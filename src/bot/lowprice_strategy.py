"""lowprice_strategy -- 低價股策略的參數決定、驗證與前瞻追蹤用的資料（#66；只讀資料、只跑回測）。

規則怎麼來的（只用參數決定段，見 docs/reports/factor-research-lowprice.md）：
因子研究在決定段（2020～2023）通過事先標準的有 rev_accel、rev_yoy、high52、rev_yoy_3m。
事先定的取法：每個家族取決定段 |t| 最大的一個 → 營收家族 rev_accel（t +5.42）、價格家族 high52
（t +3.58）。進場沿用 C2 的結構：價格因子在當天名單內的排名百分位 ≥ 0.6，營收因子 > 0
（SwingBacktester 規則三，entry="high52_accel"）。出場、部位、成交假設、資金與通過標準都和
#19／C2 相同；只比較持有期限 × 移動停利 ATR（各 3 個值），選法與 #19 相同（strategy_comparison.choose）。

紀律：因子報告同時列了驗證段的單因子數字，所以驗證段對這組規則只算弱證據；真正的檢驗是前瞻追蹤。

資料：
- 價格：全市場日報快取（data/cache/market_daily），不是資料庫的逐檔日 K。名單每天用當時的收盤與
  成交量重算（lowprice_factor.make_eligible，與 lowprice_universe 相同），只在名單內的日子能進場。
- 斷點（減資等沒有參考價的跳空，以及系統無法還原的除權息事件）：把一檔的歷史在斷點切成兩段，
  前一段以資料中斷處理（斷點當天以前一日收盤強制平倉），後一段重新暖機。為什麼：回測引擎只會
  處理「價格下跳、配發現金」的除權息，減資的股數變化無法表示，硬接會產生假的損益。
- #68 套牢轉長期持有：出場訊號出現時若虧損，且近 5 個完整年度至少 3 年配現金股利（除息日年份，
  ex_rights_events），改長期持有、不賣。另跑一個版本（lowprice_lt）並分開記帳。

    python -m bot.lowprice_strategy --root . --output docs/reports/lowprice-strategy.md --json work/lowprice-strategy/result.json
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Dict, Optional, Sequence

from bot import factor_research as fr
from bot.lowprice_factor import LIMIT_MOVE, adjust, make_eligible, read_cache
from bot.round_metrics import Round
from bot.stock_db import PriceBar
from bot.utils import now_tw

FIXED = dict(entry="high52_accel", rs_min=0.6, yoy_min=0.0, high52_days=250)
AXES = ("max_hold_days", (30, 60, 90)), ("trail_atr", (2.0, 3.0, 4.0))
DATA_START = "2019-01-01"            # 快取起點；決定段第一個訊號需要 251 根暖機
VALID_WARM_START = "2022-11-01"      # 驗證段的暖機起點（2024-01-02 前約 290 個交易日）
FORWARD_WARM_START = "2025-09-01"    # 前瞻追蹤的暖機起點（2026-11-01 前約 290 個交易日）
DIVIDEND_SPAN, DIVIDEND_MIN = 5, 3   # #68：近 5 個完整年度至少 3 年配現金股利
SEP = "~"                            # 斷點後的分段代號：<代號>~<斷點日>


def base_symbol(key: str) -> str:
    return key.split(SEP, 1)[0]


def _split_days(rows: Sequence[tuple], events: Sequence[dict], breaks: Sequence[dict]) -> list:
    """要切段的日子：開盤相對前收跳空超過漲跌幅限制（LIMIT_MOVE）的斷點，或引擎無法還原的除權息事件
    （參考價不低於前收，例如減資）。

    跳空在限制內的斷點（例如小額現金減資、恢復交易）不切：回測照一般漲跌處理，損益會略失真；
    跳空超過限制的一定是公司行動，硬接會產生假的大額損益。
    """
    from bot.smile_curve_backtest import ex_rights_adjustment
    dates = [r[0] for r in rows]
    candidates = {b["date"] for b in breaks}
    for ev in events or []:
        adj = ex_rights_adjustment(ev)
        if adj and 0 < adj[1] <= 1:
            continue
        k = bisect.bisect_left(dates, str(ev["ex_date"])[:10])
        if 0 < k < len(dates):
            candidates.add(dates[k])
    days = []
    for day in sorted(candidates):
        k = dates.index(day)
        if k > 0 and abs(rows[k][1] / rows[k - 1][4] - 1) > LIMIT_MOVE:
            days.append(day)
    return days


def segment(symbol: str, rows: Sequence[tuple], events: Sequence[dict], breaks: Sequence[dict]) -> dict:
    """→ {分段代號: (PriceBar 清單, 該段的除權息事件)}。"""
    cuts = _split_days(rows, events, breaks)
    out: dict = {}
    bounds = [None] + cuts + [None]
    for k in range(len(bounds) - 1):
        lo, hi = bounds[k], bounds[k + 1]
        part = [r for r in rows if (lo is None or r[0] >= lo) and (hi is None or r[0] < hi)]
        if not part:
            continue
        key = symbol if lo is None else f"{symbol}{SEP}{lo}"
        first, last = part[0][0], part[-1][0]
        evs = [ev for ev in events or [] if first < str(ev["ex_date"])[:10] <= last]
        out[key] = ([PriceBar(symbol, d, open=o, high=h, low=lo_, close=c, volume=v)
                     for d, o, h, lo_, c, v in part], evs)
    return out


def dividend_qualifier(years: Dict[str, dict]):
    """#68 的資格：日期所在年之前 DIVIDEND_SPAN 個完整年度，至少 DIVIDEND_MIN 年有配現金股利。"""
    def ok(key: str, date: str) -> bool:
        y = int(date[:4])
        cells = years.get(base_symbol(key), {})
        return sum(1 for yr in range(y - DIVIDEND_SPAN, y) if cells.get(yr, {}).get("paid")) >= DIVIDEND_MIN
    return ok


