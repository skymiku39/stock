import datetime as dt
import json

from bot import forward_tracker as forward
from bot.stock_db import PriceBar, StockDB

TZ = dt.timezone(dt.timedelta(hours=8))


def _weekdays(start, end):
    day = start
    while day <= end:
        if day.weekday() < 5:
            yield day
        day += dt.timedelta(days=1)


def _project(tmp_path, symbols, last_day, *, lagging=()):
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config/backtest_universe.json").write_text(
        json.dumps({"symbols": [{"symbol": s} for s in symbols]}), encoding="utf-8")
    db = StockDB.open(root=tmp_path)
    try:
        bars = []
        for index, symbol in enumerate(symbols):
            end = last_day - dt.timedelta(days=3) if symbol in lagging else last_day
            for n, day in enumerate(_weekdays(dt.date(2026, 5, 4), end)):
                price = 50 + index + n * 0.1
                bars.append(PriceBar(symbol=symbol, date=day.isoformat(), open=price, high=price + 1,
                                     low=price - 1, close=price + 0.5, volume=5_000_000))
        db.bulk_upsert_price_bars(bars)
    finally:
        db.close()
    return tmp_path


def test_forward_run_uses_frozen_params_and_only_forward_dates(tmp_path, monkeypatch):
    monkeypatch.setattr(forward, "now_tw", lambda: dt.datetime(2026, 11, 17, 16, tzinfo=TZ))
    root = _project(tmp_path, ["1101", "1102", "1103"], dt.date(2026, 11, 16))
    result = forward.run_forward(root)
    assert result["as_of"] == "2026-11-16" and result["trading_days"] == 11 and result["coverage_ok"]
    assert result["strategies"]["smile"]["params"] == forward.FROZEN["smile"]
    assert result["strategies"]["swing"]["params"] == {"breakout_days": 20, "trail_atr": 4.0}
    assert result["strategies"]["c2"]["params"] == {"max_hold_days": 90, "trail_atr": 4.0}
    assert result["strategies"]["crash"]["params"] == {"first_drop_pct": 20.0, "max_hold_days": 90}
    assert result["strategies"]["crash_aggr"]["params"] == {"first_drop_pct": 10.0, "weighting": "all_in"}
    for data in result["strategies"].values():
        assert all(point["date"] >= forward.FORWARD_START for point in data["equity_curve"])
        assert all(r["entry_date"] >= forward.FORWARD_START for r in data["rounds"])
    text = forward.render(result)
    assert "樣本不足" in text and "2026-11-01～2026-11-16" in text


def test_update_writes_once_per_data_day_and_waits_for_coverage(tmp_path, monkeypatch):
    monkeypatch.setattr(forward, "now_tw", lambda: dt.datetime(2026, 11, 17, 16, tzinfo=TZ))
    out = tmp_path / forward.OUTPUT_REL
    # 三檔裡兩檔還沒有最新一天：涵蓋率不足，不寫檔。
    root = _project(tmp_path, ["1101", "1102", "1103"], dt.date(2026, 11, 16), lagging=("1102", "1103"))
    assert not forward.update(root)["coverage_ok"] and not (out / "latest.json").exists()
    _project(tmp_path, ["1101", "1102", "1103"], dt.date(2026, 11, 16))
    first = forward.update(root)
    assert first["coverage_ok"] and (out / "2026-11-16.json").exists() and (out / "latest.md").exists()
    # 資料日沒有前進：沿用既有結果，不重寫。
    stamp = (out / "latest.json").stat().st_mtime_ns
    monkeypatch.setattr(forward, "now_tw", lambda: dt.datetime(2026, 11, 17, 18, tzinfo=TZ))
    assert forward.update(root)["generated_at"] == first["generated_at"]
    assert (out / "latest.json").stat().st_mtime_ns == stamp
    assert forward.update(root, force=True)["generated_at"] != first["generated_at"]


def test_update_rewrites_when_same_day_prices_are_corrected(tmp_path, monkeypatch):
    monkeypatch.setattr(forward, "now_tw", lambda: dt.datetime(2026, 11, 17, 16, tzinfo=TZ))
    root = _project(tmp_path, ["1101", "1102"], dt.date(2026, 11, 16))
    first = forward.update(root)
    # 同一個資料日、同樣的檔數，但 11-16 的日 K 事後被修正：結果不同就要重寫。
    db = StockDB.open(root=tmp_path)
    try:
        db.bulk_upsert_price_bars([PriceBar(symbol="1101", date="2026-11-16", open=20, high=21,
                                            low=19, close=20, volume=5_000_000)])
    finally:
        db.close()
    monkeypatch.setattr(forward, "now_tw", lambda: dt.datetime(2026, 11, 17, 18, tzinfo=TZ))
    second = forward.update(root)
    assert second["as_of"] == first["as_of"]
    assert second["generated_at"] != first["generated_at"]


