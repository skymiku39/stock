"""crash_classify -- 個股大跌分成「大盤一起跌」與「個股自己跌」，看之後的報酬（#90，只做研究）。

大跌分批加碼研究的第 1 層。不改任何策略、不下單，也不和買進持有比較。

    python -m bot.crash_classify [--root .] [--db data/stock.db] [--out-dir work/crash-classification]

定義（跑之前寫死，見下方常數）：
- 個股大跌事件：沿用進場時機研究（docs/reports/entry-timing.md）的 A1「收盤距 20 日最高收盤跌 ≥ 10%」，
  價格經除權息還原。同一檔事件後 COOLDOWN 個交易日內不再計入（同一段下跌只算第一次）。
  另以 A2（跌 ≥ 15%）當次要定義。
- 下跌期間：20 日內最高收盤那天（同價取最近一天）到事件日收盤。
- 大盤：0050 日 K（資料庫沒有加權指數；0050 自 2020-01-02 起完整）。單日漲跌 ≥ 30% 視為資料斷點
  （2025-06 的 1 拆 4），那天報酬記 0。0050 沒有配息資料，所以大盤報酬略為低估（每年約 2～3%）。
- 分類（RULES）：用同一段下跌期間的大盤報酬判斷；主規則以外的規則與大盤（60 檔等權指數）是事先列好的敏感度。
- 報酬：事件日次一交易日開盤買進，第 h 個交易日收盤（h = 5／10／20／60），除權息還原；只用 VALID 結束日以前的資料。
- 營收條件：事件日收盤時已知的最近一個月營收年增率（次月 11 日起才視為已知，同 swing_backtest.load_revenue）。
- 資料斷點：下跌期間或持有期間任一天還原後漲跌超過漲跌幅限制（10.5%），多半是減資或拆股沒有事件，整筆不計入。
- 樣本切分沿用 factor_research 的 TRAIN／VALID（以事件日判斷）。名單排除 2330。
- 群聚：同一天常有很多檔一起大跌，所以另列事件日數、月數；平均數的 t 值與兩類差異的 t 值都以「月」為群聚
  計算標準誤（cluster-robust），有效樣本數接近月數，不是件數。60 日報酬的持有期跨越約三個月，
  相鄰月份的事件仍互相重疊，這個 t 值對 60 日仍偏高。
"""

from __future__ import annotations

import argparse
import bisect
import json
import math
import sqlite3
import statistics as st
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Optional, Sequence

from bot.factor_research import TRAIN, VALID, Series, build_series

HORIZONS = (5, 10, 20, 60)
WINDOW = 20                  # 「20 日最高收盤」
DROP = 0.10                  # 主定義：A1
ALT_DROP = 0.15              # 次要定義：A2
COOLDOWN = 20                # 同一檔事件後幾個交易日內不再計入
LIMIT_MOVE = 0.105           # 單日漲跌超過漲跌幅限制視為資料斷點
MARKET_BREAK = 0.30          # 大盤單日漲跌超過這個值視為斷點（拆股）
MARKET_SYMBOL = "0050"
EXCLUDED = frozenset({"2330"})
DATA_START = "2019-01-01"
CLASSES = ("market", "stock", "mixed")
CLASS_LABELS = {"market": "大盤一起跌", "stock": "個股自己跌", "mixed": "介於中間"}
REVENUE_LABELS = {"pos": "營收年增 > 0", "neg": "營收年增 ≤ 0", "none": "沒有營收資料"}


def _absolute(market_at_most: float, stock_above: float) -> Callable[[float, float], str]:
    def rule(stock_ret: float, market_ret: float) -> str:
        if market_ret <= market_at_most:
            return "market"
        if market_ret > stock_above:
            return "stock"
        return "mixed"
    return rule


def _share(market_at_least: float, stock_at_most: float) -> Callable[[float, float], str]:
    def rule(stock_ret: float, market_ret: float) -> str:
        share = market_ret / stock_ret if stock_ret < 0 else 0.0
        if share >= market_at_least:
            return "market"
        if share <= stock_at_most:
            return "stock"
        return "mixed"
    return rule


@dataclass(frozen=True)
class Rule:
    name: str
    text: str
    reason: str
    classify: Callable[[float, float], str]


