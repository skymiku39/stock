"""季報的資產負債表與現金流量（#69）。

來源：公開資訊觀測站的全市場彙總（和綜合損益表彙總 `ajax_t163sb04` 同型，一季一個市場一份）：
- 資產負債表彙總 `mopsov.twse.com.tw/mops/web/ajax_t163sb05`
- 現金流量表彙總 `mopsov.twse.com.tw/mops/web/ajax_t163sb20`

同一頁依產業分成數張表（一般業、銀行、證券、金控、保險、其他），欄名不同：
一般業有流動資產／流動負債，金融業沒有；合計欄有「資產總計／資產總額」等寫法。
單位是新台幣仟元；每股參考淨值是元。現金流量是年初至當季的累計金額。

存新表 `quarterly_balance`（鍵：代號、季別），不動 `quarterly_report`。已有的列不覆寫；
某一季某個市場兩份都抓到、解析成功才寫入。負債比 = 負債總計 ÷ 資產總計（金融業本來就高，不能和一般業比）。

    python -m bot.balance_sheet --root C:\\skymiku\\stock --start 2024Q4 --end 2026Q3
    python -m bot.balance_sheet --root C:\\skymiku\\stock              # 只收最新已知的一季（已有就不連線）
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence
from urllib.parse import urlencode

from bot.utils import now_tw

HOST = "https://mopsov.twse.com.tw"
BALANCE_ENDPOINT = "ajax_t163sb05"
CASHFLOW_ENDPOINT = "ajax_t163sb20"
MARKETS = ("sii", "otc")
MIN_COMPANIES = 500          # 2019Q1 上市 914 家、上櫃約 770 家
EQUATION_TOLERANCE = 5       # 仟元；各項四捨五入後的加總誤差

_ALIASES = {
    "total_assets": ("資產總計", "資產總額"),
    "total_liabilities": ("負債總計", "負債總額"),
    "total_equity": ("權益總計", "權益總額"),
    "parent_equity": ("歸屬於母公司業主之權益合計", "歸屬於母公司業主權益合計", "歸屬於母公司業主之權益"),
    "share_capital": ("股本",),
    "bvps": ("每股參考淨值",),
}
_OPTIONAL = {"current_assets": ("流動資產",), "current_liabilities": ("流動負債",)}
_CASHFLOW = {
    "operating_cash_flow": "營業活動之淨現金流入（流出）",
    "investing_cash_flow": "投資活動之淨現金流入（流出）",
    "financing_cash_flow": "籌資活動之淨現金流入（流出）",
    "cash_end": "期末現金及約當現金餘額",
}
COLUMNS = ("symbol", "period", "market", "name", "statement_type",
           "total_assets", "current_assets", "total_liabilities", "current_liabilities",
           "total_equity", "parent_equity", "share_capital", "bvps", "debt_ratio",
           "operating_cash_flow", "investing_cash_flow", "financing_cash_flow", "cash_end",
           "source_url", "retrieved_at", "quality_status", "source_record_id", "cashflow_source_record_id")


def _number(text: object) -> Optional[float]:
    s = str(text).replace(",", "").strip()
    if s in ("", "--", "-", "N/A"):
        return None
    try:
        return float(s)
    except ValueError:
        raise ValueError(f"不是數字：{text!r}") from None


def _tables(content: bytes, year: int, quarter: int, market: str, what: str) -> List[Dict[str, str]]:
    """把一頁裡各產業的表攤平成 [{欄名: 文字}]；市場、季別、單位不符就拒收。"""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(content, "lxml")
    text = soup.get_text(" ", strip=True)
    market_label = {"sii": "上市", "otc": "上櫃"}[market]
    quarter_label = {1: "第一季", 2: "第二季", 3: "第三季", 4: "第四季"}[quarter]
    headings = " ".join(node.get_text(" ", strip=True) for node in soup.find_all(["h2", "h3", "h4"]))
    if market_label not in headings or quarter_label not in headings:
        raise ValueError(f"MOPS {what} 回應的市場或季別與請求不符")
    if "新台幣仟元" not in text:
        raise ValueError(f"MOPS {what} 回應沒有標示單位（新台幣仟元）")
    rows, seen = [], set()
    for table in soup.select("table.hasBorder"):
        headers = None
        for tr in table.find_all("tr"):
            if tr.find_parent("table") is not table:
                continue
            values = [re.sub(r"\s+", "", cell.get_text()) for cell in tr.find_all(["th", "td"], recursive=False)]
            if values and values[0] == "公司代號":
                headers = values
                continue
            if not headers or not values or not re.fullmatch(r"\d{4,6}", values[0]):
                continue
            if len(values) != len(headers):
                raise ValueError(f"MOPS {what} 列寬與表頭不符：{values[0]}")
            if values[0] in seen:
                raise ValueError(f"MOPS {what} 公司重複：{values[0]}")
            seen.add(values[0])
            rows.append(dict(zip(headers, values)))
    if len(rows) < MIN_COMPANIES:
        raise ValueError(f"MOPS {what} 只有 {len(rows)} 家，少於 {MIN_COMPANIES}，視為不完整")
    return rows


def _pick(row: Dict[str, str], names: Sequence[str]) -> Optional[str]:
    return next((row[n] for n in names if n in row), None)


def balance_rows(content: bytes, year: int, quarter: int, market: str) -> List[dict]:
    out, broken = [], []
    for row in _tables(content, year, quarter, market, "資產負債表"):
        item = {"symbol": row["公司代號"], "name": row.get("公司名稱", "")}
        for key, names in _ALIASES.items():
            raw = _pick(row, names)
            if raw is None:
                raise ValueError(f"MOPS 資產負債表 {item['symbol']} 缺欄位 {names[0]}")
            item[key] = _number(raw)
        for key, names in _OPTIONAL.items():
            raw = _pick(row, names)
            item[key] = None if raw is None else _number(raw)
        item["statement_type"] = "general" if "流動資產" in row else "financial"
        assets, liabilities, equity = item["total_assets"], item["total_liabilities"], item["total_equity"]
        if assets is None or liabilities is None or equity is None or assets <= 0:
            raise ValueError(f"MOPS 資產負債表 {item['symbol']} 的資產、負債或權益是空的")
        if abs(assets - liabilities - equity) > EQUATION_TOLERANCE:
            broken.append(item["symbol"])
        item["debt_ratio"] = round(liabilities / assets * 100, 2)
        out.append(item)
    if broken:
        raise ValueError(f"MOPS 資產負債表有 {len(broken)} 家「資產 ≠ 負債 + 權益」：{broken[:5]}")
    return out


def cashflow_rows(content: bytes, year: int, quarter: int, market: str) -> List[dict]:
    out = []
    for row in _tables(content, year, quarter, market, "現金流量表"):
        item = {"symbol": row["公司代號"]}
        for key, name in _CASHFLOW.items():
            if name not in row:
                raise ValueError(f"MOPS 現金流量表 {item['symbol']} 缺欄位 {name}")
            item[key] = _number(row[name])
        out.append(item)
    return out


def parse_period(text: str) -> tuple:
    if not re.fullmatch(r"\d{4}Q[1-4]", text or ""):
        raise ValueError(f"季別要寫成 YYYYQn：{text!r}")
    return int(text[:4]), int(text[5])


def periods_between(start: str, end: str) -> List[str]:
    (y, q), (ey, eq) = parse_period(start), parse_period(end)
    if (y, q) > (ey, eq):
        raise ValueError("起始季別晚於結束季別")
    out = []
    while (y, q) <= (ey, eq):
        out.append(f"{y}Q{q}")
        y, q = (y, q + 1) if q < 4 else (y + 1, 1)
    return out


def collect(root: Path, periods: Sequence[str], *, markets: Sequence[str] = MARKETS, refresh: bool = False,
            session=None, delay_seconds: float = 3.0, retries: int = 3, sleep=None) -> dict:
    """逐季逐市場收兩份彙總。已有資料的（季、市場）不連線，除非 refresh（仍不覆寫既有列，只補新出現的公司）。"""
    import requests

    from bot.financial_history import _fetch
    from bot.source_registry import SourceRegistry

    sess = session or requests.Session()
    result = {"status": "ok", "periods": list(periods), "collected_at": now_tw().isoformat(timespec="seconds"),
              "saved": 0, "skipped": [], "saved_by": {}, "without_cashflow": {}, "errors": []}
    with SourceRegistry(Path(root)) as registry:
        db = registry.db
        for period in periods:
            year, quarter = parse_period(period)
            for market in markets:
                key = f"{period}:{market}"
                if not refresh and db.conn.execute(
                        "SELECT 1 FROM quarterly_balance WHERE period=? AND market=? LIMIT 1",
                        (period, market)).fetchone():
                    result["skipped"].append(key)
                    continue
                data = {"encodeURIComponent": "1", "step": "1", "firstin": "1", "off": "1",
                        "TYPEK": market, "year": str(year - 1911), "season": f"{quarter:02d}"}
                meta = {"year": year, "quarter": quarter, "market": market, "request_method": "POST"}
                try:
                    fetched = {}
                    for name, endpoint, parser in (("balance", BALANCE_ENDPOINT, balance_rows),
                                                   ("cashflow", CASHFLOW_ENDPOINT, cashflow_rows)):
                        url = f"{HOST}/mops/web/{endpoint}?" + urlencode(data)
                        document, rows = _fetch(
                            registry, sess, f"quarterly_{name}_history_{market}", period, url, meta,
                            lambda raw, parser=parser: parser(raw, year, quarter, market), refresh=refresh, data=data,
                            delay_seconds=delay_seconds, retries=retries, sleep=sleep or time.sleep)
                        fetched[name] = (document, url, rows)
                except Exception as exc:  # noqa: BLE001 - 單季單市場失敗不擋其他季
                    result["errors"].append({"period": period, "market": market,
                                             "error": f"{type(exc).__name__}: {exc}"})
                    continue
                (b_doc, b_url, b_rows), (c_doc, _c_url, c_rows) = fetched["balance"], fetched["cashflow"]
                cash = {r["symbol"]: r for r in c_rows}
                stamp = now_tw().isoformat(timespec="seconds")
                full = []
                for r in b_rows:
                    c = cash.get(r["symbol"], {})
                    full.append({**{k: None for k in _CASHFLOW}, **r, **{k: c.get(k) for k in _CASHFLOW},
                                 "period": period, "market": market, "source_url": b_url, "retrieved_at": stamp,
                                 "quality_status": "ok", "source_record_id": b_doc.document_id,
                                 "cashflow_source_record_id": c_doc.document_id if c else ""})
                before = {r[0] for r in db.conn.execute(
                    "SELECT symbol FROM quarterly_balance WHERE period=?", (period,))}
                with db.transaction(immediate=True) as conn:
                    conn.executemany(
                        f"INSERT OR IGNORE INTO quarterly_balance ({', '.join(COLUMNS)}) "
                        f"VALUES ({', '.join('?' for _ in COLUMNS)})",
                        [tuple(r[col] for col in COLUMNS) for r in full])
                after = {r[0] for r in db.conn.execute(
                    "SELECT symbol FROM quarterly_balance WHERE period=?", (period,))}
                lost = [r["symbol"] for r in full if r["symbol"] not in after]
                if lost:
                    raise ValueError(f"{key} 寫入後讀不回 {len(lost)} 家：{lost[:5]}")
                result["saved_by"][key] = len(after) - len(before)
                result["saved"] += len(after) - len(before)
                missing_cash = sum(1 for r in full if r["operating_cash_flow"] is None)
                if missing_cash:
                    result["without_cashflow"][key] = missing_cash
    if result["errors"]:
        result["status"] = "partial" if result["saved"] or result["skipped"] else "failed"
    return result


def collect_latest(root: Path, *, today: Optional[dt.date] = None, **kwargs) -> dict:
    """每日收集用：最新已知的一季（法定期限隔天起）；資料庫已有就不連線。"""
    from bot.lowprice_screen import latest_known_quarter

    period = latest_known_quarter(today or now_tw().date())
    out = collect(root, [period], **kwargs)
    if out["status"] != "ok":
        raise ValueError(f"資產負債表收集不完整：{out['errors'][:2]}")
    return dict(out, period=period)


# ---------------------------------------------------------------- 查詢

def ttm(cumulative: Dict[str, Optional[float]], period: str) -> tuple:
    """(近四季合計, 缺的季別)。cumulative: {YYYYQn: 年初至當季累計}。算法和 lowprice_screen.eps_ttm 相同。"""
    year, quarter = parse_period(period)
    needed = [period] if quarter == 4 else [period, f"{year - 1}Q4", f"{year - 1}Q{quarter}"]
    missing = [p for p in needed if cumulative.get(p) is None]
    if missing:
        return None, missing
    if quarter == 4:
        return cumulative[period], []
    return cumulative[period] + cumulative[f"{year - 1}Q4"] - cumulative[f"{year - 1}Q{quarter}"], []


def snapshot(db, symbols: Sequence[str], period: str) -> Dict[str, dict]:
    """每檔在 period 那一季的每股淨值、負債比，以及近四季營業現金流（仟元）。沒有那一季的不回傳。"""
    wanted = sorted(set(symbols))
    if not wanted:
        return {}
    year, quarter = parse_period(period)
    needed = [period, f"{year - 1}Q4", f"{year - 1}Q{quarter}"]
    marks = ",".join("?" * len(wanted))
    rows: Dict[str, dict] = {}
    cash: Dict[str, dict] = {}
    cur = db.conn.execute(
        f"SELECT symbol, period, statement_type, bvps, debt_ratio, total_equity, operating_cash_flow "
        f"FROM quarterly_balance WHERE period IN (?,?,?) AND symbol IN ({marks})", needed + wanted)
    for symbol, p, kind, bvps, debt, equity, ocf in cur.fetchall():
        cash.setdefault(symbol, {})[p] = ocf
        if p == period:
            rows[symbol] = {"period": p, "statement_type": kind, "bvps": bvps, "debt_ratio": debt,
                            "total_equity": equity}
    for symbol, row in rows.items():
        value, missing = ttm(cash[symbol], period)
        row["operating_cash_flow_ttm"] = value
        if missing:
            row["operating_cash_flow_missing"] = missing
    return rows


def coverage(db, symbols: Sequence[str], periods: Sequence[str]) -> dict:
    """名單在這些季別的涵蓋情形（給完成標準用）。"""
    wanted = sorted(set(symbols))
    marks, pmarks = ",".join("?" * len(wanted)), ",".join("?" * len(periods))
    counts = dict(db.conn.execute(
        f"SELECT symbol, COUNT(*) FROM quarterly_balance WHERE symbol IN ({marks}) AND period IN ({pmarks}) "
        f"GROUP BY symbol", wanted + list(periods)).fetchall()) if wanted else {}
    full = [s for s in wanted if counts.get(s, 0) == len(periods)]
    return {"symbols": len(wanted), "periods": list(periods), "complete": len(full),
            "partial": {s: counts.get(s, 0) for s in wanted if 0 < counts.get(s, 0) < len(periods)},
            "none": [s for s in wanted if not counts.get(s)]}


def main(argv: Optional[Sequence[str]] = None) -> int:
    from bot.cli_encoding import configure_console
    from bot.stock_db import StockDB

    configure_console()
    parser = argparse.ArgumentParser(description="季報的資產負債表與現金流量（全市場彙總）")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--start", help="YYYYQn；和 --end 一起用時回補這段區間")
    parser.add_argument("--end", help="YYYYQn")
    parser.add_argument("--refresh", action="store_true", help="重新下載（既有列仍不覆寫，只補新出現的公司）")
    parser.add_argument("--delay", type=float, default=3.0)
    parser.add_argument("--no-fetch", action="store_true")
    parser.add_argument("--coverage", type=Path, help="名單檔，輸出 --start～--end 各季的涵蓋情形")
    args = parser.parse_args(argv)
    if bool(args.start) != bool(args.end):
        parser.error("--start 與 --end 要一起給")
    root = args.root.resolve()
    out: dict = {}
    if not args.no_fetch:
        if args.start:
            out["collect"] = collect(root, periods_between(args.start, args.end), refresh=args.refresh,
                                     delay_seconds=args.delay)
        else:
            out["collect"] = collect_latest(root, refresh=args.refresh, delay_seconds=args.delay)
    if args.coverage:
        if not args.start:
            parser.error("--coverage 要搭配 --start 與 --end")
        from bot.financial_history import load_symbols_file
        db = StockDB.open(root=root)
        try:
            out["coverage"] = coverage(db, load_symbols_file(args.coverage), periods_between(args.start, args.end))
        finally:
            db.close()
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0 if not out.get("collect", {}).get("errors") else 1


if __name__ == "__main__":
    raise SystemExit(main())
