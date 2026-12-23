import json
import sqlite3

from bot import tick_session_report as report


def _tick(clock, price, volume, total, *, simtrade=False, odd=False, delay=0.03, kind="tick"):
    event = f"2026-12-22 {clock}.000000"
    seconds = float(clock[-2:]) + delay
    received = f"2026-12-22T{clock[:-2]}{seconds:09.6f}+08:00"
    payload = {"code": "1513", "datetime": event, "simtrade": simtrade, "intraday_odd": odd, "suspend": False}
    if kind == "tick":
        payload.update(close=str(price), volume=volume, total_volume=total)
    return {"kind": kind, "received_at": received, "payload": payload}


def _session():
    return [
        _tick("08:30:10", 139.0, 5, 0, simtrade=True),
        _tick("09:00:05", 140.0, 6, 6),
        _tick("09:00:20", None, 0, 0, kind="bidask"),
        _tick("09:10:00", 142.5, 4, 10),
        _tick("09:10:01", 141.0, 1, 0, odd=True),
        _tick("11:00:00", 139.5, 10, 20),
        _tick("13:30:00", 140.0, 30, 50, delay=9.5),
    ]


def test_summary_uses_only_regular_board_trades():
    summary = report.summarize_symbol(_session())
    assert (summary["open"], summary["high"], summary["low"], summary["close"]) == (140.0, 142.5, 139.5, 140.0)
    assert summary["trades"] == 4 and summary["auction_ticks"] == 1 and summary["odd_ticks"] == 1
    assert summary["bidasks"] == 1
    assert summary["volume_sum"] == 50 and summary["total_volume"] == 50
    assert summary["first_trade_at"].strftime("%H:%M:%S") == "09:00:05"
    assert summary["missed_events"] == 0


def test_running_total_reveals_missed_trades():
    rows = [_tick("09:00:05", 140.0, 6, 6), _tick("09:05:00", 140.5, 2, 20), _tick("09:06:00", 140.5, 1, 21)]
    summary = report.summarize_symbol(rows)
    assert summary["missed_events"] == 1
    assert summary["missed_volume"] == 12
    assert summary["volume_sum"] == 9 and summary["total_volume"] == 21


def test_gap_is_measured_inside_continuous_trading_only():
    summary = report.summarize_symbol(_session())
    # 09:10:01 → 11:00:00；13:30 的收盤集合競價不算盤中空窗
    assert summary["longest_gap_seconds"] == 6599.0
    assert summary["longest_gap_at"].strftime("%H:%M:%S") == "09:10:01"
    assert summary["latency_max"] > 9


def test_compare_daily_splits_volume_gap_into_odd_lots_and_the_rest():
    summary = report.summarize_symbol(_session())
    daily = {"open": 140.0, "high": 142.5, "low": 139.5, "close": 140.0, "volume": 53.5}
    compared = report.compare_daily(summary, daily, odd_lot_shares=3000)
    assert compared["status"] == "ok"
    assert compared["volume_gap"] == 3.5 and compared["odd_lot_volume"] == 3.0
    assert compared["unexplained_volume"] == 0.5
    wrong = report.compare_daily(summary, {**daily, "low": 139.0})
    assert wrong["status"] == "price_mismatch" and wrong["price_mismatch"] == ["low"]
    assert report.compare_daily(summary, None)["status"] == "no_daily_bar"


def test_build_report_reads_archive_and_database_without_writing(tmp_path):
    folder = tmp_path / "data" / "ticks" / "2026-12-22"
    folder.mkdir(parents=True)
    (folder / "1513.jsonl").write_text("\n".join(json.dumps(r) for r in _session()) + "\n{broken", encoding="utf-8")
    (folder / "_summary.json").write_text("{}", encoding="utf-8")
    db = tmp_path / "data" / "stock.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE price_history (symbol, date, open, high, low, close, volume, source)")
    con.execute("CREATE TABLE odd_lot_daily (symbol, trade_date, shares)")
    con.execute("INSERT INTO price_history VALUES ('1513', '2026-12-22', 140, 142.5, 139.5, 140, 53.5, 'twse')")
    con.execute("INSERT INTO odd_lot_daily VALUES ('1513', '2026-12-22', 3000)")
    con.commit()
    con.close()
    before = db.stat().st_mtime_ns

    rows = report.build_report(tmp_path, ["2026-12-22", "2026-12-23"])

    assert [(r["date"], r["symbol"]) for r in rows] == [("2026-12-22", "1513")]
    assert rows[0]["daily"]["status"] == "ok" and rows[0]["daily"]["unexplained_volume"] == 0.5
    assert db.stat().st_mtime_ns == before
    text = report.render_markdown(rows)
    assert "| 2026-12-22 | 1513 | 4 | 1 | 09:00:05 | 13:30:00 | 相同 |" in text


def test_missing_daily_bar_is_reported(tmp_path):
    folder = tmp_path / "data" / "ticks" / "2026-12-22"
    folder.mkdir(parents=True)
    (folder / "1513.jsonl").write_text(json.dumps(_tick("09:00:05", 140.0, 6, 6)) + "\n", encoding="utf-8")
    rows = report.build_report(tmp_path, ["2026-12-22"])
    assert rows[0]["daily"]["status"] == "no_daily_bar"
    assert "沒有日 K" in report.render_markdown(rows)
