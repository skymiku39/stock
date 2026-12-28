"""永豐串流行情服務：一個常駐行程訂閱 tick 與五檔，供所有行程讀最新報價，並把每一筆落地存檔。

為什麼要有這個行程（#103）：秒級報價不能靠輪詢——永豐文件明寫快照不是即時行情來源，MIS 又要自我節流。
訂閱不耗流量，但一個帳號的訂閱上限是 200 個、連線數也有限，所以只讓這一個行程登入與訂閱，
其他行程（報價層 ``bot.quotes``、盯盤、儀表板）讀它寫的狀態檔 ``data/quotes/stream.json``。

- 只訂閱行情：以模擬環境登入、不啟用憑證、整個模組沒有任何下單呼叫。
- 落地存檔：``data/ticks/<日期>/<代號>.jsonl``，一行一筆，格式與 ``bot.observed_stream`` 的
  ``events.jsonl`` 相同（``kind``／``received_at``／``payload``），既有的 tick 回測讀取器可以直接讀。
  過了當天的檔案在下次啟動時壓成 ``.jsonl.gz``。
- 斷線：券商套件會自己重連；另外有看門狗——盤中超過 ``STALL_SECONDS`` 沒有任何事件就登出重登、重新訂閱。
- 每天結束寫 ``data/ticks/<日期>/_summary.json``：各檔筆數、延遲分布、重連次數、最長的無事件間隔。
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import gzip
import io
import json
import os
import queue
import shutil
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from bot.process_lock import ProcessLock, busy_message
from bot.runtime_state import atomic_json, read_json
from bot.utils import configure_utf8_stdio, get_logger, now_tw

MAX_SUBSCRIPTIONS = 200          # 永豐文件記載的訂閱上限（docs/quote-strategy.md）
STATE_REL = "data/quotes/stream.json"
REQUESTS_REL = "data/quotes/stream_requests.json"   # 其他行程想要串流加訂的代號（當日有效）
REQUESTS_MAX = 300
# 開盤時留給盤中加訂（盤中追蹤表等登記的代號）的額度：名單加到 181 檔之後，五檔會把 200 個額度
# 填滿，盤中加訂一檔都排不進去。保留的額度從五檔扣，tick 不受影響。
MIDSESSION_RESERVE = 10
REFRESH_SECONDS = 60          # 每隔多久重讀一次訂閱名單、加訂新的代號
LOCK_REL = "data/quotes/stream.lock"
TICKS_REL = "data/ticks"
CONFIG_REL = "config/quote_stream.json"
HEARTBEAT_SECONDS = 1.0          # 狀態檔多久寫一次
HEARTBEAT_AHEAD_MAX = 300
HEARTBEAT_MAX_AGE = 10.0         # 讀的人：心跳超過這個秒數就當成串流沒在跑
STALL_SECONDS = 90.0             # 盤中這麼久沒有任何事件就重連
RECONNECT_BACKOFF = (10, 30, 60, 120, 300)
# 登入與訂閱整段最多等這麼久。為什麼：券商套件的登入偶爾不回應也不丟例外，主迴圈會卡在裡面、
# 心跳停止，排程器要等到自己的逾時（6 小時）才處理，整個時段就沒了。
LOGIN_TIMEOUT_SECONDS = 180.0
# 重連之後到下一次停滯之間「一筆事件都沒有」時，下一次重連前多等的秒數（依連續次數）。
# 為什麼：休市日（國定假日、颱風）盤中本來就沒有事件，原本每 STALL_SECONDS 重新登入一次，一天約 175 次。
# 第一次照舊立刻重連（真的斷線時不拖延）；只要收到任何事件就歸零。
SILENT_BACKOFF = (0, 60, 300, 900, 1800)
LATENCY_SAMPLES = 5000
ARCHIVE_FLUSH_SECONDS = 1.0      # tick 存檔最久隔多久把緩衝寫到檔案
DEFAULT_START = dt.time(8, 30)
DEFAULT_UNTIL = dt.time(13, 35)

TICK_FIELDS = ("close", "volume", "amount", "total_volume", "total_amount", "open", "high", "low",
               "tick_type", "price_chg", "pct_chg", "bid_side_total_vol", "ask_side_total_vol")
BIDASK_FIELDS = ("bid_price", "bid_volume", "ask_price", "ask_volume")


# ---- 訂閱規劃 ----
def plan_subscriptions(symbols: Iterable[str], *, bidask: bool = True,
                       limit: int = MAX_SUBSCRIPTIONS, reserve: int = 0) -> Dict[str, List[str]]:
    """依優先順序分配訂閱額度：每檔先給 tick，剩下的額度才依序給五檔。超出額度的列在 dropped。

    reserve：留著不分給五檔的額度（給盤中加訂的 tick 用）；tick 本身不受它限制。
    """
    ordered = list(dict.fromkeys(str(s).strip() for s in symbols if str(s).strip()))
    tick = ordered[:limit]
    left = max(0, limit - len(tick) - max(0, reserve))
    book = tick[:left] if bidask else []
    return {"tick": tick, "bidask": book, "dropped": ordered[limit:]}


class StreamBusy(RuntimeError):
    """同一個資料夾已經有一個串流行程在跑。"""


def load_config(root: Path) -> dict:
    """``config/quote_stream.json``：symbols（額外訂閱的代號）、bidask（預設 true）、
    serve_quotes（預設 false；true 才讓報價層把串流當成第一個來源）。檔案壞掉當成空的。"""
    config = read_json(Path(root) / CONFIG_REL, {})
    return config if isinstance(config, dict) else {}


def _requested(root: Path, today: dt.date) -> List[str]:
    data = read_json(Path(root) / REQUESTS_REL, {})
    if not isinstance(data, dict) or data.get("date") != today.isoformat():
        return []
    rows = data.get("symbols")
    return [str(s) for s in rows if isinstance(s, str) and s.strip()] if isinstance(rows, list) else []


def request_symbols(root: Path, symbols: Iterable[str], now: Optional[dt.datetime] = None) -> List[str]:
    """登記「希望串流加訂」的代號（當日有效，隔天自動清空）。回傳這次新登記的代號。

    只寫一個小檔，不連線；串流行程每 ``REFRESH_SECONDS`` 秒重讀名單時才真的訂閱。額度不夠時這些排在最後。
    """
    now = now or now_tw()
    have = _requested(root, now.date())
    added = [s for s in dict.fromkeys(str(x).strip() for x in symbols) if s and s not in have]
    added = added[:max(0, REQUESTS_MAX - len(have))]
    if added:
        path = Path(root) / REQUESTS_REL
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(path, {"date": now.date().isoformat(), "symbols": have + added,
                           "updated_at": now.isoformat(timespec="seconds")})
    return added


def load_symbols(root: Path, extra: Sequence[str] = (), today: Optional[dt.date] = None) -> Tuple[List[str], bool]:
    """要訂閱的代號（依優先順序）與是否訂五檔。

    順序：命令列指定 → 實際持股（盯盤寫的 holdings.json）→ 盯盤名單 → ``config/quote_stream.json`` 的 symbols
    → 其他行程當天登記的代號（``request_symbols``）。持股排最前面：額度不夠時最後才被擠掉。
    """
    root = Path(root)
    config = load_config(root)
    symbols: List[str] = [str(s) for s in extra]
    holdings = read_json(root / "data" / "smile_watch" / "holdings.json", {})
    rows = holdings.get("holdings") if isinstance(holdings, dict) else None
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and row.get("symbol"):
            symbols.append(str(row["symbol"]))
    watch = read_json(root / "config" / "smile_watch.json", {})
    for row in (watch.get("targets") if isinstance(watch, dict) else None) or []:
        if isinstance(row, dict) and row.get("symbol"):
            symbols.append(str(row["symbol"]))
    listed = config.get("symbols")
    if isinstance(listed, list):
        symbols.extend(str(s) for s in listed if isinstance(s, (str, int)) and not isinstance(s, bool))
    symbols.extend(_requested(root, today or now_tw().date()))
    return list(dict.fromkeys(s.strip() for s in symbols if s.strip())), bool(config.get("bidask", True))


# ---- 事件轉換 ----
def _plain(value: Any) -> Any:
    """券商事件的欄位是 Decimal、datetime、list；轉成 JSON 可以存的值，價格保留字串避免浮點誤差。"""
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, bool) or value is None or isinstance(value, int):
        return value
    if isinstance(value, float):
        return value
    if isinstance(value, dt.datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S.%f")
    return str(value)


def event_row(kind: str, event: Any, received: dt.datetime) -> dict:
    """把一筆 tick 或五檔事件轉成存檔用的一行。只留回測與報價用得到的欄位。"""
    fields = TICK_FIELDS if kind == "tick" else BIDASK_FIELDS
    payload = {"code": str(getattr(event, "code", "")), "datetime": _plain(getattr(event, "datetime", None)),
               "simtrade": bool(getattr(event, "simtrade", False)),
               "intraday_odd": bool(getattr(event, "intraday_odd", False)),
               "suspend": bool(getattr(event, "suspend", False))}
    for name in fields:
        if hasattr(event, name):
            payload[name] = _plain(getattr(event, name))
    return {"kind": kind, "received_at": received.isoformat(), "payload": payload}


def _float(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and number > 0 else None


def _event_time(payload: dict, tz) -> Optional[dt.datetime]:
    try:
        return dt.datetime.fromisoformat(str(payload.get("datetime")).replace(" ", "T")).replace(tzinfo=tz)
    except ValueError:
        return None


# ---- 最新報價（記憶體）----
class StreamState:
    """各檔最新的成交與五檔，以及延遲、筆數等統計。callback 執行緒寫、主執行緒讀。"""

    def __init__(self, contracts: Optional[Dict[str, dict]] = None):
        self._guard = threading.Lock()
        self.contracts = dict(contracts or {})      # 代號 → {name, reference, limit_up, limit_down}
        self.trades: Dict[str, dict] = {}
        self.books: Dict[str, dict] = {}
        self.counts: Dict[str, Dict[str, int]] = {}
        self.latency = deque(maxlen=LATENCY_SAMPLES)
        self.latency_max = 0.0
        self.last_event: Optional[dt.datetime] = None
        self.longest_gap = 0.0                      # 盤中兩筆事件之間最長隔多久（秒）
        self.ignored = 0

    def apply(self, row: dict, received: dt.datetime) -> bool:
        """收進一筆事件。回傳 False＝不採用（盤中零股、沒有代號）。"""
        payload = row["payload"]
        symbol = payload.get("code") or ""
        if not symbol or payload.get("intraday_odd"):
            with self._guard:
                self.ignored += 1
            return False
        at = _event_time(payload, received.tzinfo)
        with self._guard:
            if self.last_event is not None and _in_regular(self.last_event) and _in_regular(received):
                self.longest_gap = max(self.longest_gap, (received - self.last_event).total_seconds())
            self.last_event = received
            bucket = self.counts.setdefault(symbol, {"tick": 0, "bidask": 0})
            bucket[row["kind"]] = bucket.get(row["kind"], 0) + 1
            if at is not None:
                lag = (received - at).total_seconds()
                if -5 <= lag <= 3600:               # 超出這個範圍的是時鐘或資料問題，不列入延遲統計
                    self.latency.append(lag)
                    self.latency_max = max(self.latency_max, lag)
            entry = {"payload": payload, "received_at": received, "at": at}
            (self.trades if row["kind"] == "tick" else self.books)[symbol] = entry
        return True

    def quote(self, symbol: str) -> Optional[dict]:
        """組成報價層（``bot.quotes``）認得的格式。沒有成交也沒有五檔就回 None。"""
        with self._guard:
            trade, book = self.trades.get(symbol), self.books.get(symbol)
            info = self.contracts.get(symbol, {})
        if not trade and not book:
            return None
        bid = ask = None
        if book:
            bids, asks = book["payload"].get("bid_price") or [], book["payload"].get("ask_price") or []
            bid, ask = _float(bids[0] if bids else None), _float(asks[0] if asks else None)
        price = _float(trade["payload"].get("close")) if trade else None
        basis = "last_trade"
        if price is None:
            if bid is None or ask is None:
                return None
            price, basis = round((bid + ask) / 2, 4), "bid_ask_mid"
        # 報價時間取「最後一次有更新」的時間（成交或五檔）：串流活著時，最後成交價就是現在的最新價；
        # 成交本身的時間另外放在 trade_time。
        latest = max((e for e in (trade, book) if e and e["at"] is not None), key=lambda e: e["at"], default=None)
        newest = max((e for e in (trade, book) if e), key=lambda e: e["received_at"])
        at = latest["at"] if latest else newest["received_at"]
        reference = _float(info.get("reference"))
        simtrade = bool((trade or book)["payload"].get("simtrade")) if basis == "last_trade" else bool(
            book["payload"].get("simtrade"))
        return {
            "symbol": symbol, "name": info.get("name") or "", "price": price, "price_basis": basis,
            "prev_close": reference,
            "pct_chg": None if reference is None else round(100 * (price - reference) / reference, 2),
            "volume": (trade["payload"].get("total_volume") if trade else None),
            "open": _float(trade["payload"].get("open")) if trade else None,
            "last_trade": _float(trade["payload"].get("close")) if trade else None,
            "trade_time": trade["at"].strftime("%H:%M:%S") if trade and trade["at"] else None,
            "best_bid": bid, "best_ask": ask,
            "quote_date": at.date().isoformat(), "quote_time": at.strftime("%H:%M:%S"),
            "fetched_at": newest["received_at"].isoformat(timespec="seconds"),
            "limit_up": _float(info.get("limit_up")), "limit_down": _float(info.get("limit_down")),
            "exchange": info.get("exchange") or "", "board": "regular",
            "source": "sinopac_stream", "mis_trial": simtrade,   # 欄位沿用報價層的名字：True＝試撮價
            "note": "永豐串流",
        }

    def stats(self) -> dict:
        with self._guard:
            lags = sorted(self.latency)
            counts = {s: dict(c) for s, c in self.counts.items()}
            last = self.last_event
            out = {"ticks": sum(c.get("tick", 0) for c in counts.values()),
                   "bidasks": sum(c.get("bidask", 0) for c in counts.values()),
                   "ignored": self.ignored, "counts": counts,
                   "last_event_at": last.isoformat(timespec="seconds") if last else None,
                   "longest_gap_seconds": round(self.longest_gap, 1),
                   "latency_samples": len(lags), "latency_max_seconds": round(self.latency_max, 3)}
        for label, q in (("p50", 0.5), ("p95", 0.95), ("p99", 0.99)):
            out[f"latency_{label}_seconds"] = round(lags[min(len(lags) - 1, int(q * len(lags)))], 3) if lags else None
        return out


def _in_regular(moment: dt.datetime) -> bool:
    return moment.weekday() < 5 and dt.time(9, 0) <= moment.timetz().replace(tzinfo=None) < dt.time(13, 25)


# ---- 落地存檔 ----
class TickArchive:
    """callback 只把資料丟進佇列，由一個寫入執行緒寫檔：callback 不能被磁碟拖慢。"""

    def __init__(self, root: Path, logger=None):
        self.base = Path(root) / TICKS_REL
        self._queue: "queue.Queue[Optional[Tuple[str, str, str]]]" = queue.Queue()
        self._handles: Dict[Tuple[str, str], Any] = {}
        self.written = 0
        self.errors = 0
        self.logger = logger
        self._thread = threading.Thread(target=self._run, name="tick-archive", daemon=True)
        self._thread.start()

    def put(self, row: dict, received: dt.datetime) -> None:
        symbol = row["payload"].get("code") or "_unknown"
        self._queue.put((received.date().isoformat(), symbol, json.dumps(row, ensure_ascii=False)))

    def _run(self) -> None:
        flushed = time.monotonic()
        while True:
            # 佇列一直有東西時也要定時把緩衝寫出去：訂閱 181 檔後佇列幾乎不會空，
            # 冷門股的幾筆 tick 會卡在緩衝裡很久，追著存檔讀的行程（當沖模擬盤 #105）就讀不到。
            if time.monotonic() - flushed >= ARCHIVE_FLUSH_SECONDS:
                self._flush()
                flushed = time.monotonic()
            try:
                item = self._queue.get(timeout=1.0)
            except queue.Empty:
                self._flush()
                flushed = time.monotonic()
                continue
            if item is None:
                break
            day, symbol, line = item
            try:
                handle = self._handles.get((day, symbol))
                if handle is None:
                    folder = self.base / day
                    folder.mkdir(parents=True, exist_ok=True)
                    handle = self._handles[(day, symbol)] = (folder / f"{symbol}.jsonl").open("a", encoding="utf-8")
                handle.write(line + "\n")
                self.written += 1
            except OSError as exc:
                self.errors += 1
                if self.logger is not None and self.errors in (1, 10, 100):
                    self.logger.warning("tick 存檔寫入失敗（第 %d 次）：%s", self.errors, type(exc).__name__)
        self._flush(close=True)

    def _flush(self, close: bool = False) -> None:
        for key, handle in list(self._handles.items()):
            try:
                handle.close() if close else handle.flush()
            except OSError:
                self.errors += 1
            if close:
                self._handles.pop(key, None)

    def close(self, timeout: float = 30.0) -> None:
        self._queue.put(None)
        self._thread.join(timeout)

    def pending(self) -> int:
        return self._queue.qsize()


def compress_old(root: Path, today: dt.date) -> int:
    """把今天以前的 ``.jsonl`` 壓成 ``.jsonl.gz``（原檔在壓縮檔寫完後才刪）。回傳壓了幾個檔。"""
    base = Path(root) / TICKS_REL
    done = 0
    if not base.is_dir():
        return 0
    for folder in sorted(p for p in base.iterdir() if p.is_dir()):
        try:
            if dt.date.fromisoformat(folder.name) >= today:
                continue
        except ValueError:
            continue
        for path in sorted(folder.glob("*.jsonl")):
            target = path.with_suffix(".jsonl.gz")
            partial = target.with_suffix(".gz.part")
            try:
                with path.open("rb") as src, gzip.open(partial, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                os.replace(partial, target)
                path.unlink()
                done += 1
            except OSError:
                with contextlib.suppress(OSError):
                    partial.unlink()
    return done


def read_day(root: Path, day: str, symbol: str) -> Iterable[dict]:
    """讀某天某檔的存檔（壓縮前後都可以）。壞掉的行（行程被強制結束時的最後一行）略過。"""
    folder = Path(root) / TICKS_REL / day
    plain, packed = folder / f"{symbol}.jsonl", folder / f"{symbol}.jsonl.gz"
    opener = (lambda: plain.open("r", encoding="utf-8")) if plain.exists() else (
        (lambda: gzip.open(packed, "rt", encoding="utf-8")) if packed.exists() else None)
    if opener is None:
        return
    with opener() as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


# ---- 給報價層讀的 ----
def _serving_state(root: Path, now: dt.datetime, max_age: float = HEARTBEAT_MAX_AGE) -> Optional[dict]:
    state = read_json(Path(root) / STATE_REL, {})
    if not isinstance(state, dict) or not state.get("connected") or not state.get("serve_quotes"):
        return None
    try:
        beat = dt.datetime.fromisoformat(str(state.get("heartbeat")))
    except ValueError:
        return None
    if beat.tzinfo is None:
        beat = beat.replace(tzinfo=now.tzinfo)
    return state if -5 <= (now - beat).total_seconds() <= max_age else None


def request_missing(root: Path, symbols: Sequence[str], now: dt.datetime) -> List[str]:
    """串流正在供價、但沒有訂這些代號時，登記請它加訂。串流沒在跑就什麼都不做。"""
    state = _serving_state(root, now)
    if state is None:
        return []
    held = set(state.get("symbols") or []) | set(state.get("dropped") or [])
    return request_symbols(root, [s for s in symbols if s not in held], now)


def read_stream_quotes(root: Path, symbols: Sequence[str], now: dt.datetime,
                       max_age: float = HEARTBEAT_MAX_AGE) -> Dict[str, dict]:
    """串流行程還活著（心跳夠新、連線中）而且設定允許供價時，回傳它手上這些代號的最新報價；否則回空的。"""
    state = _serving_state(root, now, max_age)
    if state is None:
        return {}
    quotes = state.get("quotes")
    if not isinstance(quotes, dict):
        return {}
    return {s: dict(quotes[s]) for s in symbols if isinstance(quotes.get(s), dict)
            and isinstance(quotes[s].get("price"), (int, float)) and not isinstance(quotes[s].get("price"), bool)}


# ---- 連線 ----
class StreamSession:
    """一次登入與訂閱。券商套件只在這裡碰到，測試時換成假的 ``api_factory``。"""

    def __init__(self, root: Path, plan: Dict[str, List[str]], on_event: Callable[[str, Any], None],
                 api_factory: Optional[Callable[[], Any]] = None, logger=None):
        self.root, self.plan, self.on_event = Path(root), plan, on_event
        self._factory = api_factory
        self.logger = logger
        self.api: Any = None
        self.contracts: Dict[str, dict] = {}
        self.subscribed = {"tick": [], "bidask": []}
        self.failed: List[str] = []
        self.events: Dict[str, int] = {}
        self.muted = False          # 登入逾時被放棄的連線：之後才送進來的事件一律丟掉
        self._opened: Any = None    # open() 建立過的連線；close() 之後仍留著，給 discard() 用

    def _emit(self, kind: str, event: Any) -> None:
        if not self.muted:
            self.on_event(kind, event)

    def open(self) -> None:
        # 券商套件的逾時訊息可能帶登入內容：只留例外類別，不留 str(exc)，套件自己的輸出也不留。
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                if self._factory is not None:
                    api, constant = self._factory(), None
                    self.api = self._opened = api
                    api.login()
                else:
                    import shioaji as sj
                    from bot.config import Settings
                    settings = Settings(_env_file=str(self.root / ".env"), simulation=True, run_mode="watch")
                    api, constant = sj.Shioaji(simulation=True), sj.constant
                    self.api = self._opened = api
                    api.login(api_key=settings.api_key, secret_key=settings.secret_key, contracts_timeout=60000)
                api.on_tick_stk_v1()(lambda exchange, event: self._emit("tick", event))
                api.on_bidask_stk_v1()(lambda exchange, event: self._emit("bidask", event))
                with contextlib.suppress(Exception):     # 連線事件只用來統計，掛不上不影響行情
                    api.quote.on_event(self._on_session_event)
                for kind in ("tick", "bidask"):
                    for symbol in self.plan[kind]:
                        self._subscribe(api, constant, kind, symbol)
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError("串流登入或訂閱失敗：" + type(exc).__name__) from None

    def add(self, extra: Dict[str, List[str]]) -> None:
        """盤中加訂。一檔失敗只記在 failed，不影響已經訂好的。"""
        api = self.api
        if api is None:
            return
        constant = None
        if self._factory is None:
            import shioaji as sj
            constant = sj.constant
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            for kind in ("tick", "bidask"):
                for symbol in extra.get(kind, []):
                    if symbol not in self.subscribed[kind]:
                        self._subscribe(api, constant, kind, symbol)

    def _subscribe(self, api: Any, constant: Any, kind: str, symbol: str) -> None:
        try:
            contract = api.Contracts.Stocks[symbol]
            if contract is None:
                raise KeyError(symbol)
            if constant is None:
                api.quote.subscribe(contract, quote_type=kind, version="v1")
            else:
                quote_type = constant.QuoteType.Tick if kind == "tick" else constant.QuoteType.BidAsk
                api.quote.subscribe(contract, quote_type=quote_type, version=constant.QuoteVersion.v1)
            self.subscribed[kind].append(symbol)
            self.contracts.setdefault(symbol, {
                "name": str(getattr(contract, "name", "") or ""),
                "reference": _plain(getattr(contract, "reference", None)),
                "limit_up": _plain(getattr(contract, "limit_up", None)),
                "limit_down": _plain(getattr(contract, "limit_down", None)),
                "exchange": str(getattr(getattr(contract, "exchange", ""), "value", getattr(contract, "exchange", "")) or ""),
            })
        except Exception as exc:  # noqa: BLE001 - 一檔訂不到（代號不存在、已下市）不影響其他檔
            self.failed.append(f"{symbol}:{kind}:{type(exc).__name__}")

    def _on_session_event(self, resp_code: Any, event_code: Any, info: Any, event: Any) -> None:
        key = str(event_code)
        self.events[key] = self.events.get(key, 0) + 1

    def close(self) -> None:
        api, self.api = self.api, None
        if api is None:
            return
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with contextlib.suppress(Exception):
                api.logout()

    def discard(self) -> None:
        """被放棄的連線在登入終於返回之後登出。不用 close()：主迴圈在逾時當下已經 close 過一次
        （那時登入還沒完成，登出不算數），而且這裡在背景執行緒，不能再去換 stdout／stderr。"""
        api, self.api = self._opened, None
        if api is not None:
            with contextlib.suppress(Exception):
                api.logout()


def open_with_timeout(candidate: StreamSession, timeout: float) -> None:
    """在另一個執行緒登入與訂閱，最多等 timeout 秒；逾時丟 RuntimeError（和登入失敗走同一條退避路徑）。

    逾時的那個連線沒辦法從外面中斷：把它設成靜音（之後送進來的事件不進統計與存檔，否則和新連線重複），
    等它自己結束時登出。``open`` 會暫時換掉 stdout／stderr，卡住的執行緒不會換回來，所以這裡自己還原。
    """
    done = threading.Event()
    box: Dict[str, Any] = {}
    streams = (sys.stdout, sys.stderr)

    def work() -> None:
        try:
            candidate.open()
        except RuntimeError as exc:
            box["error"] = exc
        finally:
            done.set()
            if candidate.muted:
                candidate.discard()

    threading.Thread(target=work, daemon=True, name="quote-stream-login").start()
    if not done.wait(timeout):
        candidate.muted = True
        sys.stdout, sys.stderr = streams
        if done.is_set():           # 剛好在這一瞬間完成：上面的 finally 可能還沒看到 muted
            candidate.discard()
        raise RuntimeError(f"串流登入或訂閱超過 {int(timeout)} 秒沒有回應")
    if "error" in box:
        raise box["error"]


# ---- 主迴圈 ----
def run(root: Path, *, symbols: Sequence[str], bidask: bool = True, until: Optional[dt.datetime] = None,
        serve_quotes: bool = False, api_factory: Optional[Callable[[], Any]] = None, now: Callable[[], dt.datetime] = now_tw,
        sleep: Callable[[float], None] = time.sleep, archive: bool = True, logger=None,
        heartbeat: float = HEARTBEAT_SECONDS, stall_seconds: float = STALL_SECONDS,
        refresh: Optional[Callable[[], Sequence[str]]] = None,
        refresh_seconds: float = REFRESH_SECONDS, login_timeout: float = LOGIN_TIMEOUT_SECONDS) -> dict:
    """訂閱到 ``until`` 為止。回傳當天的摘要（也寫進 ``_summary.json``）。同一個資料夾同時只能跑一個。"""
    root = Path(root)
    logger = logger or get_logger("quote_stream", log_dir=root / "log")
    plan = plan_subscriptions(symbols, bidask=bidask, reserve=MIDSESSION_RESERVE)
    if not plan["tick"]:
        raise ValueError("沒有要訂閱的代號")
    state_path = root / STATE_REL
    state_path.parent.mkdir(parents=True, exist_ok=True)
    # 在登入券商之前拿鎖：重複登入、重複訂閱會吃連線數與 200 個訂閱額度。
    lock = ProcessLock(root / LOCK_REL)
    if not lock.acquire():
        raise StreamBusy(busy_message("串流行程", lock))
    started = now()
    until = until or dt.datetime.combine(started.date(), DEFAULT_UNTIL, tzinfo=started.tzinfo)
    compressed = compress_old(root, started.date())
    state = StreamState()
    writer = TickArchive(root, logger) if archive else None
    reconnects, failures, session = 0, 0, None
    silent, note = 0, ""        # silent：連續幾次重連後到停滯前一筆事件都沒有
    connected_at: Optional[dt.datetime] = None
    retry_at = refreshed_at = started
    added_total = 0

    def grow(moment: dt.datetime) -> None:
        """重讀名單：已經訂的維持原順序不動，新的排後面；超出額度的記在 dropped。"""
        nonlocal added_total
        try:
            latest = [str(s) for s in refresh()]
        except Exception as exc:  # noqa: BLE001 - 名單讀不到就沿用現在的
            logger.warning("訂閱名單重讀失敗：%s", type(exc).__name__)
            return
        new = [s for s in dict.fromkeys(latest) if s and s not in plan["tick"]]
        room = MAX_SUBSCRIPTIONS - len(plan["tick"]) - len(plan["bidask"])
        ticks = new[:max(0, room)]
        books = ticks[:max(0, room - len(ticks))] if bidask else []
        plan["dropped"] = new[len(ticks):]
        extra = {"tick": ticks, "bidask": books}
        if not ticks:
            return
        plan["tick"], plan["bidask"] = plan["tick"] + ticks, plan["bidask"] + books
        added_total += len(extra["tick"])
        if session is not None:
            session.add(extra)
            state.contracts.update(session.contracts)
        logger.info("加訂 tick %d 檔、五檔 %d 檔（合計 tick %d 檔）",
                    len(extra["tick"]), len(extra["bidask"]), len(plan["tick"]))

    def on_event(kind: str, event: Any) -> None:
        received = now()
        try:
            row = event_row(kind, event, received)
            if state.apply(row, received) and writer is not None:
                writer.put(row, received)
        except Exception:  # noqa: BLE001 - callback 裡的例外會被券商套件吞掉，自己數
            state.ignored += 1

    def publish(connected: bool, note: str = "") -> None:
        moment = now()
        stats = state.stats()
        counts = stats.pop("counts")
        subscribed = session.subscribed if session else {"tick": [], "bidask": []}
        quotes = {s: q for s in plan["tick"] if (q := state.quote(s))}
        try:
            atomic_json(state_path, {
                "heartbeat": moment.isoformat(timespec="seconds"), "pid": os.getpid(),
                "started_at": started.isoformat(timespec="seconds"),
                "until": until.isoformat(timespec="seconds"), "connected": connected, "note": note,
                "serve_quotes": bool(serve_quotes),
                "subscribed": {k: len(v) for k, v in subscribed.items()},
                "symbols": plan["tick"], "dropped": plan["dropped"],
                "failed": session.failed if session else [], "reconnects": reconnects,
                "login_failures": failures, "session_events": dict(session.events) if session else {},
                "archive": {"written": writer.written, "errors": writer.errors,
                            "pending": writer.pending()} if writer else None,
                "stats": stats, "event_counts": counts, "quotes": quotes, "orders_sent": 0})
        except OSError as exc:
            logger.warning("串流狀態檔寫入失敗：%s", type(exc).__name__)

    try:
        while now() < until:
            moment = now()
            if session is None and moment >= retry_at:
                candidate = StreamSession(root, plan, on_event, api_factory, logger)
                try:
                    open_with_timeout(candidate, login_timeout)
                    moment = now()
                    session, connected_at, failures, note = candidate, moment, 0, ""
                    state.contracts.update(candidate.contracts)
                    logger.info("串流已連線：tick %d 檔、五檔 %d 檔、訂閱失敗 %d 個、超出額度 %d 檔",
                                len(candidate.subscribed["tick"]), len(candidate.subscribed["bidask"]),
                                len(candidate.failed), len(plan["dropped"]))
                except RuntimeError as exc:
                    candidate.close()
                    failures += 1
                    wait = RECONNECT_BACKOFF[min(failures, len(RECONNECT_BACKOFF)) - 1]
                    retry_at = moment + dt.timedelta(seconds=wait)
                    logger.warning("%s（連續第 %d 次），%d 秒後再試", exc, failures, wait)
            elif session is not None and _in_regular(moment):
                quiet_since = max(t for t in (state.last_event, connected_at) if t is not None)
                if (moment - quiet_since).total_seconds() > stall_seconds:
                    received = state.last_event is not None and state.last_event > connected_at
                    silent = 0 if received else silent + 1
                    wait = SILENT_BACKOFF[min(silent, len(SILENT_BACKOFF)) - 1] if silent else 0
                    if wait:
                        note = f"盤中連線後沒有收到任何事件（連續第 {silent} 次），可能休市；{wait} 秒後再連線"
                        logger.warning("%s", note)
                    else:
                        logger.warning("盤中超過 %d 秒沒有任何事件，重新連線", int(stall_seconds))
                    session.close()
                    session, reconnects = None, reconnects + 1
                    retry_at = moment + dt.timedelta(seconds=wait)
            if refresh is not None and (moment - refreshed_at).total_seconds() >= refresh_seconds:
                refreshed_at = moment
                grow(moment)
            publish(session is not None, note)
            sleep(heartbeat)
    except KeyboardInterrupt:
        logger.info("收到中斷，結束串流")
    finally:
        if session is not None:
            session_failed, session_events = list(session.failed), dict(session.events)
            session.close()
        else:
            session_failed, session_events = [], {}
        session = None
        if writer is not None:
            writer.close()
        publish(False, note="已結束")
        lock.release()
    stats = state.stats()
    summary = {"date": started.date().isoformat(), "started_at": started.isoformat(timespec="seconds"),
               "ended_at": now().isoformat(timespec="seconds"), "symbols": plan["tick"],
               "bidask_symbols": plan["bidask"], "dropped": plan["dropped"], "failed": session_failed,
               "reconnects": reconnects, "login_failures": failures, "session_events": session_events,
               "compressed_old_files": compressed, "added_during_session": added_total,
               "archive": {"written": writer.written, "errors": writer.errors} if writer else None,
               **stats, "orders_sent": 0}
    if archive:
        folder = root / TICKS_REL / summary["date"]
        try:
            folder.mkdir(parents=True, exist_ok=True)
            atomic_json(folder / "_summary.json", summary)
        except OSError as exc:
            logger.warning("串流摘要寫入失敗：%s", type(exc).__name__)
    return summary


def status(root: Path, now: Optional[dt.datetime] = None) -> dict:
    """給命令列與新鮮度檢查用：串流現在是不是活著、訂了幾檔、延遲多少。"""
    now = now or now_tw()
    state = read_json(Path(root) / STATE_REL, {})
    if not isinstance(state, dict) or not state.get("heartbeat"):
        return {"running": False, "reason": "沒有狀態檔"}
    try:
        beat = dt.datetime.fromisoformat(str(state["heartbeat"]))
    except ValueError:
        return {"running": False, "reason": "狀態檔的心跳時間讀不出來"}
    if beat.tzinfo is None:
        beat = beat.replace(tzinfo=now.tzinfo)
    age = (now - beat).total_seconds()
    # 呼叫端的 now 可能是好幾秒前取的（健康檢查先跑完其他項目才輪到這裡），心跳比它新正代表還活著；
    # 只擋差到離譜的（時鐘或狀態檔有問題）。
    alive = bool(state.get("connected")) and -HEARTBEAT_AHEAD_MAX <= age <= HEARTBEAT_MAX_AGE
    keep = ("heartbeat", "pid", "started_at", "until", "connected", "serve_quotes", "note", "subscribed", "dropped", "failed",
            "reconnects", "login_failures", "archive", "stats")
    return {"running": alive, "heartbeat_age_seconds": round(age, 1), "quotes": len(state.get("quotes") or {}),
            **{k: state.get(k) for k in keep}}


def main(argv: Optional[Sequence[str]] = None) -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(prog="python -m bot.quote_stream",
                                     description="永豐串流行情：訂閱 tick 與五檔、存檔、提供最新報價（不下單）")
    parser.add_argument("symbols", nargs="*", help="額外要訂閱的代號（排在最前面）")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--until", default=DEFAULT_UNTIL.strftime("%H:%M"), help="今天跑到幾點（台灣時間），預設 13:35")
    parser.add_argument("--seconds", type=int, default=0, help="只跑這麼多秒（測試用，優先於 --until）")
    parser.add_argument("--no-bidask", action="store_true", help="只訂 tick，不訂五檔")
    parser.add_argument("--no-archive", action="store_true", help="不存檔，只提供最新報價")
    parser.add_argument("--status", action="store_true", help="只顯示目前串流的狀態，不登入")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if args.status:
        out = status(root)
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0 if out.get("running") else 1
    symbols, bidask = load_symbols(root, args.symbols)
    started = now_tw()
    from bot.trading_calendar import HOLIDAYS_REL, is_market_closed
    if args.seconds <= 0 and is_market_closed(root, started.date()):
        print(json.dumps({"skipped": f"今天休市（週末或列在 {HOLIDAYS_REL}）"}, ensure_ascii=False))
        return 0
    if args.seconds > 0:
        until = started + dt.timedelta(seconds=args.seconds)
    else:
        hour, minute = (int(part) for part in args.until.split(":", 1))
        until = dt.datetime.combine(started.date(), dt.time(hour, minute), tzinfo=started.tzinfo)
    if until <= started:
        print(json.dumps({"skipped": "已經超過結束時間", "until": until.isoformat()}, ensure_ascii=False))
        return 0
    if not symbols:
        print(json.dumps({"skipped": "沒有要訂閱的代號（持股、盯盤名單、config/quote_stream.json 都是空的）"},
                         ensure_ascii=False))
        return 0
    try:
        summary = run(root, symbols=symbols, bidask=bidask and not args.no_bidask, until=until,
                      serve_quotes=bool(load_config(root).get("serve_quotes", False)),
                      archive=not args.no_archive,
                      refresh=lambda: load_symbols(root, args.symbols)[0])
    except StreamBusy as exc:
        # 排程器每分鐘會再啟動一次；已經有一個在跑是正常情況，不算失敗
        print(json.dumps({"skipped": str(exc)}, ensure_ascii=False))
        return 0
    summary.pop("counts", None)
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
