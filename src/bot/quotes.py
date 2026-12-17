"""統一的現價查詢層：分級新鮮度、跨行程共用快取與節流、後備來源、報價品質標記。

為什麼要有這一層：專案裡查現價的地方各自打證交所 MIS、各自解析，沒有共用的節流與快取，
過期只看「是不是今天」，試撮價與收盤殘留的報價都會被當成現價。做法參考其他台股程式與券商文件
（調查紀錄在 docs/quote-strategy.md）：

- 依用途分級：``live``（持倉、接近觸發價，5 秒內）、``watch``（觀察名單，60 秒內）、
  ``browse``（瀏覽、問答，5 分鐘內）。同一檔在有效期內不重查，所有行程共用同一份快取。
- 對 MIS 自我節流：一次請求最多 50 檔、兩次請求至少間隔 2 秒（社群回報的上限是 5 秒 3 次）；
  失敗就退避 30 → 60 → 120 … 秒，退避期間不再打 MIS，直接走後備。
- 來源順序：永豐串流（``bot.quote_stream`` 在跑、設定允許供價、而且這檔的報價夠新才用）→ MIS →
  富果（有金鑰才用，受它自己的額度管）→ 資料庫最近一個交易日的收盤價。
- 每一筆報價都帶來源、報價時間、年齡與品質：``live``（盤中、夠新）、``indicative``（試撮價，
  或買賣價差太寬、收盤後才拿到的委買委賣中間價，不能當成交價）、``delayed``（盤中但太舊）、
  ``close``（收盤後或後備的收盤價）、``none``。``is_trade_price`` 另外標出價格是不是真的成交價：
  MIS 只有在最新一筆更新是成交時才給成交價，其餘時候拿到的是委買委賣中間價。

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
MID_MAX_SPREAD_TICKS = 2                              # 中間價只有在買賣價差不超過這麼多檔時才算 live
CLOCK_SKEW = 5                                        # 快取時間比現在還晚超過這個秒數，當成時鐘被調過
LOCK_TRIES = 20                                       # 等快取鎖的次數，每次 0.05 秒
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
    """兩個時間點之間是不是完全沒有交易時段。不查行事曆：國定假日的平日一律當成有開盤，
    結果只是多查一次（拿到的仍是前一個交易日的報價，grade 會標成 close），不會把舊報價當成新的。"""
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


def _num(value: Any) -> float:
    """快取檔裡的數字欄位：壞掉的值（字串、NaN、布林）一律當 0，不讓查價壞掉。"""
    if isinstance(value, bool):
        return 0.0
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    return number if number == number and abs(number) != float("inf") else 0.0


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
    basis = out.get("price_basis") or "last_trade"
    usable = out.get("price") is not None and basis in USABLE_BASIS
    out.update(age_seconds=age, phase=phase, is_trial=False, stale=False)
    if out.get("source") == "db_close":
        out.update(quality="close", stale=phase != "closed")
    elif not usable:
        out.update(quality="none", stale=True)
    elif not today:
        out.update(quality="close", stale=phase != "closed")          # 假日或來源還沒換日
    elif out.get("mis_trial") or phase in ("pre_open", "closing_auction"):
        # 來源自己標了試算（延後開盤、盤中暫緩撮合也會有），或時鐘落在試撮時段
        out.update(quality="indicative", is_trial=True)
    elif phase == "regular":
        old = age is None or age > STALE_AFTER
        out.update(quality="delayed" if old else "live", stale=old)
    else:
        out.update(quality="close")
    out["is_trade_price"] = usable and basis == "last_trade" and not out["is_trial"]
    out["spread_ticks"] = None
    if usable and basis == "bid_ask_mid":
        bid, ask = out.get("best_bid"), out.get("best_ask")
        if isinstance(bid, (int, float)) and isinstance(ask, (int, float)) and ask >= bid > 0:
            out["spread_ticks"] = round((ask - bid) / tick_size(float(out["price"])), 1)
        tight = out["spread_ticks"] is not None and out["spread_ticks"] <= MID_MAX_SPREAD_TICKS
        # 中間價不是成交價：盤中價差夠窄才當現價；價差寬、或收盤後還只有中間價（整天沒成交），都只能參考
        if (out["quality"] == "live" and not tight) or out["quality"] == "close":
            out["quality"] = "indicative"
    price, up, down = out.get("price"), out.get("limit_up"), out.get("limit_down")
    out["at_limit"] = ("up" if price is not None and up and price >= up
                       else "down" if price is not None and down and price <= down else "")
    return out


def _slim(quote: dict) -> dict:
    raw = quote.get("raw") if isinstance(quote.get("raw"), dict) else {}
    keep = ("symbol", "name", "price", "prev_close", "pct_chg", "volume", "best_bid", "best_ask", "price_basis",
            "quote_date", "quote_time", "exchange", "fetched_at", "source", "open", "last_trade", "note", "board",
            "source_document_id", "mis_trial")
    out = {k: quote.get(k) for k in keep}
    out["limit_up"] = quote.get("limit_up") or _limit(raw, "u")
    out["limit_down"] = quote.get("limit_down") or _limit(raw, "w")
    return out


class MisUnavailable(RuntimeError):
    """MIS 這次沒有給可用的回應（連線失敗、逾時、格式不對）。和「回應正常但沒有這檔」不同。"""


def _mis_fetch(symbols: List[str], root: Optional[Path], timeout: float, odd_lot: bool = False,
               logger=None) -> Dict[str, dict]:
    import bot.market_source as market_source
    # 每次呼叫才取類別：既有測試是替換 bot.market_source.TwsePublicMarketSource
    kwargs: Dict[str, Any] = {"poll_seconds": 0, "root": root, "request_timeout": timeout}
    if logger is not None:
        kwargs["logger"] = logger
    source = market_source.TwsePublicMarketSource(symbols, **kwargs)
    if odd_lot:
        # 盤中零股是另一個端點，欄位相同（2026-12-10 實測）；零股 09:10 才第一次撮合
        source.MIS_API_URL = "https://mis.twse.com.tw/stock/api/getOddInfo.jsp"
    got = dict(source.get_quotes() or {})
    ok = getattr(source, "last_fetch_ok", None)
    if ok is False:
        raise MisUnavailable("MIS 沒有可用的回應")
    if ok is True:
        # 回應正常但沒有這幾檔（代號不存在、已下市）：補一筆沒有價格的紀錄，
        # 不要讓「查了一檔不存在的代號」被當成 MIS 故障而讓所有行程一起退避。
        for symbol in symbols:
            got.setdefault(symbol, {"symbol": symbol, "price": None, "source": "twse_mis",
                                    "note": "MIS 沒有這檔的報價"})
    return got


STREAM_REQUEST_TIERS = ("live", "watch")     # browse（大量瀏覽）不佔串流的訂閱額度


def _stream_request(root: Path, symbols: List[str], now: dt.datetime) -> None:
    if symbols:
        from bot.quote_stream import request_missing
        request_missing(root, symbols, now)


def _stream_quotes(root: Path, symbols: List[str], now: dt.datetime) -> Dict[str, dict]:
    from bot.quote_stream import read_stream_quotes
    return read_stream_quotes(root, symbols, now)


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
                 stream: Optional[Callable[[List[str], dt.datetime], Dict[str, dict]]] = None,
                 request: Optional[Callable[[List[str], dt.datetime], Any]] = None,
                 now: Callable[[], dt.datetime] = now_tw, sleep: Callable[[float], None] = time.sleep,
                 timeout: float = 10.0, logger=None):
        self.root = Path(root)
        self.path = self.root / CACHE_REL
        self._mis = mis or (lambda symbols: _mis_fetch(symbols, self.root, timeout, logger=logger))
        self._mis_odd = mis_odd or (
            lambda symbols: _mis_fetch(symbols, self.root, timeout, odd_lot=True, logger=logger))
        self._fugle = fugle
        self._closes = closes or (lambda symbols: _db_closes(self.root, symbols))
        self._stream = stream or (lambda symbols, now: _stream_quotes(self.root, symbols, now))
        # 注入了假的串流就不碰真的登記檔（測試）；正式執行時兩個都用預設值
        self._request = request or ((lambda symbols, now: None) if stream else (
            lambda symbols, now: _stream_request(self.root, symbols, now)))
        self._now, self._sleep = now, sleep
        self.logger = logger or get_logger("quotes", log_dir=self.root / "log")
        self.stats = {"cache_hits": 0, "mis_requests": 0, "mis_skipped_backoff": 0, "fugle": 0, "db_close": 0,
                      "lock_misses": 0, "stream": 0}
        self.last_claim_registered = True       # 最近一次排時槽有沒有寫進共用檔（False＝別的行程看不到這一次）

    # ---- 快取與節流（跨行程共用一個檔案）----
    def _load(self) -> dict:
        state = read_json(self.path, {})
        return state if isinstance(state, dict) and isinstance(state.get("quotes", {}), dict) else {}

    def _save(self, mutate: Callable[[dict], None]) -> bool:
        """在檔案鎖裡讀最新狀態、改、寫回。拿不到鎖或寫檔失敗回 False（這次的結果仍然回傳給呼叫端）。"""
        lock = FileLock(self.path.with_suffix(".lock"))
        try:
            for _ in range(LOCK_TRIES):
                if lock.acquire():
                    break
                self._sleep(0.05)
            else:
                self.stats["lock_misses"] += 1
                self.logger.warning("報價快取的鎖拿不到，這次的狀態沒有寫進共用快取")
                return False
        except OSError as exc:
            self.stats["lock_misses"] += 1
            self.logger.warning("報價快取的鎖無法建立：%s", type(exc).__name__)
            return False
        try:
            state = self._load()
            state.setdefault("quotes", {})
            mutate(state)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            atomic_json(self.path, state)
            return True
        except (OSError, ValueError) as exc:
            self.logger.warning("報價快取寫入失敗：%s", type(exc).__name__)
            return False
        finally:
            lock.release()

    def _fresh_enough(self, cached: dict, max_age: float, now: dt.datetime) -> bool:
        try:
            fetched = dt.datetime.fromisoformat(str(cached.get("fetched_at")))
        except ValueError:
            return False
        if fetched.tzinfo is None:
            fetched = fetched.replace(tzinfo=now.tzinfo)
        age = (now - fetched).total_seconds()
        if age < -CLOCK_SKEW:
            return False                # 快取時間在未來：時鐘被調過，不能一直當成新的
        then, phase = session_phase(fetched), session_phase(now)
        if phase == "closed" and then == "closed" and not cached.get("mis_trial"):
            # 兩個時間點之間沒有交易時段，報價不會變（收盤後抓到的就是定案的收盤價），不必再查
            return _no_session_between(fetched, now)
        if phase != then:
            return False                # 跨過開盤、收盤前試撮或收盤：試撮價不能沿用成現價或收盤價
        return age <= max_age

    @staticmethod
    def _blocked_seconds(state: dict, now_epoch: float) -> float:
        """還要退避幾秒。超過最長退避的值只可能來自時鐘回撥或壞掉的檔案，當成沒有退避。"""
        left = _num(state.get("mis_blocked_until_epoch")) - now_epoch
        return left if 0 < left <= max(BACKOFF) else 0.0

    def _claim_slot(self) -> bool:
        """排隊等下一個可以打 MIS 的時間。在鎖裡讀最新狀態並把時間往後登記，所以多個行程同時查也會錯開。

        回傳 False＝別的行程剛讓 MIS 進入退避，這次不要打。拿不到鎖時照讀到的狀態等，只是沒辦法登記。
        """
        result = {"wait": 0.0, "blocked": False}

        def claim(state: dict) -> None:
            now = self._now().timestamp()
            if self._blocked_seconds(state, now) > 0:
                result["blocked"] = True
                return
            last = _num(state.get("mis_last_request_epoch"))
            if last - now > MIN_INTERVAL * 5:       # 登記的時間遠在未來：時鐘回撥，重新起算
                last = 0.0
            slot = max(now, last + MIN_INTERVAL)
            result["wait"] = slot - now
            state["mis_last_request_epoch"] = slot

        self.last_claim_registered = self._save(claim)
        if not self.last_claim_registered:
            claim(self._load())
        if result["blocked"]:
            return False
        if result["wait"] > 0:
            self._sleep(result["wait"])
        return True

    # ---- 主流程 ----
    def get(self, symbols: Sequence[str], *, tier: str = "watch", max_age: Optional[float] = None,
            fallback: bool = True, odd_lot: bool = False, stream: bool = True) -> Dict[str, dict]:
        """odd_lot=True 查盤中零股的報價（另一份快取）；零股沒有後備來源，查不到就是 none。

        stream=False 不讀永豐串流（要拿 MIS 來核對串流時用）。"""
        age = float(TIERS[tier] if max_age is None else max_age)
        prefix = "odd:" if odd_lot else ""
        fallback = fallback and not odd_lot
        wanted = list(dict.fromkeys(str(s).strip() for s in symbols if str(s).strip()))
        now = self._now()
        state = self._load()
        cache = state.get("quotes", {})
        found: Dict[str, dict] = {}
        if stream and not odd_lot:
            # 串流比任何快取都新，所以排在最前面，也不寫進共用快取（串流的狀態檔本身就是共用的）。
            # 只收盤中夠新、或試撮／收盤的報價；盤中太久沒更新的（冷門股只訂 tick 時）交給 MIS。
            try:
                streamed = self._stream(wanted, now) or {}
            except Exception as exc:  # noqa: BLE001 - 串流狀態檔有問題就當成沒有串流
                self.logger.warning("串流報價讀取失敗：%s", type(exc).__name__)
                streamed = {}
            for s, q in streamed.items():
                if s in wanted and isinstance(q, dict) and grade(q, now).get("quality") in (
                        "live", "indicative", "close"):
                    found[s] = q
                    self.stats["stream"] += 1
            if tier in STREAM_REQUEST_TIERS:
                # 串流在供價但沒訂到的代號：登記請它加訂（約一分鐘內生效），這一次照舊走快取與 MIS。
                try:
                    self._request([s for s in wanted if s not in streamed], now)
                except Exception as exc:  # noqa: BLE001
                    self.logger.warning("串流加訂登記失敗：%s", type(exc).__name__)
        for s in [s for s in wanted if s not in found]:
            cached = cache.get(prefix + s)
            if (isinstance(cached, dict) and isinstance(cached.get("price"), (int, float))
                    and not isinstance(cached.get("price"), bool) and self._fresh_enough(cached, age, now)):
                found[s] = cached
                self.stats["cache_hits"] += 1
        missing = [s for s in wanted if s not in found]
        fetched: Dict[str, dict] = {}
        if missing:
            if self._blocked_seconds(state, now.timestamp()) > 0:
                self.stats["mis_skipped_backoff"] += 1
            else:
                fetched = self._from_mis(missing, self._mis_odd if odd_lot else self._mis)
                for quote in fetched.values():
                    quote["board"] = "odd_lot" if odd_lot else "regular"
        for s, q in fetched.items():
            found[s] = q
        if fallback:
            # 只有單邊掛單（漲跌停鎖住時常見）也算沒有可用價格，要問富果有沒有當日成交價
            for s in [s for s in wanted if not _has_usable_price(found.get(s))]:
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

    def _from_mis(self, symbols: List[str], fetch: Callable) -> Dict[str, dict]:
        out: Dict[str, dict] = {}
        for i in range(0, len(symbols), BATCH):
            chunk = symbols[i:i + BATCH]
            if not self._claim_slot():
                self.stats["mis_skipped_backoff"] += 1
                break
            self.stats["mis_requests"] += 1
            stamp = self._now().timestamp()
            try:
                got = fetch(chunk) or {}
            except Exception as exc:  # noqa: BLE001 - 來源失敗走後備，不讓呼叫端壞掉
                self.logger.warning("MIS 查詢失敗：%s", type(exc).__name__)
                got = {}
            if not got:
                outcome = {"fails": 1, "wait": BACKOFF[0]}

                def failed(state: dict) -> None:
                    # 連續失敗次數以檔案裡最新的為準：別的行程也可能剛失敗過
                    outcome["fails"] = int(_num(state.get("mis_failures"))) + 1
                    outcome["wait"] = BACKOFF[min(outcome["fails"], len(BACKOFF)) - 1]
                    state.update(mis_failures=outcome["fails"], mis_blocked_until_epoch=stamp + outcome["wait"])

                self._save(failed)
                self.logger.warning("MIS 沒有回資料（連續第 %d 次），%d 秒內改用後備來源",
                                    outcome["fails"], outcome["wait"])
                break
            def succeeded(state: dict) -> None:
                # 這次請求進行中別的行程登記了退避，就留著：不能因為自己剛好成功就把它清掉
                if self._blocked_seconds(state, self._now().timestamp()) <= 0:
                    state.update(mis_failures=0, mis_blocked_until_epoch=0)

            self._save(succeeded)
            out.update({s: _slim(q) for s, q in got.items() if s in chunk and isinstance(q, dict)})
        return out

    # ---- 給不經過 get() 的 MIS 使用者（全市場掃描）共用同一份節流與退避狀態 ----
    def claim_mis_slot(self) -> bool:
        """送出一個 MIS 請求之前呼叫：和 get() 排同一列時槽（兩個請求至少隔 MIN_INTERVAL 秒，跨行程），等到輪到自己才回來。

        回傳 False＝MIS 在退避，這個請求不要送。時槽沒有優先權，先登記的先送；所以掃描要等到「真的要送」
        才來登記（不要預先佔位），這樣它等自己的批次間隔時，別的行程的查價可以排在它前面。
        ``last_claim_registered`` 是 False 代表這次沒辦法寫進共用檔（鎖或寫檔失敗），別的行程看不到這一次。
        """
        return self._claim_slot()

    def mis_backoff_seconds(self) -> float:
        """MIS 還在退避的秒數；0＝可以查。"""
        return self._blocked_seconds(self._load(), self._now().timestamp())

    def report_mis_failure(self) -> int:
        """登記一次 MIS 失敗，回傳這次要退避的秒數。所有經過報價層的查詢在這段時間都不打 MIS。"""
        stamp = self._now().timestamp()
        outcome = {"wait": BACKOFF[0]}

        def failed(state: dict) -> None:
            fails = int(_num(state.get("mis_failures"))) + 1
            outcome["wait"] = BACKOFF[min(fails, len(BACKOFF)) - 1]
            state.update(mis_failures=fails, mis_blocked_until_epoch=stamp + outcome["wait"])

        self._save(failed)
        return outcome["wait"]

    def cross_check(self, quotes: Dict[str, dict], *, max_ticks: int = 2, max_gap_seconds: int = 60) -> List[dict]:
        """拿富果的成交價核對主來源。只比兩邊都是當日成交價、時間差在容許範圍內的；差超過 max_ticks 檔就記警告。

        一檔一次請求，會用到富果的額度（免費方案每分鐘 60 次），所以只給少數重要標的用。
        """
        out: List[dict] = []
        now = self._now()
        for symbol, quote in quotes.items():
            if not isinstance(quote, dict) or quote.get("source") != "twse_mis" \
                    or quote.get("price_basis") != "last_trade" or quote.get("quality") not in ("live", "close") \
                    or not isinstance(quote.get("price"), (int, float)) or quote["price"] <= 0:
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
            raw = self._fugle.intraday_quote(symbol)
            got = describe_quote(raw, now.date())
        except Exception as exc:  # noqa: BLE001 - 額度、網路、金鑰問題都只記警告
            self.logger.warning("%s 富果備援查詢失敗：%s", symbol, type(exc).__name__)
            return None
        if not got:
            return None
        self.stats["fugle"] += 1
        # describe_quote 的 time 是 "HH:MM:SS" 字串（最後一筆成交的時間）。鎖漲跌停時可能是幾小時前，
        # 要照實帶出去，年齡與品質才會對；不能填成現在。
        at = got.get("time")
        if isinstance(at, dt.datetime):
            at = at.strftime("%H:%M:%S")
        price = float(got["price"])
        prev_close = None
        for key in ("previousClose", "referencePrice"):
            value = raw.get(key) if isinstance(raw, dict) else None
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                prev_close = float(value)
                break
        return {"symbol": symbol, "price": price, "price_basis": "last_trade", "source": "fugle",
                "prev_close": prev_close,
                "pct_chg": None if prev_close is None else round(100 * (price - prev_close) / prev_close, 2),
                "quote_date": now.date().isoformat(),
                "quote_time": at if isinstance(at, str) and at else now.strftime("%H:%M:%S"),
                "fetched_at": now.isoformat(timespec="seconds"), "note": got.get("note") or ""}


def _has_usable_price(quote: Optional[dict]) -> bool:
    return bool(quote) and quote.get("price") is not None and (
        quote.get("price_basis") or "last_trade") in USABLE_BASIS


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


def build_service(root: Path, logger=None) -> QuoteService:
    """正式環境用：有富果金鑰就把它接成後備。"""
    fugle = None
    try:
        from bot.config import Settings
        from bot.smile_watch import build_fugle_client
        fugle = build_fugle_client(Settings())
    except Exception as exc:  # noqa: BLE001 - 沒有設定就不用後備
        (logger or get_logger("quotes")).warning("富果後備沒有接上：%s", type(exc).__name__)
        fugle = None
    return QuoteService(root, fugle=fugle, logger=logger)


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
