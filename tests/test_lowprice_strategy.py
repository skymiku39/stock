"""低價股策略（#66）：斷點切段、#68 配息資格、名單等權指數、長期部位估值、名單限制進場。"""
import datetime as dt

import pytest

from bot import lowprice_strategy as ls
from bot.stock_db import PriceBar


def day(i):
    return (dt.date(2026, 1, 1) + dt.timedelta(days=i)).isoformat()


def rows(closes, *, gap_at=None, gap_open=None):
    out = []
    for i, c in enumerate(closes):
        o = closes[i - 1] if i else c
        if i == gap_at:
            o = gap_open
        out.append((day(i), o, max(o, c) + 0.1, min(o, c) - 0.1, c, 5000.0))
    return out


def test_segment_splits_only_on_gaps_beyond_price_limit():
    closes = [10.0] * 5 + [15.0] * 5
    r = rows(closes, gap_at=5, gap_open=15.0)          # 減資：開盤跳空 +50%
    small = [{"date": day(2), "prev_close": 10.0, "open": 10.1, "close": 10.0, "marker": True}]
    big = [{"date": day(5), "prev_close": 10.0, "open": 15.0, "close": 15.0, "marker": True}]
    assert list(ls.segment("1234", r, [], small)) == ["1234"]       # 1% 的斷點不切
    parts = ls.segment("1234", r, [], small + big)
    assert list(parts) == ["1234", f"1234{ls.SEP}{day(5)}"]
    first, second = parts["1234"][0], parts[f"1234{ls.SEP}{day(5)}"][0]
    assert [b.date for b in first] == [day(i) for i in range(5)]
    assert second[0].open == 15.0 and second[0].symbol == "1234"
    assert ls.base_symbol(f"1234{ls.SEP}{day(5)}") == "1234"


def test_segment_splits_on_unrepresentable_event_and_keeps_events_per_segment():
    r = rows([10.0] * 5 + [20.0] * 5, gap_at=5, gap_open=20.0)
    reduction = {"ex_date": day(5), "prev_close": 10.0, "reference_price": 20.0}   # 參考價高於前收
    dividend = {"ex_date": day(7), "prev_close": 20.0, "reference_price": 19.0}
    parts = ls.segment("1234", r, [reduction, dividend], [])
    assert len(parts) == 2
    assert parts["1234"][1] == [] and parts[f"1234{ls.SEP}{day(5)}"][1] == [dividend]


def test_dividend_qualifier_counts_five_full_years_before_date():
    years = {"1234": {y: {"paid": y in (2021, 2023, 2025)} for y in range(2019, 2027)}}
    ok = ls.dividend_qualifier(years)
    assert ok("1234", "2026-03-01") and ok(f"1234{ls.SEP}2026-01-05", "2026-03-01")
    assert not ok("1234", "2025-12-31")     # 2020～2024 只有 2 年
    assert not ok("9999", "2026-03-01")


def test_member_index_uses_previous_day_members():
    a = [PriceBar("A", day(i), close=c) for i, c in enumerate([10, 11, 9.9])]
    b = [PriceBar("B", day(i), close=c) for i, c in enumerate([10, 5, 5])]   # 腰斬那天 B 不在名單內
    members = {day(0): {"A"}, day(1): {"A", "B"}, day(2): {"A", "B"}}
    mdd = ls.member_index_mdd({"A": a, "B": b}, {}, members, start=day(0), end=day(2))
    assert mdd == pytest.approx(5.0)        # 只有 A：+10% 後 −10%；第三天 B 持平 → 平均 −5%


class _Summary:
    def __init__(self):
        self.rounds, self.long_term_rounds = [], []
        self.equity_curve = [{"date": "2026-06-30", "equity": 1.0}]
        self.end = "2026-06-30"
        self.long_term_positions = [dict(symbol="A", entry_date="2026-01-31", mark=8.0, shares=1000,
                                         paid_twd=10000.0, received_twd=0.0, distribution_twd=300.0,
                                         entry_shares=1000)]
        self.long_term_conversions = [dict(symbol="A")]


def test_long_term_open_positions_count_as_rounds_marked_at_last_close():
    rnd, = ls.long_term_rounds(_Summary())
    assert rnd.exit_reason == "long_term_open" and rnd.hold_days == 150
    # 7.99（滑價 10 bps 進位到 0.01）× 1000，扣手續費與證交稅，加配發，減成本 → 約 −1,750
    assert -1800 < rnd.pnl_twd < -1700
    book = ls.long_term_book(_Summary())
    assert book["open"] == 1 and book["open_value_twd"] == 8000 and book["longest_hold_days"] == 150


def test_run_strategy_only_buys_listed_stocks():
    bars = {s: [PriceBar(s, day(i), open=10 + 0.1 * i, high=10.2 + 0.1 * i, low=9.9 + 0.1 * i,
                         close=10.1 + 0.1 * i, volume=100000) for i in range(30)] for s in ("A", "B")}
    bars["C"] = [PriceBar("C", day(i), open=10 - 0.1 * i, high=10.2 - 0.1 * i, low=9.8 - 0.1 * i,
                          close=9.9 - 0.1 * i, volume=100000) for i in range(30)]   # 名單內較弱的一檔
    revenue = [("2025-09-11", 0.0), ("2025-10-11", 0.0), ("2025-11-11", 0.0), ("2025-12-11", 9.0)]
    data = dict(histories=bars, ex_rights={s: [] for s in bars}, revenue={s: revenue for s in bars},
                members={day(i): {"B", "C"} for i in range(30)}, dividends={})
    s = ls.run_strategy(data, {"max_hold_days": 30, "trail_atr": 3.0, "high52_days": 5, "momentum_days": 5,
                               "slow_ma": 10, "fast_ma": 5, "breakout_days": 5, "atr_days": 5},
                        trade_start=day(0))
    assert {o["symbol"] for o in s.orders if o["side"] == "buy"} == {"B"}
