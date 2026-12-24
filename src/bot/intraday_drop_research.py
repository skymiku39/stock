"""盤中大跌研究（#127）：盤中跌到「前一日收盤 ×(1 − X%)」時買進，當日收盤賣（H3 當沖）或隔日開盤賣（H4 隔日沖）。

    python -m bot.intraday_drop_research --root <資料所在的專案根目錄> [--out <報告寫到哪個根目錄>]

只讀 `data/cache/market_daily/` 與資料庫（唯讀，取除權息事件），不寫資料庫、不送委託。
假設、參數格、選法與通過標準都寫在 #127，看過驗證段之後不改。

名詞：
- 觀察值：某一天、某一檔在名單內而且隔天賣得掉的一筆（不論有沒有觸發）。
- 觸發價 L：前一日收盤 ×(1 − X%)，向下取到合法升降單位；當日最低 ≤ L 算觸發。
- 跳空：開盤已經 ≤ L，這時買在開盤價，不是 L。
- 跌停鎖死：跌幅 ≥ 9%、收盤 = 最低、最後揭示買價空白；收盤賣不掉，當沖被迫留到隔日開盤。
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import json
import math
import random
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from bot.overnight_research import (
    BOOTSTRAP_RUNS, CACHE_START, CAPITAL, EXCLUDED, FEE, LIMIT_MOVE, LOCK_MOVE, MAX_POSITIONS,
    MIN_AVG_VALUE, RANDOM_RUNS, SLIPPAGE, TAX, TRAIN, VALID, WINDOW,
    _mean, _pct, bootstrap_p5, choose, max_drawdown, read_cache, tick_size)
from bot.random_entry import percentile
from bot.utils import now_tw

DAY_TAX = 0.0015                 # 現股當沖證交稅（2020～2026 實際適用）
SEED = "intraday-drop-127"
REPORT_REL = "docs/reports/intraday-drop-research.md"
OUT_REL = "work/intraday-drop-research"
GRID = [(x, g) for x in (3.0, 5.0, 7.0) for g in (0.0, 1.0)]   # g=1：只算盤中跌破（開盤 > L）
EXITS = (("H3 當沖（當日收盤賣）", "close"), ("H4 隔日沖（隔日開盤賣）", "open"))


def floor_tick(price: float) -> float:
    tick = tick_size(price)
    return round(math.floor(price / tick + 1e-9) * tick, 4)


def net(buy: float, sell: float, tax: float, *, slip_buy: float = SLIPPAGE, slip_sell: float = SLIPPAGE) -> float:
    return sell * (1 - slip_sell) * (1 - FEE - tax) / (buy * (1 + slip_buy) * (1 + FEE)) - 1


# ---------------------------------------------------------------- 觀察值

def build_observations(calendar: Sequence[str], quotes: Dict[str, dict], markers: set,
                       ex_dates: Optional[Dict[str, Sequence[str]]] = None, *,
                       window: int = WINDOW, min_avg_value: float = MIN_AVG_VALUE,
                       excluded: frozenset = EXCLUDED) -> Dict[str, List[dict]]:
    """→ {日期: [觀察值]}，每筆有 symbol、prev、open、high、low、close、ret、locked_down、next_open。

    名單條件只用到前一日：前 window 天每天成交、平均成交金額達標。當日或出場日是除權息／不比價、
    當日任何一個價位或隔日開盤超過漲跌幅限制、之後沒有成交日，都不產生觀察值。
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
                special.add(dates[k])
        for k in range(window, len(rs) - 1):
            di, day, q = rs[k]
            if di - rs[k - window][0] != window:
                continue
            if sum(r[2].get("amount") or 0.0 for r in rs[k - window:k]) / window < min_avg_value:
                continue
            prev = rs[k - 1][2]["close"]
            nxt_di, nxt_day, nq = rs[k + 1]
            if day in special or nxt_day in special:
                continue
            if any(abs(q[f] / prev - 1) > LIMIT_MOVE for f in ("open", "high", "low", "close")):
                continue
            if nxt_di == di + 1 and abs(nq["open"] / q["close"] - 1) > LIMIT_MOVE:
                continue
            ret = q["close"] / prev - 1
            out.setdefault(day, []).append(dict(
                symbol=code, prev=prev, open=q["open"], high=q["high"], low=q["low"], close=q["close"], ret=ret,
                locked_down=ret <= -LOCK_MOVE and q["close"] <= q["low"] and not q.get("bid"),
                next_open=nq["open"]))
    return out


# ---------------------------------------------------------------- 交易

