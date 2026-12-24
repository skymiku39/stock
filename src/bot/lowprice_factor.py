"""低價股因子報告（#66）：用全市場日報快取重建每個評估日「當時」的低價股名單，沿用 factor_research 的方法。

    python -m bot.lowprice_factor --root . [--start 2019-01-01] [--end 2026-12-08]

為什麼價格不從 price_history 來：曾經在名單內的股票有八百多檔，大多沒有逐檔日 K；
全市場日報一天兩次請求就有每檔的開高低收量（`lowprice_universe --history-start` 補的快取）。

還原：
- 除權息用 ex_rights_events 的參考價（係數 = 參考價 ÷ 前收盤，套在除權息日之前的所有日子）。
- 「斷點」：證交所標 X（不比價）卻沒有除權息事件，或單日漲跌超過漲跌幅限制卻沒有事件，
  多半是減資、減資後恢復交易。參考價查不到，改用當天開盤當參考價（保留盤中漲跌、丟掉跳空），
  並把斷點數量寫進報告。

名單（與 lowprice_universe.build_universe 相同）：普通股、評估日收盤 < 30 元、
近 20 個交易日平均成交量 ≥ 1,000 張、而且 20 天每天都有成交。
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import json
import math
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

from bot import factor_research as fr
from bot.backtest_universe import is_common_stock
from bot.price_crosscheck import CACHE_REL, parse_tpex_quotes, parse_twse_quotes
from bot.utils import now_tw

MAX_PRICE = 30.0
MIN_AVG_LOTS = 1000.0
WINDOW = 20
LIMIT_MOVE = 0.105          # 漲跌幅限制 10%，留一點進位誤差
DEFAULT_START = "2019-01-01"
REPORT_REL = "docs/reports/factor-research-lowprice.md"
OUT_REL = "work/lowprice-factor"


# ---------------------------------------------------------------- 讀快取

def _twse_markers(payload: dict) -> set:
    """證交所「漲跌(+/-)」欄是 X（不比價：除權息、減資恢復交易等）的代號。"""
    for table in payload.get("tables") or []:
        fields = table.get("fields") or []
        if "證券代號" in fields and "漲跌(+/-)" in fields:
            k, m = fields.index("證券代號"), fields.index("漲跌(+/-)")
            return {str(r[k]).strip() for r in table.get("data") or [] if "X" in str(r[m])}
    return set()


def _tpex_markers(payload: dict) -> set:
    """櫃買中心「漲跌」欄寫除息、除權、除權息的代號。"""
    out = set()
    for table in payload.get("tables") or []:
        fields = [str(f).strip() for f in table.get("fields") or []]
        if "代號" in fields and "漲跌" in fields:
            k, m = fields.index("代號"), fields.index("漲跌")
            out |= {str(r[k]).strip() for r in table.get("data") or [] if "除" in str(r[m])}
    return out


def read_cache(root: Path, start: str, end: str, *, symbols: Optional[Iterable[str]] = None):
    """→ (日曆, {代號: [(日期, 開, 高, 低, 收, 張)]}, {(代號, 日期)：X 或除權息標記}, {代號: {日期: 張}})。

    只收普通股。成交量另外記：只有零股成交、沒有開高低收的日子不算一根 K，但和 lowprice_universe 一樣算「有成交」。
    """
    from bot.lowprice_universe import cached_sessions
    wanted = set(symbols) if symbols is not None else None
    cache = Path(root) / CACHE_REL
    calendar = [d.isoformat() for d in cached_sessions(Path(root)) if start <= d.isoformat() <= end]
    bars: Dict[str, list] = {}
    volumes: Dict[str, dict] = {}
    markers: set = set()
    for day in calendar:
        tw = json.loads((cache / f"twse-{day}.json").read_text(encoding="utf-8"))
        tp = json.loads((cache / f"tpex-{day}.json").read_text(encoding="utf-8"))
        quotes = {**parse_twse_quotes(tw), **parse_tpex_quotes(tp)}
        for code in _twse_markers(tw) | _tpex_markers(tp):
            markers.add((code, day))
        for code, q in quotes.items():
            if not is_common_stock(code) or (wanted is not None and code not in wanted):
                continue
            o, h, low, c, v = q.get("open"), q.get("high"), q.get("low"), q.get("close"), q.get("volume")
            if v:
                volumes.setdefault(code, {})[day] = float(v)
            if not all(x and x > 0 for x in (o, h, low, c)):
                continue        # 沒成交（只有參考價）的日子不算一根 K
            bars.setdefault(code, []).append((day, float(o), float(h), float(low), float(c), float(v or 0)))
    return calendar, bars, markers, volumes


# ---------------------------------------------------------------- 還原

def adjust(symbol: str, rows: Sequence[tuple], events: Sequence[dict], markers: set) -> tuple:
    """→ (Series, 斷點清單)。斷點：沒有除權息事件卻有 X 標記或超過漲跌幅限制的日子。"""
    from bot.smile_curve_backtest import ex_rights_adjustment
    dates = [r[0] for r in rows]
    factor = [1.0] * len(rows)
    event_days = set()
    for ev in events or []:
        ex = str(ev["ex_date"])[:10]
        k = bisect.bisect_left(dates, ex)
        if k < len(dates):
            event_days.add(dates[k])          # 颱風休市時，除權息生效在下一個交易日
        adj = ex_rights_adjustment(ev)
        if not adj or not (0 < adj[1] <= 1):
            continue
        for j in range(k):
            factor[j] *= adj[1]
    breaks = []
    for k in range(1, len(rows)):
        day, o, _, _, c, _ = rows[k]
        if day in event_days:
            continue
        prev = rows[k - 1][4]
        if (symbol, day) in markers or abs(c / prev - 1) > LIMIT_MOVE:
            ratio = o / prev                  # 以開盤價當參考價
            breaks.append({"date": day, "prev_close": prev, "open": o, "close": c,
                           "marker": (symbol, day) in markers})
            for j in range(k):
                factor[j] *= ratio
    series = fr.Series(symbol, dates,
                       [r[1] * f for r, f in zip(rows, factor)],
                       [r[4] * f for r, f in zip(rows, factor)],
                       [r[4] for r in rows],
                       [r[5] for r in rows])
    return series, breaks


# ---------------------------------------------------------------- 名單

def make_eligible(calendar: Sequence[str], volumes: Dict[str, dict], *, max_price: float = MAX_PRICE,
                  min_avg_lots: float = MIN_AVG_LOTS, window: int = WINDOW):
    """回傳 eligible_fn(s, i, date)：評估日收盤 < max_price，近 window 個交易日每天有成交且均量達標
    （與 lowprice_universe.build_universe 相同；評估日本身要有收盤價）。"""
    pos = {d: k for k, d in enumerate(calendar)}

    def ok(s: fr.Series, i: int, date: str) -> bool:
        if not s.raw_close[i] < max_price:
            return False
        ci = pos.get(date)
        if ci is None or ci + 1 < window:
            return False
        vol = volumes.get(s.symbol, {})
        vols = [vol.get(d, 0.0) for d in calendar[ci - window + 1:ci + 1]]
        return all(v > 0 for v in vols) and sum(vols) / window >= min_avg_lots
    return ok


def members_by_date(panel: fr.Panel, eligible_fn) -> dict:
    return {d: sorted(sym for sym, s in panel.series.items() if d in s.index and eligible_fn(s, s.index[d], d))
            for d in fr.eval_dates(panel.calendar)}


# ---------------------------------------------------------------- 組裝

def load_panel(root: Path, *, start: str = DEFAULT_START, end: str = "") -> tuple:
    """→ (Panel, 名單函式, 中繼資料)。"""
    from bot.smile_curve_backtest import load_ex_rights
    from bot.swing_backtest import open_readonly_db
    from bot.swing_backtest import load_revenue
    end = end or now_tw().date().isoformat()
    calendar, bars, markers, volumes = read_cache(root, start, end)
    db = open_readonly_db(root)   # 只讀：不建檔、不跑 schema（見 swing_backtest.open_readonly_db）
    try:
        events = load_ex_rights(db, sorted(bars))
        revenue = load_revenue(db, sorted(bars))
        quarterly = fr.load_quarterly(db, sorted(bars))
    finally:
        db.close()
    series, breaks = {}, {}
    for sym, rows in bars.items():
        series[sym], b = adjust(sym, rows, events.get(sym, []), markers)
        if b:
            breaks[sym] = b
    panel = fr.Panel(series, revenue, quarterly, calendar=list(calendar))
    eligible_fn = make_eligible(calendar, volumes)
    meta = {"start": start, "end": end, "sessions": len(calendar), "symbols_in_cache": len(series),
            "breaks": breaks, "break_days": sum(len(v) for v in breaks.values())}
    return panel, eligible_fn, meta


def evaluate(root: Path, *, start: str = DEFAULT_START, end: str = "") -> dict:
    panel, eligible_fn, meta = load_panel(root, start=start, end=end)
    members = members_by_date(panel, eligible_fn)
    ever = sorted({s for v in members.values() for s in v})
    # 因子只對曾經在名單內的股票算（其他股票不影響任何評估日的結果，省時間）
    sub = fr.Panel({s: panel.series[s] for s in ever}, panel.revenue, panel.quarterly, calendar=panel.calendar)
    result = fr.evaluate(sub, eligible_fn=eligible_fn)
    broken = {s: v for s, v in meta["breaks"].items() if s in set(ever)}
    result["config"].update(
        universe="lowprice", price_source="全市場日報",
        eligibility=(f"普通股、評估日收盤 < {MAX_PRICE:.0f} 元、近 {WINDOW} 個交易日平均成交量 ≥ "
                     f"{MIN_AVG_LOTS:,.0f} 張且每天都有成交（每個評估日用當時的資料判斷）"),
        cache_start=meta["start"], cache_end=meta["end"], sessions=meta["sessions"],
        ever_members=len(ever), break_symbols=len(broken), break_days=sum(len(v) for v in broken.values()))
    result["members"] = members
    result["breaks"] = broken
    return result


def render(result: dict) -> str:
    cfg = result["config"]
    text = fr.render(result)
    extra = [
        "",
        "## 資料與還原（#66）",
        "",
        f"- 價格來源：證交所、櫃買中心全市場日報快取（{cfg['cache_start']}～{cfg['cache_end']}，{cfg['sessions']} 個交易日），"
        f"曾經在名單內的有 {cfg['ever_members']} 檔。",
        "- 除權息用 `ex_rights_events` 的參考價還原；颱風休市時除權息生效在下一個交易日。",
        f"- 斷點：沒有除權息事件、但證交所標 X 或單日漲跌超過 10.5% 的日子，共 {cfg['break_symbols']} 檔 {cfg['break_days']} 天"
        "（多半是減資或減資後恢復交易）。參考價查不到，用當天開盤價當參考價：保留盤中漲跌、丟掉跳空。",
        "- 超額報酬是相對同一天名單內所有股票的平均，不和大盤、0050 或 2330 比。",
        "",
        "## 結論",
        "",
        "- 單因子有統計上的訊號（上面的通過因子），但這只說明排名和之後的超額報酬有關，不等於能賺錢的交易規則。",
        "- 能不能拿來交易，看 `docs/reports/lowprice-strategy.md`：用決定段 |t| 最大的兩個因子定好規則、凍結後跑驗證段，"
        "結論寫在那份報告的「結論」一節；規則同時加入前瞻追蹤（`lowprice`、`lowprice_lt`）。",
    ]
    return text.rstrip("\n") + "\n" + "\n".join(extra) + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    from bot.cli_encoding import configure_console
    configure_console()
    parser = argparse.ArgumentParser(description="低價股因子報告（全市場日報快取、當時的名單）")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--start", default=DEFAULT_START)
    parser.add_argument("--end", default="")
    parser.add_argument("--report", default=REPORT_REL)
    args = parser.parse_args(argv)
    root = args.root.resolve()
    result = evaluate(root, start=args.start, end=args.end)
    out = root / OUT_REL
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    text = render(result)
    (root / args.report).write_text(text, encoding="utf-8", newline="\n")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
