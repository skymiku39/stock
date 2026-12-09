import json

import pytest

from bot import factor_research as fr
from bot import lowprice_factor as lf
from bot import price_crosscheck as check

TWSE_FIELDS = ["證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額", "開盤價", "最高價", "最低價", "收盤價",
               "漲跌(+/-)", "漲跌價差"]
TPEX_FIELDS = ["代號", "名稱", "收盤 ", "漲跌", "開盤 ", "最高 ", "最低", "成交股數  ", "成交金額(元)"]


def _twse(rows):
    """rows: (代號, 成交股數, 開, 收, 標記)。"""
    return {"tables": [{"fields": TWSE_FIELDS, "data": [
        [c, "x", f"{v:,}", "1", "1", o, max(o, cl), min(o, cl), cl, mark, "0.00"] for c, v, o, cl, mark in rows]}]}


def _tpex(rows):
    """rows: (代號, 成交股數, 開, 收, 漲跌欄)。"""
    return {"tables": [{"fields": TPEX_FIELDS, "data": [
        [c, "x", cl, chg, o, max(o, cl), min(o, cl), f"{v:,}", "1"] for c, v, o, cl, chg in rows]}]}


@pytest.fixture(autouse=True)
def _small_min_quotes(monkeypatch):
    monkeypatch.setattr(check, "MIN_QUOTES", 1)


def _seed(root, day, twse_rows, tpex_rows):
    cache = root / check.CACHE_REL
    cache.mkdir(parents=True, exist_ok=True)
    (cache / f"twse-{day}.json").write_text(json.dumps(_twse(twse_rows), ensure_ascii=False), encoding="utf-8")
    (cache / f"tpex-{day}.json").write_text(json.dumps(_tpex(tpex_rows), ensure_ascii=False), encoding="utf-8")


def test_read_cache_keeps_common_stocks_markers_and_odd_lot_volume(tmp_path):
    _seed(tmp_path, "2026-12-01",
          [("2002", 2_000_000, "20.00", "20.50", "+"), ("0050", 9_000_000, "90.00", "90.00", "+"),
           ("1101", 22, "--", "--", " ")],
          [("6488", 1_500_000, "25.00", "24.00", "除息")])
    calendar, bars, markers, volumes = lf.read_cache(tmp_path, "2026-01-01", "2026-12-31")
    assert calendar == ["2026-12-01"]
    assert set(bars) == {"2002", "6488"}                       # ETF 不收；只有零股成交的不算一根 K
    assert bars["2002"][0] == ("2026-12-01", 20.0, 20.5, 20.0, 20.5, 2000.0)
    assert ("6488", "2026-12-01") in markers and ("2002", "2026-12-01") not in markers
    assert volumes["1101"] == {"2026-12-01": 0.022}            # 但算有成交


def _rows(closes, opens=None):
    opens = opens or closes
    return [(f"2026-01-{k + 1:02d}", o, max(o, c), min(o, c), c, 2000.0) for k, (o, c) in enumerate(zip(opens, closes))]


def test_adjust_uses_reference_price_and_shifts_typhoon_ex_date():
    rows = [r for r in _rows([20.0, 20.0, 19.0, 19.0]) if r[0] != "2026-01-02"]   # 01-02 休市
    ev = {"ex_date": "2026-01-02", "prev_close": 20.0, "reference_price": 19.0}
    s, breaks = lf.adjust("2002", rows, [ev], markers={("2002", "2026-01-03")})
    assert breaks == []                                        # 有事件的 X 不是斷點
    assert s.close == pytest.approx([19.0, 19.0, 19.0])        # 除息日前的價格乘上 19/20
    assert s.raw_close == [20.0, 19.0, 19.0]


def test_adjust_treats_unexplained_jump_as_break_with_open_as_reference():
    rows = _rows([10.0, 10.0, 21.0, 22.0], opens=[10.0, 10.0, 20.0, 21.0])  # 減資後恢復交易
    s, breaks = lf.adjust("2603", rows, [], markers=set())
    assert [b["date"] for b in breaks] == ["2026-01-03"]
    # 參考價 = 開盤 20：之前的價格乘 2，當天只算盤中 20 → 21
    assert s.close[:3] == pytest.approx([20.0, 20.0, 21.0])
    assert s.close[2] / s.close[1] - 1 == pytest.approx(0.05)


def test_adjust_marker_without_event_is_break_even_when_small():
    rows = _rows([10.0, 10.2], opens=[10.0, 10.1])
    _, breaks = lf.adjust("1236", rows, [], markers={("1236", "2026-01-02")})
    assert len(breaks) == 1 and breaks[0]["marker"] is True


def test_make_eligible_matches_lowprice_universe_rule():
    calendar = [f"2026-01-{k:02d}" for k in range(1, 23)]
    vols = {d: 1200.0 for d in calendar}
    s = fr.Series("2002", calendar, [10.0] * 22, [10.0] * 22, [10.0] * 22, [1200.0] * 22)
    ok = lf.make_eligible(calendar, {"2002": vols}, window=20)
    assert ok(s, 21, calendar[21])
    assert not ok(s, 18, calendar[18])                         # 不滿 20 個交易日
    thin = dict(vols, **{calendar[10]: 0.0})
    assert not lf.make_eligible(calendar, {"2002": thin}, window=20)(s, 21, calendar[21])
    odd = dict(vols, **{calendar[10]: 0.022})                  # 只有零股成交也算有成交
    assert lf.make_eligible(calendar, {"2002": odd}, window=20)(s, 21, calendar[21])
    pricey = fr.Series("2002", calendar, [30.0] * 22, [30.0] * 22, [30.0] * 22, [1200.0] * 22)
    assert not ok(pricey, 21, calendar[21])                    # 收盤要低於 30
    low = lf.make_eligible(calendar, {"2002": {d: 900.0 for d in calendar}}, window=20)
    assert not low(s, 21, calendar[21])


def test_score_dates_default_eligibility_unchanged_and_custom_hook():
    calendar = [f"2026-01-{k:02d}" for k in range(1, 32)] + [f"2026-02-{k:02d}" for k in range(1, 29)]
    n = len(calendar)
    series = {sym: fr.Series(sym, calendar, [10.0] * n, [10.0 + k * 0.1 for k in range(n)], [10.0] * n, [v] * n)
              for sym, v in (("A", 10_000.0), ("B", 1.0))}
    panel = fr.Panel(series, {}, {}, calendar=calendar)
    factors = [f for f in fr.FACTORS if f.name == "mom_20"]
    default = fr.score_dates(panel, factors)
    assert default["2026-02-11"]["pool"] == ["A"]              # B 成交金額不足
    custom = fr.score_dates(panel, factors, eligible_fn=lambda s, i, d: s.symbol == "B")
    assert custom["2026-02-11"]["pool"] == ["B"] and custom["2026-01-11"]["pool"] == ["B"]
