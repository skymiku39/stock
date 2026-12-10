import datetime as dt
import math
import sqlite3

import pytest

from bot import crash_classify as cc
from bot.factor_research import Series


def _dates(n, start="2021-03-01"):
    d, out = dt.date.fromisoformat(start), []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += dt.timedelta(days=1)
    return out


def _series(sym, closes, dates=None, opens=None):
    dates = dates or _dates(len(closes))
    opens = opens or list(closes)
    return Series(sym, list(dates), list(opens), list(closes), list(closes), [1000.0] * len(closes))


def _steps(start, rets):
    out = [start]
    for r in rets:
        out.append(out[-1] * (1 + r))
    return out


def test_market_levels_treat_split_day_as_zero_return():
    m = _series("0050", [100.0, 101.0, 25.25, 25.5])
    levels = cc.market_levels(m)
    d = m.dates
    assert levels[d[1]] == pytest.approx(1.01)
    assert levels[d[2]] == pytest.approx(1.01)            # 1 拆 4 的 −75% 不算
    assert levels[d[3]] == pytest.approx(1.01 * 25.5 / 25.25)


def test_find_event_measures_drop_from_latest_20_day_high_and_same_window_market():
    closes = [100.0] * 20 + _steps(100.0, [-0.04, -0.04, -0.04])[1:] + [86.0] * 70
    s = _series("2454", closes)
    market = _series("0050", _steps(100.0, [0.0] * 19 + [-0.01, -0.01, -0.01] + [0.0] * 70))
    events = cc.find_events(s, cc.market_levels(market), revenue=[("2021-01-11", 12.5)])
    assert len(events) == 1
    ev = events[0]
    assert ev.date == s.dates[22]                           # 第三天累計 −11.5% 才跨過 10%
    assert ev.peak_date == s.dates[19]                      # 同價取最近一天
    assert ev.stock_ret == pytest.approx(0.96 ** 3 - 1)
    assert ev.market_ret == pytest.approx(0.99 ** 3 - 1)    # 高點（第 19 天）到事件日（第 22 天）
    assert ev.yoy == 12.5
    assert set(ev.returns) == {5, 10, 20, 60}


def test_cooldown_counts_only_first_event_and_data_break_is_skipped():
    closes = _steps(100.0, [0.0] * 19 + [-0.015] * 50)          # 第 20 天起每天跌 1.5%
    s = _series("2603", closes)
    levels = cc.market_levels(_series("0050", [50.0] * len(closes)))
    # 0.985^7 ≈ −10.0%，第 26 天第一次成立；之後每天都成立，冷卻 20 天後第 47 天是第二件
    assert [s.dates.index(e.date) for e in cc.find_events(s, levels, cooldown=20)] == [26, 47, 68]
    assert len(cc.find_events(s, levels, cooldown=0)) == len(closes) - 26
    # 單日跌 20% 超過漲跌幅限制 → 視為資料斷點（多半是減資或拆股沒有事件）而略過
    broken = _series("2603", [100.0] * 20 + [80.0] * 30)
    counters = {}
    assert cc.find_events(broken, cc.market_levels(_series("0050", [50.0] * 50)), counters=counters) == []
    assert counters["data_break"] >= 1


def test_event_without_market_bar_is_skipped():
    closes = [100.0] * 20 + _steps(100.0, [-0.06, -0.06])[1:] + [88.0] * 5
    s = _series("3008", closes)
    market = _series("0050", [50.0] * 21, dates=s.dates[:21])   # 事件日 0050 沒有日 K（例如拆股停止交易）
    counters = {}
    assert cc.find_events(s, cc.market_levels(market), counters=counters) == []
    assert counters["no_market"] == 6                          # 第 21～26 天都成立、都沒有大盤


def test_primary_rule_boundaries_and_share_rule():
    primary = {r.name: r for r in cc.RULES}["primary"].classify
    assert primary(-0.12, -0.05) == "market"
    assert primary(-0.12, -0.0499) == "mixed"
    assert primary(-0.12, -0.02) == "mixed"
    assert primary(-0.12, -0.0199) == "stock"
    assert primary(-0.12, 0.03) == "stock"
    share = {r.name: r for r in cc.RULES}["share"].classify
    assert share(-0.20, -0.10) == "market"
    assert share(-0.20, -0.04) == "stock"
    assert share(-0.20, -0.06) == "mixed"
    assert share(-0.20, 0.02) == "stock"


def test_known_yoy_uses_availability_date():
    rev = [("2023-02-11", -3.0), ("2023-03-11", 8.0)]
    assert cc.known_yoy(rev, "2023-02-10") is None
    assert cc.known_yoy(rev, "2023-02-11") == -3.0
    assert cc.known_yoy(rev, "2023-03-10") == -3.0
    assert cc.known_yoy(rev, "2023-03-11") == 8.0
    assert cc.revenue_group(None) == "none"
    assert cc.revenue_group(0.0) == "neg"
    assert cc.revenue_group(0.1) == "pos"


def test_forward_return_buys_next_open_and_stops_at_data_end():
    s = _series("1301", [10.0, 10.0, 10.5, 11.0], opens=[10.0, 10.2, 10.4, 10.8])
    assert cc.forward_return(s, 0, 2) == pytest.approx(10.5 / 10.2 - 1)
    assert cc.forward_return(s, 0, 3) == pytest.approx(11.0 / 10.2 - 1)
    assert cc.forward_return(s, 1, 3) is None
    jump = _series("1301", [10.0, 10.0, 13.0, 13.0])
    assert cc.forward_return(jump, 0, 3) is None              # 持有期間有斷點


