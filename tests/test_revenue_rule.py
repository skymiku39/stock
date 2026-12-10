"""營收年增率規則（#89）：凍結的規則與名單、成交金額門檻、前瞻追蹤的區段。"""
import datetime as dt
import json

from bot import forward_tracker as forward
from bot import revenue_rule as rr
from bot.stock_db import PriceBar, StockDB


def test_rule_is_frozen_and_matches_forward_tracker():
    assert rr.FIXED == dict(entry="rev_yoy_rank", rs_min=0.6, yoy_min=0.0)
    assert forward.FROZEN["revgrowth"] == {"max_hold_days": 90, "trail_atr": 4.0}
    # 其他策略的凍結參數不變。
    assert forward.FROZEN["c2"] == {"max_hold_days": 90, "trail_atr": 4.0}
    assert forward.FROZEN["lowprice"] == {"max_hold_days": 90, "trail_atr": 4.0}
    assert forward.FROZEN["swing"] == {"breakout_days": 20, "trail_atr": 4.0}


def test_committed_universe_excludes_2330_and_etfs():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    data = json.loads((root / rr.UNIVERSE_REL).read_text(encoding="utf-8"))
    assert data["symbols"] and "2330" not in data["symbols"]
    assert not any(s.startswith("00") for s in data["symbols"])
    assert rr.load_symbols(root) == data["symbols"]


def test_load_symbols_drops_excluded_even_if_listed(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / rr.UNIVERSE_REL).write_text(json.dumps({"symbols": ["2317", "2330"]}), encoding="utf-8")
    assert rr.load_symbols(tmp_path) == ["2317"]
    assert rr.load_symbols(tmp_path / "missing") == []


def _bar(sym, i, close, volume):
    day = (dt.date(2026, 1, 1) + dt.timedelta(days=i)).isoformat()
    return PriceBar(sym, day, open=close, high=close, low=close, close=close, volume=volume)


def test_liquid_days_uses_trailing_20_day_average_value():
    # 收盤 50 元 × 1,000 張 × 1000 = 5,000 萬元：剛好達標；第 20 根起才算得出平均。
    ok = [_bar("A", i, 50.0, 1000) for i in range(25)]
    thin = [_bar("B", i, 50.0, 999) for i in range(25)]
    out = rr.liquid_days({"A": ok, "B": thin})
    assert sorted(out["A"]) == [b.date for b in ok[19:]]
    assert out["B"] == set()
    # 一天爆量只會讓含那天的 20 日窗口達標。
    spike = [_bar("C", i, 50.0, 0) for i in range(25)]
    spike[21] = _bar("C", 21, 50.0, 20_000)
    assert sorted(rr.liquid_days({"C": spike})["C"]) == [b.date for b in spike[21:25]]


def test_forward_section_skipped_without_universe(tmp_path):
    assert forward._revenue_results(tmp_path, "2026-11-17") == {}


def _weekdays(start, end):
    day = start
    while day <= end:
        if day.weekday() < 5:
            yield day
        day += dt.timedelta(days=1)


def test_forward_section_trades_only_after_forward_start(tmp_path, monkeypatch):
    symbols = ["1101", "1102", "1103", "2330"]
    (tmp_path / "config").mkdir()
    (tmp_path / rr.UNIVERSE_REL).write_text(json.dumps({"symbols": symbols}), encoding="utf-8")
    db = StockDB.open(root=tmp_path)
    try:
        bars = []
        for index, symbol in enumerate(symbols):
            for n, day in enumerate(_weekdays(dt.date(2026, 5, 4), dt.date(2026, 11, 20))):
                price = 50 + index + n * 0.1 + (1.5 if n % 2 else 0)
                bars.append(PriceBar(symbol=symbol, date=day.isoformat(), open=price, high=price + 1,
                                     low=price - 1, close=price + 0.5, volume=5_000))
        db.bulk_upsert_price_bars(bars)
    finally:
        db.close()
    revenue = {s: [("2026-06-11", 10.0 + k)] for k, s in enumerate(symbols)}
    monkeypatch.setattr("bot.swing_backtest.load_revenue", lambda db, syms: {s: revenue.get(s, []) for s in syms})
    out = forward._revenue_results(tmp_path, "2026-11-20")
    data = out["revgrowth"]
    assert data["params"] == forward.FROZEN["revgrowth"]
    assert "3 檔" in data["note"]                                          # 2330 不算
    assert all(p["date"] >= forward.FORWARD_START for p in data["equity_curve"])
    entries = [p["entry_date"] for p in data["open_positions"]] + [r["entry_date"] for r in data["rounds"]]
    assert entries and min(entries) >= forward.FORWARD_START
    assert all(p["symbol"] != "2330" for p in data["open_positions"])
    text = forward.render(dict(forward_start=forward.FORWARD_START, as_of="2026-11-20", trading_days=15,
                               symbols=60, symbols_at_as_of=60, coverage_ok=True, initial_cash=500000,
                               execution={}, ex_rights_last_event=None, ex_rights_retrieved_at=None,
                               generated_at="x", reference_rounds=60, index_max_drawdown_pct=10.0,
                               strategies=out))
    assert "營收年增率規則（#89）" in text and "同期等權指數" not in text


def test_report_says_the_drawdown_benchmark_is_its_own_universe():
    """#89 的回撤基準是自己名單的等權指數，報告不能只寫沿用的「60 檔等權指數」。"""
    from pathlib import Path

    from bot.strategy_comparison_report import notes_block

    result = {"benchmark": {"index_max_drawdown_pct": 28.3}}
    assert "不是 60 檔等權指數" not in notes_block(result)[0]
    own = notes_block(result, own_index="某名單的等權指數")[0]
    assert "本報告的回撤基準不是 60 檔等權指數" in own and "某名單的等權指數" in own
    assert notes_block({}, own_index="某名單的等權指數") == []
    for name in ("revenue-rule.md", "lowprice-strategy.md"):
        report = (Path(__file__).parents[1] / "docs/reports" / name).read_text(encoding="utf-8")
        assert "本報告的回撤基準不是 60 檔等權指數" in report
