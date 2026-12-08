"""注意股、處置股與交易狀態快照（#63）。

來源（都是交易所網頁的 JSON 介面，沒有文件；欄位不符就整份拒收）：
- 上市注意 `twse.com.tw/rwd/zh/announcement/notice`、上市處置 `.../punish`：可指定日期區間。
- 上櫃注意 `tpex.org.tw/www/zh-tw/bulletin/attention`、上櫃處置 `.../disposal`：可指定日期區間。
- 交易狀態快照（只有當下，沒有歷史，從開始收的那天往後累積）：
  上市變更交易（分盤集合競價）`openapi.twse.com.tw/v1/exchangeReport/TWT85U`、
  上市暫停交易 `.../TWTAWU`、上櫃 `tpex.org.tw/openapi/v1/tpex_cmode`（變更交易、分盤、管理股、停止交易等旗標）。

唯一鍵：`編號` 每天從 1 重來，不能用。注意股用（市場、代號、公告日、注意交易資訊），
處置股用（市場、代號、公布日、處置起日、處置迄日）。已有的列不覆寫。
處置的區間查詢回傳「處置期間和查詢區間重疊」的公告，所以公布日可能早於查詢起日。

    python -m bot.trading_alerts --root C:\\skymiku\\stock --start 2026-06-01 --end 2026-12-08
    python -m bot.trading_alerts --root C:\\skymiku\\stock              # 最近 14 天＋今天的快照
    python -m bot.trading_alerts --root C:\\skymiku\\stock --no-fetch --report data\\lowprice_universe\\latest.json
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

from bot.backtest_universe import fetch_json, is_common_stock
from bot.ex_rights import roc_to_iso
from bot.runtime_state import atomic_json
from bot.utils import now_tw

TWSE_NOTICE = "https://www.twse.com.tw/rwd/zh/announcement/notice?startDate={start}&endDate={end}&response=json"
TWSE_PUNISH = "https://www.twse.com.tw/rwd/zh/announcement/punish?startDate={start}&endDate={end}&response=json"
TPEX_ATTENTION = "https://www.tpex.org.tw/www/zh-tw/bulletin/attention?startDate={start}&endDate={end}&id=&response=json"
TPEX_DISPOSAL = "https://www.tpex.org.tw/www/zh-tw/bulletin/disposal?startDate={start}&endDate={end}&id=&response=json"
TWSE_ALTERED = "https://openapi.twse.com.tw/v1/exchangeReport/TWT85U"
TWSE_HALT = "https://openapi.twse.com.tw/v1/exchangeReport/TWTAWU"
TPEX_CMODE = "https://www.tpex.org.tw/openapi/v1/tpex_cmode"
DAILY_LOOKBACK_DAYS = 14

ATTENTION_COLUMNS = ("market", "symbol", "notice_date", "info", "name", "cumulative",
                     "source_url", "retrieved_at", "quality_status", "source_record_id")
DISPOSAL_COLUMNS = ("market", "symbol", "announced_date", "start_date", "end_date", "name", "cumulative",
                    "condition", "measure", "detail", "source_url", "retrieved_at", "quality_status",
                    "source_record_id")
SNAPSHOT_COLUMNS = ("snapshot_date", "market", "symbol", "status", "name", "detail",
                    "source_url", "retrieved_at", "quality_status", "source_record_id")

_NAME_LINK = re.compile(r"\(\.\./.*?\)$")
_RANGE = re.compile(r"(\d{2,3}/\d{1,2}/\d{1,2})\s*[～~]\s*(\d{2,3}/\d{1,2}/\d{1,2})")


def _table(payload: dict, market: str) -> dict:
    if market == "twse":
        if str(payload.get("stat", "")).upper() != "OK":
            raise ValueError(f"TWSE 回應狀態：{payload.get('stat')!r}")
        table = payload
    else:
        tables = payload.get("tables") or []
        if str(payload.get("stat", "")).lower() != "ok" or not tables:
            raise ValueError(f"TPEx 回應狀態：{payload.get('stat')!r}")
        table = tables[0]
    data = table.get("data") or []
    total = payload.get("total")
    if isinstance(total, int) and total != len(data):   # 有分頁就拒收，免得只存到一部分
        raise ValueError(f"回應 {len(data)} 列，總數 {total}")
    return {"fields": [str(f).strip() for f in table.get("fields") or []], "data": data}


def _columns(fields: List[str], expected: Sequence[str], what: str) -> Dict[str, int]:
    missing = [name for name in expected if name not in fields]
    if missing:
        raise ValueError(f"{what} 欄位與預期不符，缺 {missing}：{fields}")
    return {name: fields.index(name) for name in expected}


def _date(text: object, what: str) -> str:
    value = roc_to_iso(str(text))
    if not value:
        raise ValueError(f"{what} 日期無法解析：{text!r}")
    return value


def _range(text: object) -> tuple:
    m = _RANGE.search(str(text))
    if not m:
        raise ValueError(f"處置起迄無法解析：{text!r}")
    return roc_to_iso(m.group(1)), roc_to_iso(m.group(2))


def _cum(text: object) -> Optional[int]:
    try:
        return int(str(text).replace(",", "").strip())
    except ValueError:
        return None


def parse_attention(payload: dict, market: str) -> List[dict]:
    t = _table(payload, market)
    if market == "twse":
        idx = _columns(t["fields"], ("證券代號", "證券名稱", "累計次數", "注意交易資訊", "日期"), "上市注意")
        day, cum = "日期", "累計次數"
    else:
        idx = _columns(t["fields"], ("證券代號", "證券名稱", "累計", "注意交易資訊", "公告日期"), "上櫃注意")
        day, cum = "公告日期", "累計"
    rows = []
    for r in t["data"]:
        symbol = str(r[idx["證券代號"]]).strip()
        if not symbol:
            continue
        rows.append({"market": market, "symbol": symbol, "notice_date": _date(r[idx[day]], "注意"),
                     "info": str(r[idx["注意交易資訊"]]).strip(), "name": str(r[idx["證券名稱"]]).strip(),
                     "cumulative": _cum(r[idx[cum]])})
    return rows


def parse_disposal(payload: dict, market: str) -> List[dict]:
    t = _table(payload, market)
    if market == "twse":
        names = ("公布日期", "證券代號", "證券名稱", "累計", "處置條件", "處置起迄時間", "處置措施", "處置內容")
        idx = _columns(t["fields"], names, "上市處置")
        period, condition = "處置起迄時間", "處置條件"
    else:
        names = ("公布日期", "證券代號", "證券名稱", "累計", "處置起訖時間", "處置原因", "處置措施", "處置內容")
        idx = _columns(t["fields"], names, "上櫃處置")
        period, condition = "處置起訖時間", "處置原因"
    rows = []
    for r in t["data"]:
        symbol = str(r[idx["證券代號"]]).strip()
        if not symbol:     # 上櫃「本日無處置資料」的空白列
            continue
        start, end = _range(r[idx[period]])
        rows.append({"market": market, "symbol": symbol, "announced_date": _date(r[idx["公布日期"]], "處置"),
                     "start_date": start, "end_date": end,
                     "name": _NAME_LINK.sub("", str(r[idx["證券名稱"]]).strip()),
                     "cumulative": _cum(r[idx["累計"]]), "condition": str(r[idx[condition]]).strip(),
                     "measure": str(r[idx["處置措施"]]).strip(), "detail": str(r[idx["處置內容"]]).strip()})
    return rows


def _compact_roc(text: str) -> str:
    """'1151208' → '2026-12-08'。"""
    s = str(text).strip()
    if not re.fullmatch(r"\d{7}", s):
        return ""
    return roc_to_iso(f"{s[:3]}/{s[3:5]}/{s[5:]}")


def parse_snapshots(altered: list, halt: list, cmode: list, snapshot_date: str) -> List[dict]:
    """三個快照轉成 (代號, 狀態) 列；狀態：altered_trading、periodic_call、managed、halt、
    matching_frequency、financial_announcement（上櫃旗標）、twse_periodic_call、twse_halt。"""
    if not all(isinstance(x, list) for x in (altered, halt, cmode)):
        raise ValueError("交易狀態快照應為 list")
    rows = []
    for item in altered:
        if not {"Code", "Name", "PeriodicCallAuctionTrading"} <= set(item):
            raise ValueError(f"TWT85U 欄位與預期不符：{sorted(item)}")
        rows.append({"market": "twse", "symbol": str(item["Code"]).strip(), "status": "twse_periodic_call",
                     "name": str(item["Name"]).strip(), "detail": json.dumps(item, ensure_ascii=False)})
    for item in halt:
        if not {"Code", "Name", "TradingHaltDate", "TradingResumptionDate"} <= set(item):
            raise ValueError(f"TWTAWU 欄位與預期不符：{sorted(item)}")
        rows.append({"market": "twse", "symbol": str(item["Code"]).strip(), "status": "twse_halt",
                     "name": str(item["Name"]).strip(), "detail": json.dumps(
                         {**item, "halt_date": _compact_roc(item["TradingHaltDate"]),
                          "resume_date": _compact_roc(item["TradingResumptionDate"])}, ensure_ascii=False)})
    flags = {"AlteredTrading": "altered_trading", "PeriodicTrading": "periodic_call", "ManagedStock": "managed",
             "MatchingFrequency": "matching_frequency", "SuspensionOfTrading": "halt",
             "FinancialAnnouncements": "financial_announcement"}
    for item in cmode:
        clean = {str(k).strip(): v for k, v in item.items()}
        if not {"SecuritiesCompanyCode", "CompanyName", *flags} <= set(clean):
            raise ValueError(f"tpex_cmode 欄位與預期不符：{sorted(clean)}")
        for key, status in flags.items():
            if str(clean[key]).strip():
                rows.append({"market": "tpex", "symbol": str(clean["SecuritiesCompanyCode"]).strip(),
                             "status": status, "name": str(clean["CompanyName"]).strip(),
                             "detail": json.dumps(clean, ensure_ascii=False)})
    return [dict(r, snapshot_date=snapshot_date) for r in rows if r["symbol"]]


def _insert(db, table: str, columns: Sequence[str], rows: List[dict]) -> int:
    with db.transaction(immediate=True) as c:
        before = c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        c.executemany(f"INSERT OR IGNORE INTO {table} ({', '.join(columns)}) "
                      f"VALUES ({', '.join('?' for _ in columns)})",
                      [tuple(r[col] for col in columns) for r in rows])
        return c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] - before


def _register(registry, source: str, url: str, payload, as_of: str, stamp: str, rows: int) -> str:
    document = registry.capture_document(
        source, json.dumps(payload, ensure_ascii=False), source_url=url, source_ref=as_of,
        title=f"{source} {as_of}", kind="http_response", suffix="json", mime_type="application/json",
        as_of=as_of, retrieved_at=stamp, metadata={"rows": rows})
    return document.document_id


def collect_range(root: Path, start: dt.date, end: dt.date, *, fetcher: Callable = fetch_json) -> dict:
    """四份名單各一次請求；先全部解析成功才登錄與寫入。"""
    from bot.source_registry import SourceRegistry

    stamp = now_tw().isoformat(timespec="seconds")
    as_of = f"{start.isoformat()}~{end.isoformat()}"
    twse = dict(start=start.strftime("%Y%m%d"), end=end.strftime("%Y%m%d"))
    tpex = dict(start=start.strftime("%Y/%m/%d"), end=end.strftime("%Y/%m/%d"))
    plan = [
        ("twse_attention", TWSE_NOTICE.format(**twse), "twse", parse_attention, "trading_attention", ATTENTION_COLUMNS),
        ("twse_disposal", TWSE_PUNISH.format(**twse), "twse", parse_disposal, "trading_disposal", DISPOSAL_COLUMNS),
        ("tpex_attention", TPEX_ATTENTION.format(**tpex), "tpex", parse_attention, "trading_attention", ATTENTION_COLUMNS),
        ("tpex_disposal", TPEX_DISPOSAL.format(**tpex), "tpex", parse_disposal, "trading_disposal", DISPOSAL_COLUMNS),
    ]
    fetched = []
    for source, url, market, parser, table, columns in plan:
        payload = fetcher(url)
        fetched.append((source, url, payload, parser(payload, market), table, columns))
    result = {"status": "ok", "start": start.isoformat(), "end": end.isoformat(), "collected_at": stamp}
    with SourceRegistry(Path(root)) as registry:
        for source, url, payload, rows, table, columns in fetched:
            doc = _register(registry, source, url, payload, as_of, stamp, len(rows))
            rows = [dict(r, source_url=url, retrieved_at=stamp, quality_status="ok", source_record_id=doc)
                    for r in rows]
            result[source] = {"rows": len(rows), "saved": _insert(registry.db, table, columns, rows)}
    return result


def collect_snapshots(root: Path, *, fetcher: Callable = fetch_json, today: Optional[dt.date] = None) -> dict:
    """當下的變更交易、暫停交易、上櫃交易狀態；同一天重收不重複寫入。"""
    from bot.source_registry import SourceRegistry

    day = (today or now_tw().date()).isoformat()
    stamp = now_tw().isoformat(timespec="seconds")
    payloads = {url: fetcher(url) for url in (TWSE_ALTERED, TWSE_HALT, TPEX_CMODE)}
    rows = parse_snapshots(payloads[TWSE_ALTERED], payloads[TWSE_HALT], payloads[TPEX_CMODE], day)
    with SourceRegistry(Path(root)) as registry:
        db = registry.db
        if db.conn.execute("SELECT 1 FROM trading_status_snapshots WHERE snapshot_date=? LIMIT 1", (day,)).fetchone():
            return {"status": "ok", "snapshot_date": day, "rows": len(rows), "saved": 0, "note": "今天已經收過"}
        docs = {}
        for source, url in (("twse_altered_trading", TWSE_ALTERED), ("twse_trading_halt", TWSE_HALT),
                            ("tpex_trading_mode", TPEX_CMODE)):
            docs[url] = _register(registry, source, url, payloads[url], day, stamp, len(payloads[url]))
        url_of = {"twse_periodic_call": TWSE_ALTERED, "twse_halt": TWSE_HALT}
        full = [dict(r, source_url=url_of.get(r["status"], TPEX_CMODE), retrieved_at=stamp, quality_status="ok",
                     source_record_id=docs[url_of.get(r["status"], TPEX_CMODE)]) for r in rows]
        saved = _insert(db, "trading_status_snapshots", SNAPSHOT_COLUMNS, full)
    return {"status": "ok", "snapshot_date": day, "rows": len(rows), "saved": saved}


def collect_daily(root: Path, *, fetcher: Callable = fetch_json, today: Optional[dt.date] = None) -> dict:
    """每日收集用：最近 DAILY_LOOKBACK_DAYS 天的名單（漏收的日子會補上）＋今天的快照。"""
    today = today or now_tw().date()
    out = collect_range(root, today - dt.timedelta(days=DAILY_LOOKBACK_DAYS), today, fetcher=fetcher)
    out["snapshots"] = collect_snapshots(root, fetcher=fetcher, today=today)
    return out


# ---------------------------------------------------------------- 查詢

def disposals_on(db, symbol: str, day: str) -> List[dict]:
    """某檔在某日是否在處置期間（含起迄兩天）。"""
    cur = db.conn.execute(
        "SELECT * FROM trading_disposal WHERE symbol=? AND start_date<=? AND end_date>=? ORDER BY start_date",
        (symbol, day, day))
    return [dict(r) for r in cur.fetchall()]


def attention_days(db, symbol: str, end: str, days: int) -> int:
    """end 往前 days 個日曆天（含 end）內，被列注意股的天數（同一天多個條件算一天）。"""
    start = (dt.date.fromisoformat(end) - dt.timedelta(days=days - 1)).isoformat()
    return db.conn.execute(
        "SELECT COUNT(DISTINCT notice_date) FROM trading_attention WHERE symbol=? AND notice_date BETWEEN ? AND ?",
        (symbol, start, end)).fetchone()[0]


def report(db, symbols: Sequence[str], start: str, end: str) -> dict:
    """名單在 [start, end] 內被列注意股的天數、處置次數（給 #58／#67 定排除規則用）。"""
    wanted = [s for s in symbols if is_common_stock(s)]
    rows = {}
    for s in wanted:
        attention = db.conn.execute(
            "SELECT COUNT(DISTINCT notice_date) FROM trading_attention WHERE symbol=? AND notice_date BETWEEN ? AND ?",
            (s, start, end)).fetchone()[0]
        disposal = db.conn.execute(
            "SELECT COUNT(*) FROM trading_disposal WHERE symbol=? AND start_date<=? AND end_date>=?",
            (s, end, start)).fetchone()[0]
        rows[s] = {"attention_days": attention, "disposals": disposal}

    def bucket(key, edges):
        out = {}
        for lo, hi in edges:
            label = f"{lo}" if lo == hi else (f"{lo}+" if hi is None else f"{lo}-{hi}")
            out[label] = sum(1 for v in rows.values() if v[key] >= lo and (hi is None or v[key] <= hi))
        return out
    return {"start": start, "end": end, "symbols": len(wanted),
            "with_attention": sum(1 for v in rows.values() if v["attention_days"]),
            "with_disposal": sum(1 for v in rows.values() if v["disposals"]),
            "attention_days": bucket("attention_days", [(0, 0), (1, 2), (3, 5), (6, 10), (11, 20), (21, None)]),
            "disposals": bucket("disposals", [(0, 0), (1, 1), (2, 3), (4, None)]),
            "rows": rows}


