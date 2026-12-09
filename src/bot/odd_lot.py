"""盤中零股每日行情（#70）。

來源（交易所網頁的 JSON 介面，一份檔涵蓋全市場；欄位不符就整份拒收）：
- 上市 `twse.com.tw/rwd/zh/afterTrading/TWTC7U?date=YYYYMMDD`：盤中零股交易行情單。
  最後一列是「合計」，用來核對成交股數、筆數、金額的加總。休市日回「沒有符合條件的資料」。
- 上櫃 `tpex.org.tw/www/zh-tw/afterTrading/oddQuote?date=YYYY/MM/DD`：盤中零股每日收盤行情。
  休市日回空表；沒成交的價格是 0.00。

單位是「股」與「元」，不是張。只收盤中零股（09:00–13:30），不含盤後零股；
`price_history` 的成交量定義不變。收盤當天 15:00 前不收（和 #73 同一條規則）。
唯一鍵（代號、交易日）；已有的列不覆寫。

    python -m bot.odd_lot --root C:\\skymiku\\stock                       # 最近 7 天缺的交易日
    python -m bot.odd_lot --root C:\\skymiku\\stock --start 2026-09-01 --end 2026-12-09
    python -m bot.odd_lot --root C:\\skymiku\\stock --no-fetch --report data\\lowprice_universe\\latest.json --as-of 2026-12-09
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

from bot.backtest_universe import fetch_json
from bot.runtime_state import atomic_json
from bot.utils import now_tw

TWSE_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/TWTC7U?date={day}&response=json"
TPEX_URL = "https://www.tpex.org.tw/www/zh-tw/afterTrading/oddQuote?date={day}&response=json"
MARKETS = ("twse", "tpex")
MIN_ROWS = {"twse": 500, "tpex": 300}     # 2021 年初上市約 1,100 檔、上櫃約 880 檔
DAILY_LOOKBACK_DAYS = 7
FINAL_HOUR = 15
DEFAULT_SESSIONS = 20

COLUMNS = ("symbol", "trade_date", "market", "name", "shares", "trades", "amount",
           "open", "close", "high", "low",
           "source_url", "retrieved_at", "quality_status", "source_record_id")

_TWSE_FIELDS = ("證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額",
                "當日第一次成交價", "當日最後一次成交價", "當日最高價", "當日最低價")
_TPEX_FIELDS = ("代號", "名稱", "成交股數", "成交筆數", "成交金額(元)", "首筆成交價", "最後成交價", "最高", "最低")


def _int(text: object, what: str) -> int:
    try:
        value = int(str(text).replace(",", "").strip())
    except ValueError:
        raise ValueError(f"{what} 不是整數：{text!r}") from None
    if value < 0:
        raise ValueError(f"{what} 是負數：{text!r}")
    return value


def _price(text: object) -> Optional[float]:
    """沒成交時上市給 '-'、上櫃給 '0.00'，都存成 None。"""
    s = str(text).replace(",", "").strip()
    try:
        value = float(s)
    except ValueError:
        return None
    return value if value > 0 else None


def _columns(fields: Sequence[object], expected: Sequence[str], what: str) -> Dict[str, int]:
    clean = [str(f).strip() for f in fields]
    missing = [name for name in expected if name not in clean]
    if missing:
        raise ValueError(f"{what} 欄位與預期不符，缺 {missing}：{clean}")
    return {name: clean.index(name) for name in expected}


def _check_rows(rows: List[dict], market: str) -> List[dict]:
    if len(rows) < MIN_ROWS[market]:
        raise ValueError(f"{market} 只有 {len(rows)} 檔，少於 {MIN_ROWS[market]}，視為不完整")
    symbols = [r["symbol"] for r in rows]
    if len(set(symbols)) != len(symbols):
        raise ValueError(f"{market} 有重複代號")
    for r in rows:
        if (r["shares"] == 0) != (r["trades"] == 0):     # 金額不比：不到 1 元的成交會被捨去成 0
            raise ValueError(f"{market} {r['symbol']} 成交股數與筆數不一致：{r}")
    return rows


def parse_twse(payload: dict, day: dt.date) -> Optional[List[dict]]:
    """回傳 None 代表那天沒有資料（休市，或還沒公布）。"""
    stat = str(payload.get("stat", ""))
    if "沒有符合條件" in stat:
        return None
    if stat.upper() != "OK":
        raise ValueError(f"TWSE 回應狀態：{stat!r}")
    if str(payload.get("date", "")) != day.strftime("%Y%m%d"):
        raise ValueError(f"TWSE 回應日期 {payload.get('date')!r} 不是 {day.isoformat()}")
    idx = _columns(payload.get("fields") or [], _TWSE_FIELDS, "上市盤中零股")
    data = payload.get("data") or []
    total = payload.get("total")
    if isinstance(total, int) and total != len(data):
        raise ValueError(f"TWSE 回應 {len(data)} 列，總數 {total}")
    rows, summary = [], None
    for r in data:
        symbol, name = str(r[idx["證券代號"]]).strip(), str(r[idx["證券名稱"]]).strip()
        numbers = {"shares": _int(r[idx["成交股數"]], "成交股數"), "trades": _int(r[idx["成交筆數"]], "成交筆數"),
                   "amount": _int(r[idx["成交金額"]], "成交金額")}
        if not symbol:
            if name != "合計" or summary is not None:
                raise ValueError(f"TWSE 有沒有代號的列：{r}")
            summary = numbers
            continue
        rows.append({"symbol": symbol, "market": "twse", "name": name, **numbers,
                     "open": _price(r[idx["當日第一次成交價"]]), "close": _price(r[idx["當日最後一次成交價"]]),
                     "high": _price(r[idx["當日最高價"]]), "low": _price(r[idx["當日最低價"]])})
    if summary is None:
        raise ValueError("TWSE 回應沒有合計列，無法核對")
    for key in ("shares", "trades", "amount"):
        got = sum(r[key] for r in rows)
        if got != summary[key]:
            raise ValueError(f"TWSE {key} 加總 {got} 與合計列 {summary[key]} 不符")
    return _check_rows(rows, "twse")


def parse_tpex(payload: dict, day: dt.date) -> Optional[List[dict]]:
    tables = payload.get("tables") or []
    if str(payload.get("stat", "")).lower() != "ok" or not tables:
        raise ValueError(f"TPEx 回應狀態：{payload.get('stat')!r}")
    table = tables[0]
    if str(table.get("date", payload.get("date", ""))) != day.strftime("%Y%m%d"):
        raise ValueError(f"TPEx 回應日期 {table.get('date')!r} 不是 {day.isoformat()}")
    data = table.get("data") or []
    if not data:
        return None
    total = table.get("totalCount")
    if isinstance(total, int) and total != len(data):
        raise ValueError(f"TPEx 回應 {len(data)} 列，總數 {total}")
    idx = _columns(table.get("fields") or [], _TPEX_FIELDS, "上櫃盤中零股")
    rows = []
    for r in data:
        symbol = str(r[idx["代號"]]).strip()
        if not symbol:
            raise ValueError(f"TPEx 有沒有代號的列：{r}")
        rows.append({"symbol": symbol, "market": "tpex", "name": str(r[idx["名稱"]]).strip(),
                     "shares": _int(r[idx["成交股數"]], "成交股數"), "trades": _int(r[idx["成交筆數"]], "成交筆數"),
                     "amount": _int(r[idx["成交金額(元)"]], "成交金額"),
                     "open": _price(r[idx["首筆成交價"]]), "close": _price(r[idx["最後成交價"]]),
                     "high": _price(r[idx["最高"]]), "low": _price(r[idx["最低"]])})
    return _check_rows(rows, "tpex")


_PLAN = {"twse": ("twse_odd_lot", TWSE_URL, "%Y%m%d", parse_twse),
         "tpex": ("tpex_odd_lot", TPEX_URL, "%Y/%m/%d", parse_tpex)}


def _stored_markets(db, day: str) -> set:
    return {r[0] for r in db.conn.execute("SELECT DISTINCT market FROM odd_lot_daily WHERE trade_date=?", (day,))}


def collect_range(root: Path, start: dt.date, end: dt.date, *, fetcher: Callable = fetch_json,
                  now: Optional[dt.datetime] = None, pause: float = 3.0,
                  sleep: Callable[[float], None] = time.sleep) -> dict:
    """逐日收上市、上櫃各一份；已收過的（市場、日）與週末不連線。單日失敗記在 errors，其餘照收。"""
    from bot.source_registry import SourceRegistry

    now = now or now_tw()
    result = {"status": "ok", "start": start.isoformat(), "end": end.isoformat(),
              "collected_at": now.isoformat(timespec="seconds"),
              "requests": 0, "saved": 0, "days_saved": [], "no_data": [], "skipped_not_final": [], "errors": []}
    with SourceRegistry(Path(root)) as registry:
        db = registry.db
        day = start
        while day <= end:
            iso = day.isoformat()
            if day.weekday() >= 5 or day > now.date():
                day += dt.timedelta(days=1)
                continue
            if day == now.date() and now.hour < FINAL_HOUR:
                result["skipped_not_final"].append(iso)
                day += dt.timedelta(days=1)
                continue
            have = _stored_markets(db, iso)
            for market in MARKETS:
                if market in have:
                    continue
                source, template, fmt, parser = _PLAN[market]
                url = template.format(day=day.strftime(fmt))
                if result["requests"] and pause > 0:
                    sleep(pause)
                result["requests"] += 1
                try:
                    payload = fetcher(url)
                    rows = parser(payload, day)
                except Exception as exc:  # noqa: BLE001 - 單日單市場失敗不擋其他日子
                    result["errors"].append({"date": iso, "market": market, "error": f"{type(exc).__name__}: {exc}"})
                    continue
                if rows is None:
                    result["no_data"].append(f"{iso}:{market}")
                    continue
                stamp = now_tw().isoformat(timespec="seconds")
                document = registry.capture_document(
                    source, json.dumps(payload, ensure_ascii=False), source_url=url, source_ref=iso,
                    title=f"{source} {iso}", kind="http_response", suffix="json", mime_type="application/json",
                    as_of=iso, retrieved_at=stamp, metadata={"rows": len(rows)})
                full = [dict(r, trade_date=iso, source_url=url, retrieved_at=stamp, quality_status="ok",
                             source_record_id=document.document_id) for r in rows]
                with db.transaction(immediate=True) as c:
                    c.executemany(f"INSERT OR IGNORE INTO odd_lot_daily ({', '.join(COLUMNS)}) "
                                  f"VALUES ({', '.join('?' for _ in COLUMNS)})",
                                  [tuple(r[col] for col in COLUMNS) for r in full])
                stored = db.conn.execute(
                    "SELECT COUNT(*), SUM(shares) FROM odd_lot_daily WHERE trade_date=? AND market=?",
                    (iso, market)).fetchone()
                if stored[0] != len(rows) or stored[1] != sum(r["shares"] for r in rows):
                    raise ValueError(f"{iso} {market} 讀回 {stored[0]} 列與寫入 {len(rows)} 列不一致")
                result["saved"] += len(rows)
                result["days_saved"].append(f"{iso}:{market}")
            day += dt.timedelta(days=1)
    if result["errors"]:
        result["status"] = "partial" if result["saved"] else "failed"
    return result


def collect_daily(root: Path, *, fetcher: Callable = fetch_json, now: Optional[dt.datetime] = None,
                  pause: float = 3.0, sleep: Callable[[float], None] = time.sleep) -> dict:
    """每日收集用：最近 DAILY_LOOKBACK_DAYS 天裡還沒收到的交易日。"""
    now = now or now_tw()
    out = collect_range(root, now.date() - dt.timedelta(days=DAILY_LOOKBACK_DAYS), now.date(),
                        fetcher=fetcher, now=now, pause=pause, sleep=sleep)
    if out["status"] != "ok":
        raise ValueError(f"盤中零股收集不完整：{out['errors'][:3]}")
    return out


# ---------------------------------------------------------------- 查詢

def session_dates(db, as_of: str, sessions: int = DEFAULT_SESSIONS) -> List[str]:
    """as_of（含）以前最近的 sessions 個「兩個市場都收到」的交易日，由新到舊。"""
    cur = db.conn.execute(
        "SELECT trade_date FROM odd_lot_daily WHERE trade_date<=? GROUP BY trade_date "
        "HAVING COUNT(DISTINCT market)=? ORDER BY trade_date DESC LIMIT ?", (as_of, len(MARKETS), sessions))
    return [r[0] for r in cur.fetchall()]


def averages(db, symbols: Sequence[str], as_of: str, sessions: int = DEFAULT_SESSIONS) -> dict:
    """每檔近 sessions 個交易日的盤中零股日均成交股數與金額。

    分母是交易日數（那天行情單沒列這一檔就當 0 股）；`listed_days` 是行情單有列的天數，
    `traded_days` 是有成交的天數。交易日不足 sessions 時 `complete` 為 False，數字照給。
    """
    dates = session_dates(db, as_of, sessions)
    out = {"as_of": as_of, "sessions": sessions, "dates": len(dates), "complete": len(dates) >= sessions,
           "first_date": dates[-1] if dates else None, "last_date": dates[0] if dates else None, "rows": {}}
    if not dates:
        return out
    stats: Dict[str, list] = {}
    cur = db.conn.execute(
        "SELECT symbol, COUNT(*), SUM(shares>0), SUM(shares), SUM(amount), SUM(trades) FROM odd_lot_daily "
        "WHERE trade_date BETWEEN ? AND ? GROUP BY symbol", (dates[-1], dates[0]))
    for symbol, listed, traded, shares, amount, trades in cur.fetchall():
        stats[symbol] = [listed, traded, shares, amount, trades]
    n = len(dates)
    for s in symbols:
        if s not in stats:
            continue
        listed, traded, shares, amount, trades = stats[s]
        out["rows"][s] = {"avg_shares": round(shares / n, 1), "avg_amount": round(amount / n, 1),
                          "avg_trades": round(trades / n, 1), "traded_days": traded, "listed_days": listed}
    return out


def report(db, symbols: Sequence[str], as_of: str, sessions: int = DEFAULT_SESSIONS) -> dict:
    """名單的盤中零股日均量分布（給 #58 看小額交易好不好成交）。"""
    result = averages(db, symbols, as_of, sessions)
    values = sorted(v["avg_shares"] for v in result["rows"].values())

    def pct(p: float) -> Optional[float]:
        return values[min(len(values) - 1, int(p * len(values)))] if values else None
    edges = [(0, 100), (100, 1000), (1000, 10000), (10000, 100000), (100000, None)]
    result["symbols"] = len(symbols)
    result["missing"] = sorted(s for s in symbols if s not in result["rows"])
    result["avg_shares_percentiles"] = {"p10": pct(0.1), "p50": pct(0.5), "p90": pct(0.9)}
    result["avg_shares_buckets"] = {
        (f"{lo:,}+" if hi is None else f"{lo:,}-{hi:,}"): sum(1 for v in values if v >= lo and (hi is None or v < hi))
        for lo, hi in edges}
    return result


