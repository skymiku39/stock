"""smile_curve_backtest -- 以日 K 回測微笑曲線策略。"""

from __future__ import annotations

import dataclasses
from dataclasses import asdict, dataclass, field
import math
from pathlib import Path
from typing import List, Optional, Sequence

from bot.config import Settings
from bot.smile_curve import (SmileAccount, SmileCurveEngine, SmileRoundTrip, SmileLot,
                             smile_fund_cap)
from bot.models import qty_multiplier
from bot.trade_cost import buy_cash_required, sell_cash_received, net_pnl_twd, max_affordable_qty
from bot.stock_db import StockDB, default_db_path
from bot.smile_execution import SmileExecution
from bot.round_metrics import Round, group_rounds, summarize_rounds, account_metrics


def ex_rights_adjustment(event: dict) -> Optional[tuple]:
    """除權息事件 → (每股配發, 標準價係數)；資料不足以計算時回傳 None。

    每股配發 = 前收盤價 − 除權息參考價，也就是日 K 在除權息日的理論跳空。
    配股（權）的部分無法從 TWSE 資料拆出股數，一律視為以參考價折現的現金。
    """
    prev, ref = event.get("prev_close"), event.get("reference_price")
    try:
        prev, ref = float(prev), float(ref)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(prev) and math.isfinite(ref)) or ref <= 0 or prev <= ref:
        return None
    return prev - ref, ref / prev


def load_ex_rights(db: StockDB, symbols: Sequence[str], *, start: str = "", end: str = "") -> dict:
    """讀取各代號的除權息事件（依日期排序）；資料表不存在時回傳空表。"""
    import sqlite3
    from bot.ex_rights import load_events
    out: dict = {}
    for sym in sorted(set(symbols)):
        try:
            rows = load_events(db, sym, start=start, end=end)
        except sqlite3.OperationalError as exc:
            # 只有「資料表不存在」才當成沒有事件；資料庫鎖住、損毀等錯誤要讓它失敗，
            # 否則回測會在沒有除權息調整的情況下照跑，數字錯了也看不出來。
            if "no such table" not in str(exc).lower():
                raise
            return {}
        if rows:
            out[sym] = rows
    return out


@dataclass
class SmileSymbolResult:
    symbol: str
    round_trips: List[SmileRoundTrip] = field(default_factory=list)
    bar_count: int = 0
    cycle_count: int = 0
    open_lots: int = 0
    skip_reason: str = ""
    unrealized_pnl_twd: float = 0.0
    open_cost_twd: float = 0.0
    last_price_date: str = ""
    pending_orders: int = 0
    stopped_date: Optional[str] = None  # 單檔停損出清並停用的日期；未觸發為 None

    @property
    def net_pnl_twd(self) -> float:
        return self.total_pnl_twd + self.unrealized_pnl_twd

    @property
    def trade_count(self) -> int:
        return len(self.round_trips)

    @property
    def total_pnl_twd(self) -> float:
        return sum(r.pnl_twd for r in self.round_trips)

    @property
    def win_count(self) -> int:
        return sum(1 for r in self.round_trips if r.pnl_twd > 0)

    @property
    def win_rate(self) -> float:
        if not self.round_trips:
            return 0.0
        return 100.0 * self.win_count / len(self.round_trips)


