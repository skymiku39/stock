"""除權息資料：從 TWSE／TPEx 取得除權息日、前收盤價、參考價與股利，存入 ex_rights_events。

price_history 是未還原價格。除權息日的跳空不是真實下跌，回測要用這張表調整標準價與停損價、
並把現金股利計入。本模組只負責取得與保存；回測套用留給 #18。

欄位語意：
- prev_close／reference_price：交易所公布的除權息前收盤價與除權息參考價，
  調整係數 = reference_price ÷ prev_close。
- value_total：權值＋息值（元／股）。
- cash_dividend：TPEx 直接提供；TWSE 只有「權值＋息值」，僅在 kind 為「息」時等於現金股利，
  「權息」時無法拆分，存 NULL。
- stock_per_1000：每仟股無償配股數（僅 TPEx 提供）。

#61：低價股名單的歷年現金股利也從這張表來（`--start/--end` 一次查一段區間，每個市場一次請求）。
「有沒有配現金」：kind 為「息」或「權息」就算有配，「權」算沒配；年度用除息日的年份。
"""
from __future__ import annotations

import argparse
import datetime as dt
import re
from pathlib import Path
from typing import Iterable, List, Optional, Sequence

import requests

from bot.backtest_universe import fetch_json, load_universe
from bot.utils import now_tw

TWSE_URL = (
    "https://www.twse.com.tw/exchangeReport/TWT49U"
    "?response=json&startDate={start}&endDate={end}"
)
TPEX_URL = (
    "https://www.tpex.org.tw/www/zh-tw/bulletin/exDailyQ"
    "?startDate={start}&endDate={end}&response=json"
)

_ROC_DATE = re.compile(r"(\d{2,3})\D+(\d{1,2})\D+(\d{1,2})")


def roc_to_iso(text: str) -> str:
    """'109年01月30日' 或 '109/01/02' → '2020-01-30'；無法解析回空字串。"""
    m = _ROC_DATE.search(str(text))
    if not m:
        return ""
    y, mo, d = (int(g) for g in m.groups())
    try:
        return dt.date(y + 1911, mo, d).isoformat()
    except ValueError:
        return ""


def _f(text: object) -> Optional[float]:
    s = str(text).replace(",", "").strip()
    if not s or s in {"--", "-", "N/A"}:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _kind(text: str) -> str:
    t = str(text)
    if "權" in t and "息" in t:
        return "權息"
    if "權" in t:
        return "權"
    if "息" in t:
        return "息"
    return t.strip()


def _index(fields: Sequence[str], *names: str) -> int:
    clean = [str(f).replace(" ", "").strip() for f in fields]
    for name in names:
        if name in clean:
            return clean.index(name)
    return -1


def parse_twse(payload: dict, *, url: str = "", retrieved_at: str = "") -> List[dict]:
    fields = payload.get("fields") or []
    i_date, i_code = _index(fields, "資料日期"), _index(fields, "股票代號")
    i_prev, i_ref = _index(fields, "除權息前收盤價"), _index(fields, "除權息參考價")
    i_val, i_kind = _index(fields, "權值+息值"), _index(fields, "權/息")
    if min(i_date, i_code, i_prev, i_ref, i_val, i_kind) < 0:
        raise ValueError("TWSE 除權息欄位與預期不符")
    rows = []
    for r in payload.get("data") or []:
        kind = _kind(r[i_kind])
        value = _f(r[i_val])
        rows.append({
            "symbol": str(r[i_code]).strip(),
            "ex_date": roc_to_iso(r[i_date]),
            "kind": kind,
            "prev_close": _f(r[i_prev]),
            "reference_price": _f(r[i_ref]),
            "value_total": value,
            "cash_dividend": value if kind == "息" else (0.0 if kind == "權" else None),
            "stock_per_1000": None,
            "market": "twse",
            "source_url": url,
            "retrieved_at": retrieved_at,
        })
    return [r for r in rows if r["ex_date"] and r["symbol"]]