def member_index_mdd(histories: dict, ex_rights: dict, members: Dict[str, set], *, start: str,
                     end: str) -> Optional[float]:
    """同期名單等權指數的最大回撤（%）：每天取前一個交易日在名單內的股票，平均收盤對收盤報酬
    （除權息日以還原後前收計算，單日超過 ±30% 不計）。"""
    from bot.benchmark_index import max_drawdown_pct
    from bot.smile_curve_backtest import ex_rights_adjustment
    factors = {}
    for key, events in ex_rights.items():
        for ev in events:
            adj = ex_rights_adjustment(ev)
            if adj and 0 < adj[1] <= 1:
                factors[(key, str(ev["ex_date"])[:10])] = adj[1]
    daily: dict = {}
    for key, bars in histories.items():
        sym = base_symbol(key)
        for prev, bar in zip(bars, bars[1:]):
            if sym not in members.get(prev.date, ()):
                continue
            r = bar.close / (prev.close * factors.get((key, bar.date), 1.0)) - 1.0
            if abs(r) < 0.3:
                daily.setdefault(bar.date, []).append(r)
    level, curve = 1.0, []
    for date in sorted(daily):
        level *= 1.0 + sum(daily[date]) / len(daily[date])
        curve.append((date, level))
    return max_drawdown_pct(curve, start=start, end=end)