def main(argv: Optional[Sequence[str]] = None) -> int:
    from bot.cli_encoding import configure_console
    from bot.stock_db import StockDB

    configure_console()
    parser = argparse.ArgumentParser(description="注意股、處置股與交易狀態快照")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--start", help="YYYY-MM-DD；和 --end 一起用時回補這段區間（不收快照）")
    parser.add_argument("--end", help="YYYY-MM-DD")
    parser.add_argument("--no-fetch", action="store_true")
    parser.add_argument("--report", type=Path, help="名單檔，輸出近 --days 天的分布")
    parser.add_argument("--days", type=int, default=183)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if bool(args.start) != bool(args.end):
        parser.error("--start 與 --end 要一起給")
    root = args.root.resolve()
    out: dict = {}
    if not args.no_fetch:
        if args.start:
            out["collect"] = collect_range(root, dt.date.fromisoformat(args.start), dt.date.fromisoformat(args.end))
        else:
            out["collect"] = collect_daily(root)
    if args.report:
        from bot.financial_history import load_symbols_file
        end = args.end or now_tw().date().isoformat()
        start = (dt.date.fromisoformat(end) - dt.timedelta(days=args.days - 1)).isoformat()
        db = StockDB.open(root=root)
        try:
            result = report(db, load_symbols_file(args.report), start, end)
        finally:
            db.close()
        if args.output:
            atomic_json(args.output, result)
        out["report"] = {k: v for k, v in result.items() if k != "rows"}
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