RULES = (
    Rule("primary", "同期大盤跌 ≥ 5% → 大盤一起跌；同期大盤跌不到 2%（或上漲）→ 個股自己跌；其餘介於中間",
         "0050 的 20 日報酬標準差約 5～6%，跌 5% 接近一個標準差、也是個股門檻（10%）的一半；"
         "跌不到 2% 在正常波動內，可視為大盤沒有跌。中間地帶不硬分，避免邊界附近的事件把兩類混在一起。",
         _absolute(-0.05, -0.02)),
    Rule("strict", "同期大盤跌 ≥ 7% → 大盤一起跌；同期大盤上漲或持平 → 個股自己跌",
         "主規則兩邊各收緊一點，看結論是否只靠邊界附近的事件。", _absolute(-0.07, 0.0)),
    Rule("share", "大盤跌幅 ÷ 個股跌幅 ≥ 50% → 大盤一起跌；≤ 20% → 個股自己跌",
         "用比例而不是絕對值：個股跌 30% 時大盤跌 5% 只解釋一小部分。", _share(0.5, 0.2)),
)
PRIMARY_RULE = "primary"


# ---------------------------------------------------------------- 資料
@dataclass
class Bar:
    date: str
    open: float
    high: float
    low: float
    close: float
    volume: float


class _ReadOnlyDB:
    """只給 bot.ex_rights.load_events 與 swing_backtest.load_revenue 用的 .conn 外殼。"""

    def __init__(self, path: Path):
        self.conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
        self.conn.row_factory = sqlite3.Row

    def close(self) -> None:
        self.conn.close()


def load(db_path: Path, symbols: Sequence[str], *, start: str = DATA_START, end: str = VALID[1]) -> dict:
    """唯讀讀取：{"series": {代號: Series}, "market": Series, "revenue": {代號: [(可用日, 年增率)]}}。"""
    from bot.ex_rights import load_events
    from bot.swing_backtest import load_revenue
    wanted = sorted(set(symbols) - EXCLUDED - {MARKET_SYMBOL})
    db = _ReadOnlyDB(db_path)
    try:
        series = {}
        for sym in wanted + [MARKET_SYMBOL]:
            rows = db.conn.execute(
                "SELECT date, open, high, low, close, volume FROM price_history WHERE symbol = ? AND close > 0 "
                "AND date >= ? AND date <= ? ORDER BY date", (sym, start, end)).fetchall()
            bars = [Bar(str(r[0])[:10], *(float(v) if v is not None else 0.0 for v in r[1:])) for r in rows]
            if not bars:
                continue
            events = load_events(db, sym, start=start, end=end)
            series[sym] = build_series(sym, bars, events)
        revenue = load_revenue(db, wanted)
    finally:
        db.close()
    market = series.pop(MARKET_SYMBOL, None)
    if market is None:
        raise ValueError(f"資料庫沒有 {MARKET_SYMBOL} 的日 K")
    return dict(series=series, market=market, revenue=revenue)


# ---------------------------------------------------------------- 大盤
def market_levels(market: Series) -> Dict[str, float]:
    """{日期: 水準}。單日漲跌 ≥ MARKET_BREAK 視為斷點，報酬記 0。"""
    out: Dict[str, float] = {}
    level = 1.0
    for k, date in enumerate(market.dates):
        if k > 0 and market.close[k - 1] > 0:
            r = market.close[k] / market.close[k - 1] - 1.0
            if abs(r) < MARKET_BREAK:
                level *= 1.0 + r
        out[date] = level
    return out


def equal_weight_levels(series: Dict[str, Series]) -> Dict[str, float]:
    """名單等權指數（敏感度用）：每天把當天與前一天都有收盤的標的日報酬平均後累乘。"""
    daily: Dict[str, list] = {}
    for s in series.values():
        for k in range(1, len(s.dates)):
            r = s.close[k] / s.close[k - 1] - 1.0
            if abs(r) < MARKET_BREAK:
                daily.setdefault(s.dates[k], []).append(r)
    out, level = {}, 1.0
    for date in sorted(daily):
        level *= 1.0 + st.mean(daily[date])
        out[date] = level
    return out


# ---------------------------------------------------------------- 事件
@dataclass
class Event:
    symbol: str
    date: str
    index: int
    peak_date: str
    stock_ret: float             # 下跌期間個股報酬（負值）
    market_ret: float            # 同期間大盤報酬
    yoy: Optional[float] = None  # 事件日已知的最近一期營收年增率
    returns: Optional[dict] = None   # {h: 報酬}；算不出來的 h 不放

    def segment(self) -> Optional[str]:
        if TRAIN[0] <= self.date <= TRAIN[1]:
            return "train"
        if VALID[0] <= self.date <= VALID[1]:
            return "valid"
        return None