def load(root: Path, *, start: str = DATA_START, end: str = "") -> dict:
    """讀快取與資料庫 → 回測需要的全部資料（只含期間內曾經在名單內的股票）。"""
    from bot.ex_rights import cash_dividend_years
    from bot.smile_curve_backtest import load_ex_rights
    from bot.swing_backtest import load_revenue, open_readonly_db
    end = end or now_tw().date().isoformat()
    calendar, bars, markers, volumes = read_cache(root, start, end)
    ok = make_eligible(calendar, volumes)
    db = open_readonly_db(root)
    try:
        events = load_ex_rights(db, sorted(bars))
        members: Dict[str, set] = {d: set() for d in calendar}
        adjusted = {}
        for sym, rows in bars.items():
            series, breaks = adjust(sym, rows, events.get(sym, []), markers)
            hit = [d for i, d in enumerate(series.dates) if ok(series, i, d)]
            if hit:
                adjusted[sym] = breaks
                for d in hit:
                    members[d].add(sym)
        symbols = sorted(adjusted)
        revenue = load_revenue(db, symbols)
        first_year = int(start[:4]) - DIVIDEND_SPAN
        dividends = cash_dividend_years(db, symbols, first_year, int(end[:4]))
    finally:
        db.close()
    histories, seg_events, seg_revenue = {}, {}, {}
    for sym in symbols:
        for key, (seg_bars, evs) in segment(sym, bars[sym], events.get(sym, []), adjusted[sym]).items():
            histories[key], seg_events[key] = seg_bars, evs
            seg_revenue[key] = revenue.get(sym, [])
    return dict(start=start, end=end, calendar=calendar, histories=histories, ex_rights=seg_events,
                revenue=seg_revenue, members=members, dividends=dividends, symbols=symbols,
                break_days=sum(len(v) for v in adjusted.values()),
                segments=len(histories) - len(symbols))


def slice_data(data: dict, start: str, end: str) -> dict:
    """同一份資料取一段日期（暖機起點～結束），不重讀快取。"""
    histories, events = {}, {}
    for key, bars in data["histories"].items():
        part = [b for b in bars if start <= b.date <= end]
        if part:
            histories[key] = part
            events[key] = [ev for ev in data["ex_rights"][key] if start < str(ev["ex_date"])[:10] <= end]
    return dict(data, histories=histories, ex_rights=events, start=start, end=end)


def run_strategy(data: dict, params: dict, *, trade_start: str, long_term: bool = False,
                 random_entry=None):
    from bot.strategy_comparison import _swing_backtester
    members = data["members"]
    return _swing_backtester({**FIXED, **params}).run_histories(
        data["histories"], trade_start=trade_start, ex_rights=data["ex_rights"],
        revenue=data["revenue"], random_entry=random_entry,
        members=lambda key, date: base_symbol(key) in members.get(date, ()),
        long_term=dividend_qualifier(data["dividends"]) if long_term else None)


def long_term_rounds(summary) -> list:
    """#68 版本的完整輪次：波段平倉 + 長期部位資料中斷平倉 + 期末仍持有的長期部位（以收盤估值）。
    只看波段輪次會漏掉套牢的部位，期望值會被高估。"""
    from bot.config import Settings
    from bot.smile_execution import SmileExecution
    from bot.strategy_comparison import COMMON, EXECUTION
    from bot.swing_backtest import SELL_TAX, UNIT
    from bot.trade_cost import sell_cash_received
    settings, execution = Settings(**COMMON), SmileExecution(**EXECUTION)
    out = list(summary.rounds) + list(summary.long_term_rounds)
    end = summary.equity_curve[-1]["date"] if summary.equity_curve else summary.end
    for pos in summary.long_term_positions:
        px = execution.slipped(pos["mark"], "sell", pos["symbol"])   # 與回測的權益估值相同
        value = sell_cash_received(px, pos["shares"], UNIT, settings=settings, sell_tax_rate=SELL_TAX)
        pnl = value + pos["received_twd"] + pos["distribution_twd"] - pos["paid_twd"]
        out.append(Round(symbol=pos["symbol"], entry_date=pos["entry_date"], exit_date=end, lot_count=1,
                         cost_twd=pos["paid_twd"], pnl_twd=pnl,
                         return_pct=100.0 * pnl / pos["paid_twd"] if pos["paid_twd"] else 0.0,
                         hold_days=(dt.date.fromisoformat(end) - dt.date.fromisoformat(pos["entry_date"])).days,
                         exit_reason="long_term_open"))
    return out