def parse_tpex(payload: dict, *, url: str = "", retrieved_at: str = "") -> List[dict]:
    tables = payload.get("tables") or []
    if not tables:
        return []
    table = tables[0]
    fields = table.get("fields") or []
    i_date, i_code = _index(fields, "除權息日期"), _index(fields, "代號")
    i_prev, i_ref = _index(fields, "除權息前收盤價"), _index(fields, "除權息參考價")
    i_val, i_kind = _index(fields, "權值+息值"), _index(fields, "權/息")
    i_cash, i_stock = _index(fields, "現金股利"), _index(fields, "每仟股無償配股")
    if min(i_date, i_code, i_prev, i_ref, i_val, i_kind, i_cash, i_stock) < 0:
        raise ValueError("TPEx 除權息欄位與預期不符")
    rows = []
    for r in table.get("data") or []:
        rows.append({
            "symbol": str(r[i_code]).strip(),
            "ex_date": roc_to_iso(r[i_date]),
            "kind": _kind(r[i_kind]),
            "prev_close": _f(r[i_prev]),
            "reference_price": _f(r[i_ref]),
            "value_total": _f(r[i_val]),
            "cash_dividend": _f(r[i_cash]),
            "stock_per_1000": _f(r[i_stock]),
            "market": "tpex",
            "source_url": url,
            "retrieved_at": retrieved_at,
        })
    return [r for r in rows if r["ex_date"] and r["symbol"]]


def fetch_range(
    start: dt.date,
    end: dt.date,
    *,
    session: Optional[requests.Session] = None,
    fetcher=fetch_json,
    now: Optional[str] = None,
    registry=None,
) -> List[dict]:
    """一次查一段區間（上市、上櫃各一次請求）；有 registry 時把兩份原始回應登錄為來源文件。"""
    import json

    stamp = now or now_tw().isoformat(timespec="seconds")
    as_of = f"{start.isoformat()}~{end.isoformat()}"
    rows: List[dict] = []
    for source, url, parser in (
        ("twse_ex_rights", TWSE_URL.format(start=start.strftime("%Y%m%d"), end=end.strftime("%Y%m%d")), parse_twse),
        ("tpex_ex_rights", TPEX_URL.format(start=start.strftime("%Y/%m/%d"), end=end.strftime("%Y/%m/%d")), parse_tpex),
    ):
        payload = fetcher(url, session=session)
        parsed = parser(payload, url=url, retrieved_at=stamp)   # 欄位不符直接丟例外，不保存
        if registry is not None:
            # 資料列靠 source_url 與 retrieved_at 對回這份原始回應（不改 ex_rights_events 的結構）
            registry.capture_document(
                source, json.dumps(payload, ensure_ascii=False), source_url=url, source_ref=as_of,
                title=f"{source} {as_of}", kind="http_response", suffix="json", mime_type="application/json",
                as_of=as_of, retrieved_at=stamp, metadata={"rows": len(parsed)})
        rows += parsed
    return rows


def fetch_year(
    year: int,
    *,
    session: Optional[requests.Session] = None,
    fetcher=fetch_json,
    now: Optional[str] = None,
) -> List[dict]:
    stamp = now or now_tw().isoformat(timespec="seconds")
    twse_url = TWSE_URL.format(start=f"{year}0101", end=f"{year}1231")
    tpex_url = TPEX_URL.format(start=f"{year}/01/01", end=f"{year}/12/31")
    rows = parse_twse(fetcher(twse_url, session=session), url=twse_url, retrieved_at=stamp)
    rows += parse_tpex(fetcher(tpex_url, session=session), url=tpex_url, retrieved_at=stamp)
    return rows


_COLUMNS = (
    "symbol", "ex_date", "kind", "prev_close", "reference_price", "value_total",
    "cash_dividend", "stock_per_1000", "market", "source_url", "retrieved_at",
)