def _broken(s: Series, first: int, last: int) -> bool:
    """first+1..last 之間任一天還原後收盤對收盤漲跌超過漲跌幅限制。"""
    return any(abs(s.close[k] / s.close[k - 1] - 1.0) > LIMIT_MOVE for k in range(max(first + 1, 1), last + 1))


def known_yoy(revenue: Sequence[tuple], date: str) -> Optional[float]:
    """date 收盤時已知的最近一期營收年增率；revenue 是依可用日排序的 [(可用日, 年增率)]。"""
    k = bisect.bisect_right([r[0] for r in revenue], date)
    return float(revenue[k - 1][1]) if k else None


def forward_return(s: Series, i: int, h: int) -> Optional[float]:
    """i 的次一交易日開盤買、第 i+h 個交易日收盤賣；超出資料或期間有斷點時回傳 None。"""
    if i + h >= len(s.dates) or s.open[i + 1] <= 0:
        return None
    if abs(s.open[i + 1] / s.close[i] - 1.0) > LIMIT_MOVE or _broken(s, i, i + h):
        return None
    return s.close[i + h] / s.open[i + 1] - 1.0


def find_events(s: Series, levels: Dict[str, float], *, drop: float = DROP, window: int = WINDOW,
                cooldown: int = COOLDOWN, revenue: Sequence[tuple] = (), horizons: Sequence[int] = HORIZONS,
                counters: Optional[dict] = None) -> list:
    """一檔股票的大跌事件（只依事件日收盤以前的資料判斷是否成立與分類）。"""
    events = []
    skip_until = -1
    for i in range(window - 1, len(s.dates)):
        if i <= skip_until:
            continue
        lo = i - window + 1
        top = max(s.close[lo:i + 1])
        if s.close[i] / top - 1.0 > -drop + 1e-12:
            continue
        p = max(k for k in range(lo, i + 1) if s.close[k] == top)
        date, peak = s.dates[i], s.dates[p]
        if date not in levels or peak not in levels:
            if counters is not None:
                counters["no_market"] = counters.get("no_market", 0) + 1
            continue
        if _broken(s, p, i):
            if counters is not None:
                counters["data_break"] = counters.get("data_break", 0) + 1
            continue
        ev = Event(s.symbol, date, i, peak, s.close[i] / s.close[p] - 1.0, levels[date] / levels[peak] - 1.0,
                   yoy=known_yoy(revenue, date))
        ev.returns = {h: r for h in horizons if (r := forward_return(s, i, h)) is not None}
        events.append(ev)
        skip_until = i + cooldown
    return events


def all_events(data: dict, levels: Dict[str, float], *, drop: float = DROP, counters: Optional[dict] = None) -> list:
    out = []
    for sym in sorted(data["series"]):
        out.extend(find_events(data["series"][sym], levels, drop=drop,
                               revenue=data["revenue"].get(sym, []), counters=counters))
    return out


def revenue_group(yoy: Optional[float]) -> str:
    if yoy is None:
        return "none"
    return "pos" if yoy > 0 else "neg"


# ---------------------------------------------------------------- 統計
def percentile(xs: Sequence[float], q: float) -> float:
    ys = sorted(xs)
    if len(ys) == 1:
        return ys[0]
    pos = q * (len(ys) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(ys) - 1)
    return ys[lo] + (ys[hi] - ys[lo]) * (pos - lo)


def _clustered_t(a: Sequence[tuple], b: Sequence[tuple] = ()) -> Optional[float]:
    """平均數（或 a − b 平均數差）的 t 值，標準誤以「月」為群聚（cluster-robust）。

    同一個月的事件視為相關：每月把 (x − 組平均) ÷ 組件數加總（b 組取負號），
    變異數 = G/(G−1) × Σ 月加總²，G 是有事件的月數。兩組同一個月的事件也在同一群，所以兩組之間的相關有算進去。
    """
    groups = [(list(a), 1.0)] + ([(list(b), -1.0)] if b else [])
    if any(not rows for rows, _ in groups):
        return None
    est = 0.0
    sums: Dict[str, float] = {}
    for rows, sign in groups:
        mean = st.mean(x for _, x in rows)
        est += sign * mean
        for date, x in rows:
            sums[date[:7]] = sums.get(date[:7], 0.0) + sign * (x - mean) / len(rows)
    g = len(sums)
    if g < 3:
        return None
    var = g / (g - 1) * sum(v * v for v in sums.values())
    return est / math.sqrt(var) if var > 0 else None


