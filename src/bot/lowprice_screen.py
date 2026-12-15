"""低價股篩選報告（#64）：把價格、流動性、股權集中度、財務四組門檻套在 #59 的低價股名單上。

每檔輸出四組門檻各自的數值與結果（pass／fail／insufficient），以及沒通過或資料不足的原因。
「資料不足」（歷史太短、缺某個月或某一季）不等於沒通過，另外列；缺資料也不會當成通過。
報告只列數值與是否通過，不做買賣建議。

資料（全部只讀）：
- 名單：`data/lowprice_universe/latest.json`（#59，收盤價、20 日均量、20 天是否每天有成交）。
- 月營收 `monthly_revenue`：某月營收視為次月 11 日起才知道（沿用 `swing_backtest.load_revenue`）。
- 季報 `quarterly_report`：EPS 是年初至當季的累計值（Q1 即單季）；季報依法定期限隔天才視為已知
  （`factor_research.QUARTER_AVAILABLE`）。近四季 EPS 合計 = 最新一季累計 + 去年 Q4 累計 − 去年同季累計。
- 現金股利：`ex_rights_events`（#61），以除息日的年份算，看名單日之前 5 個完整年度。
- 處置股、注意股：`trading_disposal`、`trading_attention`（#63）；集保股權分散表 `shareholding_distribution`（#62）。
- 參考欄位：全市場日報快取 `data/cache/market_daily/`（60 日報酬、ATR）。快取價格沒有除權息還原。

門檻在 `config/lowprice_screen.json`。

    python -m bot.lowprice_screen --root C:\\skymiku\\stock
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import statistics
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from bot.runtime_state import atomic_json
from bot.utils import now_tw

CONFIG_REL = "config/lowprice_screen.json"
UNIVERSE_REL = "data/lowprice_universe/latest.json"
OUTPUT_REL = "data/lowprice_screen"
GROUPS = ("price", "liquidity", "concentration", "financial")
GROUP_NAMES = {"price": "價格", "liquidity": "流動性", "concentration": "股權集中度", "financial": "財務"}
PASS, FAIL, SHORT = "pass", "fail", "insufficient"


def load_config(root: Path, path: Optional[Path] = None) -> dict:
    return json.loads(Path(path or Path(root) / CONFIG_REL).read_text(encoding="utf-8"))


def combine(results: Sequence[str]) -> str:
    """任何一項沒過就是 fail；沒有 fail 但有資料不足就是 insufficient；全部通過才是 pass。"""
    if FAIL in results:
        return FAIL
    if SHORT in results:
        return SHORT
    return PASS


# ---------------------------------------------------------------- 月份與季別

def _month_add(ym: str, n: int) -> str:
    year, month = int(ym[:4]), int(ym[5:7])
    total = year * 12 + (month - 1) + n
    return f"{total // 12:04d}-{total % 12 + 1:02d}"


def latest_known_month(as_of: dt.date) -> str:
    """as_of 當天已經知道的最新月營收月份（某月營收次月 11 日起才算知道）。"""
    ym = f"{as_of.year:04d}-{as_of.month:02d}"
    return _month_add(ym, -1 if as_of.day >= 11 else -2)


def latest_known_quarter(as_of: dt.date) -> str:
    from bot.factor_research import quarter_available

    year = as_of.year
    for y in (year, year - 1, year - 2):
        for q in (4, 3, 2, 1):
            period = f"{y}Q{q}"
            if quarter_available(period) <= as_of.isoformat():
                return period
    raise ValueError(f"找不到 {as_of} 之前已知的季別")


# ---------------------------------------------------------------- 財務三項

def revenue_check(revenue: Dict[str, Optional[float]], as_of: dt.date, months: int = 12) -> dict:
    """近 months 個月累計營收 ≥ 前 months 個月。revenue: {YYYY-MM: 營收}。"""
    last = latest_known_month(as_of)
    window = [_month_add(last, -i) for i in range(2 * months - 1, -1, -1)]
    known = [m for m in revenue if m <= last and revenue[m] is not None]
    out = {"latest_month": last, "months_available": len(known)}
    missing = [m for m in window if revenue.get(m) is None]
    if missing:
        out.update(result=SHORT, reason=f"月營收缺 {len(missing)} 個月（最早缺 {missing[0]}，需要 {window[0]}～{last}）")
        return out
    recent = sum(revenue[m] for m in window[months:])
    prior = sum(revenue[m] for m in window[:months])
    out.update(recent=recent, prior=prior, change_pct=round(100 * (recent / prior - 1), 2) if prior else None)
    if recent >= prior:
        out["result"] = PASS
    else:
        out.update(result=FAIL, reason=f"近 {months} 個月營收 {recent:,.0f} 低於前 {months} 個月 {prior:,.0f}")
    return out


def eps_ttm(cumulative: Dict[str, Optional[float]], period: str) -> tuple:
    """(近四季 EPS 合計, 缺的季別)。cumulative: {YYYYQn: 年初至當季累計 EPS}。"""
    year, quarter = int(period[:4]), int(period[5])
    needed = [period] if quarter == 4 else [period, f"{year - 1}Q4", f"{year - 1}Q{quarter}"]
    missing = [p for p in needed if cumulative.get(p) is None]
    if missing:
        return None, missing
    if quarter == 4:
        return round(cumulative[period], 4), []
    value = cumulative[period] + cumulative[f"{year - 1}Q4"] - cumulative[f"{year - 1}Q{quarter}"]
    return round(value, 4), []


def eps_check(cumulative: Dict[str, Optional[float]], as_of: dt.date, minimum: float = 0.0) -> dict:
    from bot.factor_research import quarter_available

    period = latest_known_quarter(as_of)
    known = [p for p, v in cumulative.items() if v is not None and (quarter_available(p) or "9") <= as_of.isoformat()]
    value, missing = eps_ttm(cumulative, period)
    out = {"latest_quarter": period, "quarters_available": len(known), "eps_ttm": value}
    if missing:
        out.update(result=SHORT, reason=f"季報缺 {'、'.join(missing)}")
    elif value > minimum:
        out["result"] = PASS
    else:
        out.update(result=FAIL, reason=f"近四季 EPS 合計 {value} 不大於 {minimum:g}")
    return out


def dividend_check(years: Dict[int, dict], listed_date: Optional[str], as_of: dt.date,
                   span: int = 5, minimum: int = 3, covered: bool = True) -> dict:
    """as_of 之前 span 個完整年度裡，至少 minimum 年有配現金股利（以除息日年份算）。

    covered=False：這檔的除權息歷史還沒回補過（`ex_rights_events` 沒事件分不出「沒配」還是「沒收」），
    除非已經數到 minimum 年，否則算資料不足。
    """
    window = list(range(as_of.year - span, as_of.year))
    paid = [y for y in window if years.get(y, {}).get("paid")]
    out = {"years": f"{window[0]}～{window[-1]}", "span": span, "paid_years": len(paid), "paid": paid,
           "listed_date": listed_date or None, "covered": covered}
    if len(paid) >= minimum:
        out["result"] = PASS
        return out
    start = f"{window[0]}-01-01"
    if not covered:
        out.update(result=SHORT, reason=f"除權息歷史還沒回補（目前 {len(paid)} 年有配）")
    elif not listed_date or listed_date > start:
        out.update(result=SHORT, reason=(f"上市日 {listed_date} 晚於 {start}，配息年數不滿 {span} 年"
                                          if listed_date else "查不到上市日")
                   + f"（目前 {len(paid)} 年有配）")
    else:
        out.update(result=FAIL, reason=f"{out['years']} 只有 {len(paid)} 年配現金股利（需要 {minimum} 年）")
    return out


# ---------------------------------------------------------------- 參考欄位

def revenue_reference(yoy: Dict[str, Optional[float]], as_of: dt.date, months: int = 3) -> dict:
    """最新已知月份的年增率，以及營收加速（近 months 個月平均年增率 − 再前 months 個月）。"""
    last = latest_known_month(as_of)
    recent = [yoy.get(_month_add(last, -i)) for i in range(months)]
    prior = [yoy.get(_month_add(last, -months - i)) for i in range(months)]
    accel = (round(statistics.fmean(recent) - statistics.fmean(prior), 2)
             if None not in recent and None not in prior else None)
    latest = yoy.get(last)
    return {"revenue_yoy_latest": None if latest is None else round(latest, 2), "revenue_accel": accel}


def price_reference(series: List[dict], rs_sessions: int = 60, atr_sessions: int = 14) -> dict:
    """series：由舊到新的 {close, high, low}。60 日報酬（%）、ATR 佔收盤價（%）。快取價格沒有除權息還原。"""
    out = {"return_60": None, "atr_pct": None}
    closes = [b.get("close") for b in series]
    if len(series) > rs_sessions and closes[-1] and closes[-1 - rs_sessions]:
        out["return_60"] = round(100 * (closes[-1] / closes[-1 - rs_sessions] - 1), 2)
    if len(series) > atr_sessions:
        tail = series[-atr_sessions - 1:]
        ranges = []
        for prev, bar in zip(tail, tail[1:]):
            if None in (bar.get("high"), bar.get("low"), prev.get("close")):
                break
            ranges.append(max(bar["high"] - bar["low"], abs(bar["high"] - prev["close"]),
                              abs(bar["low"] - prev["close"])))
        if len(ranges) == atr_sessions and closes[-1]:
            out["atr_pct"] = round(100 * statistics.fmean(ranges) / closes[-1], 2)
    return out


def load_price_series(root: Path, symbols: Sequence[str], as_of: dt.date, sessions: int) -> Dict[str, List[dict]]:
    """全市場日報快取裡 as_of 以前最近 sessions 個交易日的開高低收（沒有成交的日子收盤是 None）。"""
    from bot.lowprice_universe import cached_sessions
    from bot.price_crosscheck import CACHE_REL, parse_tpex_quotes, parse_twse_quotes

    wanted = set(symbols)
    days = [d for d in cached_sessions(root) if d <= as_of][-sessions:]
    out: Dict[str, List[dict]] = {s: [] for s in wanted}
    for day in days:
        quotes: dict = {}
        for market, parser in (("twse", parse_twse_quotes), ("tpex", parse_tpex_quotes)):
            path = Path(root) / CACHE_REL / f"{market}-{day.isoformat()}.json"
            quotes.update(parser(json.loads(path.read_text(encoding="utf-8"))))
        for s in wanted:
            q = quotes.get(s) or {}
            out[s].append({"date": day.isoformat(), "close": q.get("close"), "high": q.get("high"),
                           "low": q.get("low")})
    return out


# ---------------------------------------------------------------- 資料讀取

def dividend_coverage(root: Path, path: Optional[str], first_year: int, last_year: int) -> Optional[set]:
    """#61 回補時輸出的摘要檔列了哪些代號（而且年份涵蓋 first_year～last_year）。沒設定就回傳 None（不檢查）。"""
    if not path:
        return None
    file = Path(root) / path
    if not file.exists():
        return set()
    data = json.loads(file.read_text(encoding="utf-8"))
    if int(data.get("start_year", 9999)) > first_year or int(data.get("end_year", 0)) < last_year:
        return set()
    return set(data.get("symbols") or {})