def long_term_book(summary) -> dict:
    """長期部位的獨立帳（#68 分開記帳）。"""
    open_value = sum(p["mark"] * p["shares"] for p in summary.long_term_positions)
    open_cost = sum(p["paid_twd"] * p["shares"] / p["entry_shares"] for p in summary.long_term_positions)
    return dict(conversions=len(summary.long_term_conversions),
                closed=len(summary.long_term_rounds),
                closed_pnl_twd=sum(r.pnl_twd for r in summary.long_term_rounds),
                open=len(summary.long_term_positions), open_cost_twd=open_cost, open_value_twd=open_value,
                open_distribution_twd=sum(p["distribution_twd"] for p in summary.long_term_positions),
                longest_hold_days=max((r.hold_days for r in long_term_rounds(summary)
                                       if r.exit_reason in ("long_term_open", "data_end")), default=0))


class _WithLongTerm:
    """把 #68 版本的回測摘要包成「輪次含長期部位」，讓既有的評估函式（describe、flat_metrics）照常使用。"""

    def __init__(self, summary):
        self._s = summary
        self.rounds = long_term_rounds(summary)

    def __getattr__(self, name):
        return getattr(self._s, name)


def evaluate_all(data_train: dict, data_valid: dict, *, validate: bool = True, runs: int = 200,
                 log=lambda m: None, index_mdd: Optional[float] = None) -> dict:
    from bot.random_entry import strategy_random_baseline
    from bot.strategy_comparison import (TRAIN, VALIDATION, bootstrap_p5, choose, describe, grid, judge,
                                         yearly_pnl)
    from bot.random_entry import flat_metrics

    def train(params, lt=False):
        s = run_strategy(data_train, params, trade_start=TRAIN[0], long_term=lt)
        return _WithLongTerm(s) if lt else s

    def valid(params, lt=False, entry=None):
        s = run_strategy(data_valid, params, trade_start=VALIDATION[0], long_term=lt, random_entry=entry)
        return _WithLongTerm(s) if lt else s

    combos = grid(AXES)
    for c in combos:
        s = train(c["params"])
        c["train"] = flat_metrics(s)
        c["train_yearly_pnl_twd"] = yearly_pnl(s.equity_curve, s.initial_cash)
        log(f"[lowprice] train {c['params']}: rounds={c['train']['round_count']} "
            f"expectancy={c['train']['expectancy_pct']:.2f}%")
    chosen = choose(combos)
    for c in combos:
        c["chosen"] = c["index"] == chosen["index"]
        c["index"] = list(c["index"])
    chosen = dict(chosen, index=list(chosen["index"]))
    params = chosen["params"]
    lt_train = train(params, lt=True)
    out = dict(axes=[dict(name=a, values=list(v)) for a, v in AXES], combos=combos, chosen=chosen,
               train_long_term=dict(metrics=flat_metrics(lt_train), book=long_term_book(lt_train._s)))
    if not validate:
        return out

    def entry_rate(summary) -> dict:
        days = sum(1 for key, bars in data_valid["histories"].items() for b in bars
                   if b.date >= VALIDATION[0] and base_symbol(key) in data_valid["members"].get(b.date, ()))
        fills = sum(1 for o in summary.orders if o["side"] == "buy" and o["status"] == "filled")
        return {"entry": fills / days} if days and fills else {}

    strategies = {}
    for name, lt in (("lowprice", False), ("lowprice_lt", True)):
        log(f"[{name}] validation with {params} (run once)")
        s = valid(params, lt)
        described = describe(s, year_from=VALIDATION[0])
        bootstrap = bootstrap_p5([r.return_pct for r in s.rounds])
        log(f"[{name}] random-entry baseline x{runs}")
        baseline = strategy_random_baseline(lambda entry, lt=lt: valid(params, lt, entry), entry_rate, runs=runs)
        spread = baseline["random_entry"]["distribution"].get("expectancy_pct")
        strategies[name] = dict(
            validation=described, bootstrap_p5_expectancy_pct=bootstrap,
            random_entry=baseline["random_entry"],
            verdict=judge(described, bootstrap, spread["p95"] if spread else None, index_mdd),
            long_term_book=long_term_book(s._s) if lt else None)
    out["strategies"] = strategies
    return out