def _settle(o: dict, entry: float, exit_kind: str) -> dict:
    """entry 買進後依出場方式結算。當沖遇到收盤跌停鎖死就留到隔日開盤、課全額稅。"""
    forced = exit_kind == "close" and o["locked_down"]
    overnight = exit_kind == "open" or forced
    sell, tax = (o["next_open"], TAX) if overnight else (o["close"], DAY_TAX)
    return dict(symbol=o["symbol"], entry=entry, sell=sell, forced=forced,
                gross=sell / entry - 1, net=net(entry, sell, tax),
                net_tick=net(entry, sell, tax, slip_buy=tick_size(entry) / entry, slip_sell=tick_size(sell) / sell),
                net_fulltax=net(entry, sell, TAX))


def trade(o: dict, x: float, no_gap: float, exit_kind: str) -> Optional[dict]:
    level = floor_tick(o["prev"] * (1 - x / 100))
    if o["low"] > level:
        return None
    gap = o["open"] <= level
    if no_gap and gap:
        return None
    return dict(_settle(o, o["open"] if gap else level, exit_kind), gap=gap)


def select_trades(obs: Dict[str, List[dict]], x: float, no_gap: float, exit_kind: str,
                  period: tuple) -> Dict[str, List[dict]]:
    """當天全部觸發的都算，不挑選。"""
    out = {}
    for day in sorted(obs):
        if period[0] <= day <= period[1]:
            hits = [t for t in (trade(o, x, no_gap, exit_kind) for o in obs[day]) if t]
            if hits:
                out[day] = hits
    return out


# ---------------------------------------------------------------- 統計

def account(trades: Dict[str, List[dict]], sessions: Sequence[str], *, capital: float = CAPITAL,
            max_positions: int = MAX_POSITIONS, key: str = "net") -> dict:
    """當天觸發 n 檔時投入 min(n, max_positions)/max_positions 的權益，平均分給全部觸發的股票。"""
    equity, curve, yearly, used = capital, [capital], {}, 0
    for day in sessions:
        picks = trades.get(day, [])
        slots = min(len(picks), max_positions)
        pnl = equity * slots / max_positions * _mean([t[key] for t in picks])
        equity += pnl
        curve.append(equity)
        yearly[day[:4]] = yearly.get(day[:4], 0.0) + pnl
        used += slots
    return dict(final_equity=equity, total_return=equity / capital - 1, max_drawdown=max_drawdown(curve),
                yearly_pnl=yearly, utilization=used / (len(sessions) * max_positions) if sessions else 0.0)


def summarize(trades: Dict[str, List[dict]], sessions: Sequence[str]) -> dict:
    flat = [t for v in trades.values() for t in v]
    return dict(trades=len(flat), days=len(trades), sessions=len(sessions),
                mean_net=_mean([t["net"] for t in flat]), mean_gross=_mean([t["gross"] for t in flat]),
                mean_net_tick=_mean([t["net_tick"] for t in flat]),
                mean_net_fulltax=_mean([t["net_fulltax"] for t in flat]),
                win_rate=_mean([1.0 if t["net"] > 0 else 0.0 for t in flat]),
                gap_share=_mean([1.0 if t["gap"] else 0.0 for t in flat]),
                forced=sum(1 for t in flat if t["forced"]), **account(trades, sessions))


def random_baseline(obs: Dict[str, List[dict]], trades: Dict[str, List[dict]], exit_kind: str, *,
                    runs: int = RANDOM_RUNS, seed: str = SEED) -> Optional[dict]:
    """同一天、同樣檔數，從名單隨機取，開盤買、同樣的出場方式與成本。"""
    if not trades:
        return None
    pools = {d: [_settle(o, o["open"], exit_kind)["net"] for o in obs[d]] for d in trades}
    rng = random.Random(seed + "-random-" + exit_kind)
    means = []
    for _ in range(runs):
        picked = []
        for day in sorted(trades):
            pool = pools[day]
            picked += rng.sample(pool, min(len(trades[day]), len(pool)))
        means.append(_mean(picked))
    return dict(median=percentile(means, 50), p95=percentile(means, 95), runs=runs)


def index_drawdown(obs: Dict[str, List[dict]], sessions: Sequence[str]) -> float:
    """名單等權指數（收盤對收盤）的最大回撤。"""
    level, curve = 1.0, [1.0]
    for day in sessions:
        level *= 1 + _mean([o["ret"] for o in obs.get(day, [])])
        curve.append(level)
    return max_drawdown(curve)


# ---------------------------------------------------------------- 評估

