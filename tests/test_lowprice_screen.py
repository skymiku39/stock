"""#64 低價股篩選：每條門檻的邊界、資料不足、月營收與季報的已知日規則、缺資料不當通過。不連網。"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest

from bot import lowprice_screen as ls
from bot.stock_db import StockDB

D = dt.date


# ---------------------------------------------------------------- 已知日規則

@pytest.mark.parametrize("day, month", [
    (D(2026, 12, 10), "2026-10"), (D(2026, 12, 11), "2026-11"),
    (D(2026, 1, 10), "2025-11"), (D(2026, 1, 11), "2025-12"),
])
def test_latest_known_month_uses_day_11(day, month):
    assert ls.latest_known_month(day) == month


@pytest.mark.parametrize("day, period", [
    (D(2026, 11, 14), "2026Q2"), (D(2026, 11, 15), "2026Q3"),
    (D(2026, 3, 31), "2025Q3"), (D(2026, 4, 1), "2025Q4"),
    (D(2026, 5, 16), "2026Q1"), (D(2026, 8, 31), "2026Q1"), (D(2026, 9, 1), "2026Q2"),
])
def test_latest_known_quarter_uses_legal_deadline(day, period):
    assert ls.latest_known_quarter(day) == period


# ---------------------------------------------------------------- 營收

def _months(last="2026-10", n=24, value=100.0, **override):
    out = {ls._month_add(last, -i): value for i in range(n)}
    out.update(override)
    return out


def test_revenue_equal_passes_and_lower_fails():
    rev = _months()
    out = ls.revenue_check(rev, D(2026, 12, 8))
    assert out["result"] == "pass" and out["recent"] == out["prior"] == 1200 and out["change_pct"] == 0
    rev["2026-10"] = 99.0
    out = ls.revenue_check(rev, D(2026, 12, 8))
    assert out["result"] == "fail" and "低於" in out["reason"]


def test_revenue_uses_only_announced_months():
    # 2026-11 營收 12-11 才知道：12-10 不能用，12-11 才用
    rev = _months(last="2026-11", n=25)
    rev["2026-11"] = 1.0
    assert ls.revenue_check(rev, D(2026, 12, 10))["result"] == "pass"
    out = ls.revenue_check(rev, D(2026, 12, 11))
    assert out["latest_month"] == "2026-11" and out["result"] == "fail"


def test_revenue_missing_month_or_short_history_is_insufficient():
    rev = _months()
    rev["2025-03"] = None
    out = ls.revenue_check(rev, D(2026, 12, 8))
    assert out["result"] == "insufficient" and "2025-03" in out["reason"]
    out = ls.revenue_check(_months(n=23), D(2026, 12, 8))
    assert out["result"] == "insufficient" and out["months_available"] == 23
    assert ls.revenue_check({}, D(2026, 12, 8))["result"] == "insufficient"


# ---------------------------------------------------------------- EPS

def test_eps_ttm_from_cumulative_values():
    cum = {"2025Q3": 0.9, "2025Q4": 1.2, "2026Q3": 0.6}
    assert ls.eps_ttm(cum, "2026Q3") == (round(0.6 + 1.2 - 0.9, 4), [])
    assert ls.eps_ttm({"2025Q4": -0.3}, "2025Q4") == (-0.3, [])
    assert ls.eps_ttm({"2026Q3": 0.6, "2025Q4": 1.2}, "2026Q3") == (None, ["2025Q3"])


@pytest.mark.parametrize("q3, result", [(0.3, "fail"), (0.31, "pass"), (0.2, "fail")])
def test_eps_boundary_is_strictly_positive(q3, result):
    # 近四季 = q3 + 1.0 − 1.3；q3 = 0.3 時剛好 0，不算通過
    cum = {"2025Q3": 1.3, "2025Q4": 1.0, "2026Q3": q3}
    assert ls.eps_check(cum, D(2026, 12, 8))["result"] == result


def test_eps_ignores_quarter_not_yet_due_and_flags_missing():
    cum = {"2025Q2": 0.5, "2025Q4": 1.0, "2026Q2": 0.4, "2026Q3": -5.0}
    # 11-14 只知道 2026Q2：0.4 + 1.0 − 0.5 = 0.9；Q3 的 −5 還不能用
    out = ls.eps_check(cum, D(2026, 11, 14))
    assert out["latest_quarter"] == "2026Q2" and out["eps_ttm"] == 0.9 and out["result"] == "pass"
    out = ls.eps_check(cum, D(2026, 11, 15))
    assert out["result"] == "insufficient" and "2025Q3" in out["reason"]
    assert ls.eps_check({}, D(2026, 12, 8))["result"] == "insufficient"


# ---------------------------------------------------------------- 股利

def _years(*paid):
    return {y: {"paid": y in paid} for y in range(2021, 2026)}


def test_dividend_three_of_five_years():
    out = ls.dividend_check(_years(2021, 2023, 2025), "1990-01-01", D(2026, 12, 8))
    assert out["result"] == "pass" and out["paid_years"] == 3 and out["years"] == "2021～2025"
    out = ls.dividend_check(_years(2024, 2025), "1990-01-01", D(2026, 12, 8))
    assert out["result"] == "fail"


def test_dividend_short_listing_or_not_collected_is_insufficient():
    out = ls.dividend_check(_years(2024, 2025), "2022-05-01", D(2026, 12, 8))
    assert out["result"] == "insufficient" and "上市日" in out["reason"]
    assert ls.dividend_check(_years(), None, D(2026, 12, 8))["result"] == "insufficient"
    out = ls.dividend_check(_years(), "1990-01-01", D(2026, 12, 8), covered=False)
    assert out["result"] == "insufficient" and "還沒回補" in out["reason"]
    # 已經數到 3 年就算通過，即使上市不滿 5 年
    assert ls.dividend_check(_years(2023, 2024, 2025), "2022-05-01", D(2026, 12, 8))["result"] == "pass"


def test_dividend_coverage_file(tmp_path: Path):
    assert ls.dividend_coverage(tmp_path, None, 2021, 2025) is None
    assert ls.dividend_coverage(tmp_path, "x.json", 2021, 2025) == set()
    (tmp_path / "x.json").write_text(json.dumps(
        {"start_year": 2021, "end_year": 2025, "symbols": {"1101": {}}}), encoding="utf-8")
    assert ls.dividend_coverage(tmp_path, "x.json", 2021, 2025) == {"1101"}
    assert ls.dividend_coverage(tmp_path, "x.json", 2022, 2026) == set()


# ---------------------------------------------------------------- 參考欄位

def test_price_reference_return_and_atr():
    series = [{"close": 10.0, "high": 10.5, "low": 9.5} for _ in range(60)] + \
             [{"close": 12.0, "high": 12.5, "low": 11.5}]
    out = ls.price_reference(series, 60, 14)
    assert out["return_60"] == 20.0
    # 最後一天 TR = max(1.0, 2.5, 1.5) = 2.5，其餘 13 天 1.0 → ATR = 15.5/14
    assert out["atr_pct"] == round(100 * (15.5 / 14) / 12.0, 2)
    assert ls.price_reference(series[:30], 60, 14)["return_60"] is None
    series[-5]["high"] = None
    assert ls.price_reference(series, 60, 14)["atr_pct"] is None


def test_revenue_reference_acceleration():
    yoy = {"2026-10": 30.0, "2026-09": 20.0, "2026-08": 10.0, "2026-07": 5.0, "2026-06": 5.0, "2026-05": 5.0}
    out = ls.revenue_reference(yoy, D(2026, 12, 8), 3)
    assert out == {"revenue_yoy_latest": 30.0, "revenue_accel": 15.0}
    del yoy["2026-05"]
    assert ls.revenue_reference(yoy, D(2026, 12, 8), 3)["revenue_accel"] is None


def test_combine_order():
    assert ls.combine(["pass", "pass"]) == "pass"
    assert ls.combine(["pass", "insufficient"]) == "insufficient"
    assert ls.combine(["insufficient", "fail"]) == "fail"


# ---------------------------------------------------------------- 股權集中度（資料庫）

def _db(tmp_path: Path) -> StockDB:
    return StockDB.open(root=tmp_path)


def _disposal(db, symbol, announced, start, end):
    db.conn.execute(
        "INSERT INTO trading_disposal (market, symbol, name, announced_date, start_date, end_date, measure) "
        "VALUES ('twse', ?, '', ?, ?, ?, '')", (symbol, announced, start, end))
    db.conn.commit()


CONC = {"exclude_disposal": True, "max_pct_1000": None, "min_holders": None, "max_attention_days": None,
        "attention_window_days": 60, "alerts_max_stale_days": 5}


@pytest.mark.parametrize("announced, start, end, result", [
    ("2026-12-01", "2026-12-02", "2026-12-08", "fail"),     # 處置最後一天
    ("2026-12-07", "2026-12-09", "2026-12-20", "fail"),     # 已公告、明天開始
    ("2026-11-20", "2026-11-21", "2026-12-07", "pass"),     # 前一天已解除
    ("2026-12-09", "2026-12-10", "2026-12-20", "pass"),     # 名單日之後才公告
])
def test_disposal_boundaries(tmp_path: Path, announced, start, end, result):
    db = _db(tmp_path)
    try:
        _disposal(db, "1101", announced, start, end)
        out = ls.concentration_check(db, "1101", D(2026, 12, 8), CONC, "2026-12-08")
        assert out["result"] == result
    finally:
        db.close()


def test_stale_alerts_and_optional_thresholds(tmp_path: Path):
    db = _db(tmp_path)
    try:
        out = ls.concentration_check(db, "1101", D(2026, 12, 8), CONC, "2026-12-02")
        assert out["result"] == "insufficient" and "只到" in out["reason"]
        assert ls.concentration_check(db, "1101", D(2026, 12, 8), CONC, "2026-12-03")["result"] == "pass"
        # 設了大戶占比上限但沒有集保資料：資料不足，不當成通過
        cfg = dict(CONC, max_pct_1000=60)
        out = ls.concentration_check(db, "1101", D(2026, 12, 8), cfg, "2026-12-08")
        assert out["result"] == "insufficient"
        db.conn.execute("INSERT INTO trading_attention (market, symbol, name, notice_date, info) "
                        "VALUES ('twse', '1101', '', '2026-12-01', 'x')")
        db.conn.commit()
        cfg = dict(CONC, max_attention_days=0)
        out = ls.concentration_check(db, "1101", D(2026, 12, 8), cfg, "2026-12-08")
        assert out["result"] == "fail" and out["attention_days_60"] == 1
    finally:
        db.close()


# ---------------------------------------------------------------- 整體

def _write_cache(root: Path, days, quotes):
    folder = root / "data/cache/market_daily"
    folder.mkdir(parents=True, exist_ok=True)
    for i, day in enumerate(days):
        twse = {"tables": [{"fields": ["證券代號", "證券名稱", "成交股數", "開盤價", "最高價", "最低價", "收盤價"],
                            "data": [[s, s, "1000000", str(c), str(c + 0.5), str(c - 0.5), str(c)]
                                     for s, c in ((s, f(i)) for s, f in quotes.items())]}]}
        tpex = {"tables": [{"fields": ["代號", "名稱", "收盤", "開盤", "最高", "最低", "成交股數"],
                            "data": []}]}
        (folder / f"twse-{day}.json").write_text(json.dumps(twse, ensure_ascii=False), encoding="utf-8")
        (folder / f"tpex-{day}.json").write_text(json.dumps(tpex, ensure_ascii=False), encoding="utf-8")


def test_screen_end_to_end(tmp_path: Path, monkeypatch):
    days = [(D(2026, 9, 1) + dt.timedelta(days=i)).isoformat() for i in range(61)]
    _write_cache(tmp_path, days, {"1101": lambda i: 10.0 + i * 0.1, "1102": lambda i: 20.0})
    monkeypatch.setattr("bot.lowprice_universe.cached_sessions",
                        lambda root: [D.fromisoformat(d) for d in days])
    as_of = days[-1]
    db = _db(tmp_path)
    try:
        c = db.conn
        for s in ("1101", "1102"):
            for ym, v in _months(last=ls.latest_known_month(D.fromisoformat(as_of))).items():
                c.execute("INSERT INTO monthly_revenue (symbol, year_month, revenue, yoy_pct) VALUES (?, ?, ?, 5)",
                          (s, ym, v if s == "1101" else 50.0))
            for period, eps in (("2025Q2", 0.5), ("2025Q4", 1.0), ("2026Q2", 0.6)):
                c.execute("INSERT INTO quarterly_report (symbol, period, eps) VALUES (?, ?, ?)", (s, period, eps))
            c.execute("INSERT INTO stock_info (symbol, name, listed_date) VALUES (?, ?, '1990-01-01')", (s, s))
            for y in (2021, 2022, 2023):
                c.execute("INSERT INTO ex_rights_events (symbol, ex_date, kind, cash_dividend) VALUES (?, ?, '息', 1)",
                          (s, f"{y}-07-01"))
        c.execute("INSERT INTO trading_attention (market, symbol, name, notice_date, info) "
                  "VALUES ('twse', '9999', '', ?, 'x')", (as_of,))
        for day, shares in ((days[-2], 500), (days[-1], 1500)):      # #70：只有兩天的盤中零股行情
            c.execute("INSERT INTO odd_lot_daily (symbol, trade_date, market, shares, trades, amount) "
                      "VALUES ('1101', ?, 'twse', ?, 3, 9000)", (day, shares))
            c.execute("INSERT INTO odd_lot_daily (symbol, trade_date, market, shares, trades, amount) "
                      "VALUES ('6488', ?, 'tpex', 1, 1, 500)", (day,))
        period = ls.latest_known_quarter(D.fromisoformat(as_of))      # #69：1101 一般業、1102 金融業
        year, quarter = int(period[:4]), int(period[5])
        for p, ocf in ((period, 3000.0), (f"{year - 1}Q4", 10000.0), (f"{year - 1}Q{quarter}", 7000.0)):
            c.execute("INSERT INTO quarterly_balance (symbol, period, market, statement_type, bvps, debt_ratio, "
                      "total_equity, operating_cash_flow) VALUES ('1101', ?, 'sii', 'general', 8.0, 40.0, 1, ?)",
                      (p, ocf))
        c.execute("INSERT INTO quarterly_balance (symbol, period, market, statement_type, bvps, debt_ratio, "
                  "total_equity) VALUES ('1102', ?, 'sii', 'financial', 25.0, 92.5, 1)", (period,))
        c.commit()
        universe = {"as_of": as_of, "generated_at": "x", "params": {"window": 20}, "rows": [
            {"symbol": "1101", "name": "A", "market": "twse", "close": 16.0, "avg_volume_lots": 1000.0,
             "min_volume_lots": 800.0, "traded_days": 20},
            {"symbol": "1102", "name": "B", "market": "twse", "close": 20.0, "avg_volume_lots": 999.9,
             "min_volume_lots": 800.0, "traded_days": 20},
            {"symbol": "1103", "name": "C", "market": "twse", "close": 30.0, "avg_volume_lots": 5000.0,
             "min_volume_lots": 800.0, "traded_days": 19},
        ]}
        config = json.loads((Path(__file__).resolve().parents[1] / "config/lowprice_screen.json")
                            .read_text(encoding="utf-8"))
        config["financial"]["dividend_coverage_file"] = None
        result = ls.screen(tmp_path, db=db, universe=universe, config=config)
    finally:
        db.close()
    rows = {r["symbol"]: r for r in result["rows"]}
    assert rows["1101"]["result"] == "pass", rows["1101"]["reasons"]
    assert rows["1102"]["liquidity"]["result"] == "fail"           # 999.9 張 < 1,000
    assert rows["1102"]["financial"]["result"] == "pass"           # 營收持平、EPS 1.1、配息 3 年
    assert rows["1103"]["price"]["result"] == "fail"               # 30 元不算「低於 30」
    assert rows["1103"]["liquidity"]["result"] == "fail" and "19 天" in rows["1103"]["liquidity"]["reason"]
    assert rows["1103"]["financial"]["result"] == "insufficient"   # 完全沒有財務資料：不足，不是通過
    assert set(rows["1103"]["history_short"]) == {"月營收不滿 24 個月", "季報不滿 8 季", "股利不滿 5 年"}
    assert [f["remaining"] for f in result["funnel"]] == [2, 1, 1, 1]
    ref = rows["1101"]["reference"]
    assert ref["return_60"] == round(100 * (16.0 / 10.0 - 1), 2)
    assert ref["rs_60"] == round(ref["return_60"] - (ref["return_60"] + 0.0) / 2, 2)
    assert ref["revenue_yoy_latest"] == 5.0 and ref["min_volume_lots"] == 800.0
    assert ref["odd_lot_avg_shares"] == 1000.0 and ref["odd_lot_traded_days"] == 2
    assert rows["1102"]["reference"]["odd_lot_avg_shares"] is None      # 行情單沒列的不補 0
    assert result["notes"]["odd_lot"] == {"sessions": 20, "dates": 2, "complete": False,
                                          "first_date": days[-2], "last_date": days[-1]}
    assert (ref["bvps"], ref["price_to_book"], ref["debt_ratio"]) == (8.0, 2.0, 40.0)
    assert ref["operating_cash_flow_ttm_m"] == 6.0                       # (3000 + 10000 − 7000) 仟元
    bank = rows["1102"]["reference"]
    assert bank["statement_type"] == "financial" and bank["operating_cash_flow_ttm_m"] is None
    assert rows["1103"]["reference"]["bvps"] is None
    assert result["notes"]["balance"] == {"period": period, "symbols": 2}
    md = ls.render_markdown(result)
    assert "| 8.00 | 40.00 | 6 |" in md and "金融業" in md          # 1102 沒過流動性，不在表格裡
    assert "| 名單 | 3 |" in md and "| 財務 | 1 |" in md and "1101" in md
    assert "零股日均(股)" in md and "不滿 20 個交易日" in md and "| 1,000 |" in md
    paths = ls.write_outputs(tmp_path, result)
    assert Path(paths["latest"]).exists() and Path(paths[as_of]).exists()


@pytest.mark.parametrize("industry, expected", [
    ("金融保險業", True), ("證券業", True), ("水泥工業", False), ("", False), (None, False)])
def test_is_financial_industry(industry, expected):
    assert ls.is_financial_industry(industry) is expected


def test_broker_with_general_statement_format_gets_financial_note(tmp_path: Path, monkeypatch):
    """證券商的資產負債表有「流動資產」欄，quarterly_balance 標成 general；改看產業別加註記。"""
    days = [(D(2026, 9, 1) + dt.timedelta(days=i)).isoformat() for i in range(61)]
    symbols = {"1101": "水泥工業", "6005": "金融保險業"}
    _write_cache(tmp_path, days, {s: (lambda i: 10.0 + i * 0.1) for s in symbols})
    monkeypatch.setattr("bot.lowprice_universe.cached_sessions",
                        lambda root: [D.fromisoformat(d) for d in days])
    as_of = days[-1]
    db = _db(tmp_path)
    try:
        c = db.conn
        period = ls.latest_known_quarter(D.fromisoformat(as_of))
        for s, industry in symbols.items():
            for ym, v in _months(last=ls.latest_known_month(D.fromisoformat(as_of))).items():
                c.execute("INSERT INTO monthly_revenue (symbol, year_month, revenue, yoy_pct) VALUES (?, ?, ?, 5)",
                          (s, ym, v))
            for p, eps in (("2025Q2", 0.5), ("2025Q4", 1.0), ("2026Q2", 0.6)):
                c.execute("INSERT INTO quarterly_report (symbol, period, eps) VALUES (?, ?, ?)", (s, p, eps))
            c.execute("INSERT INTO stock_info (symbol, name, listed_date, industry) VALUES (?, ?, '1990-01-01', ?)",
                      (s, s, industry))
            for y in (2021, 2022, 2023):
                c.execute("INSERT INTO ex_rights_events (symbol, ex_date, kind, cash_dividend) VALUES (?, ?, '息', 1)",
                          (s, f"{y}-07-01"))
            # 兩檔的報表格式都是 general（資料庫不改）
            c.execute("INSERT INTO quarterly_balance (symbol, period, market, statement_type, bvps, debt_ratio, "
                      "total_equity) VALUES (?, ?, 'sii', 'general', 8.0, ?, 1)",
                      (s, period, 40.0 if s == "1101" else 85.5))
        c.execute("INSERT INTO trading_attention (market, symbol, name, notice_date, info) "
                  "VALUES ('twse', '9999', '', ?, 'x')", (as_of,))
        c.commit()
        universe = {"as_of": as_of, "generated_at": "x", "params": {"window": 20}, "rows": [
            {"symbol": s, "name": s, "market": "twse", "close": 16.0, "avg_volume_lots": 1000.0,
             "min_volume_lots": 800.0, "traded_days": 20} for s in symbols]}
        config = json.loads((Path(__file__).resolve().parents[1] / "config/lowprice_screen.json")
                            .read_text(encoding="utf-8"))
        config["financial"]["dividend_coverage_file"] = None
        result = ls.screen(tmp_path, db=db, universe=universe, config=config)
        stored = dict(c.execute("SELECT symbol, statement_type FROM quarterly_balance"))
    finally:
        db.close()
    rows = {r["symbol"]: r for r in result["rows"]}
    assert rows["6005"]["result"] == rows["1101"]["result"] == "pass"
    assert rows["6005"]["reference"]["financial_industry"] is True
    assert rows["6005"]["reference"]["statement_type"] == "general"        # 原欄位照實保留
    assert rows["1101"]["reference"]["financial_industry"] is False
    assert stored == {"1101": "general", "6005": "general"}
    md = ls.render_markdown(result)
    assert "| 85.50* |" in md and "| 40.00 |" in md and "40.00*" not in md


# ---------------------------------------------------------------- #65 名單匯出

def _result(as_of, results):
    def row(symbol, result):
        return {"symbol": symbol, "name": symbol, "market": "twse", "result": result,
                "price": {"close": 10.0}, "liquidity": {"avg_volume_lots": 2000.0},
                "concentration": {"pct_1000": 50.0, "holders": 30000},
                "financial": {"revenue": {"change_pct": 1.0}, "eps": {"eps_ttm": 0.5},
                              "dividend": {"paid_years": 4}}}
    return {"as_of": as_of, "rows": [row(s, r) for s, r in results.items()]}


def test_export_universe_merges_without_overwriting(tmp_path: Path):
    path = tmp_path / "config/lowprice_universe.json"
    first = ls.export_universe(_result("2026-12-08", {"1101": "pass", "1102": "insufficient", "1103": "fail"}),
                               path, include=("pass", "insufficient"), today="2026-12-09")
    assert first["added"] == ["1101", "1102"] and first["total"] == 2
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert [e["symbol"] for e in doc["symbols"]] == ["1101", "1102"]
    assert doc["symbols"][0]["added"] == "2026-12-09" and doc["symbols"][0]["added_values"]["eps_ttm"] == 0.5
    # 下一次：1101 不再通過 → 保留並標 not_passing；1103 新通過 → 加入；加入日期不變
    second = ls.export_universe(_result("2026-12-15", {"1101": "fail", "1103": "pass"}), path,
                                today="2026-12-16")
    doc = {e["symbol"]: e for e in json.loads(path.read_text(encoding="utf-8"))["symbols"]}
    assert second["added"] == ["1103"] and set(second["newly_not_passing"]) == {"1101", "1102"}
    assert doc["1101"]["status"] == "not_passing" and doc["1101"]["added"] == "2026-12-09"
    assert doc["1101"]["latest"]["result"] == "fail" and doc["1102"]["latest"]["result"] == "not_in_universe"
    assert doc["1103"]["status"] == "active" and doc["1103"]["added_as_of"] == "2026-12-15"


def test_export_universe_extra_symbol_must_exist(tmp_path: Path):
    with pytest.raises(ValueError, match="9999"):
        ls.export_universe(_result("2026-12-08", {"1101": "pass"}), tmp_path / "x.json", extra_symbols=["9999"])