def run(root: Path, *, validate: bool = True, runs: int = 200, log=lambda m: None) -> dict:
    from bot.strategy_comparison import (BOOTSTRAP_RUNS, EXECUTION, INITIAL_CASH, TRAIN, VALIDATION)
    data = load(root, start=DATA_START, end=VALIDATION[1])
    log(f"loaded {len(data['symbols'])} symbols, {len(data['histories'])} segments")
    data_train = slice_data(data, DATA_START, TRAIN[1])
    data_valid = slice_data(data, VALID_WARM_START, VALIDATION[1])
    index_mdd = member_index_mdd(data_valid["histories"], data_valid["ex_rights"], data["members"],
                                 start=VALIDATION[0], end=VALIDATION[1])
    result = evaluate_all(data_train, data_valid, validate=validate, runs=runs, log=log, index_mdd=index_mdd)
    result.update(train=dict(start=TRAIN[0], end=TRAIN[1]),
                  validation=dict(start=VALIDATION[0], end=VALIDATION[1]),
                  initial_cash=INITIAL_CASH, execution=EXECUTION, fixed=FIXED, random_runs=runs,
                  bootstrap_runs=BOOTSTRAP_RUNS, validated=validate,
                  benchmark=dict(index_max_drawdown_pct=index_mdd),
                  data=dict(symbols=len(data["symbols"]), segments=data["segments"],
                            break_days=data["break_days"], cache_start=data["calendar"][0],
                            cache_end=data["calendar"][-1],
                            revenue_symbols=sum(1 for s in data["symbols"] if data["revenue"].get(s))))
    return result


def forward(root: Path, params: dict, *, start: str, end: str) -> dict:
    """前瞻追蹤用：從 FORWARD_WARM_START 讀快取暖機，start 起才進場。快取沒有 start 之後的資料時回傳 {}。

    回傳 {"summaries": {"lowprice": 摘要, "lowprice_lt": 含長期部位的摘要}, "cache_as_of": 日期,
    "members_at_as_of": 檔數}。
    """
    from bot.lowprice_universe import cached_sessions
    days = [d.isoformat() for d in cached_sessions(Path(root))]
    if not any(start <= d <= end for d in days):
        return {}
    data = load(Path(root), start=FORWARD_WARM_START, end=end)
    plain = run_strategy(data, params, trade_start=start)
    held = _WithLongTerm(run_strategy(data, params, trade_start=start, long_term=True))
    as_of = data["calendar"][-1]
    return dict(summaries=dict(lowprice=plain, lowprice_lt=held), cache_as_of=as_of,
                members_at_as_of=len(data["members"].get(as_of, ())))


