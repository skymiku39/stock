"""盤中大跌的情境分析（#128）：把 #127 的觸發依市場狀態、價值位置、下跌來源分組，看各組報酬差多少。

    python -m bot.drop_context_analysis --root <資料所在的專案根目錄> [--out <報告寫到哪個根目錄>]

描述性分析，不做通過／不通過的判定：#127 的驗證段已經看過，這裡只找線索。
只讀 `data/cache/market_daily/` 與資料庫（唯讀），不寫資料庫、不送委託。分組變數與切點寫在 #128。

名詞：
- 觸發：盤中跌到前一日收盤 ×(1 − X%)（定義同 #127，含跳空）。
- 逐日平均：每天先把當天的觸發平均，再跨日平均；每天的權重相同，不會被單一急跌日主導。
- 事後才知道：分組用到當天收盤後才有的資訊（當天一共觸發幾檔、當天的高低點），觸發當下不知道，收盤時才知道。
- 收盤買：不在觸發價買，改在當天收盤買、隔日開盤賣；用來看「收盤時才知道的事」有沒有用。
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import json
import statistics
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

from bot import intraday_drop_research as drop
from bot.overnight_research import CACHE_START, EXCLUDED, TAX, TRAIN, VALID, _mean, _pct, read_cache
from bot.random_entry import percentile
from bot.utils import now_tw

LONG_WINDOW = 240
VOL_WINDOW = 20
X_MAIN, X_ALT = 7.0, 5.0
PERIOD = (TRAIN[0], VALID[1])
REPORT_REL = "docs/reports/drop-context-analysis.md"
OUT_REL = "work/drop-context-analysis"
NA = "資料不足"
SUPPORT_EARLY_DAYS = 20
# 國安基金執行安定市場任務的期間（進場日, 停止日）。來源：中央社 2026-11-09、聯合新聞網 2026-01-12、公視 2023-04-13 的報導。
SUPPORT_PERIODS = (("2020-03-20", "2020-10-12"), ("2022-07-13", "2023-04-13"), ("2025-04-09", "2026-01-12"),
                   ("2026-11-06", "9999-12-31"))
_DEADLINE = {1: (0, "05-15"), 2: (0, "08-14"), 3: (0, "11-14"), 4: (1, "03-31")}   # 季別 → (年份加幾, 月-日)


# ---------------------------------------------------------------- 基本面（只用當時已公告的）

def quarter_available(period: str) -> str:
    """'2024Q3' → 法定申報期限 '2024-11-14'；這天之後才算知道。"""
    year, q = int(period[:4]), int(period[5])
    add, md = _DEADLINE[q]
    return f"{year + add}-{md}"


def ttm_series(cumulative: Dict[str, float]) -> List[tuple]:
    """{期別: 累計 EPS} → [(可用日, 近四季 EPS, 一年前的近四季 EPS 或 None)]，依可用日排序。

    近四季 = 本期累計 + 去年全年 − 去年同期累計；缺任何一項就不算。
    """
    def ttm(year: int, q: int) -> Optional[float]:
        cur = cumulative.get(f"{year}Q{q}")
        if cur is None:
            return None
        if q == 4:
            return cur
        last_full, last_same = cumulative.get(f"{year - 1}Q4"), cumulative.get(f"{year - 1}Q{q}")
        return None if last_full is None or last_same is None else cur + last_full - last_same

    out = []
    for period in cumulative:
        year, q = int(period[:4]), int(period[5])
        value = ttm(year, q)
        if value is not None:
            out.append((quarter_available(period), value, ttm(year - 1, q)))
    return sorted(out)


def revenue_series(rows: Sequence[tuple]) -> List[tuple]:
    """[(年-月, 年增率%)] → [(可用日, 近 3 個月年增率平均)]；可用日是次月 10 日。"""
    rows = sorted((ym, y) for ym, y in rows if y is not None)
    out = []
    for i in range(2, len(rows)):
        year, month = int(rows[i][0][:4]), int(rows[i][0][5:7])
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        out.append((f"{year}-{month:02d}-10", _mean([r[1] for r in rows[i - 2:i + 1]])))
    return out


def latest_before(series: Sequence[tuple], day: str) -> Optional[tuple]:
    """可用日嚴格早於 day 的最後一筆。"""
    k = bisect.bisect_left(series, (day,))
    return series[k - 1] if k else None


def load_fundamentals(db, symbols: Sequence[str]) -> tuple:
    eps: Dict[str, dict] = {}
    for s, period, value in db.conn.execute("select symbol, period, eps from quarterly_report where eps is not null"):
        eps.setdefault(str(s), {})[str(period)] = float(value)
    rev: Dict[str, list] = {}
    for s, ym, yoy in db.conn.execute("select symbol, year_month, yoy_pct from monthly_revenue"):
        rev.setdefault(str(s), []).append((str(ym), yoy))
    industry = {str(s): str(i) for s, i in db.conn.execute("select symbol, industry from stock_info") if i}
    wanted = set(symbols)
    return ({s: ttm_series(v) for s, v in eps.items() if s in wanted},
            {s: revenue_series(v) for s, v in rev.items() if s in wanted}, industry)


# ---------------------------------------------------------------- 分組標籤

def _bucket(value: Optional[float], cuts: Sequence[tuple], last: str) -> str:
    if value is None:
        return NA
    for limit, label in cuts:
        if value < limit:
            return label
    return last


def label_prev_index(v):
    return _bucket(v, ((-0.02 + 1e-12, "前一日 ≤ −2%"), (-0.005, "−2%～−0.5%"), (0.005 + 1e-12, "−0.5%～+0.5%")), "> +0.5%")


def label_cum3(v):
    return _bucket(v, ((-0.05 + 1e-12, "前 3 日 ≤ −5%"), (-0.02 + 1e-12, "−5%～−2%")), "> −2%")


def label_open_breadth(v):
    return _bucket(v, ((0.01, "開盤跌 ≥3% 的 < 1%"), (0.10, "1%～10%")), "≥ 10%")


def label_from_high(v):
    return _bucket(v, ((0.10, "距 240 日高點 < 10%"), (0.30, "10%～30%")), "≥ 30%")


def label_vs_mean(v):
    return NA if v is None else ("240 日均價以上" if v >= 0 else "240 日均價以下")


def label_pe(ttm: Optional[float], price: float) -> str:
    if ttm is None:
        return NA
    if ttm <= 0:
        return "虧損"
    return _bucket(price / ttm, ((12, "本益比 < 12"), (20, "12～20"), (40, "20～40")), "≥ 40")


def label_eps_trend(ttm: Optional[float], year_ago: Optional[float]) -> str:
    return NA if ttm is None or year_ago is None else ("近四季 EPS 成長" if ttm > year_ago else "近四季 EPS 衰退")


def label_revenue(v):
    return _bucket(v, ((0.0, "營收年增 < 0"), (10.0, "0～+10%")), "≥ +10%")


def label_run5(v):
    return _bucket(v, ((-0.10 + 1e-12, "前 5 日 ≤ −10%（續跌）"), (0.10, "−10%～+10%")), "≥ +10%（漲多回檔）")


def label_day_breadth(v):
    return _bucket(v, ((0.02, "當日觸發 < 2%（個股事件）"), (0.10, "2%～10%")), "≥ 10%（全市場）")


def label_source(day_share: float, ind_share: Optional[float], ind_hits: int) -> str:
    if day_share >= 0.10:
        return "全市場"
    if ind_share is not None and ind_share >= 0.30 and ind_hits >= 3:
        return "產業事件"
    return "個股事件"


def label_support(day: str, calendar: Sequence[str]) -> str:
    """國安基金：進場後前 SUPPORT_EARLY_DAYS 個交易日、進場期間其餘、非進場期間。"""
    for start, end in SUPPORT_PERIODS:
        if start <= day <= end:
            elapsed = bisect.bisect_right(calendar, day) - bisect.bisect_left(calendar, start)
            return "國安基金進場後 20 個交易日內" if elapsed <= SUPPORT_EARLY_DAYS else "進場期間其餘日子"
    return "非進場期間"


def label_low(v):
    return _bucket(v, ((-0.095 + 1e-12, "最低 ≤ −9.5%（碰跌停）"), (-0.08 + 1e-12, "−9.5%～−8%")), "> −8%（觸發價附近止跌）")


def label_high(v):
    return _bucket(v, ((0.0, "最高 < 0（全天在平盤下）"), (0.02, "0～+2%")), "≥ +2%（由紅翻黑）")


def label_close_pos(o: dict) -> str:
    span = o["high"] - o["low"]
    return _bucket((o["close"] - o["low"]) / span if span > 0 else 0.0,
                   ((0.2, "收在低點（位置 < 0.2）"), (0.5, "0.2～0.5")), "明顯拉回（≥ 0.5）")


DIMENSIONS = (
    ("一、市場狀態", (("vol", "指數 20 日波動", False), ("prev_index", "前一日指數", False),
                 ("cum3", "前 3 日指數累計", False), ("open_breadth", "當日開盤廣度", False),
                 ("support", "國安基金（政府護盤）", False))),
    ("二、價值位置", (("from_high", "相對 240 日高點", False), ("vs_mean", "相對 240 日均價", False),
                 ("pe", "本益比（近四季 EPS）", False), ("eps_trend", "獲利趨勢", False),
                 ("revenue", "近 3 個月營收年增", False))),
    ("三、下跌來源", (("gap", "跳空或盤中", False), ("run5", "前 5 日個股漲跌", False),
                 ("day_breadth", "當日名單觸發比例", True), ("source", "全市場／產業／個股", True))),
    ("四、當天高低點", (("low", "當天最低相對前一日收盤", True), ("high", "當天最高相對前一日收盤", True),
                  ("close_pos", "收盤在當天高低區間的位置", True))),
)


# ---------------------------------------------------------------- 情境

def market_state(obs: Dict[str, List[dict]], calendar: Sequence[str]) -> Dict[str, dict]:
    """→ {日期: {prev_index, cum3, vol, open_breadth}}，前三項只用到前一日。"""
    days = [d for d in calendar if d in obs]
    index = [_mean([o["ret"] for o in obs[d]]) for d in days]
    out = {}
    for i, day in enumerate(days):
        cum3 = None
        if i >= 3:
            cum3 = (1 + index[i - 1]) * (1 + index[i - 2]) * (1 + index[i - 3]) - 1
        out[day] = dict(
            prev_index=index[i - 1] if i >= 1 else None, cum3=cum3,
            vol=statistics.pstdev(index[i - VOL_WINDOW:i]) if i >= VOL_WINDOW else None,
            open_breadth=_mean([1.0 if o["open"] / o["prev"] - 1 <= -0.03 else 0.0 for o in obs[day]]))
    return out


def vol_cuts(state: Dict[str, dict]) -> tuple:
    """決定段波動的三分位數。"""
    values = [s["vol"] for d, s in state.items() if TRAIN[0] <= d <= TRAIN[1] and s["vol"] is not None]
    return (percentile(values, 100 / 3), percentile(values, 200 / 3)) if values else (0.0, 0.0)


def close_history(calendar: Sequence[str], quotes: Dict[str, dict]) -> Dict[str, tuple]:
    """→ {代號: (日期列, 收盤列)}，未還原。"""
    hist: Dict[str, tuple] = {}
    for day in calendar:
        for code, q in quotes.get(day, {}).items():
            if q.get("close") and q["close"] > 0:
                dates, closes = hist.setdefault(code, ([], []))
                dates.append(day)
                closes.append(q["close"])
    return hist


def price_context(history: tuple, day: str) -> dict:
    """前一日為止的 240 日位置與前 5 日漲跌；天數不夠回 None。"""
    dates, closes = history
    k = bisect.bisect_left(dates, day)          # closes[:k] 是 day 之前
    out = dict(from_high=None, vs_mean=None, run5=None)
    if k >= LONG_WINDOW:
        window = closes[k - LONG_WINDOW:k]
        out["from_high"] = 1 - closes[k - 1] / max(window)
        out["vs_mean"] = closes[k - 1] / (sum(window) / LONG_WINDOW) - 1
    if k >= 6:
        out["run5"] = closes[k - 1] / closes[k - 6] - 1
    return out


def build_records(obs: Dict[str, List[dict]], calendar: Sequence[str], quotes: Dict[str, dict],
                  ttm: Dict[str, list], revenue: Dict[str, list], industry: Dict[str, str], *,
                  x: float, period: tuple = PERIOD) -> List[dict]:
    """每筆觸發一列：日期、兩種出場的淨報酬、各分組的標籤。"""
    state = market_state(obs, calendar)
    low_cut, high_cut = vol_cuts(state)
    history = close_history(calendar, quotes)
    records = []
    for day in sorted(obs):
        if not period[0] <= day <= period[1]:
            continue
        pairs = [(o, drop.trade(o, x, 0.0, "close"), drop.trade(o, x, 0.0, "open")) for o in obs[day]]
        hits = [p for p in pairs if p[1]]
        if not hits:
            continue
        day_share = len(hits) / len(obs[day])
        ind_total: Dict[str, int] = {}
        ind_hit: Dict[str, int] = {}
        for o, t, _ in pairs:
            ind = industry.get(o["symbol"])
            if ind:
                ind_total[ind] = ind_total.get(ind, 0) + 1
                ind_hit[ind] = ind_hit.get(ind, 0) + (1 if t else 0)
        s = state[day]
        for o, close_trade, open_trade in hits:
            sym = o["symbol"]
            px = price_context(history.get(sym, ([], [])), day)
            fund = latest_before(ttm.get(sym, []), day)
            rev = latest_before(revenue.get(sym, []), day)
            ind = industry.get(sym)
            records.append(dict(
                day=day, symbol=sym, net_close=close_trade["net"], net_open=open_trade["net"],
                net_c2o=drop.net(o["close"], o["next_open"], TAX),
                after_low=o["low"] / close_trade["entry"] - 1, close_vs_entry=o["close"] / close_trade["entry"] - 1,
                support=label_support(day, calendar), low=label_low(o["low"] / o["prev"] - 1),
                high=label_high(o["high"] / o["prev"] - 1), close_pos=label_close_pos(o),
                vol=NA if s["vol"] is None else "低" if s["vol"] < low_cut else "中" if s["vol"] < high_cut else "高",
                prev_index=label_prev_index(s["prev_index"]), cum3=label_cum3(s["cum3"]),
                open_breadth=label_open_breadth(s["open_breadth"]),
                from_high=label_from_high(px["from_high"]), vs_mean=label_vs_mean(px["vs_mean"]),
                pe=label_pe(fund[1] if fund else None, o["prev"]),
                eps_trend=label_eps_trend(fund[1] if fund else None, fund[2] if fund else None),
                revenue=label_revenue(rev[1] if rev else None),
                gap="跳空" if close_trade["gap"] else "盤中跌破", run5=label_run5(px["run5"]),
                day_breadth=label_day_breadth(day_share),
                source=label_source(day_share, ind_hit[ind] / ind_total[ind] if ind else None,
                                    ind_hit.get(ind, 0) if ind else 0)))
    return records


# ---------------------------------------------------------------- 彙總

def group_stats(rows: Sequence[dict]) -> dict:
    by_day: Dict[str, list] = {}
    c2o_day: Dict[str, list] = {}
    for r in rows:
        by_day.setdefault(r["day"], []).append(r["net_open"])
        c2o_day.setdefault(r["day"], []).append(r["net_c2o"])
    day_means = [_mean(v) for v in by_day.values()]

    def part(period):
        return [r["net_open"] for r in rows if period[0] <= r["day"] <= period[1]]

    train, valid = part(TRAIN), part(VALID)
    return dict(trades=len(rows), days=len(by_day), mean_open=_mean([r["net_open"] for r in rows]),
                day_mean_open=_mean(day_means), day_win=_mean([1.0 if m > 0 else 0.0 for m in day_means]),
                train_open=_mean(train) if train else None, valid_open=_mean(valid) if valid else None,
                mean_close=_mean([r["net_close"] for r in rows]),
                mean_c2o=_mean([r["net_c2o"] for r in rows]), day_mean_c2o=_mean([_mean(v) for v in c2o_day.values()]))


def excursion(records: Sequence[dict]) -> dict:
    """觸發後還會再跌多少、收盤有沒有回到進場價以上。"""
    after = sorted(r["after_low"] for r in records)
    if not after:
        return {}
    return dict(median_after_low=after[len(after) // 2], mean_after_low=_mean(after),
                within_1pct=_mean([1.0 if a >= -0.01 else 0.0 for a in after]),
                beyond_3pct=_mean([1.0 if a <= -0.03 else 0.0 for a in after]),
                close_above_entry=_mean([1.0 if r["close_vs_entry"] > 0 else 0.0 for r in records]))


def summarize(records: Sequence[dict]) -> dict:
    out = dict(all=group_stats(records), excursion=excursion(records), dimensions={})
    for _, dims in DIMENSIONS:
        for key, _, _ in dims:
            groups: Dict[str, list] = {}
            for r in records:
                groups.setdefault(r[key], []).append(r)
            out["dimensions"][key] = {label: group_stats(rows) for label, rows in groups.items()}
    return out


def analyze(root: Path) -> dict:
    from bot.smile_curve_backtest import load_ex_rights
    from bot.swing_backtest import open_readonly_db
    calendar, quotes, markers = read_cache(Path(root), CACHE_START, VALID[1])
    symbols = sorted({c for q in quotes.values() for c in q})
    db = open_readonly_db(root)
    try:
        events = load_ex_rights(db, symbols)
        ttm, revenue, industry = load_fundamentals(db, symbols)
    finally:
        db.close()
    ex_dates = {s: [str(e["ex_date"])[:10] for e in evs] for s, evs in events.items()}
    obs = drop.build_observations(calendar, quotes, markers, ex_dates, excluded=EXCLUDED)
    result = dict(config=dict(period=PERIOD, train=TRAIN, valid=VALID, long_window=LONG_WINDOW,
                              vol_cuts=vol_cuts(market_state(obs, calendar))), levels={})
    for x in (X_MAIN, X_ALT):
        records = build_records(obs, calendar, quotes, ttm, revenue, industry, x=x)
        result["levels"][f"{x:g}"] = summarize(records)
    return result


# ---------------------------------------------------------------- 報告

_HEAD = ["| 分組 | 筆數 | 天數 | 隔日沖每筆淨 | 逐日平均 | 正報酬天數 | 決定段 | 驗證段 | 當沖每筆淨 | 收盤買每筆淨 | 收盤買逐日平均 |",
         "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]


def _row(label: str, s: dict) -> str:
    return (f"| {label} | {s['trades']:,} | {s['days']:,} | {_pct(s['mean_open'])} | {_pct(s['day_mean_open'])} | "
            f"{s['day_win'] * 100:.0f}% | {_pct(s['train_open'])} | {_pct(s['valid_open'])} | {_pct(s['mean_close'])} | "
            f"{_pct(s['mean_c2o'])} | {_pct(s['day_mean_c2o'])} |")


def _order(key: str, labels: Sequence[str]) -> List[str]:
    """照切點由小到大排，資料不足放最後。"""
    fixed = {"vol": ["低", "中", "高"], "gap": ["盤中跌破", "跳空"], "source": ["個股事件", "產業事件", "全市場"],
             "vs_mean": ["240 日均價以上", "240 日均價以下"],
             "support": ["國安基金進場後 20 個交易日內", "進場期間其餘日子", "非進場期間"],
             "close_pos": ["收在低點（位置 < 0.2）", "0.2～0.5", "明顯拉回（≥ 0.5）"], "eps_trend": ["近四季 EPS 成長", "近四季 EPS 衰退"]}
    probes = {"prev_index": (label_prev_index, (-0.03, -0.01, 0.0, 0.01)), "cum3": (label_cum3, (-0.06, -0.03, 0.0)),
              "open_breadth": (label_open_breadth, (0.0, 0.05, 0.5)), "from_high": (label_from_high, (0.0, 0.2, 0.5)),
              "revenue": (label_revenue, (-1.0, 5.0, 20.0)), "run5": (label_run5, (-0.2, 0.0, 0.2)),
              "day_breadth": (label_day_breadth, (0.0, 0.05, 0.5)),
              "low": (label_low, (-0.1, -0.09, -0.07)), "high": (label_high, (-0.01, 0.01, 0.05)),
              "pe": (lambda v: label_pe(1.0, v) if v > 0 else label_pe(-1.0, 1.0), (-1, 5, 15, 30, 50))}
    wanted = fixed.get(key) or [probes[key][0](v) for v in probes[key][1]]
    return [w for w in wanted if w in labels] + [l for l in labels if l not in wanted]


def render(result: dict) -> str:
    cfg = result["config"]
    lines = [
        "# 盤中大跌的情境分析（#128）", "",
        "把 #127 的觸發（盤中跌到前一日收盤 −X% 買進，含跳空）依三個面向分組，看各組報酬差多少。", "",
        "**這是描述性分析，不是策略驗證。** #127 的驗證段已經看過，分組又多，一定有幾組純屬巧合地好看；"
        "這裡的差異只能當線索，要另寫事前假設、用之後的前瞻紀錄檢驗。", "",
        f"- 期間 {cfg['period'][0]}～{cfg['period'][1]}；成本同 #127（隔日沖來回約 0.58%、當沖約 0.43%）。",
        "- 逐日平均：每天先平均再跨日平均，每天權重相同。每筆淨與逐日平均差很多的組，代表被少數幾天主導。",
        "- 決定段／驗證段兩欄是隔日沖每筆淨，用來看方向是否一致。",
        "- 收盤買兩欄：同一批觸發的股票改在當天收盤買、隔日開盤賣（來回成本約 0.58%）。"
        "「四、當天高低點」的分組收盤時才知道，要看這兩欄；它們的隔日沖與當沖欄位包含了分組本身的資訊，只供對照。",
        "- 國安基金期間：" + "、".join(f"{a}～{b if b < '9999' else '進行中'}" for a, b in SUPPORT_PERIODS)
        + f"；前 {SUPPORT_EARLY_DAYS} 個交易日另外分一組。只有 3 次落在分析期間內。",
        f"- 指數波動的低／中／高以決定段三分位數切：{cfg['vol_cuts'][0] * 100:.2f}%、{cfg['vol_cuts'][1] * 100:.2f}%（日波動）。",
        "- 標「事後才知道」的分組用到當天收盤後才有的資訊，進場當下不知道。", ""]
    for x, title in ((f"{X_MAIN:g}", f"跌 {X_MAIN:g}% 觸發（主要）"), (f"{X_ALT:g}", f"跌 {X_ALT:g}% 觸發（對照）")):
        level = result["levels"][x]
        ex = level["excursion"]
        lines += [f"## {title}", "", *_HEAD, _row("全部", level["all"]), "",
                  f"觸發後還會再跌多少：從進場價到當天最低，中位數 {_pct(ex['median_after_low'])}、平均 {_pct(ex['mean_after_low'])}；"
                  f"{ex['within_1pct'] * 100:.0f}% 的觸發在進場價下方 1% 內就止跌，{ex['beyond_3pct'] * 100:.0f}% 再跌超過 3%；"
                  f"收盤高於進場價的占 {ex['close_above_entry'] * 100:.0f}%。", ""]
        for section, dims in DIMENSIONS:
            lines += [f"### {section}", ""]
            for key, name, hindsight in dims:
                groups = level["dimensions"][key]
                lines += [f"**{name}**" + ("（事後才知道）" if hindsight else ""), "", *_HEAD]
                lines += [_row(label, groups[label]) for label in _order(key, list(groups))]
                lines.append("")
    lines += ["## 限制", "",
              "- 股價未還原，240 日高點與均價的位置會被除權息拉低一些。",
              "- 財報的實際公告日未知，用法定申報期限近似（金融業期限較晚，會略早算）；營收用次月 10 日。",
              "- 產業別是現在的分類；2025 以前的財報與營收只涵蓋約 1,250 檔，其餘歸在「資料不足」。",
              "- 重大訊息、處置／注意這類個股事件沒有納入。",
              "- 同一天的觸發高度相關，每筆淨的差異不能直接當成統計上顯著。", ""]
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="盤中大跌的情境分析（#128）")
    ap.add_argument("--root", default=".", help="資料所在的專案根目錄（讀 data/）")
    ap.add_argument("--out", default="", help="報告與結果寫到哪個根目錄（預設同 --root）")
    args = ap.parse_args(argv)
    root, out = Path(args.root), Path(args.out or args.root)
    result = analyze(root)
    result["generated_at"] = now_tw().isoformat(timespec="seconds")
    (out / OUT_REL).mkdir(parents=True, exist_ok=True)
    (out / OUT_REL / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    (out / REPORT_REL).parent.mkdir(parents=True, exist_ok=True)
    (out / REPORT_REL).write_text(render(result), encoding="utf-8")
    print(f"觸發 {result['levels'][f'{X_MAIN:g}']['all']['trades']:,} 筆，報告寫到 {out / REPORT_REL}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
