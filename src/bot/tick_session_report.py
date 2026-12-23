"""串流 tick 存檔的整日核對（#103）：延遲、空窗、漏接，以及和日 K 的開高低收量比對。

只讀 ``data/ticks/<日期>/<代號>.jsonl(.gz)`` 與資料庫（唯讀連線），不寫任何資料。

    python -m bot.tick_session_report --days 2026-12-18 2026-12-22

漏接的量法：券商每筆 tick 帶「當日累計量」``total_volume``。相鄰兩筆的累計量差如果
大於後一筆自己的量，中間就有沒收到的成交；差額就是漏掉的張數。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from bot.quote_stream import TICKS_REL, read_day

REGULAR_START = dt.time(9, 0)
REGULAR_END = dt.time(13, 25)        # 之後是收盤前 5 分鐘集合競價，本來就沒有逐筆成交
PRICE_TOLERANCE = 1e-6


def _moment(text: Any) -> Optional[dt.datetime]:
    try:
        return dt.datetime.fromisoformat(str(text).replace(" ", "T")).replace(tzinfo=None)
    except ValueError:
        return None


def _number(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _percentile(ordered: Sequence[float], fraction: float) -> Optional[float]:
    if not ordered:
        return None
    return ordered[min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))]


def summarize_symbol(rows: Iterable[dict]) -> Dict[str, Any]:
    """把一檔一天的存檔整理成核對用的數字。價格取非試撮、非零股的成交。"""
    auction_ticks = odd_ticks = trades = bidasks = 0
    first_auction = first_trade = last_trade = None
    open_ = high = low = close = None
    volume_sum = 0.0
    total_volume = None
    missed_events = 0
    missed_volume = 0.0
    latencies: List[float] = []
    longest_gap = 0.0
    longest_gap_at = None
    previous_regular = None
    for row in rows:
        payload = row.get("payload") or {}
        event_at = _moment(payload.get("datetime"))
        received = _moment(str(row.get("received_at", ""))[:26])
        if event_at is None:
            continue
        if received is not None:
            latencies.append((received - event_at).total_seconds())
        simtrade = bool(payload.get("simtrade"))
        if not simtrade and REGULAR_START <= event_at.time() < REGULAR_END:
            if previous_regular is not None:
                gap = (event_at - previous_regular).total_seconds()
                if gap > longest_gap:
                    longest_gap, longest_gap_at = gap, previous_regular
            previous_regular = event_at
        if row.get("kind") != "tick":
            bidasks += 1
            continue
        if simtrade:
            auction_ticks += 1
            first_auction = first_auction or event_at
            continue
        if payload.get("intraday_odd"):
            odd_ticks += 1
            continue
        price, size = _number(payload.get("close")), _number(payload.get("volume")) or 0.0
        if price is None or price <= 0:
            continue
        trades += 1
        first_trade = first_trade or event_at
        last_trade = event_at
        open_ = price if open_ is None else open_
        high = price if high is None else max(high, price)
        low = price if low is None else min(low, price)
        close = price
        volume_sum += size
        running = _number(payload.get("total_volume"))
        if running is not None:
            expected = (total_volume or 0.0) + size
            if running > expected + PRICE_TOLERANCE:
                missed_events += 1
                missed_volume += running - expected
            total_volume = running
    latencies.sort()
    return {
        "trades": trades, "bidasks": bidasks, "auction_ticks": auction_ticks, "odd_ticks": odd_ticks,
        "first_auction_at": first_auction, "first_trade_at": first_trade, "last_trade_at": last_trade,
        "open": open_, "high": high, "low": low, "close": close,
        "volume_sum": volume_sum, "total_volume": total_volume,
        "missed_events": missed_events, "missed_volume": missed_volume,
        "latency_p50": _percentile(latencies, 0.50), "latency_p99": _percentile(latencies, 0.99),
        "latency_max": latencies[-1] if latencies else None,
        "longest_gap_seconds": longest_gap, "longest_gap_at": longest_gap_at,
    }


def compare_daily(summary: Dict[str, Any], daily: Optional[Dict[str, Any]],
                  odd_lot_shares: Optional[float] = None) -> Dict[str, Any]:
    """和日 K 比。日 K 的量（張）含零股與盤後交易，串流只有盤中整股，所以量另外列出差額。"""
    if not daily:
        return {"status": "no_daily_bar"}
    mismatched = [name for name in ("open", "high", "low", "close")
                  if summary.get(name) is None or daily.get(name) is None
                  or abs(summary[name] - daily[name]) > PRICE_TOLERANCE]
    stream_volume = summary.get("total_volume") or summary.get("volume_sum") or 0.0
    daily_volume = daily.get("volume") or 0.0
    gap = daily_volume - stream_volume
    odd_lots = None if odd_lot_shares is None else odd_lot_shares / 1000.0
    return {
        "status": "ok" if not mismatched else "price_mismatch",
        "price_mismatch": mismatched,
        "daily_volume": daily_volume, "stream_volume": stream_volume,
        "volume_gap": gap, "volume_gap_pct": (gap / daily_volume * 100.0) if daily_volume else None,
        "odd_lot_volume": odd_lots,
        "unexplained_volume": None if odd_lots is None else gap - odd_lots,
    }


def _daily_rows(db_path: Path, day: str, symbols: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    if not db_path.is_file() or not symbols:
        return out
    marks = ",".join("?" for _ in symbols)
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=10)
    try:
        con.row_factory = sqlite3.Row
        for row in con.execute(
                f"SELECT symbol, open, high, low, close, volume, source FROM price_history "
                f"WHERE date = ? AND symbol IN ({marks})", [day, *symbols]):
            out[row["symbol"]] = dict(row)
        try:
            for row in con.execute(
                    f"SELECT symbol, SUM(shares) AS shares FROM odd_lot_daily "
                    f"WHERE trade_date = ? AND symbol IN ({marks}) GROUP BY symbol", [day, *symbols]):
                out.setdefault(row["symbol"], {})["odd_lot_shares"] = row["shares"]
        except sqlite3.OperationalError:
            pass
    finally:
        con.close()
    return out


def day_symbols(root: Path, day: str) -> List[str]:
    folder = Path(root) / TICKS_REL / day
    if not folder.is_dir():
        return []
    return sorted({p.name.split(".")[0] for p in folder.glob("*.jsonl*") if not p.name.startswith("_")})


def build_report(root: Path, days: Sequence[str], symbols: Sequence[str] = ()) -> List[Dict[str, Any]]:
    root = Path(root)
    out: List[Dict[str, Any]] = []
    for day in days:
        chosen = list(symbols) or day_symbols(root, day)
        daily = _daily_rows(root / "data" / "stock.db", day, chosen)
        for symbol in chosen:
            summary = summarize_symbol(read_day(root, day, symbol))
            bar = daily.get(symbol) or {}
            compared = compare_daily(summary, bar if bar.get("close") is not None else None,
                                     bar.get("odd_lot_shares"))
            out.append({"date": day, "symbol": symbol, **summary, "daily": compared})
    return out


def _clock(moment: Optional[dt.datetime]) -> str:
    return moment.strftime("%H:%M:%S") if moment else "—"


def _fmt(value: Optional[float], digits: int = 3) -> str:
    return "—" if value is None else f"{value:,.{digits}f}"


def render_markdown(rows: Sequence[Dict[str, Any]]) -> str:
    lines = ["| 日期 | 代號 | 成交筆數 | 試撮 | 第一筆成交 | 最後一筆 | 開高低收 | 串流量（張） | 日 K 量 | 差額 | 零股 | 零股以外 | "
             "漏接筆／張 | 延遲 p50／p99／最大（秒） | 盤中最長空窗（秒） |",
             "|---|---|---:|---:|---|---|---|---:|---:|---:|---:|---:|---|---|---|"]
    for row in rows:
        daily = row["daily"]
        price = {"ok": "相同", "price_mismatch": "不同：" + "、".join(daily.get("price_mismatch", [])),
                 "no_daily_bar": "沒有日 K"}[daily["status"]]
        lines.append(
            f"| {row['date']} | {row['symbol']} | {row['trades']:,} | {row['auction_ticks']:,} | "
            f"{_clock(row['first_trade_at'])} | {_clock(row['last_trade_at'])} | {price} | "
            f"{_fmt(daily.get('stream_volume'), 0)} | {_fmt(daily.get('daily_volume'), 0)} | "
            f"{_fmt(daily.get('volume_gap'), 0)}（{_fmt(daily.get('volume_gap_pct'), 2)}%） | "
            f"{_fmt(daily.get('odd_lot_volume'), 0)} | {_fmt(daily.get('unexplained_volume'), 0)} | "
            f"{row['missed_events']}／{_fmt(row['missed_volume'], 0)} | "
            f"{_fmt(row['latency_p50'])}／{_fmt(row['latency_p99'])}／{_fmt(row['latency_max'])} | "
            f"{_fmt(row['longest_gap_seconds'], 1)}（{_clock(row['longest_gap_at'])} 起） |")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="串流 tick 存檔的整日核對（唯讀）")
    parser.add_argument("--root", default=".")
    parser.add_argument("--days", nargs="+", required=True, help="YYYY-MM-DD，可以多個")
    parser.add_argument("--symbols", nargs="*", default=[], help="不給就用當天有存檔的全部代號")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    rows = build_report(Path(args.root), args.days, args.symbols)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2, default=str))
    else:
        print(render_markdown(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