def render(result: dict) -> str:
    from bot.strategy_comparison_report import _num, notes_block
    f = result["fixed"]
    d = result["data"]
    lines = ["# 低價股策略：參數決定與驗證（#66）", "",
             f"參數決定段 {result['train']['start']}～{result['train']['end']}，驗證段 "
             f"{result['validation']['start']}～{result['validation']['end']}。資金 {result['initial_cash']:,} 元、"
             f"成交假設（{result['execution']}）、通過標準與 #19 相同（`docs/swing-strategy-design.md` 四之 5）。", "",
             "## 規則（看驗證段之前就定好）", "",
             "- 名單：每個交易日用當時的資料判斷，普通股、收盤 < 30 元、近 20 個交易日平均成交量 ≥ 1,000 張且每天有成交"
             "（與 `lowprice_universe` 相同）。只有當天在名單內的股票能進場，排名也只在名單內算。",
             f"- 進場：收盤 ÷ 近 {f['high52_days']} 根最高收盤（`high52`）在名單內的排名百分位 ≥ {f['rs_min']:g}，"
             f"且營收加速（最新已知月營收年增率 − 前 3 個月平均，`rev_accel`）> {f['yoy_min']:g}；次日開盤買進，"
             "候選多於空位時取 `high52` 較高者。",
             "- 為什麼是這兩個因子：因子報告（`docs/reports/factor-research-lowprice.md`）決定段通過的四個因子中，"
             "每個家族取 |t| 最大的一個（營收 `rev_accel` t +5.42、價格 `high52` t +3.58）；門檻沿用 C2（排名 ≥ 0.6、營收條件 > 0）。",
             "- 出場與部位：同波段原型與 C2（初始停損 2 倍 ATR、移動停利、持有期限；每筆風險 1%、單檔上限 20%、最多 6 檔，零股）。",
             "- 比較：持有期限 × 移動停利 ATR 倍數（各 3 個值），選法同 #19（期望值最高且相鄰組合都為正）。",
             "- #68 版本（`lowprice_lt`）：出場訊號出現時若虧損，且近 5 個完整年度至少 3 年配現金股利，改長期持有、不賣；"
             "不設檔數與資金上限，長期部位不佔波段檔數。判定時，期末仍持有的長期部位以最後收盤估值算成一輪"
             "（只看波段平倉會漏掉套牢的部位）。", "",
             "> 因子報告同時列出了驗證段的單因子數字，選規則時已經看得到，所以驗證段只算弱證據；真正的檢驗是前瞻追蹤。", "",
             "## 資料", "",
             f"- 價格：全市場日報快取 {d['cache_start']}～{d['cache_end']}；期間曾在名單內的 {d['symbols']} 檔，"
             f"其中 {d['revenue_symbols']} 檔有月營收。",
             f"- 斷點 {d['break_days']} 天（沒有除權息事件卻標 X 或漲跌超過 10.5%，多半是減資）。其中開盤跳空超過 10.5% 的"
             f"（一定是公司行動），加上無法還原的除權息事件，共切出 {d['segments']} 個新分段：前一段以資料中斷處理"
             "（以前一日收盤強制平倉），後一段重新暖機 250 根才能進場。跳空在 10.5% 以內的斷點照一般漲跌處理，"
             "持有中遇到時損益會略失真。",
             "- 已下市的公司：下市前都在快取裡，下市後以資料中斷平倉；評估期間之前就下市的公司不在名單裡。", ""]
    lines += notes_block(result, own_index="低價股名單的等權指數（每天取前一日在名單內的股票）")
    lines += ["## 參數決定段", "", "| 持有期限 | ATR 倍數 | 輪數 | 每輪期望值 | 年化 | 最大回撤 | 選定 |", "|---|---|---|---|---|---|---|"]
    for c in result["combos"]:
        m = c["train"]
        lines.append(f"| {c['params']['max_hold_days']} | {c['params']['trail_atr']:g} | {m['round_count']} | "
                     f"{_num(m['expectancy_pct'], 2, '%')} | {_num(m.get('annualized_return_pct'), 1, '%')} | "
                     f"{_num(m['max_drawdown_pct'], 1, '%')} | {'**是**' if c['chosen'] else ''} |")
    ch = result["chosen"]
    lines += ["", f"選定：持有期限 {ch['params']['max_hold_days']} 天、移動停利 {ch['params']['trail_atr']:g} 倍 ATR"
              f"（相鄰組合{'都' if ch['neighbours_all_positive'] else '不全'}為正）。", ""]
    lt = result["train_long_term"]
    lines += [f"#68 版本在決定段（同一組參數）：{lt['metrics']['round_count']} 輪（含期末長期部位）、每輪期望值 "
              f"{_num(lt['metrics']['expectancy_pct'], 2, '%')}、最大回撤 {_num(lt['metrics']['max_drawdown_pct'], 1, '%')}；"
              f"轉長期 {lt['book']['conversions']} 次，期末仍持有 {lt['book']['open']} 檔。", ""]
    if not result["validated"]:
        return "\n".join(lines)
    index_mdd = result["benchmark"]["index_max_drawdown_pct"]
    lines += [f"同期（驗證段）低價股名單等權指數的最大回撤：{_num(index_mdd, 1, '%')}（每天取前一日在名單內的股票）。", ""]
    labels = {"lowprice": "低價股策略", "lowprice_lt": "低價股策略（#68 套牢轉長期）"}
    for name, s in result["strategies"].items():
        v, m = s["validation"], s["validation"]["metrics"]
        dist = s["random_entry"]["distribution"].get("expectancy_pct") or {}
        lines += [f"## 驗證段：{labels[name]}", "",
                  f"- 輪數 {m['round_count']}、每輪期望值 {_num(m['expectancy_pct'], 2, '%')}、勝率 {_num(m.get('win_rate'), 1, '%')}、"
                  f"平均持有 {_num(m['hold_days_mean'], 1)} 天、年化 {_num(m.get('annualized_return_pct'), 1, '%')}、"
                  f"最大回撤 {_num(m['max_drawdown_pct'], 1, '%')}、淨損益 {m['net_pnl_twd']:,.0f} 元",
                  f"- 重抽樣第 5 百分位：{_num(s['bootstrap_p5_expectancy_pct'], 2, '%')}；隨機進場 {result['random_runs']} 次的期望值"
                  f"第 50／95 百分位：{_num(dist.get('p50'), 2, '%')}／{_num(dist.get('p95'), 2, '%')}",
                  "- 逐年淨損益：" + "、".join(f"{y} {p:,.0f}" for y, p in v["yearly_pnl_twd"].items()),
                  "- 出場原因：" + "、".join(f"{k} {n}" for k, n in sorted(v["exit_reasons"].items()))]
        if s.get("long_term_book"):
            b = s["long_term_book"]
            lines.append(f"- 長期部位（分開記帳）：轉長期 {b['conversions']} 次；資料中斷平倉 {b['closed']} 檔、損益 "
                         f"{b['closed_pnl_twd']:,.0f} 元；期末持有 {b['open']} 檔、成本 {b['open_cost_twd']:,.0f} 元、"
                         f"市值 {b['open_value_twd']:,.0f} 元、期間配發 {b['open_distribution_twd']:,.0f} 元；"
                         f"最長持有 {b['longest_hold_days']} 天")
        lines += ["", "| 核心條件 | 結果 |", "|---|---|"]
        for c in s["verdict"]["core"]:
            lines.append(f"| {c['name']} | {'通過' if c['passed'] else '**未通過**'} |")
        for c in s["verdict"]["reference"]:
            lines.append(f"| {c['name']}（參考） | {'符合' if c['met'] else c['note'] or '不符合'} |")
        lines.append("")
    main_v = result["strategies"]["lowprice"]["verdict"]
    lt_v = result["strategies"]["lowprice_lt"]["verdict"]

    def verdict_text(v):
        failed = [c["name"] for c in v["core"] if not c["passed"]]
        return "核心條件全部通過" if not failed else "未通過：" + "；".join(failed)
    lines += ["## 結論", "",
              ("**有證據（弱）。**" if main_v["has_evidence"] else "**沒有證據。**")
              + f" 低價股策略{verdict_text(main_v)}。#68 版本{verdict_text(lt_v)}。",
              "", "驗證段只算弱證據（理由見上）；不論結果，規則與參數都凍結，從 2026-11-01 起加入前瞻追蹤"
              "（`bot.forward_tracker` 的 `lowprice`、`lowprice_lt`），之後不再調整。", ""]
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    from bot.cli_encoding import configure_console
    configure_console()
    parser = argparse.ArgumentParser(description="低價股策略的參數決定與驗證（只讀資料）")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path, help="Markdown 報告路徑")
    parser.add_argument("--json", type=Path, help="完整結果 JSON 路徑")
    parser.add_argument("--runs", type=int, default=200, help="隨機進場重複次數")
    parser.add_argument("--train-only", action="store_true", help="只跑參數決定段，不碰驗證段")
    parser.add_argument("--from-json", type=Path, help="不重跑回測，讀先前存下的結果")
    args = parser.parse_args(argv)
    if args.from_json:
        result = json.loads(args.from_json.read_text(encoding="utf-8"))
    else:
        result = run(args.root.resolve(), validate=not args.train_only, runs=args.runs,
                     log=lambda m: print(m, file=sys.stderr, flush=True))
    text = render(result)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(result, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
