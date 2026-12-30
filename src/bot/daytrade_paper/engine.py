"""當沖模擬盤的狀態機（#105）：吃一串成交 tick，吐出帳本事件。純內部記帳，沒有任何委託。

同一份邏輯給即時（追著 tick 存檔讀）與重播（讀已存的 tick 檔）用；#104 的回測也用這個。

一天一個 ``Engine``。輸入：
- context：當天開盤前就知道的資料（``bot.daytrade_paper.context.build`` 的輸出）。
- carry_in：前一個交易日留下來的留倉部位；book_realized：各帳本到前一日為止的累計已實現淨損益。
- news_lookup：查「這檔當天或前一個交易日收盤後有沒有重大訊息」的介面，預設是「資料不可用」。

個股的訊號只看自己的 tick 與時間，不受別檔 tick 先後影響；跨檔的只有三件事——
各 R 帳的同時持有上限與單日損失上限、開盤廣度、下跌原因的全市場／產業分類。

帳本：每個止穩定義（S1～S3）對同一檔各自產生「不受部位上限限制」的交易（一天最多
``MAX_ENTRIES_PER_SYMBOL`` 次），這是算每筆期望值的樣本；R1～R3 各自決定收不收這一筆，
收了才佔那本帳的部位與損益。九本帳的代號是 S1R1 … S3R3。
"""
from __future__ import annotations

import copy
import datetime as dt
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence

from bot.daytrade_paper import rules, smile

NEWS_UNAVAILABLE = {"status": "unavailable", "items": []}
NewsLookup = Callable[[str, dt.datetime], dict]


@dataclass
class Trade:
    id: str
    date: str
    symbol: str
    stability: str
    seq: int
    signal_at: str
    entry_at: str
    entry_price: float
    shares: int
    cost: float
    low_at_entry: float
    stop_price: float
    books: List[str] = field(default_factory=list)       # 收了這一筆的 R 帳
    rejected: Dict[str, str] = field(default_factory=dict)
    status: str = "open"                                 # open → closed／carried
    exit_signal_at: Optional[str] = None
    exit_reason: Optional[str] = None                    # stop／time
    sell_blocked: int = 0                                # 跌停鎖死、賣不掉的次數
    exit_at: Optional[str] = None
    exit_price: Optional[float] = None
    exit_basis: Optional[str] = None                     # next_tick／last_price（之後沒有成交了）
    net: Optional[float] = None
    net_pct: Optional[float] = None
    carried: bool = False
    mark_net: Optional[float] = None                     # 留倉當天以最後成交價、全額證交稅計的損益（評估用）
    mark_net_pct: Optional[float] = None


@dataclass
class Track:
    """一檔股票在一個止穩定義下的狀態。"""
    armed_after: Optional[dt.datetime] = None            # 這個時間之後成立的訊號才算（觸發時間，或上一筆出場時間）
    established_at: Optional[str] = None                 # 第一次成立的時間（不論有沒有買到）
    pending_signal: Optional[dt.datetime] = None
    trade: Optional[Trade] = None
    trades: List[Trade] = field(default_factory=list)
    cancelled: List[dict] = field(default_factory=list)


@dataclass
class SymbolDay:
    symbol: str
    prev_close: float
    industry: str
    tradable: bool
    exclude_reason: Optional[str]
    trigger: float
    limit_down: float
    touch: float
    open: Optional[float] = None
    open_at: Optional[dt.datetime] = None
    last: Optional[float] = None
    last_at: Optional[dt.datetime] = None
    low: Optional[float] = None
    low_at: Optional[dt.datetime] = None
    ticks: int = 0
    triggered_at: Optional[dt.datetime] = None
    trigger_record: Optional[dict] = None
    touched_at: Optional[dt.datetime] = None
    tracks: Dict[str, Track] = field(default_factory=dict)


@dataclass
class Book:
    key: str
    stability: str
    risk: rules.RiskBook
    equity: float                                        # 當日開始時的權益
    open: Dict[str, Trade] = field(default_factory=dict)
    realized: float = 0.0                                # 當日當沖已實現淨損益
    smile_realized: float = 0.0                          # 當日留倉部位（A 帳）賣出的已實現淨損益
    halted_at: Optional[str] = None
    accepted: int = 0
    rejected: Dict[str, int] = field(default_factory=dict)
    closed: int = 0
    worst: float = 0.0                                   # 當日已實現加未實現淨損益的最低點


