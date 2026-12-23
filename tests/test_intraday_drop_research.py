"""盤中大跌研究（#127）的單元測試：觸發、進場價、出場與成本、名單條件、帳戶。"""
import pytest

from bot import intraday_drop_research as r


def _obs(**kw):
    base = dict(symbol="1101", prev=100.0, open=99.0, low=94.0, close=96.0, ret=-0.04,
                locked_down=False, next_open=97.0)
    return dict(base, **kw)


def test_floor_tick_rounds_down_to_valid_price():
    assert r.floor_tick(97.03) == 97.0
    assert r.floor_tick(48.52) == 48.5
    assert r.floor_tick(9.999) == 9.99
    assert r.floor_tick(95.0) == 95.0


def test_no_trade_when_low_stays_above_level():
    assert r.trade(_obs(low=95.5), 5.0, 0.0, "close") is None


def test_intraday_break_buys_at_level_and_sells_at_close():
    t = r.trade(_obs(), 5.0, 0.0, "close")
    assert t["entry"] == 95.0 and t["sell"] == 96.0 and not t["gap"] and not t["forced"]
    assert t["gross"] == pytest.approx(96 / 95 - 1)
    assert t["net"] == pytest.approx(r.net(95.0, 96.0, r.DAY_TAX))
    assert t["net_fulltax"] < t["net"] < t["gross"]


def test_gap_down_open_buys_at_open_and_is_dropped_by_no_gap_filter():
    o = _obs(open=93.0, low=92.0)
    t = r.trade(o, 5.0, 0.0, "close")
    assert t["entry"] == 93.0 and t["gap"]
    assert r.trade(o, 5.0, 1.0, "close") is None


def test_overnight_exit_sells_next_open_with_full_tax():
    t = r.trade(_obs(), 5.0, 0.0, "open")
    assert t["sell"] == 97.0
    assert t["net"] == pytest.approx(r.net(95.0, 97.0, r.TAX))


def test_locked_limit_down_forces_day_trade_to_next_open():
    t = r.trade(_obs(low=90.0, close=90.0, ret=-0.10, locked_down=True, next_open=88.0), 5.0, 0.0, "close")
    assert t["forced"] and t["sell"] == 88.0
    assert t["net"] == pytest.approx(r.net(95.0, 88.0, r.TAX))


def _quotes(days, closes, *, amount=1e8, last=None):
    out = {}
    for i, (d, c) in enumerate(zip(days, closes)):
        q = dict(open=c, high=c, low=c, close=c, amount=amount, shares=1e6, bid=c, ask=c)
        if last and i == len(days) - 2:
            q.update(last)
        out[d] = {"1101": q}
    return out


def _days(n):
    return [f"2021-01-{i + 1:02d}" for i in range(n)]


def test_build_observations_uses_previous_close_and_next_open():
    days = _days(23)
    quotes = _quotes(days, [100.0] * 23, last=dict(open=99.0, low=94.0, close=96.0))
    obs = r.build_observations(days, quotes, set(), window=20)
    o = obs[days[21]][0]
    assert (o["prev"], o["open"], o["low"], o["close"], o["next_open"]) == (100.0, 99.0, 94.0, 96.0, 100.0)
    assert not o["locked_down"]


def test_build_observations_skips_low_liquidity_and_special_days():
    days = _days(23)
    assert r.build_observations(days, _quotes(days, [100.0] * 23, amount=1e6), set(), window=20) == {}
    obs = r.build_observations(days, _quotes(days, [100.0] * 23), {("1101", days[21])}, window=20)
    assert days[21] not in obs and days[20] not in obs      # 當日與出場日是特殊日都不算


def test_liquidity_filter_ignores_the_signal_day():
    days = _days(23)
    quotes = _quotes(days, [100.0] * 23, amount=1e6, last=dict(amount=1e12))
    assert days[21] not in r.build_observations(days, quotes, set(), window=20)


def test_select_trades_takes_every_hit_in_period():
    obs = {"2021-03-01": [_obs(symbol=str(1100 + i)) for i in range(8)] + [_obs(symbol="9999", low=99.0)],
           "2025-03-01": [_obs()]}
    trades = r.select_trades(obs, 5.0, 0.0, "close", ("2021-01-01", "2021-12-31"))
    assert list(trades) == ["2021-03-01"] and len(trades["2021-03-01"]) == 8


def test_account_caps_exposure_at_max_positions():
    two = {"d1": [dict(net=0.10), dict(net=0.10)]}
    ten = {"d1": [dict(net=0.10)] * 10}
    assert r.account(two, ["d1"], capital=100.0)["final_equity"] == pytest.approx(104.0)
    assert r.account(ten, ["d1"], capital=100.0)["final_equity"] == pytest.approx(110.0)
    assert r.account(ten, ["d1"], capital=100.0)["utilization"] == 1.0


def test_random_baseline_draws_from_open_entries():
    obs = {"d1": [_obs(symbol=str(i), open=100.0, close=101.0) for i in range(10)]}
    trades = {"d1": [dict(net=0.0)] * 3}
    rnd = r.random_baseline(obs, trades, "close", runs=5)
    assert rnd["median"] == pytest.approx(r.net(100.0, 101.0, r.DAY_TAX))
