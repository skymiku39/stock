"""隔日沖研究（#109）：成本、觀察值、鎖死判定、選法、帳戶與重抽樣。"""
import datetime as dt

import pytest

from bot import overnight_research as onr


def _calendar(n):
    day, out = dt.date(2021, 1, 4), []
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day.isoformat())
        day += dt.timedelta(days=1)
    return out


def _q(o, h, low, c, shares=2_000_000, amount=None, bid=None, ask=None):
    return dict(open=o, high=h, low=low, close=c, shares=shares,
                amount=amount if amount is not None else shares * c,
                bid=c if bid is None else bid, ask=c if ask is None else ask)


def _flat(calendar, code="1101", price=100.0):
    return {d: {code: _q(price, price, price, price)} for d in calendar}


def test_tick_size_and_cost():
    assert [onr.tick_size(p) for p in (9.99, 10, 49.95, 50, 99.9, 100, 499.5, 500, 1000)] == \
        [0.01, 0.05, 0.05, 0.1, 0.1, 0.5, 0.5, 1.0, 5.0]
    flat = onr.net_return(100, 100)
    assert flat == pytest.approx(-(2 * onr.FEE + onr.TAX + 2 * onr.SLIPPAGE), abs=2e-5)
    assert onr.net_return_tick(20, 20) < onr.net_return(20, 20)      # 20 元一檔 0.25% > 10 bps


def test_observation_values_and_strong_close():
    cal = _calendar(23)
    quotes = _flat(cal)
    quotes[cal[21]]["1101"] = _q(101, 106, 100, 106, shares=6_000_000)
    quotes[cal[22]]["1101"] = _q(108, 109, 107, 107)
    obs = onr.build_observations(cal, quotes, set())
    assert cal[22] not in obs                                         # 最後一天沒有出場日
    o = obs[cal[21]][0]
    assert o["ret"] == pytest.approx(0.06) and o["pos"] == 1.0 and o["vr"] == pytest.approx(3.0)
    assert o["gross"] == pytest.approx(108 / 106 - 1) and o["net"] == pytest.approx(onr.net_return(106, 108))
    assert not o["locked_up"] and o["exit_date"] == cal[22]
    assert onr.h1(5, 3)(o) and not onr.h1(7, 3)(o) and not onr.h1(5, 3.5)(o)


def test_limit_up_lock_cannot_be_bought():
    cal = _calendar(23)
    quotes = _flat(cal)
    quotes[cal[21]]["1101"] = _q(105, 110, 105, 110, shares=6_000_000, ask=0.0)
    quotes[cal[22]]["1101"] = _q(115, 116, 112, 113)
    o = onr.build_observations(cal, quotes, set())[cal[21]][0]
    assert o["locked_up"]
    assert not onr.h1(3, 1.5)(o) and onr.h1(3, 1.5, allow_locked=True)(o)
    quotes[cal[21]]["1101"]["ask"] = 110.0                              # 漲停但還有賣單：買得到
    assert not onr.build_observations(cal, quotes, set())[cal[21]][0]["locked_up"]


def test_limit_down_lock_and_rebound_rule():
    cal = _calendar(23)
    quotes = _flat(cal)
    quotes[cal[21]]["1101"] = _q(99, 99, 94, 94)
    quotes[cal[22]]["1101"] = _q(95, 96, 94, 95)
    o = onr.build_observations(cal, quotes, set())[cal[21]][0]
    assert onr.h2(5, 0)(o) and not onr.h2(7, 0)(o) and not onr.h2(5, 2)(o)
    quotes[cal[21]]["1101"] = _q(95, 95, 90, 90, bid=0.0)
    o = onr.build_observations(cal, quotes, set())[cal[21]][0]
    assert o["locked_down"] and not onr.h2(3, 0)(o)


def test_skips_ex_rights_markers_illiquid_and_gaps():
    cal = _calendar(24)
    base = _flat(cal)
    assert cal[21] in onr.build_observations(cal, base, set())
    assert cal[21] not in onr.build_observations(cal, base, {("1101", cal[22])})      # 出場日不比價
    assert cal[21] not in onr.build_observations(cal, base, set(), {"1101": [cal[21]]})  # 當日除權息
    assert not onr.build_observations(cal, base, set(), min_avg_value=1e12)
    assert not onr.build_observations(cal, _flat(cal, code="2330"), set())
    missing = _flat(cal)
    del missing[cal[10]]["1101"]                                        # 中間一天沒成交
    obs = onr.build_observations(cal, missing, set())
    assert cal[21] not in obs and cal[22] not in obs
    no_trade = _flat(cal)
    no_trade[cal[5]]["1101"] = dict(open=None, high=None, low=None, close=100.0, shares=0, amount=0, bid=None, ask=None)
    assert cal[21] not in onr.build_observations(cal, no_trade, set())


def test_exit_uses_next_traded_day():
    cal = _calendar(25)
    quotes = _flat(cal)
    del quotes[cal[22]]["1101"]                                         # 訊號日隔天沒成交
    quotes[cal[23]]["1101"] = _q(120, 120, 120, 120)
    o = onr.build_observations(cal, quotes, set())[cal[21]][0]
    assert o["exit_date"] == cal[23] and o["gross"] == pytest.approx(0.2) and o["cc_next"] == 0.0