def evaluate_hypothesis(name: str, exit_kind: str, obs: dict, calendar: Sequence[str], *,
                        validate: bool = True) -> dict:
    train_days = [d for d in calendar if TRAIN[0] <= d <= TRAIN[1]]
    valid_days = [d for d in calendar if VALID[0] <= d <= VALID[1]]
    table, means = [], {}
    for g in GRID:
        s = summarize(select_trades(obs, g[0], g[1], exit_kind, TRAIN), train_days)
        means[g] = s["mean_net"] if s["trades"] else float("-inf")
        table.append(dict(params=list(g), **s))
    chosen, qualified = choose(GRID, means)
    base = dict(name=name, exit=exit_kind, train_grid=table, chosen=list(chosen), train_qualified=qualified)
    if not validate:
        return base
    valid_trades = select_trades(obs, chosen[0], chosen[1], exit_kind, VALID)
    valid = summarize(valid_trades, valid_days)
    p5 = bootstrap_p5(valid_trades, runs=BOOTSTRAP_RUNS, seed=SEED)
    rnd = random_baseline(obs, valid_trades, exit_kind)
    idx_dd = index_drawdown(obs, valid_days)
    years = sorted({d[:4] for d in valid_days})
    checks = dict(
        expectancy_positive=valid["trades"] > 0 and valid["mean_net"] > 0 and p5 is not None and p5 > 0,
        every_year_positive=all(valid["yearly_pnl"].get(y, 0.0) > 0 for y in years),
        beats_random_p95=rnd is not None and valid["mean_net"] > rnd["p95"],
        drawdown_within_index=valid["max_drawdown"] <= idx_dd)
    return dict(base, valid=valid, bootstrap_p5=p5, random=rnd, index_drawdown=idx_dd, checks=checks,
                has_evidence=qualified and all(checks.values()))


def evaluate(root: Path, *, end: str = "", validate: bool = True) -> dict:
    """validate=False 時只讀到決定段結束、只算決定段各組，不碰驗證段。"""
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
    result = dict(config=dict(train=TRAIN, valid=VALID, end=end, window=WINDOW, min_avg_value=MIN_AVG_VALUE,
                              fee=FEE, tax=TAX, day_tax=DAY_TAX, slippage=SLIPPAGE, capital=CAPITAL,
                              max_positions=MAX_POSITIONS, sessions=len(calendar)),
                  baseline={}, hypotheses=[])
    for label, period in (("train", TRAIN), ("valid", VALID))[:2 if validate else 1]:
        flat = [o for d, v in obs.items() if period[0] <= d <= period[1] for o in v]
        result["baseline"][label] = dict(
            observations=len(flat),
            open_to_close=_mean([o["close"] / o["open"] - 1 for o in flat]),
            open_to_next_open=_mean([o["next_open"] / o["open"] - 1 for o in flat]))
    for name, exit_kind in EXITS:
        result["hypotheses"].append(evaluate_hypothesis(name, exit_kind, obs, calendar, validate=validate))
    return result


# ---------------------------------------------------------------- 報告

def _gap_label(g: float) -> str:
    return "只算盤中跌破" if g else "含跳空"