def test_summary_and_clustered_t():
    pairs = [("2022-01-03", 0.10), ("2022-01-03", 0.10), ("2022-02-07", -0.02), ("2022-03-01", 0.04)]
    s = cc.summarize(pairs)
    assert (s["n"], s["dates"], s["months"], s["max_per_date"]) == (4, 3, 3, 2)
    assert s["mean"] == pytest.approx(5.5)
    assert s["win"] == pytest.approx(75.0)
    assert s["p10"] == pytest.approx(100 * (-0.02 + 0.3 * 0.06))
    # 手算：平均 0.055；每月 (x − 平均) ÷ 4 的加總，變異數 = G/(G−1) × Σ²，G = 3
    sums = [2 * 0.045 / 4, -0.075 / 4, -0.015 / 4]
    var = 1.5 * sum(v * v for v in sums)
    assert s["t_month"] == pytest.approx(0.055 / math.sqrt(var))
    assert cc.summarize([]) == {"n": 0}
    # 差異的 t 和差的正負號一致
    a = [("2022-01-03", 0.05), ("2022-02-07", 0.03), ("2022-03-01", 0.04), ("2022-04-01", 0.06)]
    b = [("2022-01-04", 0.01), ("2022-02-08", -0.01), ("2022-03-02", 0.00), ("2022-04-05", 0.02)]
    d = cc.difference(a, b)
    assert d["diff"] == pytest.approx(4.0)
    assert d["t_month"] > 0
    assert cc.difference(b, a)["t_month"] == pytest.approx(-d["t_month"])
    assert cc.difference([], b) == {"diff": None, "t_month": None}


def _event(date, stock_ret, market_ret, yoy, ret):
    return cc.Event("2603", date, 0, date, stock_ret, market_ret, yoy=yoy, returns={h: ret for h in cc.HORIZONS})


def test_tabulate_splits_segments_classes_and_revenue():
    rule = {r.name: r for r in cc.RULES}["primary"]
    events = [_event("2021-05-03", -0.12, -0.08, 5.0, 0.06), _event("2021-06-01", -0.11, 0.01, -2.0, -0.01),
              _event("2024-03-04", -0.12, -0.03, None, 0.02), _event("2019-06-03", -0.12, -0.08, 5.0, 0.5),
              _event("2026-11-03", -0.12, -0.08, 5.0, 0.5)]
    out = cc.tabulate(events, rule)
    assert out["train"]["market"]["20"]["n"] == 1
    assert out["train"]["stock"]["20"]["n"] == 1
    assert out["train"]["all"]["20"]["n"] == 2                # 兩段以外的事件不算
    assert out["valid"]["mixed"]["5"]["mean"] == pytest.approx(2.0)
    assert out["diff"]["train"]["20"]["diff"] == pytest.approx(7.0)
    rev = cc.tabulate(events, rule, by_revenue=True)
    assert set(rev["train"]) == {"market|pos", "stock|neg", "all"}
    assert rev["valid"]["mixed|none"]["20"]["n"] == 1
    assert rev["diff"]["train"]["market:20"] == {"diff": None, "t_month": None}


def _make_db(path, symbols_closes, revenue=()):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE price_history (symbol TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, "
                "volume REAL)")
    con.execute("CREATE TABLE ex_rights_events (symbol TEXT, ex_date TEXT, kind TEXT, prev_close REAL, "
                "reference_price REAL)")
    con.execute("CREATE TABLE monthly_revenue (symbol TEXT, year_month TEXT, yoy_pct REAL)")
    for sym, closes in symbols_closes.items():
        for date, c in zip(_dates(len(closes), "2021-01-04"), closes):
            con.execute("INSERT INTO price_history VALUES (?,?,?,?,?,?,?)", (sym, date, c, c, c, c, 1000))
    con.executemany("INSERT INTO monthly_revenue VALUES (?,?,?)", revenue)
    con.commit()
    con.close()


def test_load_is_read_only_excludes_2330_and_evaluate_renders(tmp_path):
    n = 140
    drop = [100.0] * 30 + _steps(100.0, [-0.04] * 3)[1:] + [88.0] * (n - 33)
    flat_market = [50.0] * n
    db = tmp_path / "stock.db"
    _make_db(db, {"2454": drop, "2330": drop, "0050": flat_market},
             revenue=[("2454", "2020-12", 15.0)])
    before = db.stat().st_mtime_ns
    data = cc.load(db, ["2454", "2330"], start="2021-01-01", end="2026-10-31")
    assert set(data["series"]) == {"2454"}
    assert data["revenue"]["2454"] == [("2021-01-11", 15.0)]
    assert db.stat().st_mtime_ns == before
    result = cc.evaluate(data)
    assert result["events"] == 1
    assert result["by_rule"]["primary"]["train"]["stock"]["20"]["n"] == 1
    text = cc.render(result)
    assert "個股自己跌" in text and "敏感度" in text


def test_load_requires_market_series(tmp_path):
    db = tmp_path / "stock.db"
    _make_db(db, {"2454": [100.0] * 30})
    with pytest.raises(ValueError):
        cc.load(db, ["2454"], start="2021-01-01")
