"""統一的現價查詢層：分級新鮮度、跨行程共用快取與節流、後備來源、報價品質標記。

為什麼要有這一層：專案裡查現價的地方各自打證交所 MIS、各自解析，沒有共用的節流與快取，
過期只看「是不是今天」，試撮價與收盤殘留的報價都會被當成現價。做法參考其他台股程式與券商文件
（調查紀錄在 docs/quote-strategy.md）：

- 依用途分級：``live``（持倉、接近觸發價，5 秒內）、``watch``（觀察名單，60 秒內）、
  ``browse``（瀏覽、問答，5 分鐘內）。同一檔在有效期內不重查，所有行程共用同一份快取。
- 對 MIS 自我節流：一次請求最多 50 檔、兩次請求至少間隔 2 秒（社群回報的上限是 5 秒 3 次）；
  失敗就退避 30 → 60 → 120 … 秒，退避期間不再打 MIS，直接走後備。
- 後備順序：MIS → 富果（有金鑰才用，受它自己的額度管）→ 資料庫最近一個交易日的收盤價。
- 每一筆報價都帶來源、報價時間、年齡與品質：``live``（盤中、夠新）、``indicative``（試撮時段，
  不能當成交價）、``delayed``（盤中但太舊）、``close``（收盤後或後備的收盤價）、``none``。

只讀公開資料，不登入券商、不下單。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

from bot.runtime_state import FileLock, atomic_json, read_json
from bot.utils import configure_utf8_stdio, get_logger, now_tw

TIERS = {"live": 5, "watch": 60, "browse": 300}       # 各級可以接受的快取秒數
BATCH = 50                                            # 一次 MIS 請求最多幾檔
MIN_INTERVAL = 2.0                                    # 兩次 MIS 請求的最短間隔（秒），跨行程
BACKOFF = (30, 60, 120, 300, 600)                     # MIS 連續失敗時的退避秒數
STALE_AFTER = 300                                     # 盤中報價超過這個秒數算過期
CACHE_REL = "data/quotes/cache.json"

PRE_OPEN = (dt.time(8, 30), dt.time(9, 0))            # 開盤前試撮
REGULAR = (dt.time(9, 0), dt.time(13, 25))
CLOSING_AUCTION = (dt.time(13, 25), dt.time(13, 30))  # 收盤前集合競價，揭露的是試算價
USABLE_BASIS = {"last_trade", "previous_trade", "bid_ask_mid"}


def session_phase(now: dt.datetime) -> str:
    """pre_open／regular／closing_auction／closed。週末一律 closed；國定假日靠報價日期判斷。"""
    if now.weekday() >= 5:
        return "closed"
    t = now.timetz().replace(tzinfo=None)
    if PRE_OPEN[0] <= t < PRE_OPEN[1]:
        return "pre_open"
    if REGULAR[0] <= t < REGULAR[1]:
        return "regular"
    if CLOSING_AUCTION[0] <= t < CLOSING_AUCTION[1]:
        return "closing_auction"
    return "closed"


def _no_session_between(start: dt.datetime, end: dt.datetime) -> bool:
    if end < start or (end - start).days > 5:
        return False
    day = start.date()
    while day <= end.date():
        if day.weekday() < 5:
            opens = dt.datetime.combine(day, PRE_OPEN[0], tzinfo=start.tzinfo)
            closes = dt.datetime.combine(day, CLOSING_AUCTION[1], tzinfo=start.tzinfo)
            if start < closes and end >= opens:
                return False
        day += dt.timedelta(days=1)
    return True


def _quote_at(quote_date: str, quote_time: str, tz) -> Optional[dt.datetime]:
    try:
        return dt.datetime.fromisoformat(f"{quote_date}T{quote_time}").replace(tzinfo=tz)
    except ValueError:
        return None


def _limit(raw: dict, key: str) -> Optional[float]:
    try:
        value = float(str(raw.get(key) or "").replace(",", ""))
        return value if value > 0 else None
    except ValueError:
        return None


def grade(quote: dict, now: dt.datetime) -> dict:
    """替一筆報價補上年齡、是否試撮、是否過期與品質。不改價格本身。"""
    out = dict(quote)
    phase = session_phase(now)
    at = _quote_at(str(out.get("quote_date") or ""), str(out.get("quote_time") or ""), now.tzinfo)
    age = None if at is None else max(0, int((now - at).total_seconds()))
    today = out.get("quote_date") == now.date().isoformat()
    usable = out.get("price") is not None and (out.get("price_basis") or "last_trade") in USABLE_BASIS
    out.update(age_seconds=age, phase=phase, is_trial=False, stale=False)
    if out.get("source") == "db_close":
        out.update(quality="close", stale=phase != "closed")
    elif not usable:
        out.update(quality="none", stale=True)
    elif not today:
        out.update(quality="close", stale=phase != "closed")          # 假日或來源還沒換日
    elif phase in ("pre_open", "closing_auction"):
        out.update(quality="indicative", is_trial=True)
    elif phase == "regular":
        old = age is None or age > STALE_AFTER
        out.update(quality="delayed" if old else "live", stale=old)
    else:
        out.update(quality="close")
    price, up, down = out.get("price"), out.get("limit_up"), out.get("limit_down")
    out["at_limit"] = ("up" if price is not None and up and price >= up
                       else "down" if price is not None and down and price <= down else "")
    return out


def _slim(quote: dict) -> dict:
    raw = quote.get("raw") if isinstance(quote.get("raw"), dict) else {}
    keep = ("symbol", "name", "price", "prev_close", "pct_chg", "volume", "best_bid", "best_ask", "price_basis",
            "quote_date", "quote_time", "exchange", "fetched_at", "source", "open", "last_trade", "note", "board")
    out = {k: quote.get(k) for k in keep}
    out["limit_up"] = quote.get("limit_up") or _limit(raw, "u")
    out["limit_down"] = quote.get("limit_down") or _limit(raw, "w")
    return out


def _mis_fetch(symbols: List[str], root: Optional[Path], timeout: float, odd_lot: bool = False) -> Dict[str, dict]:
    from bot.market_source import TwsePublicMarketSource
    source = TwsePublicMarketSource(symbols, poll_seconds=0, root=root, request_timeout=timeout)
    if odd_lot:
        # 盤中零股是另一個端點，欄位相同（2026-12-10 實測）；零股 09:10 才第一次撮合
        source.MIS_API_URL = "https://mis.twse.com.tw/stock/api/getOddInfo.jsp"
    return source.get_quotes()


def _db_closes(root: Path, symbols: Iterable[str]) -> Dict[str, dict]:
    import sqlite3
    path = Path(root) / "data" / "stock.db"
    if not path.exists():
        return {}
    out: Dict[str, dict] = {}
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=10)
    try:
        for symbol in symbols:
            row = con.execute("SELECT date, close FROM price_history WHERE symbol = ? AND close > 0 "
                              "ORDER BY date DESC LIMIT 1", (symbol,)).fetchone()
            if row:
                out[symbol] = {"symbol": symbol, "price": float(row[1]), "price_basis": "last_trade",
                               "quote_date": row[0], "quote_time": "13:30:00", "source": "db_close",
                               "note": f"資料庫 {row[0]} 收盤價"}
    except sqlite3.Error:
        return out
    finally:
        con.close()
    return out


class QuoteService:
    """查現價的唯一入口。可以注入假的來源，測試不連線。"""

    def __init__(self, root: Path, *, mis: Optional[Callable[[List[str]], Dict[str, dict]]] = None,
                 mis_odd: Optional[Callable[[List[str]], Dict[str, dict]]] = None,
                 fugle: Any = None, closes: Optional[Callable[[List[str]], Dict[str, dict]]] = None,
                 now: Callable[[], dt.datetime] = now_tw, sleep: Callable[[float], None] = time.sleep,
                 timeout: float = 10.0, logger=None):
        self.root = Path(root)
        self.path = self.root / CACHE_REL
        self._mis = mis or (lambda symbols: _mis_fetch(symbols, self.root, timeout))
        self._mis_odd = mis_odd or (lambda symbols: _mis_fetch(symbols, self.root, timeout, odd_lot=True))
        self._fugle = fugle
        self._closes = closes or (lambda symbols: _db_closes(self.root, symbols))
        self._now, self._sleep = now, sleep
        self.logger = logger or get_logger("quotes", log_dir=self.root / "log")
        self.stats = {"cache_hits": 0, "mis_requests": 0, "mis_skipped_backoff": 0, "fugle": 0, "db_close": 0}

    # ---- 快取與節流（跨行程共用一個檔案）----
    def _load(self) -> dict:
        state = read_json(self.path, {})
        return state if isinstance(state, dict) and isinstance(state.get("quotes", {}), dict) else {}

    def _save(self, mutate: Callable[[dict], None]) -> None:
        lock = FileLock(self.path.with_suffix(".lock"))
        for _ in range(20):
            if lock.acquire():
                break
            self._sleep(0.05)
        else:
            return                      # 拿不到鎖就不寫，這次的結果仍然回傳
        try:
            state = self._load()
            state.setdefault("quotes", {})
            mutate(state)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            atomic_json(self.path, state)
        finally:
            lock.release()

    def _fresh_enough(self, cached: dict, max_age: float, now: dt.datetime) -> bool:
        try:
            fetched = dt.datetime.fromisoformat(str(cached.get("fetched_at")))
        except ValueError:
            return False
        if fetched.tzinfo is None:
            fetched = fetched.replace(tzinfo=now.tzinfo)
        if session_phase(now) == "closed" and session_phase(fetched) == "closed":
            # 兩個時間點之間沒有交易時段，報價不會變（收盤後抓到的就是定案的收盤價），不必再查
            return _no_session_between(fetched, now)
        return (now - fetched).total_seconds() <= max_age

    def _wait_turn(self, state: dict, now: dt.datetime) -> None:
        last = float(state.get("mis_last_request_epoch") or 0)
        wait = MIN_INTERVAL - (now.timestamp() - last)
        if 0 < wait <= MIN_INTERVAL:
            self._sleep(wait)

    # ---- 主流程 ----
    def get(self, symbols: Sequence[str], *, tier: str = "watch", max_age: Optional[float] = None,
            fallback: bool = True, odd_lot: bool = False) -> Dict[str, dict]:
        """odd_lot=True 查盤中零股的報價（另一份快取）；零股沒有後備來源，查不到就是 none。"""
        age = float(TIERS[tier] if max_age is None else max_age)
        prefix = "odd:" if odd_lot else ""
        fallback = fallback and not odd_lot
        wanted = list(dict.fromkeys(str(s).strip() for s in symbols if str(s).strip()))
        now = self._now()
        state = self._load()
        cache = state.get("quotes", {})
        found: Dict[str, dict] = {}
        for s in wanted:
            cached = cache.get(prefix + s)
            if isinstance(cached, dict) and cached.get("price") is not None and self._fresh_enough(cached, age, now):
                found[s] = cached
                self.stats["cache_hits"] += 1
        missing = [s for s in wanted if s not in found]
        fetched: Dict[str, dict] = {}
        if missing:
            if now.timestamp() < float(state.get("mis_blocked_until_epoch") or 0):
                self.stats["mis_skipped_backoff"] += 1
            else:
                fetched = self._from_mis(missing, state, self._mis_odd if odd_lot else self._mis)
                for quote in fetched.values():
                    quote["board"] = "odd_lot" if odd_lot else "regular"
        for s, q in fetched.items():
            found[s] = q
        if fallback:
            for s in [s for s in wanted if found.get(s, {}).get("price") is None]:
                got = self._from_fugle(s, now)
                if got:
                    found[s] = fetched[s] = got
            left = [s for s in wanted if found.get(s, {}).get("price") is None]
            if left:
                for s, q in self._closes(left).items():
                    q = {**q, "fetched_at": now.isoformat(timespec="seconds")}
                    found[s] = q
                    self.stats["db_close"] += 1
        if fetched:
            self._save(lambda st: st["quotes"].update(
                {prefix + s: q for s, q in fetched.items() if q.get("price") is not None}))
        now = self._now()
        return {s: grade(found[s], now) if s in found else
                grade({"symbol": s, "price": None, "source": "", "note": "所有來源都沒有價格"}, now)
                for s in wanted}

    def _from_mis(self, symbols: List[str], state: dict, fetch: Callable) -> Dict[str, dict]:
        out: Dict[str, dict] = {}
        for i in range(0, len(symbols), BATCH):
            chunk = symbols[i:i + BATCH]
            self._wait_turn(state, self._now())
            self.stats["mis_requests"] += 1
            stamp = self._now().timestamp()
            try:
                got = fetch(chunk) or {}
            except Exception as exc:  # noqa: BLE001 - 來源失敗走後備，不讓呼叫端壞掉
                self.logger.warning("MIS 查詢失敗：%s", type(exc).__name__)
                got = {}
            state["mis_last_request_epoch"] = stamp
            if not got:
                fails = int(state.get("mis_failures") or 0) + 1
                wait = BACKOFF[min(fails, len(BACKOFF)) - 1]
                state.update(mis_failures=fails, mis_blocked_until_epoch=stamp + wait)
                self._save(lambda st: st.update(mis_failures=fails, mis_last_request_epoch=stamp,
                                                mis_blocked_until_epoch=stamp + wait))
                self.logger.warning("MIS 沒有回資料（連續第 %d 次），%d 秒內改用後備來源", fails, wait)
                break
            state.update(mis_failures=0, mis_blocked_until_epoch=0)
            self._save(lambda st: st.update(mis_failures=0, mis_last_request_epoch=stamp, mis_blocked_until_epoch=0))
            out.update({s: _slim(q) for s, q in got.items() if s in chunk})
        return out

    def cross_check(self, quotes: Dict[str, dict], *, max_ticks: int = 2, max_gap_seconds: int = 60) -> List[dict]:
        """拿富果的成交價核對主來源。只比兩邊都是當日成交價、時間差在容許範圍內的；差超過 max_ticks 檔就記警告。

        一檔一次請求，會用到富果的額度（免費方案每分鐘 60 次），所以只給少數重要標的用。
        """
        out: List[dict] = []
        now = self._now()
        for symbol, quote in quotes.items():
            if quote.get("source") != "twse_mis" or quote.get("price_basis") != "last_trade" \
                    or quote.get("quality") not in ("live", "close"):
                continue
            other = self._from_fugle(symbol, now)
            if not other:
                out.append({"symbol": symbol, "status": "no_second_source"})
                continue
            a = _quote_at(quote.get("quote_date") or "", quote.get("quote_time") or "", now.tzinfo)
            b = _quote_at(other["quote_date"], other["quote_time"], now.tzinfo)
            gap = None if a is None or b is None else abs(int((a - b).total_seconds()))
            ticks = round(abs(quote["price"] - other["price"]) / tick_size(quote["price"]), 1)
            status = ("time_gap" if gap is None or gap > max_gap_seconds
                      else "mismatch" if ticks > max_ticks else "ok")
            if status == "mismatch":
                self.logger.warning("%s 兩個來源的成交價差 %.1f 檔：MIS %s、富果 %s", symbol, ticks,
                                    quote["price"], other["price"])
            out.append({"symbol": symbol, "status": status, "mis": quote["price"], "fugle": other["price"],
                        "ticks": ticks, "time_gap_seconds": gap})
        return out

    def _from_fugle(self, symbol: str, now: dt.datetime) -> Optional[dict]:
        if self._fugle is None:
            return None
        from bot.free_sources.fugle import describe_quote
        try:
            got = describe_quote(self._fugle.intraday_quote(symbol), now.date())
        except Exception as exc:  # noqa: BLE001 - 額度、網路、金鑰問題都只記警告
            self.logger.warning("%s 富果備援查詢失敗：%s", symbol, type(exc).__name__)
            return None
        if not got:
            return None
        self.stats["fugle"] += 1
        at = got.get("time")
        return {"symbol": symbol, "price": float(got["price"]), "price_basis": "last_trade", "source": "fugle",
                "quote_date": now.date().isoformat(),
                "quote_time": at.strftime("%H:%M:%S") if isinstance(at, dt.datetime) else now.strftime("%H:%M:%S"),
                "fetched_at": now.isoformat(timespec="seconds"), "note": got.get("note") or ""}


def tick_size(price: float) -> float:
    """台股整股的升降單位（ETF 另有規則，這裡只用來判斷兩個來源差多少檔）。"""
    for limit, tick in ((10, 0.01), (50, 0.05), (100, 0.1), (500, 0.5), (1000, 1.0)):
        if price < limit:
            return tick
    return 5.0


def plan_tiers(*, held: Iterable[str] = (), near_trigger: Iterable[str] = (),
               watchlist: Iterable[str] = ()) -> Dict[str, List[str]]:
    """把標的分到三級：持倉與接近觸發價的用 live，其餘觀察名單用 watch。一檔只出現在最高的那一級。"""
    live = list(dict.fromkeys([*held, *near_trigger]))
    watch = [s for s in dict.fromkeys(watchlist) if s not in live]
    return {"live": live, "watch": watch}


def build_service(root: Path) -> QuoteService:
    """正式環境用：有富果金鑰就把它接成後備。"""
    fugle = None
    try:
        from bot.config import Settings
        from bot.smile_watch import build_fugle_client
        fugle = build_fugle_client(Settings())
    except Exception:  # noqa: BLE001 - 沒有設定就不用後備
        fugle = None
    return QuoteService(root, fugle=fugle)


def main(argv: Optional[Sequence[str]] = None) -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(prog="python -m bot.quotes", description="查現價（含來源、年齡與品質）")
    parser.add_argument("symbols", nargs="+")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--tier", choices=sorted(TIERS), default="watch")
    parser.add_argument("--no-fallback", action="store_true")
    parser.add_argument("--odd-lot", action="store_true", help="查盤中零股的報價")
    parser.add_argument("--check", action="store_true", help="同時查富果，列出兩個來源的價差")
    args = parser.parse_args(argv)
    service = build_service(args.root.resolve())
    quotes = service.get(args.symbols, tier=args.tier, fallback=not args.no_fallback, odd_lot=args.odd_lot)
    out = {"quotes": quotes, "stats": service.stats}
    if args.check:
        out["cross_check"] = service.cross_check(quotes)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0 if all(q.get("price") is not None for q in quotes.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