def summarize(pairs: Sequence[tuple]) -> dict:
    """pairs: [(事件日, 報酬)] → 件數、事件日數、月數、平均、中位數、勝率、第 10 百分位（%）、以月群聚的 t 值。"""
    if not pairs:
        return dict(n=0)
    xs = [x for _, x in pairs]
    per_date = Counter(d for d, _ in pairs)
    return dict(n=len(xs), dates=len(per_date), months=len({d[:7] for d in per_date}),
                max_per_date=max(per_date.values()),
                mean=100 * st.mean(xs), median=100 * st.median(xs), win=100 * sum(x > 0 for x in xs) / len(xs),
                p10=100 * percentile(xs, 0.10), t_month=_clustered_t(pairs))


def difference(a: Sequence[tuple], b: Sequence[tuple]) -> dict:
    """兩組事件平均報酬的差（a − b，百分點）與以月群聚的 t 值。"""
    if not a or not b:
        return dict(diff=None, t_month=None)
    return dict(diff=100 * (st.mean(x for _, x in a) - st.mean(x for _, x in b)), t_month=_clustered_t(a, b))


def _pairs(events: Sequence[Event], h: int) -> list:
    return [(e.date, e.returns[h]) for e in events if h in e.returns]


def tabulate(events: Sequence[Event], rule: Rule, *, by_revenue: bool = False) -> dict:
    """{segment: {group: {h: summary}}, "diff": {segment: {h: ...}}}；group 為類別或「類別|營收」。"""
    out: dict = {"train": {}, "valid": {}, "diff": {"train": {}, "valid": {}}}
    grouped: Dict[tuple, list] = {}
    for e in events:
        seg = e.segment()
        if seg is None:
            continue
        cls = rule.classify(e.stock_ret, e.market_ret)
        key = f"{cls}|{revenue_group(e.yoy)}" if by_revenue else cls
        grouped.setdefault((seg, key), []).append(e)
        grouped.setdefault((seg, "all"), []).append(e)
    for (seg, key), evs in grouped.items():
        out[seg][key] = {str(h): summarize(_pairs(evs, h)) for h in HORIZONS}
    for seg in ("train", "valid"):
        for h in HORIZONS:
            if by_revenue:
                for cls in ("market", "stock"):
                    out["diff"][seg][f"{cls}:{h}"] = difference(
                        _pairs(grouped.get((seg, f"{cls}|pos"), []), h),
                        _pairs(grouped.get((seg, f"{cls}|neg"), []), h))
            else:
                out["diff"][seg][str(h)] = difference(_pairs(grouped.get((seg, "market"), []), h),
                                                      _pairs(grouped.get((seg, "stock"), []), h))
    return out


# ---------------------------------------------------------------- 執行
def evaluate(data: dict) -> dict:
    levels = market_levels(data["market"])
    ew = equal_weight_levels(data["series"])
    counters: dict = {}
    main = all_events(data, levels, counters=counters)
    alt = all_events(data, levels, drop=ALT_DROP)
    ew_events = all_events(data, ew)
    rules = {r.name: r for r in RULES}
    primary = rules[PRIMARY_RULE]
    result = dict(
        params=dict(horizons=list(HORIZONS), window=WINDOW, drop=DROP, alt_drop=ALT_DROP, cooldown=COOLDOWN,
                    limit_move=LIMIT_MOVE, market=MARKET_SYMBOL, train=list(TRAIN), valid=list(VALID),
                    excluded=sorted(EXCLUDED)),
        rules=[dict(name=r.name, text=r.text, reason=r.reason) for r in RULES],
        symbols=len(data["series"]),
        data_end=max(s.dates[-1] for s in data["series"].values()) if data["series"] else "",
        skipped=counters,
        events=len(main),
        by_rule={r.name: tabulate(main, r) for r in RULES},
        by_revenue=tabulate(main, primary, by_revenue=True),
        alt_drop=tabulate(alt, primary),
        ew_market=tabulate(ew_events, primary),
        market_moves=_market_moves(main, primary),
    )
    return result