def load_financials(db, symbols: Sequence[str]) -> dict:
    wanted = sorted(set(symbols))
    marks = ",".join("?" * len(wanted))
    revenue: Dict[str, dict] = {s: {} for s in wanted}
    yoy: Dict[str, dict] = {s: {} for s in wanted}
    eps: Dict[str, dict] = {s: {} for s in wanted}
    listed: Dict[str, Optional[str]] = {s: None for s in wanted}
    industry: Dict[str, str] = {s: "" for s in wanted}
    if not wanted:
        return {"revenue": revenue, "yoy": yoy, "eps": eps, "listed": listed, "industry": industry}
    for sym, ym, rev, y in db.conn.execute(
            f"SELECT symbol, year_month, revenue, yoy_pct FROM monthly_revenue WHERE symbol IN ({marks})", wanted):
        revenue[sym][str(ym)[:7]] = None if rev is None else float(rev)
        yoy[sym][str(ym)[:7]] = None if y is None else float(y)
    for sym, period, value in db.conn.execute(
            f"SELECT symbol, period, eps FROM quarterly_report WHERE symbol IN ({marks})", wanted):
        eps[sym][str(period)] = None if value is None else float(value)
    for sym, date, sector in db.conn.execute(
            f"SELECT symbol, listed_date, industry FROM stock_info WHERE symbol IN ({marks})", wanted):
        listed[sym] = (str(date)[:10] or None) if date else None
        industry[sym] = str(sector or "")
    return {"revenue": revenue, "yoy": yoy, "eps": eps, "listed": listed, "industry": industry}