class Engine:
    def __init__(self, context: dict, *, carry_in: Sequence[dict] = (), book_realized: Optional[Dict[str, float]] = None,
                 news_lookup: Optional[NewsLookup] = None):
        self.context = context
        self.date = str(context["date"])
        self._day = dt.date.fromisoformat(self.date)
        self.market = dict(context.get("market") or {})
        self.news_lookup = news_lookup or (lambda symbol, at: dict(NEWS_UNAVAILABLE))
        self.symbols: Dict[str, SymbolDay] = {}
        for symbol, row in (context.get("symbols") or {}).items():
            prev = row.get("prev_close")
            if not prev or prev <= 0:
                continue
            self.symbols[symbol] = SymbolDay(
                symbol=symbol, prev_close=float(prev), industry=str(row.get("industry") or ""),
                tradable=bool(row.get("in_universe")), exclude_reason=row.get("exclude_reason"),
                trigger=rules.trigger_price(float(prev)), limit_down=rules.limit_down_price(float(prev)),
                touch=rules.touch_price(float(prev)))
        realized = dict(book_realized or {})
        self.book_realized_in = realized
        self.books: Dict[str, Book] = {}
        for s in rules.STABILITY:
            for risk in rules.RISK_BOOKS:
                key = s + risk.code
                self.books[key] = Book(key, s, risk, rules.CAPITAL + float(realized.get(key, 0.0)))
        self.carried: List[dict] = copy.deepcopy(list(carry_in))
        for position in self.carried:
            if position.get("carried_on") != self.date and position.get("last_session") != self.date:
                smile.start_day(position)
                position["last_session"] = self.date
        self.new_carries: List[dict] = []
        self.clock: Optional[dt.datetime] = None
        self.open_breadth: Optional[dict] = None
        self.ignored = {"other_date": 0, "unknown_symbol": 0, "before_open": 0}
        self.finished = False
        self._ladder: Optional[dict] = None

    # ------------------------------------------------------------ 小工具
    def _at(self, clock: dt.time) -> dt.datetime:
        return dt.datetime.combine(self._day, clock)

    def _event(self, kind: str, key: str, at: dt.datetime, **extra: Any) -> dict:
        return {"id": f"{self.date}|{key}", "kind": kind, "at": at.isoformat(), **extra}

    def _slots_used(self, book: Book) -> int:
        held = sum(1 for p in self.carried + self.new_carries
                   if smile.occupies_slot(p) and book.risk.code in p["books"] and p["stability"] == book.stability)
        return len(book.open) + held

    def _holds_carry(self, book: Book, symbol: str) -> bool:
        """這本帳還留著這一檔（賣不掉的部位）。以 A 帳是否持有為準，和佔用名額的算法一致。"""
        return any(p["symbol"] == symbol and p["stability"] == book.stability and book.risk.code in p["books"]
                   and smile.occupies_slot(p) for p in self.carried)

    def _day_pnl(self, book: Book) -> float:
        total = book.realized
        for trade in book.open.values():
            last = self.symbols[trade.symbol].last or trade.entry_price
            total += rules.sell_proceeds(last, trade.shares, rules.DAY_TAX) - trade.cost
        return total

    def _check_halt(self, book: Book, at: dt.datetime, events: List[dict]) -> None:
        pnl = self._day_pnl(book)
        book.worst = min(book.worst, pnl)
        if book.halted_at is None and pnl <= -book.risk.loss_pct * book.equity:
            book.halted_at = at.isoformat()
            events.append(self._event("halt", f"{book.key}|halt", at, book=book.key, day_pnl=round(pnl, 2),
                                      limit=round(-book.risk.loss_pct * book.equity, 2)))

    # ------------------------------------------------------------ 訊號
    def _clock_signal(self, sd: SymbolDay, stability: str, armed: dt.datetime) -> Optional[dt.datetime]:
        """這一筆成交之前（只看到上一筆為止的狀態），止穩條件最早在什麼時間成立。還沒成立回 None。"""
        floor = max(armed, self._at(rules.ENTRY_START))
        s1 = max(sd.low_at + rules.S1_QUIET, floor)
        rebound = sd.last >= sd.low * (1 + rules.S2_REBOUND) - 1e-9
        # last_at：回升是上一筆成交才看到的，成立時間不會早於那一筆
        s2 = max(sd.low_at + rules.S2_MIN_AGE, floor, sd.last_at) if rebound else None
        if stability == "S1":
            return s1
        if stability == "S2":
            return s2
        return max(s1, s2) if s2 is not None else None

    def _price_signal(self, sd: SymbolDay, stability: str, at: dt.datetime, armed: dt.datetime) -> bool:
        """這一筆成交讓回升條件成立（S2），或在 S1 已成立的狀態下讓回升條件成立（S3）。"""
        if stability == "S1" or at < armed or at.time() < rules.ENTRY_START:
            return False
        rebound = sd.last >= sd.low * (1 + rules.S2_REBOUND) - 1e-9 and at - sd.low_at >= rules.S2_MIN_AGE
        if stability == "S2":
            return rebound
        return rebound and at - sd.low_at >= rules.S1_QUIET

    def _signal(self, sd: SymbolDay, stability: str, track: Track, when: dt.datetime, events: List[dict]) -> None:
        track.pending_signal = when
        track.established_at = track.established_at or when.isoformat()
        seq = len(track.trades) + len(track.cancelled) + 1
        events.append(self._event("signal", f"{sd.symbol}|{stability}|{seq}|signal", when, symbol=sd.symbol,
                                  stability=stability, seq=seq, low=sd.low, low_at=sd.low_at.isoformat()))

    def _can_signal(self, sd: SymbolDay, track: Track) -> bool:
        return (sd.tradable and sd.triggered_at is not None and sd.touched_at is None and track.trade is None
                and track.pending_signal is None and track.armed_after is not None
                and len(track.trades) < rules.MAX_ENTRIES_PER_SYMBOL)

    def _carry_equity(self, position: dict) -> float:
        """留倉加碼的單檔上限用哪個權益：持有它的帳本中最前面那一本（R1 優先）當日開始時的權益。

        帳本賠錢後上限跟著縮小，五檔都加到上限也不會超過那本帳實際有的錢。
        """
        for risk in rules.RISK_BOOKS:
            if risk.code in (position.get("books") or []):
                book = self.books.get(str(position.get("stability")) + risk.code)
                if book is not None:
                    return max(0.0, book.equity)
        return rules.CAPITAL

    # ------------------------------------------------------------ 進場
    def _fill_entry(self, sd: SymbolDay, stability: str, track: Track, at: dt.datetime, price: float,
                    events: List[dict]) -> None:
        signal_at, track.pending_signal = track.pending_signal, None
        seq = len(track.trades) + len(track.cancelled) + 1
        key = f"{sd.symbol}|{stability}|{seq}"
        entry = rules.up_tick(price)
        lots = rules.lots_for(entry)
        reason = None
        if price <= sd.touch + 1e-9 or sd.touched_at is not None:
            reason = "limit_touch"                       # 碰跌停，當天不再進場
        elif at.time() > rules.ENTRY_END:
            reason = "no_fill_before_entry_end"          # 12:30 之後不進場，看的是成交時間
        elif lots <= 0:
            reason = "cannot_afford_one_lot"
        if reason:
            row = {"stability": stability, "seq": seq, "signal_at": signal_at.isoformat(), "reason": reason}
            track.cancelled.append(row)
            # 買不起一張的當天不會變得買得起：這個止穩定義當天不再出訊號
            track.armed_after = None if reason == "cannot_afford_one_lot" else at
            events.append(self._event("entry_cancelled", key + "|entry", at, symbol=sd.symbol, price=price, **row))
            return
        shares = lots * rules.LOT
        low = min(sd.low, price)
        trade = Trade(id=f"{self.date}|{key}", date=self.date, symbol=sd.symbol, stability=stability, seq=seq,
                      signal_at=signal_at.isoformat(), entry_at=at.isoformat(), entry_price=entry, shares=shares,
                      cost=round(rules.buy_cost(entry, shares), 2), low_at_entry=low,
                      stop_price=rules.down_tick(low))
        track.trade = trade
        track.trades.append(trade)
        for book in self.books.values():
            if book.stability != stability:
                continue
            why = None
            if book.halted_at is not None:
                why = "daily_loss_limit"
            elif len(track.trades) > book.risk.entries_per_symbol:
                why = "entries_per_symbol"               # 數當天第幾筆，不數這本帳收過幾筆：錯過不遞補
            elif self._holds_carry(book, sd.symbol):
                why = "carried_symbol"
            elif self._slots_used(book) >= book.risk.max_positions:
                why = "max_positions"
            if why:
                trade.rejected[book.risk.code] = why
                book.rejected[why] = book.rejected.get(why, 0) + 1
            else:
                trade.books.append(book.risk.code)
                book.open[trade.id] = trade
                book.accepted += 1
        events.append(self._event("entry", key + "|entry", at, symbol=sd.symbol, stability=stability, seq=seq,
                                  signal_at=trade.signal_at, tick_price=price, price=entry, shares=shares,
                                  stop_price=trade.stop_price, low_at_entry=low, books=list(trade.books),
                                  rejected=dict(trade.rejected)))

    # ------------------------------------------------------------ 出場
    def _close(self, sd: SymbolDay, track: Track, trade: Trade, at: dt.datetime, sell: float, basis: str,
               events: List[dict]) -> None:
        net = rules.sell_proceeds(sell, trade.shares, rules.DAY_TAX) - trade.cost
        trade.status, trade.exit_at, trade.exit_price, trade.exit_basis = "closed", at.isoformat(), sell, basis
        trade.net, trade.net_pct = round(net, 2), round(net / trade.cost * 100, 4)
        track.trade, track.armed_after = None, at
        events.append(self._event("exit", f"{sd.symbol}|{trade.stability}|{trade.seq}|exit", at, symbol=sd.symbol,
                                  stability=trade.stability, seq=trade.seq, reason=trade.exit_reason, price=sell,
                                  basis=basis, signal_at=trade.exit_signal_at, sell_blocked=trade.sell_blocked,
                                  net=trade.net, net_pct=trade.net_pct, books=list(trade.books)))
        for code in trade.books:
            book = self.books[trade.stability + code]
            book.open.pop(trade.id, None)
            book.realized += net
            book.closed += 1
            self._check_halt(book, at, events)

    def _exit_step(self, sd: SymbolDay, track: Track, trade: Trade, at: dt.datetime, price: float,
                   events: List[dict]) -> None:
        key = f"{sd.symbol}|{trade.stability}|{trade.seq}"
        if trade.exit_signal_at is None and at.time() >= rules.EXIT_TIME:
            trade.exit_signal_at, trade.exit_reason = self._at(rules.EXIT_TIME).isoformat(), "time"
        if trade.exit_signal_at is not None:
            if price <= sd.limit_down + 1e-9:            # 跌停鎖死：市價賣單排不到，不成交
                trade.sell_blocked += 1
                if trade.sell_blocked == 1:
                    events.append(self._event("sell_blocked", key + "|sell_blocked", at, symbol=sd.symbol,
                                              stability=trade.stability, seq=trade.seq, reason=trade.exit_reason,
                                              price=price, limit_down=sd.limit_down))
                return
            self._close(sd, track, trade, at, max(rules.down_tick(price), sd.limit_down), "next_tick", events)
        elif price <= trade.stop_price + 1e-9:           # 跌破進場前的當日低點
            trade.exit_signal_at, trade.exit_reason = at.isoformat(), "stop"
            events.append(self._event("exit_signal", key + "|exit_signal", at, symbol=sd.symbol,
                                      stability=trade.stability, seq=trade.seq, reason="stop", price=price,
                                      stop_price=trade.stop_price))

    # ------------------------------------------------------------ 觸發與下跌原因
    def _shares_down(self, at: dt.datetime, industry: Optional[str] = None) -> tuple:
        rows = [s for s in self.symbols.values() if s.tradable and s.last is not None
                and (industry is None or s.industry == industry)]
        down = sum(1 for s in rows if s.last / s.prev_close - 1 <= -rules.BREADTH_DROP + 1e-12)
        return len(rows), down

    def _trigger(self, sd: SymbolDay, at: dt.datetime, price: float, events: List[dict]) -> None:
        sd.triggered_at = at
        for s in rules.STABILITY:
            sd.tracks[s] = Track(armed_after=at)
        total, down = self._shares_down(at)
        ind_total, ind_down = self._shares_down(at, sd.industry) if sd.industry else (0, 0)
        row = (self.context.get("symbols") or {}).get(sd.symbol, {})
        alerts = list(row.get("alerts") or [])
        try:
            news = self.news_lookup(sd.symbol, at) or dict(NEWS_UNAVAILABLE)
        except Exception as exc:  # noqa: BLE001 - 查消息失敗不能影響記帳
            news = {"status": "error", "items": [], "error": type(exc).__name__}
        market_share = down / total if total else None
        industry_share = ind_down / ind_total if ind_total else None
        if market_share is not None and market_share >= rules.REASON_MARKET_SHARE:
            category = "market"
        elif ind_total >= rules.REASON_INDUSTRY_MIN and industry_share >= rules.REASON_INDUSTRY_SHARE:
            category = "industry"
        elif alerts or news.get("items"):
            category = "stock_news"
        elif news.get("status") == "available":
            category = "stock_unknown"
        else:
            category = "stock_news_unavailable"          # 沒有注意／處置，重大訊息查不到：分不出有沒有消息
        reason = {"category": category, "market_share": market_share, "market_down": down, "market_symbols": total,
                  "industry": sd.industry, "industry_share": industry_share, "industry_down": ind_down,
                  "industry_symbols": ind_total, "alerts": alerts, "news_status": news.get("status"),
                  "news_sources": news.get("sources"),
                  "news_items": list(news.get("items") or [])[:10]}
        market = self.market
        sd.trigger_record = {
            "id": f"{self.date}|{sd.symbol}|trigger", "date": self.date, "symbol": sd.symbol,
            "triggered_at": at.isoformat(), "gap": sd.ticks == 1, "tick_price": price, "prev_close": sd.prev_close,
            "trigger_price": sd.trigger, "limit_down": sd.limit_down, "industry": sd.industry,
            "conditions": {"open_breadth": None if self.open_breadth is None else self.open_breadth["met"],
                           "prev_index": market.get("prev_index_met"), "run5": row.get("run5_met"),
                           "run5_value": row.get("run5"), "prev_index_value": market.get("prev_index_ret")},
            "support_period": market.get("support_period"), "support_within_20": market.get("support_within_20"),
            "reason": reason, "tick_covered": True}
        events.append(self._event("trigger", f"{sd.symbol}|trigger", at, symbol=sd.symbol, price=price,
                                  trigger_price=sd.trigger, gap=sd.ticks == 1, reason=reason))

    def _freeze_open_breadth(self, at: dt.datetime, events: List[dict]) -> None:
        cut = self._at(rules.ENTRY_START)
        rows = [s for s in self.symbols.values() if s.tradable and s.open is not None and s.open_at < cut]
        down = sum(1 for s in rows if s.open / s.prev_close - 1 <= -rules.BREADTH_DROP + 1e-12)
        share = down / len(rows) if rows else None
        self.open_breadth = {"symbols": len(rows), "down": down, "share": share,
                             "met": None if share is None else share >= rules.OPEN_BREADTH_SHARE}
        for sd in self.symbols.values():
            if sd.trigger_record is not None:
                sd.trigger_record["conditions"]["open_breadth"] = self.open_breadth["met"]
        events.append(self._event("open_breadth", "open_breadth", cut, **self.open_breadth))

    # ------------------------------------------------------------ 主入口
    def on_tick(self, symbol: str, at: dt.datetime, price: float, volume: float = 0.0,
                reference: Optional[float] = None) -> List[dict]:
        """收進一筆盤中整股成交（試撮與零股請在外面濾掉）。at 是交易所時間（不帶時區的台灣時間）。"""
        events: List[dict] = []
        if at.date() != self._day:
            self.ignored["other_date"] += 1
            return events
        if at.time() < rules.SESSION_START or price <= 0:
            self.ignored["before_open"] += 1
            return events
        self.clock = at if self.clock is None else max(self.clock, at)
        if self.open_breadth is None and at.time() >= rules.ENTRY_START:
            self._freeze_open_breadth(at, events)
        limit_down = None
        sd = self.symbols.get(symbol)
        if sd is not None:
            limit_down = sd.limit_down
            if reference and sd.ticks == 0 and abs(reference - sd.prev_close) > 1e-6:
                # 交易所的參考價和前一日收盤不同（除權息、減資）：照 #127 不做這一天；跌停價改用參考價
                if sd.tradable:
                    sd.tradable, sd.exclude_reason = False, "reference_mismatch"
                    events.append(self._event("excluded", f"{symbol}|excluded", at, symbol=symbol,
                                              reason="reference_mismatch", reference=reference,
                                              prev_close=sd.prev_close))
                sd.limit_down = limit_down = rules.limit_down_price(reference)
        elif reference:
            limit_down = rules.limit_down_price(reference)
        for position in self.carried:
            if position["symbol"] == symbol and position.get("carried_on") != self.date and smile.is_open(position):
                position["last_price"] = price
                before = position["A"]["status"]
                events.extend(smile.on_tick(position, at, price, limit_down, equity=self._carry_equity(position)))
                if before == "open" and position["A"]["status"] == "closed":
                    for code in position["books"]:
                        self.books[position["stability"] + code].smile_realized += position["A"]["net"]
        if sd is None:
            self.ignored["unknown_symbol"] += 1
            return events
        first = sd.ticks == 0
        sd.ticks += 1
        if first:
            sd.open, sd.open_at, sd.low, sd.low_at = price, at, price, at
        elif sd.tradable and sd.triggered_at is not None:
            # A. 上一筆到這一筆之間，靠時間成立的止穩訊號
            for s, track in sd.tracks.items():
                if self._can_signal(sd, track):
                    when = self._clock_signal(sd, s, track.armed_after)
                    if when is not None and when <= at and when.time() <= rules.ENTRY_END:
                        self._signal(sd, s, track, when, events)
        if sd.tradable and sd.triggered_at is not None:
            # B. 訊號成立後的下一筆成交：進場；已有部位的：出場判斷
            for s, track in sd.tracks.items():
                if track.pending_signal is not None and track.trade is None:
                    self._fill_entry(sd, s, track, at, price, events)
                elif track.trade is not None:
                    self._exit_step(sd, track, track.trade, at, price, events)
        # C. 更新當日狀態
        sd.last, sd.last_at = price, at
        if price < sd.low:
            sd.low, sd.low_at = price, at
        if sd.touched_at is None and price <= sd.touch + 1e-9:
            sd.touched_at = at
        if sd.tradable and sd.triggered_at is None and price <= sd.trigger + 1e-9:
            self._trigger(sd, at, price, events)
        elif sd.tradable and sd.triggered_at is not None and at.time() <= rules.ENTRY_END:
            # D. 這一筆成交讓回升條件成立：下一筆進場
            for s, track in sd.tracks.items():
                if self._can_signal(sd, track) and self._price_signal(sd, s, at, track.armed_after):
                    self._signal(sd, s, track, at, events)
        for book in self.books.values():
            if any(t.symbol == symbol for t in book.open.values()):
                self._check_halt(book, at, events)
        return events

    def finish(self) -> List[dict]:
        """收盤後呼叫一次：沒有下一筆成交可以用的訊號取消、還沒賣掉的部位結算或留倉。"""
        events: List[dict] = []
        if self.finished:
            return events
        self.finished = True
        end = self._at(dt.time(13, 30))
        if self.open_breadth is None:
            self._freeze_open_breadth(end, events)
        for sd in self.symbols.values():
            for s, track in sd.tracks.items():
                if track.pending_signal is not None and track.trade is None:
                    seq = len(track.trades) + len(track.cancelled) + 1
                    row = {"stability": s, "seq": seq, "signal_at": track.pending_signal.isoformat(),
                           "reason": "no_later_tick"}
                    track.cancelled.append(row)
                    track.pending_signal = None
                    events.append(self._event("entry_cancelled", f"{sd.symbol}|{s}|{seq}|entry", end,
                                              symbol=sd.symbol, **row))
                trade = track.trade
                if trade is None:
                    continue
                if trade.exit_signal_at is None:
                    trade.exit_signal_at, trade.exit_reason = self._at(rules.EXIT_TIME).isoformat(), "time"
                if sd.last <= sd.limit_down + 1e-9:
                    self._carry(sd, track, trade, end, events)
                else:
                    self._close(sd, track, trade, end,
                                max(rules.down_tick(sd.last), sd.limit_down), "last_price", events)
        return events

    def _carry(self, sd: SymbolDay, track: Track, trade: Trade, at: dt.datetime, events: List[dict]) -> None:
        """賣不掉（跌停鎖死到收盤）：留倉轉微笑。當沖帳以收盤價記未實現，之後的損益在留倉帳。"""
        if self._ladder is None:
            self._ladder = (self.context.get("ladder") or smile.ladder_settings())
        row = (self.context.get("symbols") or {}).get(sd.symbol, {})
        flags = {"W1": self.market.get("support_period"), "W2": self.market.get("w2_met"),
                 "W3": row.get("dividend_ok")}
        trade.status, trade.carried = "carried", True
        trade.exit_at, trade.exit_price, trade.exit_basis = at.isoformat(), None, "unsold_limit_down"
        mark = rules.sell_proceeds(sd.last, trade.shares, rules.FULL_TAX) - trade.cost
        trade.mark_net, trade.mark_net_pct = round(mark, 2), round(mark / trade.cost * 100, 4)
        position = smile.new_position(asdict(trade), self.date, flags, self._ladder)
        position["last_session"], position["last_price"] = self.date, sd.last
        self.new_carries.append(position)
        track.trade, track.armed_after = None, at
        events.append(self._event("carry", f"{sd.symbol}|{trade.stability}|{trade.seq}|carry", at,
                                  symbol=sd.symbol, stability=trade.stability, seq=trade.seq,
                                  reason=trade.exit_reason, last_price=sd.last, limit_down=sd.limit_down, mark_net=trade.mark_net,
                                  sell_blocked=trade.sell_blocked, books=list(trade.books), switch=flags))
        for code in trade.books:
            book = self.books[trade.stability + code]
            book.open.pop(trade.id, None)

    # ------------------------------------------------------------ 輸出
    def carry_out(self) -> List[dict]:
        return [p for p in self.carried + self.new_carries if smile.is_open(p)]

    def book_realized_out(self) -> Dict[str, float]:
        return {key: round(float(self.book_realized_in.get(key, 0.0)) + book.realized + book.smile_realized, 2)
                for key, book in self.books.items()}

    def _carry_unrealized(self, book: Book) -> float:
        """這本帳留倉部位（A 帳）以最後成交價計的未實現淨損益。"""
        total = 0.0
        for p in self.carried + self.new_carries:
            if p["stability"] == book.stability and book.risk.code in p["books"] and smile.occupies_slot(p):
                total += smile.mark(p, None)["A"].get("unrealized", 0.0)
        return total

    def records(self) -> dict:
        """當天的完整紀錄（規則文件三的欄位）。finish() 之後才完整。"""
        triggers = []
        for sd in self.symbols.values():
            if sd.trigger_record is None:
                continue
            record = dict(sd.trigger_record)
            record.update(day_low=sd.low, day_low_at=sd.low_at.isoformat(), last=sd.last,
                          touched_limit_at=sd.touched_at.isoformat() if sd.touched_at else None, stability={})
            for s, track in sd.tracks.items():
                record["stability"][s] = {"established_at": track.established_at,
                                          "trades": [asdict(t) for t in track.trades],
                                          "cancelled": list(track.cancelled)}
            triggers.append(record)
        triggers.sort(key=lambda r: (r["triggered_at"], r["symbol"]))
        books = {}
        for key, book in self.books.items():
            unrealized = self._carry_unrealized(book)
            books[key] = {"stability": book.stability, "risk": book.risk.code, "main": book.risk.code == rules.MAIN_RISK,
                          "equity_start": round(book.equity, 2), "accepted": book.accepted, "closed": book.closed,
                          "rejected": dict(book.rejected), "realized": round(book.realized, 2),
                          "smile_realized": round(book.smile_realized, 2), "worst_day_pnl": round(book.worst, 2),
                          "carry_unrealized": round(unrealized, 2),
                          # 評估回撤用：期初權益只含已實現，留倉的虧損要加回來
                          "equity_marked": round(book.equity + book.realized + book.smile_realized + unrealized, 2),
                          "halted_at": book.halted_at, "open": sorted(book.open),
                          "carried_slots": self._slots_used(book) - len(book.open)}
        prices = {s: sd.last for s, sd in self.symbols.items()}
        carries = [smile.mark(p, prices.get(p["symbol"])) for p in self.carried + self.new_carries]
        return {"date": self.date, "rules_version": rules.RULES_VERSION, "finished": self.finished,
                "open_breadth": self.open_breadth, "market": self.market, "triggers": triggers, "books": books,
                "carries": carries, "ignored": dict(self.ignored),
                "symbols_with_ticks": sum(1 for s in self.symbols.values() if s.ticks),
                "tradable_with_ticks": sum(1 for s in self.symbols.values() if s.ticks and s.tradable)}