def _market_moves(events: Sequence[Event], rule: Rule) -> dict:
    """各類事件下跌期間的個股、大盤報酬中位數（%），說明分類實際分出了什麼。"""
    out: dict = {}
    for seg in ("train", "valid"):
        for cls in CLASSES:
            evs = [e for e in events if e.segment() == seg and rule.classify(e.stock_ret, e.market_ret) == cls]
            if evs:
                out[f"{seg}|{cls}"] = dict(n=len(evs), stock=100 * st.median(e.stock_ret for e in evs),
                                           market=100 * st.median(e.market_ret for e in evs),
                                           pos_yoy=sum(1 for e in evs if e.yoy is not None and e.yoy > 0),
                                           known_yoy=sum(1 for e in evs if e.yoy is not None))
    return out


# ---------------------------------------------------------------- 報告
def _fmt(x: Optional[float], digits: int = 1, sign: bool = True) -> str:
    if x is None:
        return "—"
    return f"{x:+.{digits}f}" if sign else f"{x:.{digits}f}"


def _table(block: dict, groups: Sequence[tuple]) -> list:
    lines = ["| 類別 | 天數 | 件數 | 事件日 | 月數 | 平均 | 中位數 | 勝率 | 最差 10% | t（月） |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for key, label in groups:
        for h in HORIZONS:
            s = block.get(key, {}).get(str(h), {"n": 0})
            if not s.get("n"):
                lines.append(f"| {label} | {h} | 0 | | | | | | | |")
                continue
            lines.append(f"| {label} | {h} | {s['n']} | {s['dates']} | {s['months']} | {_fmt(s['mean'])}% | "
                         f"{_fmt(s['median'])}% | {_fmt(s['win'], 0, False)}% | {_fmt(s['p10'])}% | "
                         f"{_fmt(s['t_month'], 2)} |")
    return lines


def _diff_table(diff: dict, keys: Sequence[tuple]) -> list:
    lines = ["| 比較 | 段 | " + " | ".join(f"{h} 日" for h in HORIZONS) + " |",
             "|---|---|" + "---|" * len(HORIZONS)]
    for prefix, label in keys:
        for seg, seg_label in (("train", "決定段"), ("valid", "驗證段")):
            cells = []
            for h in HORIZONS:
                d = diff[seg].get(f"{prefix}{h}", {})
                cells.append(f"{_fmt(d.get('diff'))}（t {_fmt(d.get('t_month'), 2)}）" if d.get("diff") is not None
                             else "—")
            lines.append(f"| {label} | {seg_label} | " + " | ".join(cells) + " |")
    return lines


def render(result: dict) -> str:
    p = result["params"]
    out = [
        "# 個股大跌分類：大盤一起跌 vs 個股自己跌（自動產生的結果表）",
        "",
        f"- 名單：{result['symbols']} 檔（`config/backtest_universe.json`，排除 {', '.join(p['excluded'])}）；"
        f"大盤：{p['market']}；資料到 {result['data_end']}。",
        f"- 事件：收盤距 {p['window']} 日最高收盤跌 ≥ {100 * p['drop']:.0f}%，同一檔 {p['cooldown']} 個交易日內只算第一次；"
        f"共 {result['events']} 件（含兩段以外）；略過：{json.dumps(result['skipped'], ensure_ascii=False)}。",
        f"- 決定段 {p['train'][0]}～{p['train'][1]}；驗證段 {p['valid'][0]}～{p['valid'][1]}（以事件日判斷）。",
        "- 報酬：次一交易日開盤買、第 h 個交易日收盤，除權息還原，未扣費稅；「t（月）」的標準誤以月為群聚，有效樣本接近月數；60 日的持有期跨月重疊，t 值仍偏高。",
        "",
        "## 分類規則",
        "",
    ]
    for r in result["rules"]:
        out.append(f"- `{r['name']}`：{r['text']}。理由：{r['reason']}")
    out += ["", "## 各類事件下跌期間的報酬中位數（主規則）", "",
            "| 段 | 類別 | 件數 | 個股 | 0050 | 營收已知 | 其中年增 > 0 |", "|---|---|---|---|---|---|---|"]
    for key, m in result["market_moves"].items():
        seg, cls = key.split("|")
        out.append(f"| {'決定段' if seg == 'train' else '驗證段'} | {CLASS_LABELS[cls]} | {m['n']} | "
                   f"{_fmt(m['stock'])}% | {_fmt(m['market'])}% | {m['known_yoy']} | {m['pos_yoy']} |")
    groups = [("market", CLASS_LABELS["market"]), ("stock", CLASS_LABELS["stock"]),
              ("mixed", CLASS_LABELS["mixed"]), ("all", "全部事件")]
    for seg, seg_label in (("train", "決定段"), ("valid", "驗證段")):
        out += ["", f"## 主規則：{seg_label}", ""] + _table(result["by_rule"][PRIMARY_RULE][seg], groups)
    out += ["", "## 主規則：大盤一起跌 − 個股自己跌（平均報酬差，百分點）", ""]
    out += _diff_table(result["by_rule"][PRIMARY_RULE]["diff"], [("", "大盤 − 個股")])
    out += ["", "## 營收條件（主規則）", ""]
    rev_groups = [(f"{c}|{g}", f"{CLASS_LABELS[c]}／{REVENUE_LABELS[g]}") for c in ("market", "stock")
                  for g in ("pos", "neg", "none")]
    for seg, seg_label in (("train", "決定段"), ("valid", "驗證段")):
        out += ["", f"### {seg_label}", ""] + _table(result["by_revenue"][seg], rev_groups)
    out += ["", "### 營收年增 > 0 − 營收年增 ≤ 0（平均報酬差，百分點）", ""]
    out += _diff_table(result["by_revenue"]["diff"], [("market:", "大盤一起跌"), ("stock:", "個股自己跌")])
    out += ["", "## 敏感度（事先列好，全部列出）", "",
            "每列是「大盤一起跌 − 個股自己跌」的平均報酬差（百分點）與以月為單位的 t。", ""]
    sens = [(f"規則 `{r['name']}`", result["by_rule"][r["name"]]["diff"]) for r in result["rules"]]
    sens += [(f"主規則、跌 ≥ {100 * p['alt_drop']:.0f}%", result["alt_drop"]["diff"]),
             ("主規則、大盤改用 60 檔等權指數", result["ew_market"]["diff"])]
    out += ["| 變化 | 段 | " + " | ".join(f"{h} 日" for h in HORIZONS) + " |",
            "|---|---|" + "---|" * len(HORIZONS)]
    for label, diff in sens:
        for seg, seg_label in (("train", "決定段"), ("valid", "驗證段")):
            cells = []
            for h in HORIZONS:
                d = diff[seg].get(str(h), {})
                cells.append(f"{_fmt(d.get('diff'))}（t {_fmt(d.get('t_month'), 2)}）" if d.get("diff") is not None
                             else "—")
            lines = f"| {label} | {seg_label} | " + " | ".join(cells) + " |"
            out.append(lines)
    out += ["", "### 敏感度的件數（大盤一起跌／個股自己跌，20 日）", "",
            "| 變化 | 決定段 | 驗證段 |", "|---|---|---|"]
    blocks = [(f"規則 `{r['name']}`", result["by_rule"][r["name"]]) for r in result["rules"]]
    blocks += [(f"主規則、跌 ≥ {100 * p['alt_drop']:.0f}%", result["alt_drop"]),
               ("主規則、大盤改用 60 檔等權指數", result["ew_market"])]
    for label, block in blocks:
        cells = []
        for seg in ("train", "valid"):
            m = block[seg].get("market", {}).get("20", {}).get("n", 0)
            s = block[seg].get("stock", {}).get("20", {}).get("n", 0)
            cells.append(f"{m}／{s}")
        out.append(f"| {label} | " + " | ".join(cells) + " |")
    return "\n".join(out) + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    from bot.backtest_universe import load_universe
    from bot.cli_encoding import configure_console
    configure_console()
    parser = argparse.ArgumentParser(description="個股大跌分類（大盤一起跌／個股自己跌）與之後報酬")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="讀 config/backtest_universe.json 的專案根目錄")
    parser.add_argument("--db", type=Path, default=None, help="資料庫路徑（唯讀開啟），預設 <root>/data/stock.db")
    parser.add_argument("--out-dir", type=Path, default=Path("work/crash-classification"))
    args = parser.parse_args(argv)
    root = args.root.resolve()
    symbols = load_universe(root / "config" / "backtest_universe.json")
    data = load(args.db or root / "data" / "stock.db", symbols)
    result = evaluate(data)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "results.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    text = render(result)
    (args.out_dir / "tables.md").write_text(text, encoding="utf-8", newline="\n")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
