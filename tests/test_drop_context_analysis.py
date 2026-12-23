"""盤中大跌情境分析（#128）的單元測試：基本面只用已公告的、分組標籤、彙總。"""
import pytest

from bot import drop_context_analysis as a


def test_quarter_available_uses_statutory_deadlines():
    assert a.quarter_available("2024Q1") == "2024-05-15"
    assert a.quarter_available("2024Q3") == "2024-11-14"
    assert a.quarter_available("2024Q4") == "2025-03-31"


def test_ttm_series_converts_cumulative_eps():
    cum = {"2023Q1": 1.0, "2023Q2": 2.5, "2023Q4": 6.0, "2024Q1": 2.0, "2024Q2": 3.0, "2024Q4": 8.0}
    series = dict((d, (t, y)) for d, t, y in a.ttm_series(cum))
    assert series["2024-05-15"] == (pytest.approx(7.0), None)        # 2.0 + 6.0 − 1.0；一年前缺 2022
    assert series["2024-08-14"][0] == pytest.approx(6.5)             # 3.0 + 6.0 − 2.5
    assert series["2025-03-31"] == (8.0, 6.0)
    assert "2023-05-15" not in series                                # 缺去年全年就不算


def test_latest_before_is_strict():
    series = [("2024-05-15", 1.0, None), ("2024-08-14", 2.0, None)]
    assert a.latest_before(series, "2024-05-15") is None
    assert a.latest_before(series, "2024-05-16")[1] == 1.0
    assert a.latest_before(series, "2025-01-01")[1] == 2.0


def test_revenue_series_averages_three_months_and_dates_next_month():
    series = a.revenue_series([("2023-10", 10.0), ("2023-11", 20.0), ("2023-12", 30.0)])
    assert series == [("2024-01-10", pytest.approx(20.0))]


def test_labels_cover_boundaries():
    assert a.label_prev_index(-0.02) == "前一日 ≤ −2%"
    assert a.label_prev_index(0.0) == "−0.5%～+0.5%"
    assert a.label_prev_index(None) == a.NA
    assert a.label_pe(-1.0, 50.0) == "虧損"
    assert a.label_pe(5.0, 50.0) == "本益比 < 12"
    assert a.label_pe(1.0, 50.0) == "≥ 40"
    assert a.label_eps_trend(2.0, 1.0) == "近四季 EPS 成長"
    assert a.label_eps_trend(2.0, None) == a.NA
    assert a.label_run5(0.10) == "≥ +10%（漲多回檔）"
    assert a.label_run5(-0.10) == "前 5 日 ≤ −10%（續跌）"
    assert a.label_source(0.2, 0.0, 0) == "全市場"
    assert a.label_source(0.05, 0.5, 3) == "產業事件"
    assert a.label_source(0.05, 0.5, 2) == "個股事件"


def test_price_context_uses_only_earlier_closes():
    dates = [f"d{i:03d}" for i in range(241)]
    closes = [100.0] * 239 + [80.0, 999.0]                 # 最後一筆是當天，不能用
    ctx = a.price_context((dates, closes), "d240")
    assert ctx["from_high"] == pytest.approx(0.2)
    assert ctx["run5"] == pytest.approx(-0.2)
    assert a.price_context((dates, closes), "d100")["from_high"] is None


def test_market_state_uses_previous_days_only():
    obs = {f"d{i}": [dict(ret=r, open=100.0, prev=100.0)] for i, r in enumerate([0.01, -0.03, 0.02, -0.01, 0.0])}
    obs["d4"].append(dict(ret=0.0, open=96.0, prev=100.0))
    state = a.market_state(obs, sorted(obs))
    assert state["d0"]["prev_index"] is None
    assert state["d2"]["prev_index"] == pytest.approx(-0.03)
    assert state["d3"]["cum3"] == pytest.approx(1.01 * 0.97 * 1.02 - 1)
    assert state["d4"]["open_breadth"] == pytest.approx(0.5)


def test_group_stats_separates_per_trade_and_per_day_means():
    rows = ([dict(day="2021-01-04", net_open=0.10, net_close=0.0, net_c2o=0.02)] * 9
            + [dict(day="2025-01-06", net_open=-0.10, net_close=0.0, net_c2o=-0.02)])
    s = a.group_stats(rows)
    assert s["mean_open"] == pytest.approx(0.08)
    assert s["day_mean_open"] == pytest.approx(0.0)
    assert s["day_win"] == 0.5
    assert s["train_open"] == pytest.approx(0.10) and s["valid_open"] == pytest.approx(-0.10)
    assert s["mean_c2o"] == pytest.approx(0.016) and s["day_mean_c2o"] == pytest.approx(0.0)


def test_label_support_splits_early_days_from_the_rest():
    calendar = [f"2025-04-{d:02d}" for d in range(1, 31)] + [f"2025-05-{d:02d}" for d in range(1, 31)]
    assert a.label_support("2025-04-08", calendar) == "非進場期間"
    assert a.label_support("2025-04-09", calendar) == "國安基金進場後 20 個交易日內"
    assert a.label_support("2025-04-28", calendar) == "國安基金進場後 20 個交易日內"     # 第 20 個交易日
    assert a.label_support("2025-04-29", calendar) == "進場期間其餘日子"
    assert a.label_support("2024-08-05", calendar) == "非進場期間"


def test_day_range_labels():
    assert a.label_low(-0.10) == "最低 ≤ −9.5%（碰跌停）"
    assert a.label_low(-0.072) == "> −8%（觸發價附近止跌）"
    assert a.label_high(-0.01) == "最高 < 0（全天在平盤下）"
    assert a.label_high(0.03) == "≥ +2%（由紅翻黑）"
    assert a.label_close_pos(dict(high=100.0, low=90.0, close=91.0)) == "收在低點（位置 < 0.2）"
    assert a.label_close_pos(dict(high=100.0, low=90.0, close=96.0)) == "明顯拉回（≥ 0.5）"
    assert a.label_close_pos(dict(high=90.0, low=90.0, close=90.0)) == "收在低點（位置 < 0.2）"


def test_excursion_summarizes_drop_after_entry():
    records = [dict(after_low=-0.005, close_vs_entry=0.01), dict(after_low=-0.02, close_vs_entry=-0.01),
               dict(after_low=-0.04, close_vs_entry=-0.03)]
    ex = a.excursion(records)
    assert ex["median_after_low"] == pytest.approx(-0.02)
    assert ex["within_1pct"] == pytest.approx(1 / 3) and ex["beyond_3pct"] == pytest.approx(1 / 3)
    assert ex["close_above_entry"] == pytest.approx(1 / 3)
    assert a.excursion([]) == {}
