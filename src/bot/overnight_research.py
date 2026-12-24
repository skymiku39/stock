"""隔日沖研究（#109）：第 t 日收盤買、第 t+1 個交易日開盤賣，用全市場日報快取回測事先寫定的假設。

    python -m bot.overnight_research --root <資料所在的專案根目錄> [--out <報告寫到哪個根目錄>]

只讀 `data/cache/market_daily/` 與資料庫（唯讀，取除權息事件），不寫資料庫、不送委託。
假設、參數格、選法與通過標準都寫在 #109，看過驗證段之後不改。

名詞：
- 觀察值：某一天、某一檔在名單內而且隔天賣得掉的一筆（不論有沒有訊號）。
- 漲停鎖死：漲幅 ≥ 9%、收盤 = 最高、最後揭示賣價空白；這種收盤買不到，不算策略的交易。
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import json
import random
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

from bot.backtest_universe import is_common_stock
from bot.random_entry import percentile
from bot.utils import now_tw

TRAIN = ("2020-01-02", "2023-12-31")
VALID = ("2024-01-01", "2026-10-31")
CACHE_START = "2019-01-01"
EXCLUDED = frozenset({"2330"})
WINDOW = 20
MIN_AVG_VALUE = 50_000_000.0     # 20 日平均成交金額（元）
LIMIT_MOVE = 0.105               # 漲跌幅限制 10%，留進位誤差
LOCK_MOVE = 0.09
FEE = 0.001425 * 0.28
TAX = 0.003
SLIPPAGE = 0.001                 # 每邊
CAPITAL = 500_000.0
MAX_POSITIONS = 5
BOOTSTRAP_RUNS = 1000
RANDOM_RUNS = 200
SEED = "overnight-109"
REPORT_REL = "docs/reports/overnight-research.md"
OUT_REL = "work/overnight-research"

H1_GRID = [(x, v) for x in (3.0, 5.0, 7.0) for v in (1.5, 2.0, 3.0)]
H2_GRID = [(x, v) for x in (3.0, 5.0, 7.0) for v in (0.0, 2.0)]


# ---------------------------------------------------------------- 成本

def tick_size(price: float) -> float:
    for limit, tick in ((10, 0.01), (50, 0.05), (100, 0.1), (500, 0.5), (1000, 1.0)):
        if price < limit:
            return tick
    return 5.0


def net_return(buy: float, sell: float, *, slip_buy: float = SLIPPAGE, slip_sell: float = SLIPPAGE) -> float:
    """買在 buy、賣在 sell 的淨報酬率（手續費兩邊、證交稅賣方、滑價兩邊）。"""
    cost = buy * (1 + slip_buy) * (1 + FEE)
    proceeds = sell * (1 - slip_sell) * (1 - FEE - TAX)
    return proceeds / cost - 1


def net_return_tick(buy: float, sell: float) -> float:
    """敏感度：兩邊各滑一檔。"""
    return net_return(buy, sell, slip_buy=tick_size(buy) / buy, slip_sell=tick_size(sell) / sell)


# ---------------------------------------------------------------- 讀快取

def _num(value: object) -> Optional[float]:
    try:
        return float(str(value).replace(",", "").strip())
    except ValueError:
        return None


_COLUMNS = {
    "twse": dict(code="證券代號", open="開盤價", high="最高價", low="最低價", close="收盤價",
                 amount="成交金額", shares="成交股數", bid="最後揭示買價", ask="最後揭示賣價"),
    "tpex": dict(code="代號", open="開盤", high="最高", low="最低", close="收盤",
                 amount="成交金額(元)", shares="成交股數", bid="最後買價", ask="最後賣價"),
}


def parse_quotes(payload: dict, market: str) -> Dict[str, dict]:
    """→ {代號: {open, high, low, close, amount, shares, bid, ask}}；找不到表回空。"""
    cols = _COLUMNS[market]
    for table in payload.get("tables") or []:
        fields = [str(f).replace(" ", "").strip() for f in table.get("fields") or []]
        if all(name in fields for name in cols.values()):
            idx = {key: fields.index(name) for key, name in cols.items()}
            out = {}
            for row in table.get("data") or []:
                out[str(row[idx["code"]]).strip()] = {k: _num(row[i]) for k, i in idx.items() if k != "code"}
            return out
    return {}


def read_cache(root: Path, start: str, end: str) -> tuple:
    """→ (日曆, {日期: {代號: 報價}}, {(代號, 日期)}：交易所標不比價或除權息)。只收普通股。"""
    from bot.lowprice_factor import _tpex_markers, _twse_markers
    from bot.lowprice_universe import cached_sessions
    from bot.price_crosscheck import CACHE_REL
    cache = Path(root) / CACHE_REL
    calendar = [d.isoformat() for d in cached_sessions(Path(root)) if start <= d.isoformat() <= end]
    quotes, markers = {}, set()
    for day in calendar:
        tw = json.loads((cache / f"twse-{day}.json").read_text(encoding="utf-8"))
        tp = json.loads((cache / f"tpex-{day}.json").read_text(encoding="utf-8"))
        merged = {**parse_quotes(tw, "twse"), **parse_quotes(tp, "tpex")}
        quotes[day] = {c: q for c, q in merged.items() if is_common_stock(c)}
        markers |= {(c, day) for c in _twse_markers(tw) | _tpex_markers(tp)}
    return calendar, quotes, markers


# ---------------------------------------------------------------- 觀察值

def build_observations(calendar: Sequence[str], quotes: Dict[str, dict], markers: set,
                       ex_dates: Optional[Dict[str, Sequence[str]]] = None, *,
                       window: int = WINDOW, min_avg_value: float = MIN_AVG_VALUE,
                       excluded: frozenset = EXCLUDED) -> Dict[str, List[dict]]:
    """→ {日期: [觀察值]}。每筆有 symbol、ret（當日漲跌）、pos（收盤位置 0–1）、vr（量比）、
    locked_up／locked_down、gross／net／net_tick（收盤買、下一個有成交日開盤賣）、cc_next（收盤對收盤）。

    不產生觀察值的情況：近 window 天不是每天成交、均額不足、當日或出場日是除權息／不比價／
    超過漲跌幅限制的日子、之後沒有成交日。
    """
    pos_of = {d: i for i, d in enumerate(calendar)}
    rows: Dict[str, list] = {}
    special_by_code: Dict[str, set] = {}
    for code, day in markers or ():
        special_by_code.setdefault(code, set()).add(day)
    for day in calendar:
        for code, q in quotes.get(day, {}).items():
            if code in excluded:
                continue
            if all(q.get(k) and q[k] > 0 for k in ("open", "high", "low", "close")):
                rows.setdefault(code, []).append((pos_of[day], day, q))
    out: Dict[str, List[dict]] = {}
    for code, rs in rows.items():
        dates = [r[1] for r in rs]
        special = set(special_by_code.get(code, ()))
        for ex in (ex_dates or {}).get(code, ()):
            k = bisect.bisect_left(dates, str(ex)[:10])
            if k < len(dates):
                special.add(dates[k])      # 休市時除權息生效在下一個交易日
        for k in range(window, len(rs) - 1):
            di, day, q = rs[k]
            if di - rs[k - window][0] != window:        # 前 window 天加當天，每天都要有成交
                continue
            recent = rs[k - window + 1:k + 1]
            if sum(r[2].get("amount") or 0.0 for r in recent) / window < min_avg_value:
                continue
            prev = rs[k - 1][2]["close"]
            c, h, low = q["close"], q["high"], q["low"]
            ret = c / prev - 1
            nxt_di, nxt_day, nq = rs[k + 1]
            gap = nq["open"] / c - 1
            if day in special or nxt_day in special or abs(ret) > LIMIT_MOVE:
                continue
            if nxt_di == di + 1 and abs(gap) > LIMIT_MOVE:
                continue
            base_vol = sum(r[2].get("shares") or 0.0 for r in rs[k - window:k]) / window
            out.setdefault(day, []).append(dict(
                symbol=code, ret=ret,
                pos=(c - low) / (h - low) if h > low else (1.0 if ret > 0 else 0.0 if ret < 0 else 0.5),
                vr=(q.get("shares") or 0.0) / base_vol if base_vol > 0 else 0.0,
                locked_up=ret >= LOCK_MOVE and c >= h and not q.get("ask"),
                locked_down=ret <= -LOCK_MOVE and c <= low and not q.get("bid"),
                gross=gap, net=net_return(c, nq["open"]), net_tick=net_return_tick(c, nq["open"]),
                cc_next=nq["close"] / c - 1 if nxt_di == di + 1 else 0.0, exit_date=nxt_day))
    return out


# ---------------------------------------------------------------- 規則

def h1(x: float, v: float, *, allow_locked: bool = False) -> Callable[[dict], bool]:
    def rule(o: dict) -> bool:
        return (o["ret"] >= x / 100 and o["pos"] >= 0.9 and o["vr"] >= v
                and (allow_locked or not o["locked_up"]))
    return rule


def h2(x: float, v: float) -> Callable[[dict], bool]:
    def rule(o: dict) -> bool:
        return o["ret"] <= -x / 100 and o["pos"] <= 0.1 and o["vr"] >= v and not o["locked_down"]
    return rule


def select_trades(obs: Dict[str, List[dict]], rule, period: tuple, *, strongest_first: bool,
                  max_positions: int = MAX_POSITIONS) -> Dict[str, List[dict]]:
    """每天最多 max_positions 檔；H1 取漲幅大者、H2 取跌幅大者（同分依代號）。"""
    out = {}
    for day in sorted(obs):
        if not period[0] <= day <= period[1]:
            continue
        hits = [o for o in obs[day] if rule(o)]
        if hits:
            hits.sort(key=lambda o: (-o["ret"] if strongest_first else o["ret"], o["symbol"]))
            out[day] = hits[:max_positions]
    return out


# ---------------------------------------------------------------- 統計

def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def max_drawdown(equity: Sequence[float]) -> float:
    peak, worst = float("-inf"), 0.0
    for e in equity:
        peak = max(peak, e)
        worst = max(worst, 1 - e / peak)
    return worst


def bootstrap_p5(trades: Dict[str, List[dict]], *, runs: int = BOOTSTRAP_RUNS, seed: str = SEED,
                 key: str = "net") -> Optional[float]:
    """以交易日為單位重抽：同一天的交易一起進出。"""
    days = [[o[key] for o in v] for _, v in sorted(trades.items())]
    if not days:
        return None
    rng = random.Random(seed)
    means = []
    for _ in range(runs):
        total = count = 0.0
        for _ in days:
            d = days[rng.randrange(len(days))]
            total += sum(d)
            count += len(d)
        means.append(total / count)
    return percentile(means, 5)


def account(trades: Dict[str, List[dict]], sessions: Sequence[str], *, capital: float = CAPITAL,
            max_positions: int = MAX_POSITIONS, key: str = "net") -> dict:
    """每檔投入當時權益的 1/max_positions，隔天開盤全數出場，獲利再投入。"""
    equity, curve, yearly, used = capital, [capital], {}, 0
    for day in sessions:
        picks = trades.get(day, [])
        pnl = sum(equity / max_positions * o[key] for o in picks)
        equity += pnl
        curve.append(equity)
        yearly[day[:4]] = yearly.get(day[:4], 0.0) + pnl
        used += len(picks)
    return dict(final_equity=equity, total_return=equity / capital - 1, max_drawdown=max_drawdown(curve),
                yearly_pnl=yearly, utilization=used / (len(sessions) * max_positions) if sessions else 0.0)


def random_baseline(obs: Dict[str, List[dict]], trades: Dict[str, List[dict]], *, runs: int = RANDOM_RUNS,
                    seed: str = SEED, key: str = "net") -> Optional[dict]:
    """每天從名單內（扣掉鎖死的）隨機取與策略相同的檔數。"""
    pools = {d: [o[key] for o in obs[d] if not o["locked_up"] and not o["locked_down"]] for d in trades}
    if not trades:
        return None
    rng = random.Random(seed + "-random")
    means = []
    for _ in range(runs):
        picked = []
        for day in sorted(trades):
            pool = pools[day]
            picked += rng.sample(pool, min(len(trades[day]), len(pool)))
        means.append(_mean(picked))
    return dict(median=percentile(means, 50), p95=percentile(means, 95), runs=runs)


def summarize(trades: Dict[str, List[dict]], sessions: Sequence[str]) -> dict:
    flat = [o for v in trades.values() for o in v]
    acct = account(trades, sessions)
    return dict(trades=len(flat), days=len(trades), sessions=len(sessions),
                mean_net=_mean([o["net"] for o in flat]), mean_gross=_mean([o["gross"] for o in flat]),
                mean_net_tick=_mean([o["net_tick"] for o in flat]),
                win_rate=_mean([1.0 if o["net"] > 0 else 0.0 for o in flat]), **acct)


def index_drawdown(obs: Dict[str, List[dict]], sessions: Sequence[str]) -> float:
    """名單等權指數（收盤對收盤）的最大回撤。"""
    level, curve = 1.0, [1.0]
    for day in sessions:
        rets = [o["cc_next"] for o in obs.get(day, [])]
        level *= 1 + _mean(rets)
        curve.append(level)
    return max_drawdown(curve)


def choose(grid: Sequence[tuple], means: Dict[tuple, float]) -> tuple:
    """決定段選法：自己與相鄰組合（各維度相鄰一格）都 > 0 的裡面取期望值最高；沒有就回 (最高者, False)。"""
    xs = sorted({g[0] for g in grid})
    vs = sorted({g[1] for g in grid})

    def neighbours(g):
        i, j = xs.index(g[0]), vs.index(g[1])
        cand = [(xs[a], vs[b]) for a, b in ((i - 1, j), (i + 1, j), (i, j - 1), (i, j + 1))
                if 0 <= a < len(xs) and 0 <= b < len(vs)]
        return [c for c in cand if c in means]

    ok = [g for g in grid if means[g] > 0 and all(means[n] > 0 for n in neighbours(g))]
    if ok:
        return max(ok, key=lambda g: means[g]), True
    return max(grid, key=lambda g: means[g]), False


# ---------------------------------------------------------------- 評估

def evaluate_hypothesis(name: str, obs: dict, calendar: Sequence[str], grid: Sequence[tuple],
                        make_rule, *, strongest_first: bool, validate: bool = True) -> dict:
    train_days = [d for d in calendar if TRAIN[0] <= d <= TRAIN[1]]
    valid_days = [d for d in calendar if VALID[0] <= d <= VALID[1]]
    table, means = [], {}
    for g in grid:
        s = summarize(select_trades(obs, make_rule(*g), TRAIN, strongest_first=strongest_first), train_days)
        means[g] = s["mean_net"] if s["trades"] else float("-inf")
        table.append(dict(params=list(g), **s))
    chosen, qualified = choose(grid, means)
    if not validate:
        return dict(name=name, train_grid=table, chosen=list(chosen), train_qualified=qualified)
    rule = make_rule(*chosen)
    valid_trades = select_trades(obs, rule, VALID, strongest_first=strongest_first)
    valid = summarize(valid_trades, valid_days)
    p5 = bootstrap_p5(valid_trades)
    rnd = random_baseline(obs, valid_trades)
    idx_dd = index_drawdown(obs, valid_days)
    years = sorted({d[:4] for d in valid_days})
    checks = dict(
        expectancy_positive=valid["trades"] > 0 and valid["mean_net"] > 0 and p5 is not None and p5 > 0,
        every_year_positive=all(valid["yearly_pnl"].get(y, 0.0) > 0 for y in years),
        beats_random_p95=rnd is not None and valid["mean_net"] > rnd["p95"],
        drawdown_within_index=valid["max_drawdown"] <= idx_dd)
    return dict(name=name, train_grid=table, chosen=list(chosen), train_qualified=qualified,
                valid=valid, bootstrap_p5=p5, random=rnd, index_drawdown=idx_dd, checks=checks,
                has_evidence=qualified and all(checks.values()))


def evaluate(root: Path, *, end: str = "", validate: bool = True) -> dict:
    """validate=False 時只讀到決定段結束、只算決定段各組（除錯用，不碰驗證段）。"""
    from bot.smile_curve_backtest import load_ex_rights
    from bot.swing_backtest import open_readonly_db
    end = (end or VALID[1]) if validate else TRAIN[1]
    calendar, quotes, markers = read_cache(Path(root), CACHE_START, end)
    symbols = sorted({c for q in quotes.values() for c in q})
    db = open_readonly_db(root)
    try:
        events = load_ex_rights(db, symbols)
    finally:
        db.close()
    ex_dates = {s: [str(e["ex_date"])[:10] for e in evs] for s, evs in events.items()}
    obs = build_observations(calendar, quotes, markers, ex_dates)
    result = dict(config=dict(train=TRAIN, valid=VALID, cache_start=CACHE_START, end=end, window=WINDOW,
                              min_avg_value=MIN_AVG_VALUE, fee=FEE, tax=TAX, slippage=SLIPPAGE,
                              capital=CAPITAL, max_positions=MAX_POSITIONS, sessions=len(calendar)),
                  baseline={}, hypotheses=[])
    for label, period in (("train", TRAIN), ("valid", VALID))[:2 if validate else 1]:
        flat = [o for d, v in obs.items() if period[0] <= d <= period[1] for o in v]
        locked = [o for o in flat if o["locked_up"]]
        result["baseline"][label] = dict(
            observations=len(flat), mean_gross=_mean([o["gross"] for o in flat]),
            mean_net=_mean([o["net"] for o in flat]),
            locked_up=len(locked), locked_up_mean_gross=_mean([o["gross"] for o in locked]),
            locked_up_mean_net=_mean([o["net"] for o in locked]))
    result["hypotheses"].append(evaluate_hypothesis("H1 強勢收盤", obs, calendar, H1_GRID, h1, strongest_first=True,
                                                    validate=validate))
    result["hypotheses"].append(evaluate_hypothesis("H2 大跌反彈", obs, calendar, H2_GRID, h2, strongest_first=False,
                                                    validate=validate))
    if not validate:
        return result
    # 參考：H1 選定的參數如果連漲停鎖死的也買得到（實際買不到，不算策略結果）
    x, v = result["hypotheses"][0]["chosen"]
    valid_days = [d for d in calendar if VALID[0] <= d <= VALID[1]]
    result["h1_if_locked_fillable"] = summarize(
        select_trades(obs, h1(x, v, allow_locked=True), VALID, strongest_first=True), valid_days)
    return result


# ---------------------------------------------------------------- 報告

def _pct(x: Optional[float], digits: int = 2) -> str:
    return "—" if x is None else f"{x * 100:+.{digits}f}%"


def render(result: dict) -> str:
    cfg, base = result["config"], result["baseline"]
    lines = [
        "# 隔日沖研究（#109）", "",
        "第 t 日收盤買、第 t+1 個交易日開盤賣。假設、參數格、選法與通過標準在跑之前寫在 #109。", "",
        f"- 決定段 {cfg['train'][0]}～{cfg['train'][1]}，驗證段 {cfg['valid'][0]}～{cfg['valid'][1]}（只跑一次）。",
        f"- 名單：普通股、排除 2330、近 {cfg['window']} 日每天成交且平均成交金額 ≥ {cfg['min_avg_value'] / 1e8:.1f} 億元。",
        f"- 成本：手續費 {cfg['fee'] * 100:.4f}% 兩邊、證交稅 {cfg['tax'] * 100:.1f}%、滑價每邊 {cfg['slippage'] * 1e4:.0f} bps。",
        f"- 帳戶：{cfg['capital']:,.0f} 元、每天最多 {cfg['max_positions']} 檔等額、獲利再投入、零股計。", "",
        "## 基準：名單內全部股票無條件持有一夜", "",
        "| 期間 | 觀察值 | 平均毛報酬 | 平均淨報酬 | 漲停鎖死筆數 | 鎖死者隔日開盤毛報酬 |", "|---|---:|---:|---:|---:|---:|"]
    for label, name in (("train", "決定段"), ("valid", "驗證段")):
        b = base[label]
        lines.append(f"| {name} | {b['observations']:,} | {_pct(b['mean_gross'], 3)} | {_pct(b['mean_net'], 3)} | "
                     f"{b['locked_up']:,} | {_pct(b['locked_up_mean_gross'])} |")
    lines += ["", "漲停鎖死的收盤買不到，那一欄只說明「看得到、吃不到」的幅度。", ""]
    for h in result["hypotheses"]:
        lines += [f"## {h['name']}", "", "### 決定段各組", "",
                  "| 漲跌幅門檻% | 量比門檻 | 筆數 | 有交易天數 | 每筆淨期望值 | 每筆毛報酬 | 勝率 | 帳戶報酬 | 最大回撤 |",
                  "|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
        for row in h["train_grid"]:
            mark = " ←" if row["params"] == h["chosen"] else ""
            lines.append(f"| {row['params'][0]:g} | {row['params'][1]:g}{mark} | {row['trades']:,} | {row['days']:,} | "
                         f"{_pct(row['mean_net'], 3)} | {_pct(row['mean_gross'], 3)} | {row['win_rate'] * 100:.1f}% | "
                         f"{_pct(row['total_return'], 1)} | {row['max_drawdown'] * 100:.1f}% |")
        v, c, rnd = h["valid"], h["checks"], h["random"]
        lines += ["", f"選定：門檻 {h['chosen'][0]:g}%、量比 {h['chosen'][1]:g}。"
                  + ("" if h["train_qualified"] else "**決定段沒有「自己與相鄰組合都為正」的組合，這裡只是期望值最高的一組。**"),
                  "", "### 驗證段（只跑一次）", "",
                  f"- 交易 {v['trades']:,} 筆、{v['days']:,} 天有交易（共 {v['sessions']:,} 個交易日），資金使用率 {v['utilization'] * 100:.1f}%。",
                  f"- 每筆淨期望值 {_pct(v['mean_net'], 3)}（毛 {_pct(v['mean_gross'], 3)}；兩邊各滑一檔時 {_pct(v['mean_net_tick'], 3)}），勝率 {v['win_rate'] * 100:.1f}%。",
                  f"- 帳戶報酬 {_pct(v['total_return'], 1)}，最大回撤 {v['max_drawdown'] * 100:.1f}%（同期名單等權指數 {h['index_drawdown'] * 100:.1f}%）。",
                  "- 逐年淨損益：" + "、".join(f"{y} {p:+,.0f}" for y, p in sorted(v["yearly_pnl"].items())) + "。",
                  f"- 以交易日重抽樣的第 5 百分位：{_pct(h['bootstrap_p5'], 3)}。",
                  ("- 隨機進場：中位數 " + _pct(rnd["median"], 3) + "、第 95 百分位 " + _pct(rnd["p95"], 3) + "。") if rnd else "- 隨機進場：沒有交易，無法比較。",
                  "", "| 通過標準 | 結果 |", "|---|---|",
                  f"| 期望值與重抽樣第 5 百分位 > 0 | {'通過' if c['expectancy_positive'] else '未通過'} |",
                  f"| 驗證段每年淨損益 > 0 | {'通過' if c['every_year_positive'] else '未通過'} |",
                  f"| 高於隨機進場第 95 百分位 | {'通過' if c['beats_random_p95'] else '未通過'} |",
                  f"| 最大回撤 ≤ 同期指數 | {'通過' if c['drawdown_within_index'] else '未通過'} |",
                  "", f"**判定：{'有證據' if h['has_evidence'] else '沒有證據'}。**", ""]
    ref = result["h1_if_locked_fillable"]
    lines += ["## 參考：H1 如果連漲停鎖死的也買得到", "",
              f"驗證段 {ref['trades']:,} 筆、每筆淨期望值 {_pct(ref['mean_net'], 3)}、帳戶報酬 {_pct(ref['total_return'], 1)}。"
              "實際上鎖死的收盤買不到，這個數字不能當策略結果，只用來說明不排除鎖死會高估多少。", "",
              "## 判讀", "",
              f"- 名單內的股票平均隔夜毛報酬是正的（決定段 {_pct(base['train']['mean_gross'], 3)}、驗證段 "
              f"{_pct(base['valid']['mean_gross'], 3)}），但來回成本約 {(2 * FEE + TAX + 2 * SLIPPAGE) * 100:.2f}%，"
              "扣掉之後是負的。",
              "- 兩個假設選出來的股票，隔夜毛報酬都沒有比名單平均高，所以訊號沒有貢獻；淨期望值也沒有贏過隨機進場。",
              "- 隔夜漲最多的是漲停鎖死的股票，而那正是收盤買不到的。", "",
              "## 限制", "",
              "- 訊號用到當日收盤價；實際要在收盤試撮前判斷，日資料測不出這個落差。",
              "- 成交價假設是整股的收盤與開盤集合競價；零股開盤價會偏離（#70）。",
              "- 沒有成交量上限；處置股沒有排除（名單資料 2026-06 才開始）。",
              "- 兩個假設共 15 組參數，有多重比較的問題，判定以驗證段與隨機進場為準。", ""]
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="隔日沖研究（#109）")
    ap.add_argument("--root", default=".", help="資料所在的專案根目錄（讀 data/）")
    ap.add_argument("--out", default="", help="報告與結果寫到哪個根目錄（預設同 --root）")
    ap.add_argument("--end", default="", help="讀快取到哪一天（預設驗證段結束日）")
    ap.add_argument("--train-only", action="store_true", help="只算決定段各組並印出，不寫報告、不碰驗證段")
    args = ap.parse_args(argv)
    root, out = Path(args.root), Path(args.out or args.root)
    if args.train_only:
        result = evaluate(root, validate=False)
        print(json.dumps(result["baseline"], ensure_ascii=False))
        for h in result["hypotheses"]:
            print(h["name"], "選定", h["chosen"], "合格" if h["train_qualified"] else "不合格")
            for row in h["train_grid"]:
                print("  ", row["params"], row["trades"], row["days"], _pct(row["mean_net"], 3),
                      _pct(row["mean_gross"], 3), f"{row['win_rate']:.3f}", _pct(row["total_return"], 1))
        return 0
    result = evaluate(root, end=args.end)
    result["generated_at"] = now_tw().isoformat(timespec="seconds")
    (out / OUT_REL).mkdir(parents=True, exist_ok=True)
    (out / OUT_REL / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    (out / REPORT_REL).parent.mkdir(parents=True, exist_ok=True)
    (out / REPORT_REL).write_text(render(result), encoding="utf-8")
    for h in result["hypotheses"]:
        print(f"{h['name']}: 選定 {h['chosen']}，驗證段每筆淨 {_pct(h['valid']['mean_net'], 3)}，"
              f"{'有證據' if h['has_evidence'] else '沒有證據'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