def is_financial_industry(industry: Optional[str]) -> bool:
    """stock_info.industry 是否屬金融保險、證券類（官方產業別「金融保險業」，證券商也在裡面）。

    為什麼另外判斷：balance_sheet 靠表格有沒有「流動資產」欄分一般業／金融業，證券商的表有這一欄，
    所以 quarterly_balance.statement_type 是 general（2855、6005、6024、5864、6015、6016、6020、
    6021、6023、6026），但它們的負債比一樣不能和一般業比。
    """
    from bot.free_sources.finmind_crosscheck import is_financial
    return is_financial(industry) or "證券" in str(industry or "")


def concentration_check(db, symbol: str, as_of: dt.date, cfg: dict, alerts_latest: Optional[str]) -> dict:
    """#67：只排除名單日在處置期間、或已公告即將處置的股票；大戶占比、股東人數、注意股有設門檻才用。"""
    from bot.shareholding import summary
    from bot.trading_alerts import attention_days

    day = as_of.isoformat()
    holding = summary(db, symbol, day) or {}
    window = int(cfg.get("attention_window_days") or 60)
    out = {"pct_1000": holding.get("pct_1000"), "pct_400": holding.get("pct_400"),
           "holders": holding.get("holders"), "shareholding_date": holding.get("data_date"),
           f"attention_days_{window}": attention_days(db, symbol, day, window)}
    disposals = [dict(r) for r in db.conn.execute(
        "SELECT market, announced_date, start_date, end_date FROM trading_disposal "
        "WHERE symbol=? AND announced_date<=? AND end_date>=? ORDER BY start_date", (symbol, day, day))]
    out["disposal"] = [f"{d['start_date']}～{d['end_date']}" for d in disposals]
    fails, shorts = [], []
    if cfg.get("exclude_disposal"):
        stale = int(cfg.get("alerts_max_stale_days") or 5)
        if not alerts_latest or alerts_latest < (as_of - dt.timedelta(days=stale)).isoformat():
            shorts.append(f"注意／處置資料只到 {alerts_latest}")
        elif disposals:
            fails.append(f"處置期間 {'、'.join(out['disposal'])}")
    limits = (("max_pct_1000", "pct_1000", lambda v, x: v <= x, "1,000 張以上占比 {v}% 超過 {x}%"),
              ("min_holders", "holders", lambda v, x: v >= x, "股東人數 {v} 少於 {x}"),
              ("max_attention_days", f"attention_days_{window}", lambda v, x: v <= x,
               f"近 {window} 天注意股 {{v}} 天超過 {{x}} 天"))
    for key, field, ok, message in limits:
        limit = cfg.get(key)
        if limit is None:
            continue
        value = out.get(field)
        if value is None:
            shorts.append(f"沒有 {field} 資料")
        elif not ok(value, limit):
            fails.append(message.format(v=value, x=limit))
    out["result"] = FAIL if fails else SHORT if shorts else PASS
    if fails or shorts:
        out["reason"] = "；".join(fails + shorts)
    return out