def test_lowprice_sections_use_cache_note_and_long_term_book(tmp_path, monkeypatch):
    from bot import lowprice_strategy
    from bot.round_metrics import Round
    from bot.swing_backtest import SwingSummary

    def summary(lt=False):
        s = SwingSummary(params={}, initial_cash=500000.0, cash=400000.0)
        s.equity_curve = [dict(date="2026-11-03", equity=500000.0), dict(date="2026-11-04", equity=490000.0)]
        s.rounds = [Round(symbol="2010", entry_date="2026-11-02", exit_date="2026-11-04", lot_count=1,
                          cost_twd=10000.0, pnl_twd=-500.0, return_pct=-5.0, hold_days=2,
                          exit_reason="stop_loss")]
        if lt:
            s.rounds = []
            s.long_term_conversions = [dict(symbol="2010")]
            s.long_term_positions = [dict(symbol="2010", entry_date="2026-11-02", mark=9.0, shares=1000,
                                          paid_twd=10000.0, received_twd=0.0, distribution_twd=0.0,
                                          entry_shares=1000)]
        return s

    monkeypatch.setattr(lowprice_strategy, "forward", lambda root, params, *, start, end: dict(
        summaries=dict(lowprice=summary(), lowprice_lt=lowprice_strategy._WithLongTerm(summary(True))),
        cache_as_of="2026-11-04", members_at_as_of=150))
    out = forward._lowprice_results(tmp_path, "2026-11-04")
    assert out["lowprice"]["params"] == forward.FROZEN["lowprice"] == {"max_hold_days": 90, "trail_atr": 4.0}
    assert out["lowprice_lt"]["long_term"]["open"] == 1
    assert out["lowprice_lt"]["rounds"][0]["exit_reason"] == "long_term_open"   # 套牢部位算進輪數
    text = forward.render(dict(forward_start=forward.FORWARD_START, as_of="2026-11-04", trading_days=2,
                               symbols=60, symbols_at_as_of=60, coverage_ok=True, initial_cash=500000,
                               execution={}, ex_rights_last_event="", ex_rights_retrieved_at="",
                               generated_at="", reference_rounds=60, index_max_drawdown_pct=10.0,
                               strategies=out))
    assert "當天 150 檔在名單內" in text and "轉長期 1 次" in text
    assert "同期等權指數" not in text


def test_lowprice_sections_are_skipped_without_cache(tmp_path):
    assert forward._lowprice_results(tmp_path, "2026-11-17") == {}


def test_missing_optional_sections_are_named_with_the_reason(tmp_path, monkeypatch):
    """沒有全市場日報快取、沒有營收規則的名單快照：兩個區段略過，報告寫明是哪一個、為什麼。"""
    monkeypatch.setattr(forward, "now_tw", lambda: dt.datetime(2026, 11, 17, 16, tzinfo=TZ))
    root = _project(tmp_path, ["1101", "1102", "1103"], dt.date(2026, 11, 16))
    result = forward.run_forward(root)
    assert set(result["strategies"]) == {"smile", "swing", "c2", "crash", "crash_aggr"}
    assert set(result["sections_skipped"]) == {"lowprice", "revgrowth"}
    assert "market_daily" in result["sections_skipped"]["lowprice"]
    assert "revenue_rule_universe.json" in result["sections_skipped"]["revgrowth"]
    text = forward.render(result)
    assert "這次沒有算的區段" in text
    assert "低價股策略：全市場日報快取" in text and "營收年增率規則（#89）：名單快照" in text
    assert forward.main(["--root", str(root)]) == 0          # 略過不是失敗


def test_failing_optional_section_does_not_stop_the_other_strategies(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(forward, "now_tw", lambda: dt.datetime(2026, 11, 17, 16, tzinfo=TZ))
    root = _project(tmp_path, ["1101", "1102", "1103"], dt.date(2026, 11, 16))

    def broken(root, end):
        raise ValueError("cache file is not JSON")

    monkeypatch.setattr(forward, "_lowprice_results", broken)
    result = forward.run_forward(root)
    assert set(result["strategies"]) == {"smile", "swing", "c2", "crash", "crash_aggr"}
    assert result["sections_skipped"]["lowprice"].startswith("計算失敗")
    assert "ValueError: cache file is not JSON" in result["sections_skipped"]["lowprice"]
    assert forward.main(["--root", str(root)]) == 1          # 有區段算失敗：報告照寫，回傳碼不是 0
    assert "低價股策略：計算失敗" in capsys.readouterr().out
    assert "計算失敗" in (root / forward.OUTPUT_REL / "latest.md").read_text(encoding="utf-8")


def test_run_forward_opens_the_database_read_only(tmp_path, monkeypatch):
    """只讀資料庫：不存在時報錯而不是建一個空的；存在時不能寫入。"""
    import sqlite3

    import pytest

    from bot.swing_backtest import open_readonly_db

    (tmp_path / "config").mkdir()
    (tmp_path / "config/backtest_universe.json").write_text(
        json.dumps({"symbols": [{"symbol": "1101"}]}), encoding="utf-8")
    with pytest.raises(FileNotFoundError, match="找不到資料庫"):
        forward.run_forward(tmp_path)
    assert not (tmp_path / "data").exists()

    root = _project(tmp_path, ["1101", "1102", "1103"], dt.date(2026, 11, 16))
    db = open_readonly_db(root)
    try:
        assert len(db.get_price_history("1101", start="2026-11-02", end="2026-11-16")) == 11
        with pytest.raises(sqlite3.OperationalError):
            db.conn.execute("DELETE FROM price_history")
    finally:
        db.close()