@dataclass
class SmileBacktestSummary:
    results: List[SmileSymbolResult]
    settings_note: str = ""
    start: str = ""
    end: str = ""
    initial_cash: float = 0.0
    cash: float = 0.0
    equity_curve: list[dict] = field(default_factory=list)
    orders: list[dict] = field(default_factory=list)
    max_drawdown_twd: float = 0.0
    max_drawdown_pct: float = 0.0
    execution: dict = field(default_factory=dict)
    halted_date: Optional[str] = None  # 浮虧護欄觸發日；未觸發為 None
    buy_cost_total_twd: float = 0.0  # 全部成交買進的現金支出（含費用）
    rounds: List[Round] = field(default_factory=list)  # 已平倉回合；未平倉不計
    # 除權息調整紀錄：applied＝已調整並入帳；skipped＝資料不足，當日暫停該檔訊號
    distributions: list[dict] = field(default_factory=list)
    distribution_total_twd: float = 0.0  # 入帳現金合計（已含在損益內）
    # 有套用調整、但區間內查不到任何除權息事件的代號：可能真的沒配發，也可能是資料沒收錄
    ex_rights_no_events: list[str] = field(default_factory=list)
    # 資料中途停止的代號（下市、合併等）：有持倉者以最後收盤價強制平倉；見 run_histories
    data_ended: list[dict] = field(default_factory=list)

    @property
    def unrealized_pnl_twd(self) -> float:
        return sum(r.unrealized_pnl_twd for r in self.results)

    @property
    def net_pnl_twd(self) -> float:
        return self.total_pnl_twd + self.unrealized_pnl_twd

    @property
    def return_pct(self) -> float:
        return 100 * self.net_pnl_twd / self.initial_cash if self.initial_cash else 0.0

    def to_dict(self) -> dict:
        payload = asdict(self)
        payload.update(realized_pnl_twd=self.total_pnl_twd,
                       total_pnl_twd=self.total_pnl_twd,  # legacy alias: realized only
                       unrealized_pnl_twd=self.unrealized_pnl_twd,
                       net_pnl_twd=self.net_pnl_twd, return_pct=self.return_pct,
                       final_equity=self.initial_cash + self.net_pnl_twd,
                       win_rate=self.win_rate, trade_count=len(self.all_round_trips),
                       execution_mode="close_signal_next_open")
        payload["rounds"] = [r.to_dict() for r in self.rounds]
        payload["round_metrics"] = summarize_rounds(self.rounds)
        payload["account_metrics"] = account_metrics(self.equity_curve, self.initial_cash,
                                                     self.buy_cost_total_twd)
        payload["open_positions"] = dict(
            count=sum(1 for r in self.results if r.open_lots > 0),
            unrealized_pnl_twd=self.unrealized_pnl_twd)
        round_counts: dict = {}
        for rd in self.rounds:
            round_counts[rd.symbol] = round_counts.get(rd.symbol, 0) + 1
        payload["symbols"] = [dict(symbol=r.symbol, trade_count=r.trade_count,
                                   round_count=round_counts.get(r.symbol, 0),
                                   total_pnl_twd=r.total_pnl_twd, net_pnl_twd=r.net_pnl_twd,
                                   unrealized_pnl_twd=r.unrealized_pnl_twd, win_rate=r.win_rate,
                                   open_lots=r.open_lots, cycle_count=r.cycle_count,
                                   skip_reason=r.skip_reason, stopped_date=r.stopped_date)
                              for r in self.results]
        return payload

    @property
    def all_round_trips(self) -> List[SmileRoundTrip]:
        out: List[SmileRoundTrip] = []
        for r in self.results:
            out.extend(r.round_trips)
        return out

    @property
    def total_pnl_twd(self) -> float:
        return sum(r.total_pnl_twd for r in self.results)

    @property
    def win_rate(self) -> float:
        trips = self.all_round_trips
        if not trips:
            return 0.0
        return 100.0 * sum(1 for t in trips if t.pnl_twd > 0) / len(trips)