# ---------------------------------------------------------------- 篩選

def screen(root: Path, *, db, universe: dict, config: dict) -> dict:
    from bot.ex_rights import cash_dividend_years

    root = Path(root)
    as_of = dt.date.fromisoformat(universe["as_of"])
    rows_in = universe["rows"]
    symbols = [r["symbol"] for r in rows_in]
    fin_cfg, conc_cfg, ref_cfg = config["financial"], config["concentration"], config["reference"]
    span = int(fin_cfg["dividend_years"])
    financials = load_financials(db, symbols)
    dividends = cash_dividend_years(db, symbols, as_of.year - span, as_of.year - 1)
    covered = dividend_coverage(root, fin_cfg.get("dividend_coverage_file"), as_of.year - span, as_of.year - 1)
    alerts_latest = db.conn.execute(
        "SELECT MAX(d) FROM (SELECT MAX(notice_date) d FROM trading_attention "
        "UNION ALL SELECT MAX(announced_date) FROM trading_disposal)").fetchone()[0]
    series = load_price_series(root, symbols, as_of, int(ref_cfg["rs_sessions"]) + 1)
    returns = {s: price_reference(series[s], int(ref_cfg["rs_sessions"]), int(ref_cfg["atr_sessions"]))
               for s in symbols}
    valid = [r["return_60"] for r in returns.values() if r["return_60"] is not None]
    median_return = statistics.median(valid) if valid else None
    # #70 盤中零股日均量：只當參考，不是門檻；單位是股。
    from bot.odd_lot import averages as odd_lot_averages
    odd_window = int(universe.get("params", {}).get("window") or universe.get("session_count") or 20)
    odd = odd_lot_averages(db, symbols, as_of.isoformat(), odd_window)
    # #69 每股淨值、負債比、近四季營業現金流：只當參考，不是門檻；用 as_of 當天已知的最新一季。
    from bot.balance_sheet import snapshot as balance_snapshot
    balance_period = latest_known_quarter(as_of)
    balance = balance_snapshot(db, symbols, balance_period)

    out_rows = []
    for row in rows_in:
        s = row["symbol"]
        close = row.get("close")
        price = {"close": close}
        if close is None:
            price.update(result=SHORT, reason="沒有收盤價")
        elif close < float(config["price"]["max_close"]):
            price["result"] = PASS
        else:
            price.update(result=FAIL, reason=f"收盤 {close} 不低於 {config['price']['max_close']}")

        liq_cfg = config["liquidity"]
        window = int(universe.get("params", {}).get("window") or universe.get("session_count") or 20)
        avg = row.get("avg_volume_lots")
        liquidity = {"avg_volume_lots": avg, "traded_days": row.get("traded_days"), "window": window}
        reasons = []
        if avg is None:
            liquidity.update(result=SHORT, reason="沒有均量")
        else:
            if avg < float(liq_cfg["min_avg_lots"]):
                reasons.append(f"{window} 日均量 {avg:,.0f} 張低於 {liq_cfg['min_avg_lots']:,.0f}")
            if liq_cfg.get("require_all_days_traded") and (row.get("traded_days") or 0) < window:
                reasons.append(f"{window} 天中只有 {row.get('traded_days')} 天有成交")
            liquidity["result"] = FAIL if reasons else PASS
            if reasons:
                liquidity["reason"] = "；".join(reasons)

        concentration = concentration_check(db, s, as_of, conc_cfg, alerts_latest)
        rev = revenue_check(financials["revenue"][s], as_of, int(fin_cfg["revenue_months"]))
        eps = eps_check(financials["eps"][s], as_of, float(fin_cfg["min_eps_ttm_exclusive"]))
        div = dividend_check(dividends.get(s, {}), financials["listed"][s], as_of, span,
                             int(fin_cfg["min_paid_years"]), covered is None or s in covered)
        financial = {"revenue": rev, "eps": eps, "dividend": div,
                     "result": combine([rev["result"], eps["result"], div["result"]])}
        short_history = []
        if rev["months_available"] < 24:
            short_history.append("月營收不滿 24 個月")
        if eps["quarters_available"] < 8:
            short_history.append("季報不滿 8 季")
        if div["result"] == SHORT:
            short_history.append(f"股利不滿 {span} 年")

        ref = dict(returns[s])
        ref["rs_60"] = (None if ref["return_60"] is None or median_return is None
                        else round(ref["return_60"] - median_return, 2))
        ref.update(revenue_reference(financials["yoy"][s], as_of, int(ref_cfg["accel_months"])))
        ref["min_volume_lots"] = row.get("min_volume_lots")
        odd_row = odd["rows"].get(s, {})
        ref["odd_lot_avg_shares"] = odd_row.get("avg_shares")
        ref["odd_lot_avg_amount"] = odd_row.get("avg_amount")
        ref["odd_lot_traded_days"] = odd_row.get("traded_days")
        bal = balance.get(s, {})
        ref["bvps"] = bal.get("bvps")
        ref["price_to_book"] = (round(close / bal["bvps"], 2)
                                if close is not None and (bal.get("bvps") or 0) > 0 else None)
        ref["debt_ratio"] = bal.get("debt_ratio")
        ref["statement_type"] = bal.get("statement_type")
        # 負債比的金融業註記：報表格式是金融業，或產業別屬金融保險／證券（證券商的報表格式是一般業）。
        ref["financial_industry"] = (bal.get("statement_type") == "financial"
                                     or is_financial_industry(financials["industry"][s]))
        ocf = bal.get("operating_cash_flow_ttm")
        ref["operating_cash_flow_ttm_m"] = None if ocf is None else round(ocf / 1000, 1)   # 仟元 → 百萬元

        groups = {"price": price, "liquidity": liquidity, "concentration": concentration, "financial": financial}
        result = combine([g["result"] for g in groups.values()])
        reasons = [f"{GROUP_NAMES[k]}：{groups[k]['reason']}" for k in ("price", "liquidity", "concentration")
                   if groups[k].get("reason")]
        reasons += [f"財務：{part['reason']}" for part in (rev, eps, div) if part.get("reason")]
        out_rows.append({"symbol": s, "name": row.get("name", ""), "market": row.get("market", ""),
                         "result": result, "reasons": reasons, "history_short": short_history,
                         **groups, "reference": ref})

    funnel = []
    remaining = out_rows
    for key in GROUPS:
        remaining = [r for r in remaining if r[key]["result"] == PASS]
        funnel.append({"group": key, "name": GROUP_NAMES[key], "remaining": len(remaining)})
    counts = {k: {v: sum(1 for r in out_rows if r[k]["result"] == v) for v in (PASS, FAIL, SHORT)} for k in GROUPS}
    counts["overall"] = {v: sum(1 for r in out_rows if r["result"] == v) for v in (PASS, FAIL, SHORT)}
    for part in ("revenue", "eps", "dividend"):
        counts[f"financial.{part}"] = {v: sum(1 for r in out_rows if r["financial"][part]["result"] == v)
                                       for v in (PASS, FAIL, SHORT)}
    return {"as_of": as_of.isoformat(), "generated_at": now_tw().isoformat(timespec="seconds"),
            "universe_generated_at": universe.get("generated_at"), "config": config,
            "notes": {"median_return_60": median_return, "alerts_latest": alerts_latest,
                      "latest_known_month": latest_known_month(as_of),
                      "latest_known_quarter": latest_known_quarter(as_of),
                      "dividend_years": f"{as_of.year - span}～{as_of.year - 1}",
                      "odd_lot": {k: odd[k] for k in ("sessions", "dates", "complete", "first_date", "last_date")},
                      "balance": {"period": balance_period, "symbols": len(balance)}},
            "symbols": len(out_rows), "funnel": funnel, "counts": counts, "rows": out_rows}


