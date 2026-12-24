"""低價股流動性名單：用全市場單日行情（快取）算出每檔普通股的收盤價與近 20 日成交量，
列出收盤低於門檻（預設 30 元）的股票並標出是否通過流動性門檻。只讀寫快取與輸出檔，不寫資料庫。

    python -m bot.lowprice_universe --root . [--date YYYY-MM-DD] [--sessions 60]
        [--max-price 30] [--min-avg-lots 1000] [--window 20] [--max-requests 60] [--no-fetch]

為什麼用全市場日報：一天只要 TWSE、TPEx 各一次請求，成本與檔數無關；逐檔抓 770 檔日 K 每天要
26 分鐘以上。這裡的數字只用來篩選，不寫 price_history（正式日 K 只走逐檔路徑，2026-11-17 決定）。

快取與 price_crosscheck 共用（data/cache/market_daily/），下載與存檔沿用 load_market_quotes 的規則：
任一市場少於 MIN_QUOTES 檔就不存檔。休市日（回應沒有行情、且日期早於今天 2 天以上）記在
data/lowprice_universe/non_trading_days.json，之後不再重問。

已知限制：上櫃日報的成交量不含盤後定價與零股，比 price_history 的上櫃成交量少約 0～25%，門檻因此略偏嚴格。
20 日均量會被單日爆量拉高，所以另外輸出 20 日最低量。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
import time
from collections import Counter
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

from bot.backtest_universe import fetch_json, is_common_stock, parse_tpex_daily, parse_twse_daily
from bot.price_crosscheck import (CACHE_REL, load_market_quotes, parse_tpex_quotes, parse_twse_quotes,
                                  saved_on_its_own_day)
from bot.runtime_state import atomic_json
from bot.utils import now_tw

OUTPUT_REL = "data/lowprice_universe"
NON_TRADING_NAME = "non_trading_days.json"
REQUEST_DELAY = 3.0          # 每次請求間隔（秒）
MAX_CALENDAR_DAYS = 150      # 往回最多走幾個日曆天
HOLIDAY_GRACE_DAYS = 2       # 早於今天這麼多天、回應仍沒有行情，才認定休市

DEFAULT_SESSIONS = 60
DEFAULT_WINDOW = 20
DEFAULT_MAX_PRICE = 30.0
DEFAULT_MIN_AVG_LOTS = 1000.0
DEFAULT_MAX_REQUESTS = 60

_MARKETS = (
    ("twse", parse_twse_quotes, parse_twse_daily),
    ("tpex", parse_tpex_quotes, parse_tpex_daily),
)


# ---------------------------------------------------------------- 快取

def _cache_dir(root: Path) -> Path:
    return Path(root) / CACHE_REL


def cached_sessions(root: Path) -> List[dt.date]:
    """兩個市場的原始回應都已存檔的交易日（只有完整的回應才會存檔）。"""
    cache = _cache_dir(root)
    days = []
    for path in cache.glob("twse-*.json"):
        try:
            day = dt.date.fromisoformat(path.stem[len("twse-"):])
        except ValueError:
            continue
        if (cache / f"tpex-{day.isoformat()}.json").exists():
            days.append(day)
    return sorted(days)


def _non_trading_path(root: Path) -> Path:
    return Path(root) / OUTPUT_REL / NON_TRADING_NAME


def load_non_trading_days(root: Path) -> set:
    path = _non_trading_path(root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {dt.date.fromisoformat(d) for d in data.get("days", [])}
    except (OSError, ValueError, AttributeError, TypeError):
        return set()


def _save_non_trading_days(root: Path, days: set) -> None:
    atomic_json(_non_trading_path(root), {"days": sorted(d.isoformat() for d in days)})


def _quote_count(url: str, payload: dict) -> int:
    parser = parse_twse_quotes if "twse.com.tw" in url else parse_tpex_quotes
    try:
        return len(parser(payload or {}))
    except Exception:
        return 0


def backfill(root: Path, end: dt.date, sessions: int = DEFAULT_SESSIONS, *,
             max_requests: int = DEFAULT_MAX_REQUESTS, fetcher: Callable[..., dict] = fetch_json,
             today: Optional[dt.date] = None, delay: float = REQUEST_DELAY,
             sleep: Callable[[float], None] = time.sleep,
             calendar_days: int = MAX_CALENDAR_DAYS) -> dict:
    """從 end 往回走平日，直到快取裡有 sessions 個交易日（<= end）；單次最多 max_requests 次請求。
    最多往回走 calendar_days 個日曆天。"""
    root = Path(root)
    today = today or now_tw().date()
    cache = _cache_dir(root)
    non_trading = load_non_trading_days(root)
    # 收盤當天存的上市日報還沒含鉅額交易，隔天起算成還沒有，重抓一次
    stale = {d for d in cached_sessions(root) if saved_on_its_own_day(cache / f"twse-{d.isoformat()}.json", d)}
    have = {d for d in cached_sessions(root) if d <= end} - stale
    used = {"n": 0}
    seen: List[tuple] = []

    def counted(url, **kw):
        if used["n"] and delay > 0:
            sleep(delay)
        used["n"] += 1
        payload = fetcher(url, **kw)
        seen.append((url, payload))
        return payload

    fetched, new_holidays, incomplete, errors = [], [], [], []
    status = "calendar_limit"
    day = end
    while (end - day).days <= calendar_days:
        if len(have) >= sessions:
            status = "done"
            break
        if day.weekday() >= 5 or day in non_trading or day in have:
            day -= dt.timedelta(days=1)
            continue
        need = sum(not (cache / f"{m}-{day.isoformat()}.json").exists() or (m == "twse" and day in stale)
                   for m, _, _ in _MARKETS)
        if used["n"] + need > max_requests:
            status = "max_requests"
            break
        seen.clear()
        try:
            load_market_quotes(root, day, fetcher=counted)
            if all((cache / f"{m}-{day.isoformat()}.json").exists() for m, _, _ in _MARKETS):
                have.add(day)
                fetched.append(day.isoformat())
            else:   # 收盤當天 15:00 前：不是最終值，沒有存檔（#73）
                incomplete.append(day.isoformat())
        except ValueError:
            last_url, last_payload = seen[-1] if seen else ("", {})
            if seen and _quote_count(last_url, last_payload) == 0 and (today - day).days >= HOLIDAY_GRACE_DAYS:
                non_trading.add(day)
                new_holidays.append(day.isoformat())
            else:
                incomplete.append(day.isoformat())
        except Exception as exc:   # 連線失敗：停止這次回補，下次接續
            errors.append(f"{day.isoformat()}: {type(exc).__name__}: {exc}")
            status = "error"
            break
        day -= dt.timedelta(days=1)
    else:
        status = "done" if len(have) >= sessions else "calendar_limit"
    if new_holidays:
        _save_non_trading_days(root, non_trading)
    return dict(status=status, sessions_cached=len(have), sessions_wanted=sessions,
                requests=used["n"], fetched=fetched, new_non_trading_days=new_holidays,
                incomplete=incomplete, errors=errors)


def backfill_history(root: Path, start: dt.date, end: dt.date, *, max_requests: int,
                     fetcher: Callable[..., dict] = fetch_json, today: Optional[dt.date] = None,
                     delay: float = REQUEST_DELAY, sleep: Callable[[float], None] = time.sleep) -> dict:
    """把 start～end 的全市場日報都補進快取（#66 回測用：當時是否在名單內要用當時的行情判斷）。

    只補快取，不產生名單、不寫 latest.json。已快取的日子不連線；連線失敗會停下，重跑即可接續。
    """
    if start > end:
        raise ValueError("start 晚於 end")
    result = backfill(root, end, sessions=10 ** 9, max_requests=max_requests, fetcher=fetcher,
                      today=today, delay=delay, sleep=sleep, calendar_days=(end - start).days)
    if result["status"] == "calendar_limit":
        result["status"] = "done"   # 走到 start 就是完成
    result["start"], result["end"] = start.isoformat(), end.isoformat()
    result["sessions_in_range"] = sum(start <= d <= end for d in cached_sessions(root))
    return result


# ---------------------------------------------------------------- 計算

def _read_day(root: Path, day: dt.date) -> Dict[str, dict]:
    """快取裡某一天兩個市場的行情：{代號: {market, name, close, volume_lots, turnover_twd}}。"""
    out: Dict[str, dict] = {}
    cache = _cache_dir(root)
    for market, quote_parser, daily_parser in _MARKETS:
        payload = json.loads((cache / f"{market}-{day.isoformat()}.json").read_text(encoding="utf-8"))
        names = daily_parser(payload)
        for code, quote in quote_parser(payload).items():
            name, turnover = names.get(code, ("", 0.0))
            out[code] = dict(market=market, name=name, close=quote["close"],
                             volume_lots=quote["volume"] or 0.0, turnover_twd=turnover or 0.0)
    return out


def build_universe(root: Path, as_of: dt.date, *, window: int = DEFAULT_WINDOW,
                   max_price: float = DEFAULT_MAX_PRICE, min_avg_lots: float = DEFAULT_MIN_AVG_LOTS) -> dict:
    root = Path(root)
    sessions = [d for d in cached_sessions(root) if d <= as_of][-window:]
    if not sessions or sessions[-1] != as_of:
        raise ValueError(f"快取裡沒有 {as_of.isoformat()} 的全市場行情")
    days = [_read_day(root, d) for d in sessions]
    today = days[-1]
    enough = len(sessions) >= window
    rows, reasons = [], Counter()
    common = no_close = 0
    for code in sorted(today):
        if not is_common_stock(code):
            continue
        common += 1
        quote = today[code]
        if quote["close"] is None:
            no_close += 1
            continue
        if not quote["close"] < max_price:
            continue
        vols = [day.get(code, {}).get("volume_lots", 0.0) for day in days]
        turnovers = [day.get(code, {}).get("turnover_twd", 0.0) for day in days]
        avg_volume = sum(vols) / len(vols)
        traded = sum(v > 0 for v in vols)
        fail = []
        if avg_volume < min_avg_lots:
            fail.append("avg_volume")
        if traded < len(sessions):     # 交易日不足另外以 insufficient_sessions 標示
            fail.append("not_traded_every_day")
        if not enough:
            fail.append("insufficient_sessions")
        reasons.update(fail)
        rows.append(dict(
            symbol=code, name=quote["name"], market=quote["market"], close=quote["close"],
            avg_volume_lots=round(avg_volume, 3), min_volume_lots=round(min(vols), 3),
            avg_turnover_twd=round(sum(turnovers) / len(turnovers)), traded_days=traded,
            liquidity_pass=not fail, liquidity_fail_reasons=fail))
    passed = sum(r["liquidity_pass"] for r in rows)
    return dict(
        as_of=as_of.isoformat(), generated_at=now_tw().isoformat(timespec="seconds"),
        params=dict(max_price=max_price, min_avg_lots=min_avg_lots, window=window),
        sessions=[d.isoformat() for d in sessions], session_count=len(sessions),
        counts=dict(common_stocks=common, no_close=no_close, listed=len(rows), liquidity_pass=passed,
                    liquidity_fail=len(rows) - passed,
                    fail_reasons={k: reasons.get(k, 0) for k in
                                  ("avg_volume", "not_traded_every_day", "insufficient_sessions")}),
        rows=rows)


def write_output(root: Path, result: dict) -> Path:
    out = Path(root) / OUTPUT_REL
    path = out / f"{result['as_of']}.json"
    atomic_json(path, result)
    atomic_json(out / "latest.json", result)
    return path


def describe(result: dict) -> str:
    c = result["counts"]
    r = c["fail_reasons"]
    text = (f"{result['as_of']}：普通股 {c['common_stocks']} 檔（無收盤價 {c['no_close']}），收盤低於 "
            f"{result['params']['max_price']:g} 元 {c['listed']} 檔，通過流動性 {c['liquidity_pass']} 檔；"
            f"未通過 {c['liquidity_fail']} 檔（均量不足 {r['avg_volume']}、非每天有成交 {r['not_traded_every_day']}、"
            f"交易日不足 {r['insufficient_sessions']}），使用 {result['session_count']} 個交易日")
    fill = result.get("backfill")
    if fill:
        text += (f"；回補 {fill['status']}：快取 {fill['sessions_cached']}/{fill['sessions_wanted']} 個交易日，"
                 f"本次 {fill['requests']} 次請求、新增 {len(fill['fetched'])} 天、休市 {len(fill['new_non_trading_days'])} 天")
        if fill["errors"]:
            text += f"、錯誤：{fill['errors'][0]}"
    return text


def default_date(root: Path) -> dt.date:
    """資料庫日 K 的最新日期（即主要追蹤標的的最新來源日）；讀不到就用快取最新的交易日。"""
    try:
        con = sqlite3.connect(f"file:{(Path(root) / 'data/stock.db').as_posix()}?mode=ro", uri=True, timeout=30)
        try:
            latest = con.execute("SELECT MAX(date) FROM price_history").fetchone()[0]
        finally:
            con.close()
        if latest:
            return dt.date.fromisoformat(str(latest)[:10])
    except (sqlite3.Error, ValueError):
        pass
    sessions = cached_sessions(root)
    if sessions:
        return sessions[-1]
    return now_tw().date()


def run(root: Path, as_of: dt.date, *, sessions: int = DEFAULT_SESSIONS, window: int = DEFAULT_WINDOW,
        max_price: float = DEFAULT_MAX_PRICE, min_avg_lots: float = DEFAULT_MIN_AVG_LOTS,
        max_requests: int = DEFAULT_MAX_REQUESTS, fetch: bool = True,
        fetcher: Callable[..., dict] = fetch_json, today: Optional[dt.date] = None,
        sleep: Callable[[float], None] = time.sleep) -> dict:
    fill = None
    if fetch:
        fill = backfill(root, as_of, sessions, max_requests=max_requests, fetcher=fetcher,
                        today=today, sleep=sleep)
    result = build_universe(root, as_of, window=window, max_price=max_price, min_avg_lots=min_avg_lots)
    if fill is not None:
        result["backfill"] = fill
    write_output(root, result)
    return result


def main(argv: Optional[Sequence[str]] = None) -> int:
    from bot.cli_encoding import configure_console
    configure_console()
    parser = argparse.ArgumentParser(description="低價股流動性名單（全市場日報快取；不寫資料庫）")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--date", help="名單日期 YYYY-MM-DD；預設為資料庫日 K 的最新日期")
    parser.add_argument("--sessions", type=int, default=DEFAULT_SESSIONS, help="快取要補到幾個交易日")
    parser.add_argument("--max-price", type=float, default=DEFAULT_MAX_PRICE)
    parser.add_argument("--min-avg-lots", type=float, default=DEFAULT_MIN_AVG_LOTS)
    parser.add_argument("--window", type=int, default=DEFAULT_WINDOW)
    parser.add_argument("--max-requests", type=int, default=DEFAULT_MAX_REQUESTS)
    parser.add_argument("--no-fetch", action="store_true", help="只用現有快取計算")
    parser.add_argument("--history-start", help="只補快取：把 YYYY-MM-DD 到 --date（預設昨天）的全市場日報補齊，不產生名單")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if args.history_start:
        end = dt.date.fromisoformat(args.date) if args.date else now_tw().date() - dt.timedelta(days=1)
        result = backfill_history(root, dt.date.fromisoformat(args.history_start), end,
                                  max_requests=args.max_requests)
        print(json.dumps({k: v for k, v in result.items() if k != "fetched"} | {"fetched": len(result["fetched"])},
                         ensure_ascii=False))
        return 0 if result["status"] == "done" else 1
    as_of = dt.date.fromisoformat(args.date) if args.date else default_date(root)
    try:
        result = run(root, as_of, sessions=args.sessions, window=args.window, max_price=args.max_price,
                     min_avg_lots=args.min_avg_lots, max_requests=args.max_requests, fetch=not args.no_fetch)
    except ValueError as exc:
        print(f"無法產生名單：{exc}")
        return 2
    print(describe(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