def test_select_trades_caps_and_orders():
    obs = {"2024-01-02": [dict(symbol=str(i), ret=r) for i, r in enumerate((0.03, 0.08, 0.05, 0.04, 0.06, 0.07, 0.09))],
           "2023-12-29": [dict(symbol="x", ret=0.05)]}
    picked = onr.select_trades(obs, lambda o: True, ("2024-01-01", "2024-12-31"), strongest_first=True)
    assert list(picked) == ["2024-01-02"]
    assert [o["ret"] for o in picked["2024-01-02"]] == [0.09, 0.08, 0.07, 0.06, 0.05]
    weakest = onr.select_trades(obs, lambda o: True, ("2024-01-01", "2024-12-31"), strongest_first=False)
    assert [o["ret"] for o in weakest["2024-01-02"]][:2] == [0.03, 0.04]


def test_account_compounds_and_drawdown():
    trades = {"2024-01-02": [dict(net=0.10)] * 5, "2024-01-03": [dict(net=-0.05)] * 5, "2025-01-02": [dict(net=0.02)]}
    acct = onr.account(trades, ["2024-01-02", "2024-01-03", "2024-01-04", "2025-01-02"], capital=100.0)
    assert acct["final_equity"] == pytest.approx(100 * 1.10 * 0.95 * (1 + 0.02 / 5))
    assert acct["max_drawdown"] == pytest.approx(0.05)
    assert acct["yearly_pnl"]["2024"] == pytest.approx(4.5) and acct["yearly_pnl"]["2025"] > 0
    assert acct["utilization"] == pytest.approx(11 / 20)
    assert onr.max_drawdown([1, 2, 1, 3]) == pytest.approx(0.5)


def test_bootstrap_and_random_are_deterministic():
    trades = {f"2024-01-{d:02d}": [dict(net=0.01 * (d % 3 - 1)), dict(net=0.02)] for d in range(2, 20)}
    assert onr.bootstrap_p5(trades) == onr.bootstrap_p5(trades)
    assert onr.bootstrap_p5({}) is None
    assert onr.bootstrap_p5({"2024-01-02": [dict(net=0.03)], "2024-01-03": [dict(net=0.03)]}) == pytest.approx(0.03)
    obs = {d: [dict(net=0.01, locked_up=False, locked_down=False)] * 8 + [dict(net=9.0, locked_up=True, locked_down=False)]
           for d in trades}
    rnd = onr.random_baseline(obs, trades)
    assert rnd == onr.random_baseline(obs, trades)
    assert rnd["p95"] == pytest.approx(0.01)                            # 鎖死的不在隨機池裡
    assert onr.random_baseline(obs, {}) is None


def test_choose_requires_positive_neighbours():
    grid = onr.H1_GRID
    means = {g: -0.001 for g in grid}
    means[(7.0, 3.0)] = 0.01                                            # 孤立的正值：不合格
    assert onr.choose(grid, means) == ((7.0, 3.0), False)
    means.update({(3.0, 1.5): 0.002, (3.0, 2.0): 0.003, (5.0, 1.5): 0.001, (5.0, 2.0): 0.001, (3.0, 3.0): 0.001})
    assert onr.choose(grid, means) == ((3.0, 2.0), True)


def test_parse_quotes_both_markets():
    tw = {"tables": [{"fields": ["指數"], "data": []}, {
        "fields": ["證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額", "開盤價", "最高價", "最低價", "收盤價",
                   "漲跌(+/-)", "漲跌價差", "最後揭示買價", "最後揭示買量", "最後揭示賣價", "最後揭示賣量", "本益比"],
        "data": [["2002", "中鋼", "52,484,394", "1", "978,254,846", "19.00", "19.05", "18.35", "18.60", "-", "0.70",
                  "18.55", "503", "--", "8", "18.60"]]}]}
    q = onr.parse_quotes(tw, "twse")["2002"]
    assert q["close"] == 18.6 and q["amount"] == 978254846 and q["bid"] == 18.55 and q["ask"] is None
    tp = {"tables": [{"fields": ["代號", "名稱", "收盤 ", "漲跌", "開盤 ", "最高 ", "最低", "成交股數  ", " 成交金額(元)",
                                 " 成交筆數 ", "最後買價", "最後賣價"],
                      "data": [["6488", "環球晶", "500.00", "+5", "495.00", "501.00", "494.00", "1,000,000",
                                "500,000,000", "9", "499.50", "500.00"]]}]}
    q = onr.parse_quotes(tp, "tpex")["6488"]
    assert q["open"] == 495.0 and q["shares"] == 1_000_000 and q["ask"] == 500.0
    assert onr.parse_quotes({"tables": []}, "twse") == {}


def test_render_mentions_verdicts():
    summary = dict(trades=10, days=5, sessions=20, mean_net=0.001, mean_gross=0.007, mean_net_tick=0.0005, win_rate=0.5,
                   final_equity=1.0, total_return=0.01, max_drawdown=0.02, yearly_pnl={"2024": 1.0}, utilization=0.1)
    hyp = dict(name="H1 強勢收盤", train_grid=[dict(params=[3.0, 1.5], **summary)], chosen=[3.0, 1.5],
               train_qualified=False, valid=summary, bootstrap_p5=-0.001, random=dict(median=0.0, p95=0.002, runs=200),
               index_drawdown=0.3, has_evidence=False,
               checks=dict(expectancy_positive=False, every_year_positive=True, beats_random_p95=False,
                           drawdown_within_index=True))
    base = dict(observations=1, mean_gross=0.0, mean_net=0.0, locked_up=0, locked_up_mean_gross=0.0, locked_up_mean_net=0.0)
    text = onr.render(dict(config=dict(train=onr.TRAIN, valid=onr.VALID, window=20, min_avg_value=5e7, fee=onr.FEE,
                                       tax=onr.TAX, slippage=onr.SLIPPAGE, capital=5e5, max_positions=5),
                           baseline=dict(train=base, valid=base), hypotheses=[hyp], h1_if_locked_fillable=summary))
    assert "沒有證據" in text and "決定段沒有" in text and "未通過" in text