# ---------------------------------------------------------------- 輸出

def _fmt(value, digits=2) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:,.{digits}f}"
    return f"{value:,}" if isinstance(value, int) else str(value)


def _odd_lot_note(odd: Optional[dict]) -> str:
    if not odd or not odd.get("dates"):
        return "- 盤中零股日均量：還沒有資料（#70）。"
    tail = "" if odd.get("complete") else f"，不滿 {odd['sessions']} 個交易日"
    return (f"- 盤中零股日均量：{odd['first_date']}～{odd['last_date']} 共 {odd['dates']} 個交易日{tail}"
            "（單位是股，不含盤後零股；只當參考，不是門檻）。")


def _balance_note(balance: Optional[dict]) -> str:
    if not balance or not balance.get("symbols"):
        return "- 每股淨值、負債比、營業現金流：還沒有資料（#69）。"
    return (f"- 每股淨值、負債比：{balance['period']}（{balance['symbols']} 檔有資料）；營業現金流是近四季合計。"
            "負債比標 * 的是金融業，本來就高，不能和一般業比。都只當參考，不是門檻。")


def render_markdown(result: dict) -> str:
    n = result["notes"]
    lines = [f"# 低價股篩選報告（{result['as_of']}）", "",
             f"產生時間 {result['generated_at']}。名單 {result['symbols']} 檔（#59，收盤 < 30 元的普通股）。",
             "只列數值與是否通過，不是買賣建議。", "",
             "## 各關剩餘檔數", "", "| 關卡 | 剩餘 |", "|---|---|", f"| 名單 | {result['symbols']} |"]
    lines += [f"| {f['name']} | {f['remaining']} |" for f in result["funnel"]]
    lines += ["", "## 各項結果（不分先後）", "", "| 項目 | 通過 | 沒通過 | 資料不足 |", "|---|---|---|---|"]
    labels = {"price": "價格", "liquidity": "流動性", "concentration": "股權集中度", "financial": "財務（三項）",
              "financial.revenue": "　近 12 月營收不衰退", "financial.eps": "　近四季 EPS 合計 > 0",
              "financial.dividend": f"　{n['dividend_years']} 至少 3 年配現金", "overall": "全部"}
    for key, label in labels.items():
        c = result["counts"][key]
        lines.append(f"| {label} | {c['pass']} | {c['fail']} | {c['insufficient']} |")
    lines += ["", "## 資料時點", "",
              f"- 月營收：最新已知月份 {n['latest_known_month']}（次月 11 日起才算知道）。",
              f"- 季報：最新已知季別 {n['latest_known_quarter']}（法定期限隔天才算知道）。",
              f"- 現金股利：{n['dividend_years']}（除息日年份）。",
              f"- 注意／處置股資料最新到 {n['alerts_latest']}。",
              _odd_lot_note(n.get("odd_lot")),
              _balance_note(n.get("balance")),
              f"- 60 日報酬中位數 {_fmt(n['median_return_60'])}%（相對強度 = 個股 − 中位數；快取價格未還原除權息）。",
              ""]

    def table(rows, title, with_reasons):
        out = [f"## {title}（{len(rows)} 檔）", ""]
        if not rows:
            return out + ["（無）", ""]
        head = "| 代號 | 名稱 | 收盤 | 20 日均量 | 零股日均(股) | 每股淨值 | 負債比% | 營業現金流(百萬) | 千張占比% | 股東人數 | 近 60 天注意 | 營收變化% | EPS 近四季 | 配息年數 | RS60 | 營收年增% | 加速 | ATR% |"
        out += [head + (" 原因 |" if with_reasons else ""), "|" + "---|" * (18 + with_reasons)]
        for r in rows:
            c, f, ref = r["concentration"], r["financial"], r["reference"]
            cells = [r["symbol"], r["name"], _fmt(r["price"]["close"]), _fmt(r["liquidity"]["avg_volume_lots"], 0),
                     _fmt(ref.get("odd_lot_avg_shares"), 0),
                     _fmt(ref.get("bvps")),
                     _fmt(ref.get("debt_ratio")) + ("*" if ref.get("financial_industry") or ref.get("statement_type") == "financial" else ""),
                     _fmt(ref.get("operating_cash_flow_ttm_m"), 0),
                     _fmt(c.get("pct_1000")), _fmt(c.get("holders")),
                     _fmt(next((v for k, v in c.items() if k.startswith("attention_days_")), None)),
                     _fmt(f["revenue"].get("change_pct")), _fmt(f["eps"].get("eps_ttm")),
                     f"{f['dividend']['paid_years']}/{f['dividend']['span']}",
                     _fmt(ref.get("rs_60")), _fmt(ref.get("revenue_yoy_latest")), _fmt(ref.get("revenue_accel")),
                     _fmt(ref.get("atr_pct"))]
            if with_reasons:
                cells.append("；".join(r["reasons"] + ([f"歷史：{'、'.join(r['history_short'])}"]
                                                       if r["history_short"] else [])))
            out.append("| " + " | ".join(str(x).replace("|", "/") for x in cells) + " |")
        return out + [""]

    rows = result["rows"]
    liquid = [r for r in rows if r["price"]["result"] == PASS and r["liquidity"]["result"] == PASS]
    lines += table([r for r in rows if r["result"] == PASS], "全部通過", False)
    lines += table([r for r in liquid if r["result"] == SHORT], "通過價格與流動性、其餘有資料不足", True)
    lines += table([r for r in liquid if r["result"] == FAIL], "通過價格與流動性、但沒通過其他門檻", True)
    lines += [f"其餘 {len(rows) - len(liquid)} 檔沒通過價格或流動性，明細在 `latest.json`。", ""]
    return "\n".join(lines)