def save_events(db, rows: Iterable[dict], *, keep_existing: bool = False) -> int:
    """keep_existing=True：已有的 (symbol, ex_date) 不覆寫（回補用）；回傳實際新增或覆寫的筆數。"""
    data = [tuple(r[c] for c in _COLUMNS) for r in rows]
    if not data:
        return 0
    verb = "INSERT OR IGNORE" if keep_existing else "INSERT OR REPLACE"
    if keep_existing:
        with db.transaction(immediate=True) as c:
            before = c.execute("SELECT COUNT(*) FROM ex_rights_events").fetchone()[0]
            c.executemany(
                f"{verb} INTO ex_rights_events ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' for _ in _COLUMNS)})",
                data)
            return c.execute("SELECT COUNT(*) FROM ex_rights_events").fetchone()[0] - before
    sql = (
        f"{verb} INTO ex_rights_events ({', '.join(_COLUMNS)}) "
        f"VALUES ({', '.join('?' for _ in _COLUMNS)})"
    )
    with db.transaction(immediate=True) as c:
        c.executemany(sql, data)
    return len(data)


def load_events(db, symbol: str, *, start: str = "", end: str = "") -> List[dict]:
    sql = "SELECT * FROM ex_rights_events WHERE symbol = ?"
    args: list = [symbol]
    if start:
        sql += " AND ex_date >= ?"
        args.append(start)
    if end:
        sql += " AND ex_date <= ?"
        args.append(end)
    cur = db.conn.execute(sql + " ORDER BY ex_date", args)
    return [dict(row) for row in cur.fetchall()]


CASH_KINDS = {"息", "權息"}


def cash_dividend_years(db, symbols: Iterable[str], start_year: int, end_year: int) -> dict:
    """每檔每年（除息日年份）有沒有配現金股利與每股現金合計。

    回傳 {symbol: {year: {"paid": bool, "cash": float|None, "events": int}}}；沒有事件的年度 paid=False。
    cash：該年「息」「權息」列的現金合計；有任何一列金額未知（上市「權息」）就是 None。
    """
    wanted = sorted(set(symbols))
    out = {s: {y: {"paid": False, "cash": 0.0, "events": 0} for y in range(start_year, end_year + 1)}
           for s in wanted}
    if not wanted:
        return out
    marks = ",".join("?" for _ in wanted)
    cur = db.conn.execute(
        f"SELECT symbol, ex_date, kind, cash_dividend FROM ex_rights_events "
        f"WHERE symbol IN ({marks}) AND ex_date >= ? AND ex_date <= ?",
        (*wanted, f"{start_year}-01-01", f"{end_year}-12-31"))
    for symbol, ex_date, kind, cash in cur.fetchall():
        if kind not in CASH_KINDS:
            continue
        cell = out[symbol][int(str(ex_date)[:4])]
        cell["paid"] = True
        cell["events"] += 1
        cell["cash"] = None if cell["cash"] is None or cash is None else round(cell["cash"] + float(cash), 6)
    for years in out.values():
        for cell in years.values():
            if not cell["paid"]:
                cell["cash"] = 0.0
    return out


def verify_against_price_history(db, symbol: str) -> List[dict]:
    """交叉檢查：交易所公布的「除權息前收盤價」應等於 price_history 除權息日前一個交易日的收盤價。

    回傳每筆事件的比對結果；沒有前一日日 K 的事件標 status=no_price。
    """
    results = []
    for ev in load_events(db, symbol):
        cur = db.conn.execute(
            "SELECT date, close FROM price_history WHERE symbol = ? AND date < ? AND close > 0 "
            "ORDER BY date DESC LIMIT 1",
            (symbol, ev["ex_date"]),
        )
        row = cur.fetchone()
        if row is None or ev["prev_close"] is None:
            results.append({**ev, "status": "no_price", "ok": False})
            continue
        ok = abs(float(row["close"]) - float(ev["prev_close"])) < 0.005
        results.append({**ev, "prev_date": row["date"], "db_close": float(row["close"]),
                        "status": "ok" if ok else "mismatch", "ok": ok})
    return results


