"""revenue_rule -- 營收年增率規則的參數決定、驗證與前瞻追蹤用的資料（#89；只讀資料庫、只跑回測）。

規則怎麼來的：ETF 名單的因子研究（docs/reports/factor-research-etf.md，2026-12-02）裡，最新月營收年增率
（`rev_yoy`）在參數決定段（2020～2023）通過事先標準（t +2.76、逐年同號、高減低 +3.04%、分組單調）。
進場（固定）：最近一期已公告的月營收年增率在當天的名單內排名百分位 ≥ 0.6，且年增率 > 0
（SwingBacktester 規則四，entry="rev_yoy_rank"）；門檻沿用 C2 與 #66，不另外挑。出場、部位、成交假設、
資金與通過標準都和 #19／C2 相同；只比較持有期限 × 移動停利 ATR（各 3 個值），選法同 #19（choose）。

紀律：issue #89 選這個因子時，已經看過因子報告的驗證段數字（決定段與驗證段都顯著才挑它），
所以驗證段對這條規則只算弱證據；真正的檢驗是前瞻追蹤（2026-11-01 起）。

名單：因子研究的 etf 名單（追蹤的主動 ETF 最新一期台股持股、60 檔回測名單、使用者持有的股票）
在 2026-12-10 的快照，去掉 ETF 本身（代號 00 開頭，沒有月營收）與 2330（使用者規定不拿它當證據）。
快照寫在 config/revenue_rule_universe.json：ETF 持股每期會變，不凍結的話回測與前瞻追蹤用的名單會漂移。
每天只有近 20 日平均成交金額 ≥ 0.5 億元的代號能進場、能參與排名（與因子研究的合格標的相同）。

    python -m bot.revenue_rule --root . --output docs/reports/revenue-rule.md --json work/revenue-rule/result.json
    python -m bot.revenue_rule --root . --freeze-universe .   # 只在第一次建立名單快照時用
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Callable, Dict, Optional, Sequence

FIXED = dict(entry="rev_yoy_rank", rs_min=0.6, yoy_min=0.0)
AXES = ("max_hold_days", (30, 60, 90)), ("trail_atr", (2.0, 3.0, 4.0))
UNIVERSE_REL = "config/revenue_rule_universe.json"
EXCLUDED = ("2330",)                  # 使用者規定：不拿 2330 當策略的證據
MIN_VALUE_TWD = 50_000_000            # 近 20 日平均成交金額門檻（同 factor_research.MIN_VALUE_TWD）
VALUE_DAYS = 20
C2_FORWARD = {"max_hold_days": 90, "trail_atr": 4.0}   # C2 的凍結參數（只用來在同一份名單上對照）


# ---------- 名單 ----------
def freeze_universe(source_root: Path, root: Path, *, as_of: str) -> dict:
    """用 source_root 目前的 etf 名單（ETF 持股等）寫成 root 底下的快照；已存在就不覆寫，回傳既有的內容。"""
    path = Path(root) / UNIVERSE_REL
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    from bot.daily_collection import extended_price_symbols
    raw = extended_price_symbols(Path(source_root), include_lowprice=False)
    symbols = [s for s in raw if not s.startswith("00") and s not in EXCLUDED]
    data = dict(as_of=as_of, source="bot.daily_collection.extended_price_symbols(include_lowprice=False)",
                excluded=dict(etf_codes=sorted(s for s in raw if s.startswith("00")), manual=list(EXCLUDED)),
                note="#89 營收年增率規則的凍結名單；改了就不是同一份追蹤。",
                symbols=symbols)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return data


def load_symbols(root: Path, universe: Optional[Path] = None) -> list:
    path = Path(universe) if universe else Path(root) / UNIVERSE_REL
    if not path.exists():
        return []
    symbols = json.loads(path.read_text(encoding="utf-8")).get("symbols", [])
    return [s for s in symbols if s not in EXCLUDED]


def liquid_days(histories: dict, *, min_value: float = MIN_VALUE_TWD, days: int = VALUE_DAYS) -> Dict[str, set]:
    """{代號: 合格的日期}：含當天的近 days 根日 K 平均成交金額（收盤 × 張數 × 1000）≥ min_value。
    與 factor_research.eligible 相同，只用當天收盤前已知的資料。"""
    out: Dict[str, set] = {}
    for sym, bars in histories.items():
        values = [float(b.close or 0) * float(b.volume or 0) * 1000 for b in bars]
        ok, total = set(), 0.0
        for k, value in enumerate(values):
            total += value
            if k >= days:
                total -= values[k - days]
            if k >= days - 1 and total / days >= min_value:
                ok.add(bars[k].date[:10])
        out[sym] = ok
    return out


def members_of(liquid: Dict[str, set]) -> Callable[[str, str], bool]:
    return lambda sym, date: date in liquid.get(sym, ())


# ---------- 回測 ----------
def run_strategy(data: dict, params: dict, *, trade_start: str = "", random_entry=None, fixed: dict = FIXED):
    from bot.strategy_comparison import _swing_backtester
    return _swing_backtester({**fixed, **params}).run_histories(
        data["histories"], trade_start=trade_start, ex_rights=data["ex_rights"], revenue=data["revenue"],
        random_entry=random_entry, members=members_of(data["liquid"]))


def load(root: Path, symbols: Sequence[str], *, start: str, end: str) -> dict:
    from bot.stock_db import StockDB, default_db_path
    from bot.swing_backtest import load_histories, load_revenue
    db = StockDB.open(path=default_db_path(root))
    try:
        histories, events = load_histories(db, symbols, start=start, end=end)
        revenue = load_revenue(db, symbols)
    finally:
        db.close()
    histories = {s: bars for s, bars in histories.items() if bars}
    return dict(histories=histories, ex_rights=events or {}, revenue=revenue, liquid=liquid_days(histories))


def _entry_rate(data: dict, trade_start: str):
    def rate(summary) -> dict:
        days = sum(1 for sym, dates in data["liquid"].items() for d in dates if d >= trade_start)
        fills = sum(1 for o in summary.orders if o["side"] == "buy" and o["status"] == "filled")
        return {"entry": fills / days} if days and fills else {}
    return rate


def evaluate_all(train: dict, warm: dict, *, validate: bool = True, runs: int = 200, log=lambda m: None,
                 index_mdd: Optional[float] = None) -> dict:
    from bot.random_entry import strategy_random_baseline
    from bot.strategy_comparison import VALIDATION, evaluate
    from bot.selection_strategy import C2_FIXED
    result = evaluate(
        "revenue_rule", AXES,
        lambda p: run_strategy(train, p),
        lambda p: run_strategy(warm, p, trade_start=VALIDATION[0]),
        lambda p: strategy_random_baseline(
            lambda entry: run_strategy(warm, p, trade_start=VALIDATION[0], random_entry=entry),
            _entry_rate(warm, VALIDATION[0]), runs=runs),
        validate=validate, log=log, index_mdd=index_mdd)
    # 對照：C2 的凍結參數在同一份名單、同一個成交金額門檻上跑（C2 本身的報告用的是含 2330 的 60 檔）。
    from bot.random_entry import flat_metrics
    from bot.strategy_comparison import describe
    c2 = dict(params=C2_FORWARD, train=flat_metrics(run_strategy(train, C2_FORWARD, fixed=C2_FIXED)))
    if validate:
        summary = run_strategy(warm, C2_FORWARD, trade_start=VALIDATION[0], fixed=C2_FIXED)
        c2["validation"] = describe(summary, year_from=VALIDATION[0])
    # 同一組參數在決定段的逐年損益與出場原因（報告用）。
    from bot.strategy_comparison import describe as _describe
    result["train_detail"] = _describe(run_strategy(train, result["chosen"]["params"]))
    return dict(rule=result, c2_same_universe=c2)


def run(root: Path, *, validate: bool = True, runs: int = 200, log=lambda m: None,
        universe: Optional[Path] = None) -> dict:
    from bot.benchmark_index import index_max_drawdown_pct
    from bot.strategy_comparison import (BOOTSTRAP_RUNS, EXECUTION, INITIAL_CASH, SWING_WARMUP_START, TRAIN,
                                         VALIDATION)
    root = Path(root)
    symbols = load_symbols(root, universe)
    if not symbols:
        raise SystemExit(f"{UNIVERSE_REL} 不存在或是空的；先用 --freeze-universe 建立")
    train = load(root, symbols, start=TRAIN[0], end=TRAIN[1])
    warm = load(root, symbols, start=SWING_WARMUP_START, end=VALIDATION[1])
    log(f"loaded {len(train['histories'])}/{len(warm['histories'])} symbols")
    index_mdd = index_max_drawdown_pct(warm["histories"], warm["ex_rights"], start=VALIDATION[0],
                                       end=VALIDATION[1]) if validate else None
    out = evaluate_all(train, warm, validate=validate, runs=runs, log=log, index_mdd=index_mdd)

    def liquid_count(data, lo, hi):
        per_day: dict = {}
        for dates in data["liquid"].values():
            for d in dates:
                if lo <= d <= hi:
                    per_day[d] = per_day.get(d, 0) + 1
        return round(sum(per_day.values()) / len(per_day), 1) if per_day else 0

    out.update(train=dict(start=TRAIN[0], end=TRAIN[1]), validation=dict(start=VALIDATION[0], end=VALIDATION[1]),
               initial_cash=INITIAL_CASH, execution=EXECUTION, fixed=FIXED, random_runs=runs,
               bootstrap_runs=BOOTSTRAP_RUNS, validated=validate, benchmark=dict(index_max_drawdown_pct=index_mdd),
               data=dict(symbols=len(symbols), with_bars=len(warm["histories"]),
                         revenue_symbols=sum(1 for s in symbols if train["revenue"].get(s)),
                         liquid_per_day_train=liquid_count(train, *TRAIN),
                         liquid_per_day_validation=liquid_count(warm, *VALIDATION)))
    return out


def forward(root: Path, params: dict, *, start: str, warm_start: str, end: str):
    """前瞻追蹤用：名單快照不存在或沒有 start 之後的日 K 時回傳 None。"""
    symbols = load_symbols(Path(root))
    if not symbols:
        return None
    data = load(Path(root), symbols, start=warm_start, end=end)
    if not any(b.date[:10] >= start for bars in data["histories"].values() for b in bars):
        return None
    return run_strategy(data, params, trade_start=start)


# ---------- 報告 ----------
def _row(label: str, m: dict) -> str:
    from bot.strategy_comparison_report import _num
    return (f"| {label} | {m['round_count']} | {_num(m['hold_days_mean'], 1)} | {_num(m['expectancy_pct'], 2, '%')} | "
            f"{_num(m.get('win_rate'), 1, '%')} | {_num(m['max_drawdown_pct'], 1, '%')} | "
            f"{_num(m.get('avg_capital_utilization_pct'), 0, '%')} | {_num(m.get('annualized_return_pct'), 1, '%')} | "
            f"{m['net_pnl_twd']:,.0f} |")


HEADER = ["| | 交易次數（平倉輪數） | 平均持有天數 | 每筆期望值（含虧損） | 勝率 | 最大回撤 | 平均資金使用率 | 年化 | 淨損益（元） |",
          "|---|---|---|---|---|---|---|---|---|"]


def render(result: dict) -> str:
    from bot.strategy_comparison_report import _num, notes_block
    r, f, d = result["rule"], result["fixed"], result["data"]
    lines = ["# 營收年增率規則：參數決定與驗證（#89）", "",
             f"參數決定段 {result['train']['start']}～{result['train']['end']}，驗證段 "
             f"{result['validation']['start']}～{result['validation']['end']}。資金 {result['initial_cash']:,} 元、"
             f"成交假設（{result['execution']}）、通過標準與 #19／C2 相同（`docs/swing-strategy-design.md` 四之 5）。", "",
             "## 規則（凍結）", "",
             f"- 名單：`{UNIVERSE_REL}`，因子研究 etf 名單在 2026-12-10 的快照，去掉 ETF 本身與 2330，共 {d['symbols']} 檔"
             f"（{d['revenue_symbols']} 檔有月營收）。每天只有近 20 日平均成交金額 ≥ 0.5 億元的代號能進場、參與排名"
             f"（決定段平均每天 {d['liquid_per_day_train']} 檔、驗證段 {d['liquid_per_day_validation']} 檔）。",
             f"- 進場：最近一期已公告的月營收年增率（次月 11 日起才視為已知）在當天名單內的排名百分位 ≥ {f['rs_min']:g}，"
             f"且年增率 > {f['yoy_min']:g}%；次日開盤買進。候選多於空位時取年增率較高者。",
             "- 為什麼是這個因子：ETF 名單因子報告（`docs/reports/factor-research-etf.md`）決定段 `rev_yoy` IC +0.075、t +2.76、"
             "逐年同號、五組報酬由低到高單調（-1.34%、-0.59%、+0.21%、+0.43%、+1.70%）。門檻沿用 C2 與 #66（排名 ≥ 0.6、"
             "條件 > 0），不另外挑。",
             "- 出場與部位：同波段原型與 C2（初始停損 2 倍 ATR、移動停利、持有期限；每筆風險 1%、單檔上限 20%、最多 6 檔，零股）。",
             "- 比較：持有期限 × 移動停利 ATR 倍數（各 3 個值），選法同 #19（期望值最高且相鄰組合都為正）。", "",
             "> **驗證段只算弱證據**：#89 挑 `rev_yoy` 的理由是它在因子報告的決定段**與驗證段**都顯著，也就是挑因子時已經看過"
             "驗證段。參數（持有期限、ATR 倍數）只用決定段選，驗證段只跑一次、跑完不再調整；真正的檢驗是前瞻追蹤。", ""]
    lines += notes_block(result)
    lines += ["## 參數決定段", "", "| 持有期限 | ATR 倍數 | 輪數 | 每輪期望值 | 勝率 | 平均持有 | 年化 | 最大回撤 | 選定 |",
              "|---|---|---|---|---|---|---|---|---|"]
    for c in r["combos"]:
        m = c["train"]
        lines.append(f"| {c['params']['max_hold_days']} | {c['params']['trail_atr']:g} | {m['round_count']} | "
                     f"{_num(m['expectancy_pct'], 2, '%')} | {_num(m.get('win_rate'), 1, '%')} | "
                     f"{_num(m['hold_days_mean'], 1)} | {_num(m.get('annualized_return_pct'), 1, '%')} | "
                     f"{_num(m['max_drawdown_pct'], 1, '%')} | {'**是**' if c['chosen'] else ''} |")
    ch = r["chosen"]
    td = r["train_detail"]
    lines += ["", f"選定：持有期限 {ch['params']['max_hold_days']} 天、移動停利 {ch['params']['trail_atr']:g} 倍 ATR"
              f"（相鄰組合{'都' if ch['neighbours_all_positive'] else '不全'}為正）。", "",
              "決定段逐年淨損益：" + "、".join(f"{y} {p:,.0f}" for y, p in td["yearly_pnl_twd"].items()), ""]
    if not result["validated"]:
        return "\n".join(lines)
    v, m = r["validation"], r["validation"]["metrics"]
    dist = r["random_entry"]["distribution"].get("expectancy_pct") or {}
    c2 = result["c2_same_universe"]
    lines += ["## 兩段結果（選定參數）", ""] + HEADER + [
        _row("參數決定段", ch_train(r)), _row("驗證段（只跑一次）", m), ""]
    lines += [f"- 驗證段逐年淨損益：" + "、".join(f"{y} {p:,.0f}" for y, p in v["yearly_pnl_twd"].items()),
              "- 驗證段出場原因：" + "、".join(f"{k} {n}" for k, n in sorted(v["exit_reasons"].items())),
              f"- 驗證段虧損輪數 {v['losing_round_count']}、合計 {v['losing_rounds_pnl_twd']:,.0f} 元；期末未平倉 {v['open_positions']} 檔",
              f"- 重抽樣第 5 百分位：{_num(r['bootstrap_p5_expectancy_pct'], 2, '%')}；隨機進場 {result['random_runs']} 次的每輪期望值"
              f"第 50／95 百分位：{_num(dist.get('p50'), 2, '%')}／{_num(dist.get('p95'), 2, '%')}",
              f"- 同期（驗證段）名單等權指數的最大回撤：{_num(result['benchmark']['index_max_drawdown_pct'], 1, '%')}", "",
              "| 核心條件 | 結果 |", "|---|---|"]
    for c in r["verdict"]["core"]:
        lines.append(f"| {c['name']} | {'通過' if c['passed'] else '**未通過**'} |")
    for c in r["verdict"]["reference"]:
        lines.append(f"| {c['name']}（參考） | {'符合' if c['met'] else c['note'] or '不符合'} |")
    lines += ["", "## 與 C2 比較", "",
              "C2（60 日漲幅排名 ≥ 0.6 且營收年增 > 0；凍結參數持有 90 天、4 倍 ATR）。上兩列是 C2 放在**同一份名單、同一個成交金額門檻**"
              "上跑的結果（不是 C2 的原始驗證；名單不同所以數字和 C2 報告不同）；最後一列是 C2 報告原本的驗證段（60 檔，含 2330）。", ""]
    lines += HEADER + [_row("營收規則 驗證段", m),
                       _row("C2 同名單 決定段", c2["train"]),
                       _row("C2 同名單 驗證段", c2["validation"]["metrics"]),
                       "| C2 報告（60 檔，含 2330）驗證段 | 124 | 43.0 | 8.18% | 41.1% | 32.8% | 51% | 29.1% | 529,303 |", ""]
    rt, c2t, c2v = ch_train(r)["expectancy_pct"], c2["train"]["expectancy_pct"], c2["validation"]["metrics"]["expectancy_pct"]
    lines += [f"怎麼讀：同一份名單上，營收規則的每輪期望值決定段 {_num(rt, 2, '%')}、驗證段 {_num(m['expectancy_pct'], 2, '%')}；"
              f"C2 決定段 {_num(c2t, 2, '%')}、驗證段 {_num(c2v, 2, '%')}。"
              + ("營收規則在兩段都沒有比 C2 好，看不出它比 C2 多帶來什麼。"
                 if rt <= c2t and m["expectancy_pct"] <= c2v + 0.05 else
                 "兩者互有高低，差距在單一回測的雜訊範圍內，不能說哪個較好。"), ""]
    failed = [c["name"] for c in r["verdict"]["core"] if not c["passed"]]
    lines += ["## 結論", "",
              ("**核心條件全部通過，但只算弱證據**（挑因子時看過驗證段）；要等前瞻追蹤累積到參考輪數才算有證據。"
               if not failed else f"**沒有證據。** 未通過：{'；'.join(failed)}。"),
              "", "依 #89，看過驗證段後不改規則與參數；從 2026-11-01 起加入前瞻追蹤（`bot.forward_tracker` 的 `revgrowth`），"
              "和 C2 並列。", "",
              "## 限制", "",
              "- **事後挑選的名單**：名單是 2026-12 主動 ETF 持有的股票（加上 60 檔回測名單與使用者持有的股票），等於事後挑出"
              "經理人看好、多半已經漲過的公司；回溯到 2020 年時它們當時不一定在任何 ETF 裡。整份名單的報酬偏高，"
              "兩段的絕對數字都偏樂觀；名單等權指數也同樣偏高。",
              "- **存活者偏誤**：名單只有今天還在交易的公司，期間下市的不在裡面。",
              "- **多重檢定**：因子報告一次檢定 17 個因子，|t| ≥ 2 本來就會有大約一個是運氣；`rev_yoy` 決定段 t +2.76 並不算高。"
              "前面的 C2、#66 也都用了營收類因子，同一批資料被看過很多次。",
              "- **驗證段被看過**：挑這個因子的理由包含驗證段顯著，所以驗證段的好結果有一部分是選出來的。",
              "- **沒有產業中性**：營收年增率高的股票常集中在同一個產業（例如 AI 伺服器、半導體供應鏈），排名沒有按產業調整，"
              "最多 6 檔的持股可能都押在同一個題材，回撤會跟著產業走。",
              "- **年增率的雜訊**：基期很低時年增率會非常大，候選多於空位時取年增率最高的，容易買到基期效應而不是真的成長。",
              "- **只用最新一個月**：月營收在次月 11 日才視為已知（保守），實際公告可能更早；沒有用到季報或毛利。",
              "- 成交假設、零股、滑價、成交量上限與其他策略相同；沒有考慮注意股、處置股的交易限制。", ""]
    return "\n".join(lines)


def ch_train(rule: dict) -> dict:
    return next(c["train"] for c in rule["combos"] if c["chosen"])


def main(argv: Optional[Sequence[str]] = None) -> int:
    from bot.cli_encoding import configure_console
    configure_console()
    parser = argparse.ArgumentParser(description="營收年增率規則的參數決定與驗證（只讀資料庫）")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path, help="Markdown 報告路徑")
    parser.add_argument("--json", type=Path, help="完整結果 JSON 路徑")
    parser.add_argument("--runs", type=int, default=200, help="隨機進場重複次數")
    parser.add_argument("--train-only", action="store_true", help="只跑參數決定段，不碰驗證段")
    parser.add_argument("--universe", type=Path, help=f"名單快照路徑（預設 --root 底下的 {UNIVERSE_REL}）")
    parser.add_argument("--from-json", type=Path, help="不重跑回測，讀先前存下的結果")
    parser.add_argument("--freeze-universe", type=Path, metavar="SOURCE_ROOT",
                        help="從 SOURCE_ROOT 的 ETF 持股建立名單快照，寫到 --root 的 config（已存在就不覆寫）")
    args = parser.parse_args(argv)
    if args.freeze_universe:
        from bot.utils import now_tw
        data = freeze_universe(args.freeze_universe.resolve(), args.root.resolve(),
                               as_of=now_tw().date().isoformat())
        print(f"{len(data['symbols'])} symbols")
        return 0
    if args.from_json:
        result = json.loads(args.from_json.read_text(encoding="utf-8"))
    else:
        result = run(args.root.resolve(), validate=not args.train_only, runs=args.runs,
                     log=lambda m: print(m, file=sys.stderr, flush=True), universe=args.universe)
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