def write_outputs(root: Path, result: dict) -> dict:
    folder = Path(root) / OUTPUT_REL
    folder.mkdir(parents=True, exist_ok=True)
    md = render_markdown(result)
    paths = {}
    for name in ("latest", result["as_of"]):
        atomic_json(folder / f"{name}.json", result)
        (folder / f"{name}.md").write_text(md, encoding="utf-8")
        paths[name] = str(folder / f"{name}.md")
    return paths


def _entry_values(row: dict) -> dict:
    c, f = row["concentration"], row["financial"]
    return {"close": row["price"]["close"], "avg_volume_lots": row["liquidity"]["avg_volume_lots"],
            "pct_1000": c.get("pct_1000"), "holders": c.get("holders"),
            "revenue_change_pct": f["revenue"].get("change_pct"), "eps_ttm": f["eps"].get("eps_ttm"),
            "paid_years": f["dividend"]["paid_years"]}


def export_universe(result: dict, path: Path, *, include: Sequence[str] = (PASS,),
                    extra_symbols: Sequence[str] = (), today: Optional[str] = None) -> dict:
    """#65：把篩選結果併進 `config/lowprice_universe.json`（使用者看過才提交）。

    - 新通過（result 在 include 內，或代號在 extra_symbols）的標的加入，記下加入日期與加入時的數值。
    - 已在名單上的不動加入日期與加入時的數值，只更新 `latest`（最近一次篩選的結果與數值）。
    - 不再通過的不刪除，`status` 標成 `not_passing`（仍然收日 K）；要不要移除由使用者決定。
    """
    today = today or now_tw().date().isoformat()
    path = Path(path)
    doc = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"symbols": []}
    entries = {e["symbol"]: e for e in doc.get("symbols", [])}
    rows = {r["symbol"]: r for r in result["rows"]}
    chosen = {s for s, r in rows.items() if r["result"] in include} | set(extra_symbols)
    added, flagged = [], []
    for symbol in sorted(chosen):
        row = rows.get(symbol)
        if row is None:
            raise ValueError(f"{symbol} 不在這次篩選的名單裡")
        if symbol not in entries:
            entries[symbol] = {"symbol": symbol, "name": row.get("name", ""), "market": row.get("market", ""),
                               "added": today, "added_as_of": result["as_of"], "added_result": row["result"],
                               "added_values": _entry_values(row)}
            added.append(symbol)
    for symbol, entry in entries.items():
        row = rows.get(symbol)
        entry["latest"] = ({"as_of": result["as_of"], "result": row["result"], "values": _entry_values(row)}
                           if row else {"as_of": result["as_of"], "result": "not_in_universe"})
        passing = symbol in chosen
        if not passing and entry.get("status") != "not_passing":
            flagged.append(symbol)
        entry["status"] = "active" if passing else "not_passing"
    doc = {"_說明": "#65 低價股名單：由 `python -m bot.lowprice_screen --export-universe` 產生，使用者確認後提交。"
                    "status=not_passing 的標的仍收日 K，要不要移除由使用者決定。",
           "updated": today, "screen_as_of": result["as_of"], "include": list(include),
           "symbols": [entries[s] for s in sorted(entries)]}
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(path, doc)
    return {"path": str(path), "total": len(entries), "added": added, "newly_not_passing": flagged}