def main(argv: Optional[Sequence[str]] = None) -> int:
    from bot.cli_encoding import configure_console
    from bot.stock_db import StockDB

    configure_console()
    parser = argparse.ArgumentParser(description="盤中零股每日行情")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--start", help="YYYY-MM-DD；和 --end 一起用時回補這段區間")
    parser.add_argument("--end", help="YYYY-MM-DD")
    parser.add_argument("--pause", type=float, default=3.0, help="兩次請求之間的秒數")
    parser.add_argument("--no-fetch", action="store_true")
    parser.add_argument("--report", type=Path, help="名單檔，輸出近 --sessions 個交易日的零股均量分布")
    parser.add_argument("--as-of", help="YYYY-MM-DD；報告的迄日，預設是資料庫裡最新的交易日")
    parser.add_argument("--sessions", type=int, default=DEFAULT_SESSIONS)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if bool(args.start) != bool(args.end):
        parser.error("--start 與 --end 要一起給")
    root = args.root.resolve()
    out: dict = {}
    if not args.no_fetch:
        if args.start:
            out["collect"] = collect_range(root, dt.date.fromisoformat(args.start), dt.date.fromisoformat(args.end),
                                           pause=args.pause)
        else:
            today = now_tw().date()
            out["collect"] = collect_range(root, today - dt.timedelta(days=DAILY_LOOKBACK_DAYS), today,
                                           pause=args.pause)
    if args.report:
        from bot.financial_history import load_symbols_file
        db = StockDB.open(root=root)
        try:
            as_of = args.as_of or args.end or db.conn.execute(
                "SELECT MAX(trade_date) FROM odd_lot_daily").fetchone()[0] or now_tw().date().isoformat()
            result = report(db, load_symbols_file(args.report), as_of, args.sessions)
        finally:
            db.close()
        if args.output:
            atomic_json(args.output, result)
        out["report"] = {k: v for k, v in result.items() if k != "rows"}
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0 if not out.get("collect", {}).get("errors") else 1


if __name__ == "__main__":
    raise SystemExit(main())