def render(result: dict) -> str:
    cfg, base = result["config"], result["baseline"]
    lines = [
        "# 盤中大跌研究（#127）", "",
        "盤中跌到「前一日收盤 ×(1 − X%)」時買進；開盤就低於這個價位時買在開盤價。"
        "假設、參數格、選法與通過標準在跑之前寫在 #127。", "",
        f"- 決定段 {cfg['train'][0]}～{cfg['train'][1]}，驗證段 {cfg['valid'][0]}～{cfg['valid'][1]}（只跑一次）。",
        f"- 名單：普通股、排除 2330、前 {cfg['window']} 日每天成交且平均成交金額 ≥ {cfg['min_avg_value'] / 1e8:.1f} 億元。",
        f"- 成本：手續費 {cfg['fee'] * 100:.4f}% 兩邊、滑價每邊 {cfg['slippage'] * 1e4:.0f} bps；"
        f"證交稅當沖 {cfg['day_tax'] * 100:.2f}%、隔日 {cfg['tax'] * 100:.1f}%。",
        f"- 每筆期望值用當天全部觸發的股票；帳戶 {cfg['capital']:,.0f} 元、{cfg['max_positions']} 個等額部位，"
        "當天觸發 n 檔時投入 min(n, 5)/5 的權益、平均分給全部觸發的股票。", "",
        "## 基準：名單內全部股票開盤買（毛報酬，未扣成本）", "",
        "| 期間 | 觀察值 | 開盤到收盤 | 開盤到隔日開盤 |", "|---|---:|---:|---:|"]
    for label, name in (("train", "決定段"), ("valid", "驗證段")):
        b = base[label]
        lines.append(f"| {name} | {b['observations']:,} | {_pct(b['open_to_close'], 3)} | {_pct(b['open_to_next_open'], 3)} |")
    lines.append("")
    for h in result["hypotheses"]:
        lines += [f"## {h['name']}", "", "### 決定段各組", "",
                  "| 跌幅門檻% | 跳空 | 筆數 | 有交易天數 | 每筆淨期望值 | 每筆毛報酬 | 勝率 | 跳空占比 | 帳戶報酬 | 最大回撤 |",
                  "|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
        for row in h["train_grid"]:
            mark = " ←" if row["params"] == h["chosen"] else ""
            lines.append(f"| {row['params'][0]:g} | {_gap_label(row['params'][1])}{mark} | {row['trades']:,} | {row['days']:,} | "
                         f"{_pct(row['mean_net'], 3)} | {_pct(row['mean_gross'], 3)} | {row['win_rate'] * 100:.1f}% | "
                         f"{row['gap_share'] * 100:.1f}% | {_pct(row['total_return'], 1)} | {row['max_drawdown'] * 100:.1f}% |")
        v, c, rnd = h["valid"], h["checks"], h["random"]
        lines += ["", f"選定：門檻 {h['chosen'][0]:g}%、{_gap_label(h['chosen'][1])}。"
                  + ("" if h["train_qualified"] else "**決定段沒有「自己與相鄰組合都為正」的組合，這裡只是期望值最高的一組。**"),
                  "", "### 驗證段（只跑一次）", "",
                  f"- 交易 {v['trades']:,} 筆、{v['days']:,} 天有交易（共 {v['sessions']:,} 個交易日），資金使用率 {v['utilization'] * 100:.1f}%。",
                  f"- 每筆淨期望值 {_pct(v['mean_net'], 3)}（毛 {_pct(v['mean_gross'], 3)}；兩邊各滑一檔時 {_pct(v['mean_net_tick'], 3)}"
                  + (f"；證交稅以 0.3% 計時 {_pct(v['mean_net_fulltax'], 3)}" if h["exit"] == "close" else "")
                  + f"），勝率 {v['win_rate'] * 100:.1f}%。",
                  f"- 帳戶報酬 {_pct(v['total_return'], 1)}，最大回撤 {v['max_drawdown'] * 100:.1f}%（同期名單等權指數 {h['index_drawdown'] * 100:.1f}%）。",
                  "- 逐年淨損益：" + "、".join(f"{y} {p:+,.0f}" for y, p in sorted(v["yearly_pnl"].items())) + "。",
                  f"- 以交易日重抽樣的第 5 百分位：{_pct(h['bootstrap_p5'], 3)}。",
                  ("- 隨機進場（開盤買）：中位數 " + _pct(rnd["median"], 3) + "、第 95 百分位 " + _pct(rnd["p95"], 3) + "。") if rnd else "- 隨機進場：沒有交易，無法比較。"]
        if h["exit"] == "close":
            lines.append(f"- 收盤跌停鎖死、被迫留到隔日開盤的有 {v['forced']:,} 筆。")
        lines += ["", "| 通過標準 | 結果 |", "|---|---|",
                  f"| 期望值與重抽樣第 5 百分位 > 0 | {'通過' if c['expectancy_positive'] else '未通過'} |",
                  f"| 驗證段每年淨損益 > 0 | {'通過' if c['every_year_positive'] else '未通過'} |",
                  f"| 高於隨機進場第 95 百分位 | {'通過' if c['beats_random_p95'] else '未通過'} |",
                  f"| 最大回撤 ≤ 同期指數 | {'通過' if c['drawdown_within_index'] else '未通過'} |",
                  "", f"**判定：{'有證據' if h['has_evidence'] else '沒有證據'}。**", ""]
    lines += ["## 限制", "",
              "- 日資料只知道當天有沒有跌到觸發價，不知道觸發的時間與之後的走勢；買在觸發價假設掛單一定成交。",
              "- 現股當沖只能整張、標的要在可當沖名單內；處置股沒有排除。沒有成交量上限。",
              "- 同一天觸發的股票高度相關（大盤重挫日會一次觸發很多檔），每筆期望值會被少數幾天主導；"
              "重抽樣以交易日為單位就是為了這件事。",
              "- 兩個假設共 12 組參數，有多重比較的問題，判定以驗證段與隨機進場為準。", ""]
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="盤中大跌研究（#127）")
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