class SmileCurveBacktester:
    """日 K 微笑曲線回測。"""

    def __init__(self, settings: Optional[Settings] = None, *, execution: Optional[SmileExecution] = None,
                 apply_ex_rights: bool = True, data_end_sessions: int = 20):
        self.settings = settings or Settings()
        self.execution = execution or SmileExecution()
        self.apply_ex_rights = apply_ex_rights
        # 某檔最後一根日 K 之後，其他標的還有超過這麼多個交易日，就視為資料中斷；0 停用
        self.data_end_sessions = int(data_end_sessions)

    def run_symbol(
        self,
        db: StockDB,
        symbol: str,
        *,
        start: Optional[str] = None,
        end: Optional[str] = None,
    ) -> SmileSymbolResult:
        return self.run_many([symbol], db=db, start=start, end=end).results[0]

    def run_many(
        self,
        symbols: Sequence[str],
        *,
        root: Optional[Path] = None,
        start: Optional[str] = None,
        end: Optional[str] = None,
        db: Optional[StockDB] = None,
    ) -> SmileBacktestSummary:
        owns_db = db is None
        database = db or StockDB.open(path=default_db_path(root or Path.cwd()))
        try:
            histories, events = self.load(symbols, database, start=start, end=end)
            return self.run_histories(histories, start=start or "", end=end or "", ex_rights=events)
        finally:
            if owns_db:
                database.close()

    def load(self, symbols: Sequence[str], db: StockDB, *, start: Optional[str] = None,
             end: Optional[str] = None) -> tuple:
        """讀取日 K 與除權息事件，回傳 (histories, ex_rights)；可重複餵給 run_histories。"""
        histories = {sym: db.get_price_history(sym, start=start, end=end, ascending=True)
                     for sym in sorted(set(symbols))}
        events = (load_ex_rights(db, list(histories), start=start or "", end=end or "")
                  if self.apply_ex_rights else None)
        return histories, events

    def run_histories(self, histories: dict, *, start: str = "", end: str = "",
                      ex_rights: Optional[dict] = None, random_entry=None) -> SmileBacktestSummary:
        """One cash account. Signals at close, fills at the next observed session's open.

        Buy orders use only cash available BEFORE that morning's sales, avoiding an
        assumed same-auction sell/buy order. Ties are resolved by symbol then tier.
        Missing sessions retain orders; an invalid observed open cancels that order.
        Valuation is net liquidation value (including estimated exit fees/tax).

        ex_rights: {symbol: [ex_rights_events rows]}. On the first bar on/after ex_date, before
        that morning's orders: holdings receive (prev_close - reference_price) per share as cash,
        their cost basis drops by the same amount, and the reference price is scaled by
        reference_price / prev_close. Cash credited that morning does not fund that morning's buys.
        Events that cannot be computed pause that symbol's signals for the day.

        Data end (#34): a symbol whose last bar is followed by more than data_end_sessions
        sessions of other symbols is treated as ended (delisted, merged). On the first session
        after its last bar any open position is sold at the last close (with slippage, fees and
        tax), exit reason "data_end", and the symbol is disabled. This uses the fact that the
        data stops, which the strategy could not know; it is a data treatment, not a signal.

        random_entry: 隨機進場基準（bot.random_entry.RandomEntry）。給定時買進訊號不看跌幅，
        改由各階各自的機率決定；出場、部位大小、資金與成交假設都不變。
        """
        cap = float(self.settings.effective_fund_cap())
        if not self.execution.is_ideal:
            unsupported = [s for s in histories if s != "0050" and
                           (not s.isdigit() or len(s) != 4 or s.startswith("0"))]
            # Synthetic symbols remain useful for deterministic offline tests.
            unsupported = [s for s in unsupported if s[:1].isdigit()]
            if unsupported:
                raise ValueError(f"execution model supports ordinary TW equities only, not {unsupported}")
        if not math.isfinite(cap) or cap <= 0:
            raise ValueError("fund cap must be finite and positive")
        engines = {s: SmileCurveEngine(s, self.settings) for s in sorted(histories)}
        # 依權益調整部位：所有標的共用一個帳戶，權益＝起始資金＋累計已實現損益。
        account = SmileAccount()
        for engine in engines.values():
            engine.account = account
        initial_fund = float(getattr(self.settings, "smile_initial_fund", 0) or 0)
        base = initial_fund if initial_fund > 0 else cap  # 帳戶起始現金
        unit_name = "share" if self.settings.use_odd_lot else "lot"
        results = {s: SmileSymbolResult(s, bar_count=len(histories[s])) for s in engines}
        calendar: dict = {}
        for sym, bars in histories.items():
            for bar in bars:
                date = bar.date[:10]
                if sym in calendar.setdefault(date, {}):
                    raise ValueError(f"duplicate daily bar: {sym} {date}")
                calendar[date][sym] = bar
        out = SmileBacktestSummary(list(results.values()), start=start, end=end,
                                  initial_cash=base, cash=base, execution=self.execution.to_dict(),
                                  settings_note=(f"fund_cap={cap:.0f}; "
                                                 f"initial_fund={self.settings.smile_initial_fund}; "
                                                 f"unit_equity_pct={self.settings.smile_unit_equity_pct}; tiers={self.settings.smile_buy_tiers}; "
                                                 f"base_lot={self.settings.smile_base_lot}; "
                                                 f"max_lot_per_symbol={self.settings.max_lot_per_symbol}; "
                                                 f"odd_lot={self.settings.use_odd_lot}; "
                                                 f"reference={self.settings.smile_reference_prices}; "
                                                 f"trailing_reference={self.settings.smile_trailing_reference}; "
                                                 f"symbol_stop_loss_pct={self.settings.smile_symbol_stop_loss_pct}; "
                                                 f"max_symbol_fund_pct={self.settings.smile_max_symbol_fund_pct}; "
                                                 f"take_profit_pct={self.settings.smile_take_profit_pct}; "
                                                 f"max_hold_days={self.settings.smile_max_hold_days}; "
                                                 f"reentry_cooldown_days={self.settings.smile_reentry_cooldown_days}; "
                                                 f"bottom_dca={self.settings.smile_bottom_dca_enabled}; "
                                                 f"tax={self.settings.smile_regular_tax_rate}; "
                                                 f"fee_discount={self.settings.broker_fee_discount}; "
                                                 f"min_fee={self.settings.broker_min_fee}; "
                                                 "收盤訊號→次日開盤；多檔共用現金；同日賣款不供開盤買單；"
                                                 "代號排序分配；權益含出清滑價與費稅；成交假設見 execution；"
                                                 f"資料中斷：最後一根日 K 後超過 {self.data_end_sessions} 個交易日無資料者，"
                                                 "以最後收盤價強制平倉並停用；"
                                                 + ("除權息：配發於除權息日入帳、成本與標準價同步調整，配股視為以參考價折現"
                                                    if ex_rights is not None else "除權息：未調整")))
        if ex_rights is not None:
            out.ex_rights_no_events = [s for s in engines if histories[s] and not ex_rights.get(s)]
        event_queue = {s: sorted(ex_rights.get(s, []), key=lambda ev: str(ev["ex_date"]))
                       for s in engines} if ex_rights else {}
        sessions = sorted(calendar)
        ended: dict[str, str] = {}  # 代號 → 最後一根日 K 的日期
        if self.data_end_sessions > 0:
            for sym, bars in histories.items():
                if bars:
                    last = max(b.date[:10] for b in bars)
                    after = len(sessions) - sessions.index(last) - 1
                    if after > self.data_end_sessions:
                        ended[sym] = last
                        out.data_ended.append(dict(symbol=sym, last_date=last, sessions_after=after,
                                                   forced_exit_date=None, exit_price=None,
                                                   lot_count=0, pnl_twd=0.0))
        pending: dict[str, list[dict]] = {s: [] for s in engines}
        marks: dict[str, float] = {}
        previous_volumes: dict[str, float] = {}
        # 進行中的強制出場（停損、到期）：代號 → stop 旗標、出場起始日、起始已實現損益。
        exiting: dict[str, dict] = {}
        peak = base

        def valid(value):
            return value is not None and math.isfinite(float(value)) and float(value) > 0

        def cost(lot):
            return buy_cash_required(lot.entry_price, lot.quantity, lot.unit, settings=self.settings)

        def exposure():
            return sum(cost(lot) for e in engines.values() for lot in e.open_lots)

        def expiry_orders(e, date):
            return [dict(side="sell", signal_date=date, lot=l, quantity=l.quantity, expiry=True)
                    for l in e.open_lots]

        for date, today in sorted(calendar.items()):
            opening_budget = min(out.cash, max(0.0, smile_fund_cap(self.settings, account) - exposure()))
            for record in out.data_ended:
                sym = record["symbol"]
                e = engines[sym]
                if date <= record["last_date"] or e.state.disabled and not e.open_lots:
                    continue
                pending[sym] = []
                exiting.pop(sym, None)
                if e.open_lots:
                    px = self.execution.slipped(marks[sym], "sell", sym)
                    before = e.realized_pnl_twd
                    for lot in e.open_lots:
                        e._record_sell(lot, px, date, "data_end")
                        out.cash += sell_cash_received(px, lot.quantity, lot.unit,
                                                      settings=self.settings, sell_tax_rate=e.sell_tax)
                    record.update(forced_exit_date=date, exit_price=px, lot_count=len(e.open_lots),
                                  pnl_twd=e.realized_pnl_twd - before)
                    e.state.lots = []
                e.state.disabled = True
            paused: set = set()
            for sym in sorted(today):
                e, bar = engines[sym], today[sym]
                queue = event_queue.get(sym)
                while queue and str(queue[0]["ex_date"])[:10] <= date:
                    ev = queue.pop(0)
                    if e.state.reference <= 0 and not e.open_lots:
                        continue  # 尚未開始追蹤這檔，沒有東西要調整
                    record = dict(symbol=sym, ex_date=str(ev["ex_date"])[:10], applied_date=date,
                                  kind=ev.get("kind", ""), prev_close=ev.get("prev_close"),
                                  reference_price=ev.get("reference_price"))
                    adjustment = ex_rights_adjustment(ev)
                    if adjustment is None:
                        record.update(status="skipped", reason="missing_or_invalid_reference")
                        paused.add(sym)
                        out.distributions.append(record)
                        continue
                    per_share, factor = adjustment
                    shares = sum(l.quantity * qty_multiplier(l.unit) for l in e.open_lots)
                    reference_before = e.state.reference
                    amount = e.apply_distribution(per_share, factor)
                    out.cash += amount
                    out.distribution_total_twd += amount
                    marks[sym] = float(ev["reference_price"])  # 漲跌停與估值以參考價為基準
                    record.update(status="applied", per_share=per_share, factor=factor, shares=shares,
                                  amount_twd=amount, reference_before=reference_before,
                                  reference_after=e.state.reference)
                    out.distributions.append(record)
                available_shares = self.execution.capacity(previous_volumes.get(sym))
                orders, pending[sym] = pending[sym], []
                sell_group_reason = "unset"
                realized_before = e.realized_pnl_twd
                for order in orders:
                    log = {k: v for k, v in order.items() if k != "lot"}
                    log.update(symbol=sym, execution_date=date, status="cancelled", filled_quantity=0)
                    log['unit'] = order['lot'].unit if order['side'] == 'sell' else ('share' if self.settings.use_odd_lot else 'lot')
                    out.orders.append(log)
                    if not valid(bar.open):
                        log["reason"] = "invalid_open"
                        continue
                    prior_volume = previous_volumes.get(sym)
                    log.update(open_price=float(bar.open), previous_close=marks.get(sym),
                               previous_volume_lots=prior_volume if prior_volume is not None and math.isfinite(prior_volume) else None,
                               available_shares=None if math.isinf(available_shares) else available_shares)
                    px, blocked = self.execution.quote(float(bar.open), order["side"], marks.get(sym), sym)
                    if blocked:
                        log["reason"] = blocked
                        continue
                    log["execution_price"] = px
                    if order["side"] == "sell":
                        # 停利（收盤訊號）整組成交或整組取消（11-10 規則）；停損與到期是強制出場，
                        # 受同樣的成交量上限，賣不完的部分隔天開盤續賣，直到出清。
                        forced = bool(order.get("stop") or order.get("expiry"))
                        if sell_group_reason == "unset":
                            group = [o["lot"] for o in orders if o["side"] == "sell"]
                            group_shares = sum(l.quantity * qty_multiplier(l.unit) for l in group)
                            if forced:
                                sell_group_reason = None
                            elif group_shares > available_shares:
                                sell_group_reason = "volume_limit_whole_position_sell"
                            elif not e._position_profitable(px, group):
                                sell_group_reason = "unprofitable_open"
                            else:
                                sell_group_reason = None
                        if sell_group_reason:
                            log["reason"] = sell_group_reason
                            continue
                        lot = order["lot"]
                        mult = qty_multiplier(lot.unit)
                        qty = lot.quantity
                        if not math.isinf(available_shares):
                            qty = min(qty, int(available_shares // mult))
                        if qty <= 0:
                            log["reason"] = "volume_limit_partial_exit"
                            continue
                        sold = lot if qty == lot.quantity else dataclasses.replace(lot, quantity=qty)
                        e._record_sell(sold, px, date, "stop_loss_next_open" if order.get("stop")
                                       else "expiry_next_open" if order.get("expiry")
                                       else "close_signal_next_open")
                        if forced:
                            exit_state = exiting.setdefault(
                                sym, dict(stop=bool(order.get("stop")), start=date,
                                          realized_start=realized_before))
                            e.round_trips[-1].round_id = exit_state["start"]
                        if sold is lot:
                            e.state.lots.remove(lot)
                        else:
                            lot.quantity -= qty
                        out.cash += sell_cash_received(px, qty, lot.unit,
                                                      settings=self.settings, sell_tax_rate=e.sell_tax)
                        log.update(status="filled", filled_quantity=qty)
                        available_shares -= qty * mult
                        if not e.open_lots:
                            exit_state = exiting.pop(sym, None)
                            if order.get("stop"):
                                e.state.disabled = True
                                results[sym].stopped_date = date
                            elif order.get("expiry"):
                                e.finish_expiry(px, date, e.realized_pnl_twd - exit_state["realized_start"])
                            else:
                                e._reset_cycle(px, date)
                    else:
                        unit = "share" if self.settings.use_odd_lot else "lot"
                        want = order["quantity"]
                        if not math.isinf(available_shares):
                            want = min(want, int(available_shares // qty_multiplier(unit)))
                        if want <= 0:
                            log["reason"] = "volume_limit"
                            continue
                        # Apply the same share-equivalent cap in both quantity modes.
                        limit = self.settings.max_lot_per_symbol * 1000
                        held = sum(l.quantity * qty_multiplier(l.unit) for l in e.open_lots)
                        if limit > 0:
                            want = min(want, max(0, int((limit - held) / qty_multiplier(unit))))
                        room = e.symbol_fund_room()
                        qty = max_affordable_qty(px, opening_budget if room is None
                                                 else min(opening_budget, room), unit,
                                                 max_qty=want, settings=self.settings)
                        if qty <= 0:
                            log["reason"] = "cash_or_position_limit"
                            continue
                        paid = buy_cash_required(px, qty, unit, settings=self.settings)
                        e.state.lots.append(SmileLot(px, qty, unit, date, order["label"]))
                        e._cash_used += paid
                        out.cash -= paid
                        out.buy_cost_total_twd += paid
                        opening_budget -= paid
                        available_shares -= qty * qty_multiplier(unit)
                        if order["tier"] is not None:
                            e.state.tiers_done.add(order["tier"])
                        else:
                            e.state.bottom_dca_done_dates.add(date)
                        log.update(status="filled", filled_quantity=qty)

            # Only now is today's close available to the strategy.
            for sym in sorted(today):
                if valid(today[sym].close):
                    marks[sym] = float(today[sym].close)
            loss_pct = float(getattr(self.settings, "smile_max_unrealized_loss_pct", 0.0))
            if loss_pct > 0 and out.halted_date is None:
                guard_pnl = sum(net_pnl_twd(l.entry_price, marks.get(s, l.entry_price), l.quantity,
                                            l.unit, settings=self.settings, sell_tax_rate=e.sell_tax)
                                for s, e in engines.items() for l in e.open_lots)
                if guard_pnl <= -loss_pct / 100.0 * smile_fund_cap(self.settings, account):
                    out.halted_date = date
                    for s in pending:  # Kill switch: drop queued buys, keep queued sells.
                        pending[s] = [o for o in pending[s] if o["side"] == "sell"]
            for sym in sorted(today):
                e, bar = engines[sym], today[sym]
                previous_volumes[sym] = float(bar.volume) if bar.volume is not None else 0.0
                if not valid(bar.close):
                    continue
                close = float(bar.close)
                marks[sym] = close
                results[sym].last_price_date = date
                if e.state.reference <= 0:
                    e._init_reference(close, date)
                    continue
                may_buy = False
                if sym in exiting and e.open_lots:
                    # 強制出場尚未賣完：不論今天收盤如何，剩餘部位隔天開盤續賣，不買進。
                    flag = "stop" if exiting[sym]["stop"] else "expiry"
                    pending[sym] = [dict(side="sell", signal_date=date, lot=l, quantity=l.quantity,
                                         **{flag: True}) for l in e.open_lots]
                    continue
                if sym in paused:
                    pending[sym] = []
                elif e.state.disabled:
                    pending[sym] = []
                elif e.take_profit_hit(close):
                    pending[sym] = [dict(side="sell", signal_date=date, lot=l, quantity=l.quantity)
                                    for l in e.open_lots]
                elif close >= e.state.reference:
                    if e.hold_expired(date):
                        pending[sym] = expiry_orders(e, date)
                    else:
                        pending[sym] = []
                        e.trail_reference(close)
                        # 隨機進場不看跌幅，所以價格在標準價之上也能進場。
                        may_buy = random_entry is not None
                elif e.stop_loss_breached(close):
                    pending[sym] = [dict(side="sell", signal_date=date, lot=l, quantity=l.quantity,
                                         stop=True) for l in e.open_lots]
                elif e.hold_expired(date):
                    pending[sym] = expiry_orders(e, date)
                else:
                    may_buy = True
                if may_buy and e.in_cooldown(date):
                    may_buy = False
                if may_buy and out.halted_date is None and random_entry is not None:
                    for idx, tier in enumerate(e.tiers):
                        if idx not in e.state.tiers_done and random_entry.fires(idx):
                            pending[sym].append(dict(side="buy", signal_date=date, tier=idx,
                                                    quantity=e.tier_quantity(close, tier.multiplier, unit_name),
                                                    label=f"random_tier{idx}"))
                    if e.open_lots and e.bottom_dca_allowed() and random_entry.fires("bottom"):
                        pending[sym].append(dict(side="buy", signal_date=date, tier=None,
                                                quantity=e.tier_quantity(close, 1, unit_name),
                                                label="random_bottom"))
                elif may_buy and out.halted_date is None:
                    drop = e._drop_pct(close)
                    for idx, tier in enumerate(e.tiers):
                        if idx not in e.state.tiers_done and drop + 1e-9 >= tier.drop_pct:
                            pending[sym].append(dict(side="buy", signal_date=date, tier=idx,
                                                    quantity=e.tier_quantity(close, tier.multiplier, unit_name),
                                                    label=f"dip_{tier.drop_pct:.1f}%"))
                    if drop + 1e-9 >= e.tiers[-1].drop_pct and e.bottom_dca_allowed():
                        pending[sym].append(dict(side="buy", signal_date=date, tier=None,
                                                quantity=e.tier_quantity(close, 1, unit_name),
                                                label="bottom_dca"))
                # 依權益算出的數量不足一個單位（整張模式常見）就不下單。
                pending[sym] = [o for o in pending[sym] if o["side"] != "buy" or o["quantity"] > 0]
            realized = sum(e.realized_pnl_twd for e in engines.values())
            unrealized = sum(net_pnl_twd(l.entry_price, self.execution.slipped(marks[s], "sell", s), l.quantity, l.unit,
                                        settings=self.settings, sell_tax_rate=e.sell_tax)
                             for s, e in engines.items() for l in e.open_lots)
            equity = base + realized + unrealized
            peak = max(peak, equity)
            dd = peak - equity
            dd_pct = 100 * dd / peak
            out.max_drawdown_twd = max(out.max_drawdown_twd, dd)
            out.max_drawdown_pct = max(out.max_drawdown_pct, dd_pct)
            out.equity_curve.append(dict(date=date, cash=out.cash, equity=equity,
                                         realized_pnl_twd=realized, unrealized_pnl_twd=unrealized,
                                         cost_exposure=exposure(), drawdown_pct=dd_pct,
                                         stale_marks=[s for s, e in engines.items() if e.open_lots
                                                      and results[s].last_price_date != date]))
        for sym, e in engines.items():
            r = results[sym]
            r.round_trips = list(e.round_trips)
            r.cycle_count = e.state.cycle_index
            r.open_lots = len(e.open_lots)
            r.open_cost_twd = sum(cost(l) for l in e.open_lots)
            r.unrealized_pnl_twd = sum(net_pnl_twd(l.entry_price, self.execution.slipped(marks[sym], "sell", sym), l.quantity, l.unit,
                                                settings=self.settings, sell_tax_rate=e.sell_tax)
                                       for l in e.open_lots)
            r.pending_orders = len(pending[sym])
            if not histories[sym]:
                r.skip_reason = "no_daily_bars"
            elif sym not in marks:
                r.skip_reason = "no_valid_close"
        out.rounds = group_rounds(out.all_round_trips, cost)
        return out