def main(argv: Optional[Sequence[str]] = None) -> int:
    from bot.cli_encoding import configure_console
    from bot.stock_db import StockDB

    configure_console()
    parser = argparse.ArgumentParser(description="低價股篩選報告：價格、流動性、股權集中度、財務")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--universe", type=Path, help=f"名單檔（預設 {UNIVERSE_REL}）")
    parser.add_argument("--config", type=Path, help=f"門檻檔（預設 {CONFIG_REL}）")
    parser.add_argument("--no-write", action="store_true", help="只印摘要，不寫檔")
    parser.add_argument("--export-universe", type=Path,
                        help="把結果併進名單檔（例如 config/lowprice_universe.json）；使用者確認後才提交")
    parser.add_argument("--include-insufficient", action="store_true",
                        help="--export-universe 時連「資料不足」但沒有任何一項沒過的也加入")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    universe = json.loads((args.universe or root / UNIVERSE_REL).read_text(encoding="utf-8"))
    db = StockDB.open(root=root)
    try:
        result = screen(root, db=db, universe=universe, config=load_config(root, args.config))
    finally:
        db.close()
    summary = {"as_of": result["as_of"], "funnel": result["funnel"], "counts": result["counts"]}
    if not args.no_write:
        summary["outputs"] = write_outputs(root, result)
    if args.export_universe:
        include = (PASS, SHORT) if args.include_insufficient else (PASS,)
        target = args.export_universe if args.export_universe.is_absolute() else root / args.export_universe
        summary["export"] = export_universe(result, target, include=include)
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