def main(argv: Optional[Sequence[str]] = None) -> int:
    from bot.stock_db import StockDB, default_db_path

    parser = argparse.ArgumentParser(description="取得除權息資料並存入 ex_rights_events")
    parser.add_argument("--from-year", type=int, default=2020)
    parser.add_argument("--to-year", type=int, default=now_tw().date().year)
    parser.add_argument("--universe", default="config/backtest_universe.json",
                        help="只保存這份清單內的標的；空字串表示全部")
    parser.add_argument("--symbols-file", type=Path,
                        help="改用這份清單（例如 data/lowprice_universe/latest.json），取代 --universe")
    parser.add_argument("--start", help="YYYY-MM-DD；和 --end 一起用時一次查整段區間，並登錄原始回應")
    parser.add_argument("--end", help="YYYY-MM-DD")
    parser.add_argument("--keep-existing", action="store_true", help="已有的 (代號, 除權息日) 不覆寫")
    parser.add_argument("--summary", type=Path,
                        help="輸出每檔每年有沒有配現金股利（JSON）；年度範圍取 --start/--end 的年份")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--db", default="", help="資料庫路徑，預設為正式資料庫")
    args = parser.parse_args(argv)

    if args.symbols_file:
        from bot.financial_history import load_symbols_file
        symbols = set(load_symbols_file(args.symbols_file))
    else:
        symbols = set(load_universe(Path(args.universe))) if args.universe else None
    if bool(args.start) != bool(args.end):
        parser.error("--start 與 --end 要一起給")
    if args.start:
        return _run_range(args, symbols)
    db = StockDB.open(path=Path(args.db) if args.db else default_db_path(args.root))
    try:
        for year in range(args.from_year, args.to_year + 1):
            rows = fetch_year(year)
            if symbols is not None:
                rows = [r for r in rows if r["symbol"] in symbols]
            print(f"{year}: 儲存 {save_events(db, rows)} 筆", flush=True)
    finally:
        db.close()
    return 0


def _run_range(args, symbols) -> int:
    import json

    from bot.runtime_state import atomic_json
    from bot.source_registry import SourceRegistry
    from bot.stock_db import StockDB, default_db_path

    start, end = dt.date.fromisoformat(args.start), dt.date.fromisoformat(args.end)
    root = args.root.resolve()
    with SourceRegistry(root) as registry:
        rows = fetch_range(start, end, registry=registry)
    fetched = len(rows)
    if symbols is not None:
        rows = [r for r in rows if r["symbol"] in symbols]
    db = StockDB.open(path=Path(args.db) if args.db else default_db_path(root))
    try:
        saved = save_events(db, rows, keep_existing=args.keep_existing)
        keys = {(r["symbol"], r["ex_date"]) for r in rows}
        stored = sum(1 for k in keys if db.conn.execute(
            "SELECT 1 FROM ex_rights_events WHERE symbol=? AND ex_date=?", k).fetchone())
        if stored != len(keys):
            raise ValueError(f"readback {stored} of {len(keys)} events")
        result = {"start": args.start, "end": args.end, "fetched": fetched, "matched": len(rows),
                  "unique_events": len(keys), "saved": saved, "readback": stored}
        if args.summary:
            wanted = sorted(symbols) if symbols is not None else sorted({r["symbol"] for r in rows})
            years = cash_dividend_years(db, wanted, start.year, end.year)
            listed = dict(db.conn.execute("SELECT symbol, listed_date FROM stock_info").fetchall())
            atomic_json(args.summary, {"start_year": start.year, "end_year": end.year,
                                       "symbols": {s: {"listed_date": listed.get(s, ""),
                                                       "years": {str(y): v for y, v in ys.items()}}
                                                   for s, ys in years.items()}})
            result["summary"] = str(args.summary)
    finally:
        db.close()
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
