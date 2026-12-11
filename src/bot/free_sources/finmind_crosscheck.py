"""FinMind 台股資料交叉核對：月營收、損益表關鍵科目 vs. 本地資料庫。

規格見 docs/free-sources/finmind.md。資料來源：FinMind（https://finmindtrade.com）。
唯讀開啟資料庫；報告寫到 root/data/reports/finmind_crosscheck_<台灣日期>.json。

沒有指定 --symbols 時，範圍是持股＋追蹤名單，依額度分批（第三階段，見文件）。

用法：
    python -m bot.free_sources.finmind_crosscheck [--root .] [--db 路徑] [--symbols 2330,1514]
        [--max-requests 300] [--dry-run]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from bot.free_sources.base import SourceError, redact
from bot.free_sources.finmind import FinMindClient
from bot.free_sources.quota import QuotaExceeded, default_quota
from bot.runtime_state import atomic_json
from bot.utils import get_logger, now_tw

log = get_logger(__name__)

SOURCE_NAME = "FinMind"
REVENUE_DATASET = "TaiwanStockMonthRevenue"
STATEMENT_DATASET = "TaiwanStockFinancialStatements"
MONTHS = 3
QUARTERS = 4

# 容許誤差（見文件）
REVENUE_REL_TOL = 0.001      # 營收：相對 0.1%
EPS_ABS_TOL = 0.05           # EPS：絕對 0.05 元，或相對 0.5%（取較大者）
EPS_REL_TOL = 0.005
MARGIN_ABS_TOL = 0.05        # 利潤率：0.05 個百分點

MATCH, MISMATCH, DB_MISSING, SOURCE_MISSING = "match", "mismatch", "db_missing", "source_missing"
# 不可比：累計 EPS 不一致但營收、營益率都一致（推測股數變動）；不適用：金融業資料庫刻意不存營收（見文件）。
# 兩者都不算不一致、也不算缺資料。
NOT_COMPARABLE, NOT_APPLICABLE = "not_comparable", "not_applicable"
# 尚未到期：資料庫沒有那個月的營收，但申報期限（次月 10 日）加緩衝還沒過（規則與新鮮度檢查共用：
# data_freshness.latest_due_revenue_month）。FinMind 會先有提早申報的公司，這不是資料庫缺資料。
NOT_YET_DUE = "not_yet_due"
STATUSES = (MATCH, MISMATCH, DB_MISSING, SOURCE_MISSING, NOT_COMPARABLE, NOT_APPLICABLE, NOT_YET_DUE)
NOT_YET_DUE_NOTE = "申報期限（次月 10 日）加緩衝還沒過，資料庫還沒有不算缺資料"
SHARE_CHANGE_NOTE = "營收與營業利益一致，EPS 差異推測為股數變動"
FINANCIAL_INDUSTRY_KEYWORDS = ("金融", "保險")   # stock_info.industry，例：金融保險業（company_info 產業別 17）

REQUESTS_PER_SYMBOL = 2
DEFAULT_MAX_REQUESTS = 300   # 每次執行上限；免費 600／小時，自訂計數器 500／小時
DEFAULT_RECHECK_DAYS = 7
_COMPANY = re.compile(r"^[1-9]\d{3}$")   # 公司代號；ETF（0 開頭）沒有財報


def report_path(root: Path, day: dt.date) -> Path:
    return Path(root) / "data" / "reports" / f"finmind_crosscheck_{day.isoformat()}.json"


def state_path(root: Path) -> Path:
    return Path(root) / "data" / "free_sources" / "finmind_crosscheck_state.json"


# ---------------- 資料庫（唯讀） ----------------
def _open_ro(db_path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True, timeout=30)


def _db_rows(con: sqlite3.Connection, sql: str, params: tuple) -> List[tuple]:
    try:
        return con.execute(sql, params).fetchall()
    except sqlite3.Error:
        return []


# ---------------- 比對 ----------------
def _num(value: Any) -> Optional[float]:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _item(kind: str, symbol: str, period: str, field: str, db: Optional[float],
          fm: Optional[float], tol: float, unit: str, rel: float = 0.0) -> dict:
    """db / fm 已換算成同一單位。db 為空或 0 而 FinMind 有值 → db_missing。"""
    if fm is None:
        status, diff = SOURCE_MISSING, None
    elif db is None or (db == 0 and fm != 0):
        status, diff = DB_MISSING, None
    else:
        diff = db - fm
        status = MATCH if abs(diff) <= max(tol, rel * abs(fm)) else MISMATCH
    return {"kind": kind, "symbol": symbol, "period": period, "field": field,
            "db": db, "finmind": fm, "diff": None if diff is None else round(diff, 4),
            "unit": unit, "status": status}


def compare_revenue(symbol: str, rows: List[dict], db_rows: Dict[str, float],
                    due_through: Optional[str] = None) -> List[dict]:
    """FinMind 月營收（元）對資料庫 monthly_revenue（千元）；取 FinMind 最新 MONTHS 個月。

    due_through：申報期限已過的最新月份（YYYY-MM）。比它新的月份資料庫沒有時標 not_yet_due，不算 db_missing；
    資料庫有值就照常比。沒給（None）時維持原行為。
    """
    by_month: Dict[str, float] = {}
    for r in rows:
        try:
            ym = f"{int(r['revenue_year']):04d}-{int(r['revenue_month']):02d}"
        except (KeyError, TypeError, ValueError):
            continue
        v = _num(r.get("revenue"))
        if v is not None:
            by_month[ym] = v
    out = []
    for ym in sorted(by_month, reverse=True)[:MONTHS]:
        fm = by_month[ym] / 1000.0   # 元 -> 千元
        item = _item("monthly_revenue", symbol, ym, "revenue", db_rows.get(ym), fm,
                     0.0, "千元", REVENUE_REL_TOL)
        if item["status"] == DB_MISSING and due_through and ym > due_through:
            item.update(status=NOT_YET_DUE, note=NOT_YET_DUE_NOTE)
        out.append(item)
    return out


def _quarter_label(date: str) -> Optional[tuple]:
    try:
        year, month = int(date[:4]), int(date[5:7])
    except (TypeError, ValueError):
        return None
    q = {3: 1, 6: 2, 9: 3, 12: 4}.get(month)
    return (year, q) if q else None


def is_financial(industry: Optional[str]) -> bool:
    """stock_info.industry 是否屬金融、證券、金控、保險（官方產業別「金融保險業」）。"""
    text = str(industry or "")
    return any(k in text for k in FINANCIAL_INDUSTRY_KEYWORDS)


def _special(item: dict, status: str, note: str) -> dict:
    item.update(status=status, diff=None, note=note)
    return item


def compare_statements(symbol: str, rows: List[dict], db_rows: Dict[str, dict],
                       financial: bool = False) -> List[dict]:
    """FinMind 單季損益表對資料庫 quarterly_report（累計、營收千元）。

    revenue、eps、op_margin（OperatingIncome / Revenue）：FinMind 各季加總成年初累計再比；累計所需的季別
    FinMind 缺任何一季就標 source_missing（無法驗證）。
    EPS 超出容許誤差、但同期營收與營益率都 match → not_comparable（股數變動時各季 EPS 加總本來就
    不等於累計 EPS）；營收或營益率任一不是 match（含不適用、缺資料）→ 維持 mismatch。
    financial（金融保險業）且資料庫營收為空時，revenue、op_margin 標 not_applicable。
    """
    table: Dict[tuple, Dict[str, float]] = {}
    for r in rows:
        key = _quarter_label(str(r.get("date") or ""))
        v = _num(r.get("value"))
        if key and v is not None and r.get("type"):
            table.setdefault(key, {})[str(r["type"])] = v
    quarters = sorted((k for k, v in table.items() if "Revenue" in v or "EPS" in v), reverse=True)[:QUARTERS]
    out = []
    for year, q in quarters:
        period = f"{year}Q{q}"
        parts = [table.get((year, i)) for i in range(1, q + 1)]
        complete = all(parts)

        def ytd(name: str) -> Optional[float]:
            if not complete or any(name not in p for p in parts):
                return None
            return sum(p[name] for p in parts)

        db = db_rows.get(period)
        rev, eps, op = ytd("Revenue"), ytd("EPS"), ytd("OperatingIncome")
        margin = op / rev * 100 if (op is not None and rev) else None
        rev_item = _item("quarterly_report", symbol, period, "revenue",
                         db and db.get("revenue"), None if rev is None else rev / 1000.0, 0.0, "千元(累計)", REVENUE_REL_TOL)
        op_item = _item("quarterly_report", symbol, period, "op_margin",
                        db and db.get("op_margin"), margin, MARGIN_ABS_TOL, "%(累計)")
        if financial and not (db and db.get("revenue")):
            note = "金融保險業：資料庫刻意不存營收與三率"
            rev_item, op_item = _special(rev_item, NOT_APPLICABLE, note), _special(op_item, NOT_APPLICABLE, note)
        eps_item = _item("quarterly_report", symbol, period, "eps",
                         db and db.get("eps"), eps, EPS_ABS_TOL, "元(累計)", EPS_REL_TOL)
        if eps_item["status"] == MISMATCH and rev_item["status"] == op_item["status"] == MATCH:
            eps_item.update(status=NOT_COMPARABLE, note=SHARE_CHANGE_NOTE)   # 保留 diff 供查
        out.extend((rev_item, eps_item, op_item))
    return out


def summarize(items: List[dict]) -> Dict[str, int]:
    s = {k: 0 for k in STATUSES}
    for it in items:
        s[it["status"]] += 1
    s["total"] = len(items)
    return s


# ---------------- 範圍與分批 ----------------
def default_symbols(root: Path) -> List[str]:
    from bot.held_symbols import load_held_symbols
    return load_held_symbols(root)


def _tracked_symbols(root: Path, settings: Any) -> List[str]:
    """追蹤名單（SYMBOLS、watchlist、主動式 ETF 持股），與每日研究同一份定義。"""
    from bot.daily_research import tracked_tickers
    return tracked_tickers(root, settings)


def scope_symbols(root: Path, settings: Any) -> tuple:
    """回傳 (持股, 範圍)。範圍＝持股＋追蹤名單，只留公司代號；追蹤名單讀不到就只用持股。"""
    held = [s for s in dict.fromkeys(default_symbols(root)) if _COMPANY.match(s)]
    try:
        tracked = _tracked_symbols(root, settings)
    except Exception as exc:  # noqa: BLE001 - 追蹤名單壞掉不該讓持股核對也停
        log.warning("finmind crosscheck: tracked symbols unavailable: %s", exc)
        tracked = []
    scope = list(dict.fromkeys(held + sorted(s for s in tracked if _COMPANY.match(str(s)))))
    return held, scope


def load_state(root: Path) -> Dict[str, dict]:
    try:
        data = json.loads(state_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    symbols = data.get("symbols") if isinstance(data, dict) else None
    return {str(k): v for k, v in symbols.items() if isinstance(v, dict)} if isinstance(symbols, dict) else {}


def db_fingerprint(con: Optional[sqlite3.Connection], symbol: str) -> str:
    """資料庫該檔的最新月份／季別與筆數；有新資料或回補時就會變。"""
    if con is None:
        return ""
    rev = _db_rows(con, "SELECT MAX(year_month), COUNT(*) FROM monthly_revenue WHERE symbol=?", (symbol,))
    q = _db_rows(con, "SELECT MAX(period), COUNT(*) FROM quarterly_report WHERE symbol=?", (symbol,))
    r0, q0 = (rev[0] if rev else (None, 0)), (q[0] if q else (None, 0))
    return f"{r0[0] or ''}:{r0[1]}|{q0[0] or ''}:{q0[1]}"


def select_batch(scope: List[str], held: List[str], state: Dict[str, dict], fingerprints: Dict[str, str],
                 today: dt.date, max_symbols: int, recheck_days: int = DEFAULT_RECHECK_DAYS) -> dict:
    """依優先序挑這次要查的標的。

    0 持股（每天）、1 從沒核對、2 資料庫指紋變了、3 超過 recheck_days 天沒核對；其他不查。
    當天已核對過的不重查。同優先序內上次核對越早越先。
    """
    held_set = set(held)
    due, not_due = [], []
    for sym in scope:
        st = state.get(sym) or {}
        last = str(st.get("checked") or "")
        try:
            age = (today - dt.date.fromisoformat(last)).days if last else None
        except ValueError:
            age = None
        if age == 0:
            not_due.append(sym)
            continue
        if sym in held_set:
            tier = 0
        elif age is None:
            tier = 1
        elif st.get("fingerprint") != fingerprints.get(sym):
            tier = 2
        elif age >= recheck_days:
            tier = 3
        else:
            not_due.append(sym)
            continue
        due.append((tier, last, sym))
    due.sort()
    n = max(0, int(max_symbols))
    return {"selected": [d[2] for d in due[:n]], "deferred": [d[2] for d in due[n:]],
            "not_due": not_due, "tiers": {d[2]: d[0] for d in due}}


def _setting(settings: Any, name: str, default: Any) -> Any:
    value = getattr(settings, name, None) if settings is not None else None
    return default if value in (None, "") else value


def _load_settings(root: Path) -> Any:
    from bot.config import Settings
    env_file = root / ".env"
    return Settings(_env_file=str(env_file)) if env_file.exists() else Settings()


# ---------------- 主流程 ----------------
def run_crosscheck(
    root: Path,
    *,
    now: Optional[dt.datetime] = None,
    settings: Any = None,
    client: Optional[FinMindClient] = None,
    symbols: Optional[List[str]] = None,
    db_path: Optional[Path] = None,
    dry_run: bool = False,
    max_requests: Optional[int] = None,
) -> dict:
    root = Path(root)
    now = now or now_tw()
    today = now.date()
    if settings is None and client is None:
        settings = _load_settings(root)
    db_path = Path(db_path) if db_path else root / "data" / "stock.db"
    path = report_path(root, today)
    start_rev = (today.replace(day=1) - dt.timedelta(days=MONTHS * 31 + 31)).replace(day=1)
    start_stmt = dt.date(today.year - 2, 1, 1)
    from bot.data_freshness import latest_due_revenue_month
    due_through = latest_due_revenue_month(today)
    batched = symbols is None
    limit = int(max_requests if max_requests is not None
                else _setting(settings, "finmind_crosscheck_max_requests", DEFAULT_MAX_REQUESTS))
    recheck_days = int(_setting(settings, "finmind_crosscheck_recheck_days", DEFAULT_RECHECK_DAYS))

    if not dry_run and client is None:
        key = str(getattr(settings, "finmind_token", "") or "").strip()
        if not key:
            return {"status": "skipped", "source": SOURCE_NAME, "reason": "no FINMIND_TOKEN"}
        client = FinMindClient(key, quota=default_quota("finmind", directory=root / "data" / "api_quota"))

    try:
        con = _open_ro(db_path)
    except sqlite3.Error as exc:
        if dry_run:
            con = None
        else:
            return {"status": "error", "source": SOURCE_NAME, "errors": {"db": str(exc)},
                    "symbols": list(symbols or [])}
    state = load_state(root)
    try:
        if batched:
            held, scope = scope_symbols(root, settings)
            fingerprints = {s: db_fingerprint(con, s) for s in scope}
            quota = getattr(client, "quota", None) if client is not None else default_quota(
                "finmind", directory=root / "data" / "api_quota")
            remaining = quota.remaining() if hasattr(quota, "remaining") else None
            budget = limit if remaining is None else min(limit, remaining)
            plan = select_batch(scope, held, state, fingerprints, today,
                                budget // REQUESTS_PER_SYMBOL, recheck_days)
            syms = plan["selected"]
            batch = {"scope": len(scope), "due": len(plan["selected"]) + len(plan["deferred"]),
                     "selected": len(syms), "deferred": plan["deferred"], "not_due": len(plan["not_due"]),
                     "max_requests": limit, "quota_remaining": remaining, "budget": budget}
        else:
            syms = list(dict.fromkeys(symbols))
            fingerprints = {s: db_fingerprint(con, s) for s in syms}
            batch = None

        if dry_run:
            out = {"status": "dry_run", "source": SOURCE_NAME, "symbols": syms,
                   "planned_requests": len(syms) * REQUESTS_PER_SYMBOL, "db": str(db_path), "path": str(path)}
            if batch is not None:
                out["batch"] = batch
            return out

        items: List[dict] = []
        errors: Dict[str, str] = {}
        requests_made = 0
        status = "ok"
        checked: Dict[str, List[dict]] = {}
        if batched and not syms and batch["due"]:
            status = "quota_exceeded"   # 還有該查的，但這個小時的額度不夠一檔
            errors["quota"] = f"hourly budget {budget} < {REQUESTS_PER_SYMBOL} requests"
        for sym in syms:
            db_rev = {str(r[0]): _num(r[1]) for r in _db_rows(
                con, "SELECT year_month, revenue FROM monthly_revenue WHERE symbol=?", (sym,))}
            db_rev = {k.replace("/", "-")[:7]: v for k, v in db_rev.items()}
            db_q = {str(r[0]): {"eps": _num(r[1]), "revenue": _num(r[2]), "op_margin": _num(r[3])}
                    for r in _db_rows(con, "SELECT period, eps, revenue, op_margin FROM quarterly_report WHERE symbol=?", (sym,))}
            industry = _db_rows(con, "SELECT industry FROM stock_info WHERE symbol=?", (sym,))
            financial = is_financial(industry[0][0] if industry else "")
            plan_steps = (
                ("revenue", REVENUE_DATASET, start_rev,
                 lambda rows: compare_revenue(sym, rows, db_rev, due_through)),
                ("statements", STATEMENT_DATASET, start_stmt,
                 lambda rows: compare_statements(sym, rows, db_q, financial)),
            )
            sym_items: List[dict] = []
            ok_steps = 0
            for label, dataset, start, fn in plan_steps:
                try:
                    requests_made += 1
                    rows = client.data(dataset, sym, start.isoformat(), today.isoformat())
                except QuotaExceeded as exc:
                    requests_made -= 1
                    status = "quota_exceeded"
                    errors[f"{sym}:{label}"] = str(exc)
                    break
                except SourceError as exc:
                    errors[f"{sym}:{label}"] = redact(f"{exc.kind}: {exc.message}")
                    log.warning("finmind crosscheck %s %s failed: %s", sym, label, exc.kind)
                    if exc.kind == "quota_exhausted":
                        status = "quota_exceeded"
                        break
                    continue
                sym_items.extend(fn(rows))
                ok_steps += 1
            items.extend(sym_items)
            if ok_steps == len(plan_steps):
                checked[sym] = sym_items
            if status == "quota_exceeded":
                break
    finally:
        if con is not None:
            con.close()

    if status == "ok" and errors:
        status = "partial" if items else "error"
    for sym, sym_items in checked.items():
        c = summarize(sym_items)
        state[sym] = {"checked": today.isoformat(), "fingerprint": fingerprints.get(sym, ""),
                      "mismatch": c[MISMATCH], "db_missing": c[DB_MISSING]}
    if checked:
        atomic_json(state_path(root), {"source": SOURCE_NAME, "updated_at": now.isoformat(timespec="seconds"),
                                       "symbols": state})
    in_scope = set(scope) if batched else set(syms)
    seen_now = {it["symbol"] for it in items}
    outstanding = [{"symbol": s, "checked": st.get("checked"), "mismatch": int(st.get("mismatch") or 0),
                    "db_missing": int(st.get("db_missing") or 0)}
                   for s, st in sorted(state.items())
                   if s in in_scope and s not in seen_now
                   and (int(st.get("mismatch") or 0) or int(st.get("db_missing") or 0))]
    counts = summarize(items)
    report = {
        "status": status,
        "source": SOURCE_NAME,
        "source_url": "https://finmindtrade.com",
        "generated_at": now.isoformat(timespec="seconds"),
        "date": today.isoformat(),
        "symbols": syms,
        "requests": requests_made,
        "summary": counts,
        "inconsistent": counts[MISMATCH] > 0,
        "has_db_missing": counts[DB_MISSING] > 0,
        "not_yet_due": counts[NOT_YET_DUE],          # 尚未到申報期限的月營收筆數（不算缺資料）
        "revenue_due_through": due_through,
        "errors": errors,
        "batch": batch,
        "outstanding": outstanding,
        "items": items,
    }
    atomic_json(path, report)
    report["path"] = str(path)
    return report


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="FinMind 台股資料交叉核對（月營收、損益表）")
    ap.add_argument("--root", default=".", help="專案根目錄（報告與用量檔寫在這裡）")
    ap.add_argument("--db", default=None, help="資料庫路徑（預設 <root>/data/stock.db；唯讀開啟）")
    ap.add_argument("--symbols", default=None, help="逗號分隔代號；預設用持股名單")
    ap.add_argument("--max-requests", type=int, default=None,
                    help=f"這次最多送幾次請求（預設設定值 {DEFAULT_MAX_REQUESTS}；每檔 {REQUESTS_PER_SYMBOL} 次）")
    ap.add_argument("--dry-run", action="store_true", help="只列出計畫，不連網、不寫檔")
    args = ap.parse_args(argv)
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()] if args.symbols else None
    result = run_crosscheck(Path(args.root), symbols=symbols,
                            db_path=Path(args.db) if args.db else None, dry_run=args.dry_run,
                            max_requests=args.max_requests)
    result.pop("items", None) if args.dry_run else None
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result.get("status") in ("error", "quota_exceeded") else 0


if __name__ == "__main__":
    sys.exit(main())
