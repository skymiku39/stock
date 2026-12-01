"""實際持股的微笑盯盤：純函式與提醒去重（不連網、不碰專案 data/）。"""
import json

import pytest

from bot.config import Settings
from bot.smile_watch import (Holding, SmileWatcher, build_engine, evaluate, format_alert,
                             parse_holding)

TS = "2026-11-19T10:00:00+08:00"


def settings(**kw):
    base = dict(smile_symbol_stop_loss_pct=25.0, smile_take_profit_pct=0.0,
                max_lot_per_symbol=2, broker_fee_discount=0.28)
    base.update(kw)
    return Settings(_env_file=None).model_copy(update=base)


def engine(lots=4, avg=85.65, reference=105.0, **kw):
    return build_engine(Holding("1514", lots, avg), reference, settings(**kw))


def test_parse_holding():
    assert parse_holding("1514", "4@85.65") == Holding("1514", 4, 85.65)
    for bad in ("4", "x@1", "0@85", "4@0"):
        with pytest.raises(ValueError):
            parse_holding("1514", bad)


def test_loss_position_has_no_signal_and_reports_levels():
    st = evaluate(engine(), 75.9, TS)
    assert st.signals == []
    assert st.pnl_twd < 0 and st.pnl_pct == pytest.approx(-11.7, abs=0.2)
    assert st.breakeven_price == pytest.approx(85.98, abs=0.05)
    assert st.stop_price == pytest.approx(64.49, abs=0.05)
    assert st.drop_pct == pytest.approx(27.71, abs=0.01)
    assert st.tiers_crossed == 4 and st.add_room_lots == 0


def test_breakeven_and_stop_prices_are_where_the_engine_flips():
    e = engine()
    st = evaluate(e, 80.0, TS)
    assert e.unrealized_pnl(st.breakeven_price + 0.05) > 0 > e.unrealized_pnl(st.breakeven_price - 0.05)
    assert e.stop_loss_breached(st.stop_price - 0.05)
    assert not e.stop_loss_breached(st.stop_price + 0.05)


def test_signals_by_price():
    e = engine()
    assert evaluate(e, 66.0, TS).signals == ["stop_near"]
    assert evaluate(e, 64.0, TS).signals == ["stop_loss"]
    assert evaluate(e, 90.0, TS).signals == ["breakeven"]  # 有淨利但還沒回到標準價
    assert evaluate(e, 105.0, TS).signals == ["take_profit"]


def test_take_profit_pct_and_disabled_stop():
    assert evaluate(engine(smile_take_profit_pct=5.0), 91.0, TS).signals == ["take_profit"]
    st = evaluate(engine(smile_symbol_stop_loss_pct=0.0), 50.0, TS)
    assert st.stop_price is None and st.signals == []


def test_add_buy_only_with_room_under_symbol_cap():
    assert "add_buy" in evaluate(engine(lots=1, avg=100.0), 96.0, TS).signals
    assert "add_buy" not in evaluate(engine(lots=1, avg=100.0), 104.5, TS).signals  # 未達第一階
    assert "add_buy" not in evaluate(engine(lots=2, avg=100.0), 96.0, TS).signals  # 已達上限


def test_watcher_alerts_once_per_day_and_survives_restart(tmp_path):
    sent = []
    e = engine()
    watcher = SmileWatcher(tmp_path, sent.append)
    assert watcher.handle(evaluate(e, 66.0, TS)) == ["stop_near"]
    assert watcher.handle(evaluate(e, 65.5, TS)) == []
    assert watcher.handle(evaluate(e, 64.0, TS)) == ["stop_loss"]
    assert len(sent) == 2 and "不會下單" in sent[0]
    restarted = SmileWatcher(tmp_path, sent.append)
    assert restarted.handle(evaluate(e, 64.0, TS)) == []
    assert restarted.handle(evaluate(e, 64.0, "2026-11-20T09:05:00+08:00")) == ["stop_loss"]
    rows = [json.loads(x) for x in (tmp_path / "alerts.jsonl").read_text("utf-8").splitlines()]
    assert [r["signal"] for r in rows] == ["stop_near", "stop_loss", "stop_loss"]
    assert json.loads((tmp_path / "status-1514.json").read_text("utf-8"))["price"] == 64.0


def test_format_alert_mentions_levels():
    text = format_alert(evaluate(engine(), 66.0, TS), "stop_near")
    assert "接近單檔停損" in text and "64.48" in text and "105.00" in text


def test_usable_price_accepts_trade_or_mid_of_today_only():
    from bot.smile_watch import _usable_price
    today = "2026-11-19"
    quote = {"price": 76.5, "price_basis": "bid_ask_mid", "quote_date": today}
    assert _usable_price(quote, today) == 76.5
    assert _usable_price({**quote, "price_basis": "last_trade"}, today) == 76.5
    assert _usable_price({**quote, "price_basis": "best_bid"}, today) is None  # 只有單邊掛單
    assert _usable_price({**quote, "quote_date": "2026-11-18"}, today) is None
    assert _usable_price({**quote, "price": None}, today) is None
    assert _usable_price(None, today) is None


def test_load_targets(tmp_path):
    from bot.smile_watch import WatchTarget, load_targets
    path = tmp_path / "smile_watch.json"
    assert load_targets(path) == []
    path.write_text(json.dumps({"targets": [
        {"symbol": "1514", "reference": 105},
        {"symbol": "2412", "reference": 130.5, "stop_loss_pct": 15, "holding": "2@120"}]}),
        encoding="utf-8")
    assert load_targets(path) == [
        WatchTarget("1514", 105.0),
        WatchTarget("2412", 130.5, 15.0, Holding("2412", 2, 120.0))]
    for bad in ('{"targets": [{"symbol": "1514"}]}', "not json",
                '{"targets": [{"symbol": "1514", "reference": 0}]}',
                '{"targets": [{"symbol": "1", "reference": 5}, {"symbol": "1", "reference": 6}]}'):
        path.write_text(bad, encoding="utf-8")
        with pytest.raises(ValueError):
            load_targets(path)


def test_repo_watch_list_is_valid():
    from pathlib import Path

    from bot.smile_watch import load_targets
    targets = load_targets(Path(__file__).resolve().parents[1] / "config" / "smile_watch.json")
    assert all(t.reference > 0 for t in targets)


def test_status_file_and_alert_record_source(tmp_path):
    eng = engine()
    watcher = SmileWatcher(tmp_path, None)
    status = evaluate(eng, 100.0, TS)
    assert status.price_source == "primary"
    assert "報價來源" not in format_alert(status, "breakeven")  # 主來源：提醒文字不變
    status.price_source, status.price_note = "fugle", "鎖漲停、最後成交價 100、時間 11:01:16"
    watcher.handle(status)
    saved = json.loads((tmp_path / "status-1514.json").read_text(encoding="utf-8"))
    assert saved["price_source"] == "fugle" and "鎖漲停" in saved["price_note"]
    assert "報價來源：fugle" in format_alert(status, "breakeven")


# ---- 持股開盤跳空 ----------------------------------------------------------------
DAY = "2026-11-25"


def gap_quote(open_=None, last=None, prev=100.0, day=DAY, **kw):
    q = {"open": open_, "last_trade": last, "prev_close": prev, "quote_date": day,
         "price": last, "price_basis": "last_trade" if last else ""}
    q.update(kw)
    return q


@pytest.mark.parametrize("open_, fired", [(103.2, True), (96.9, True), (102.9, False)])
def test_open_gap_threshold(tmp_path, open_, fired):
    sent = []
    watcher = SmileWatcher(tmp_path, sent.append)
    assert watcher.handle_open_gap("1514", gap_quote(open_), DAY, 3.0, "4 張、均價 85.65") is fired
    assert len(sent) == int(fired)
    if fired:
        assert ("開高 +3.2%" if open_ > 100 else "開低 -3.1%") in sent[0]
        assert "不會下單" in sent[0] and "4 張" in sent[0] and "昨收 100.00" in sent[0]


def test_open_gap_alerts_once_per_day_and_survives_restart(tmp_path):
    sent = []
    watcher = SmileWatcher(tmp_path, sent.append)
    assert watcher.handle_open_gap("1514", gap_quote(104.0), DAY, 3.0)
    assert not watcher.handle_open_gap("1514", gap_quote(104.0), DAY, 3.0)
    assert not SmileWatcher(tmp_path, sent.append).handle_open_gap("1514", gap_quote(104.0), DAY, 3.0)
    assert len(sent) == 1
    # 和其他訊號共用每日去重狀態，互不吃掉
    assert SmileWatcher(tmp_path, sent.append).handle(evaluate(engine(), 66.0, DAY + "T10:00:00+08:00")) == ["stop_near"]
    assert SmileWatcher(tmp_path, sent.append).handle_open_gap(
        "1514", gap_quote(104.0, day="2026-11-26"), "2026-11-26", 3.0)
    rows = [json.loads(x) for x in (tmp_path / "alerts.jsonl").read_text("utf-8").splitlines()]
    assert [r["signal"] for r in rows] == ["open_gap", "stop_near", "open_gap"]


def test_open_gap_uses_first_trade_when_open_missing_and_ignores_later_trades(tmp_path):
    sent = []
    watcher = SmileWatcher(tmp_path, sent.append)
    assert not watcher.handle_open_gap("1514", gap_quote(last=101.0), DAY, 3.0)  # 第一筆 +1%
    assert not watcher.handle_open_gap("1514", gap_quote(last=105.0), DAY, 3.0)  # 盤中漲上去不算
    assert sent == []
    other = SmileWatcher(tmp_path / "b", sent.append)
    assert other.handle_open_gap("2412", gap_quote(last=96.5), DAY, 3.0)
    assert "第一次拿到的成交價" in sent[0]


def test_open_gap_ignores_bid_ask_mid_only(tmp_path):
    sent = []
    watcher = SmileWatcher(tmp_path, sent.append)
    mid_only = gap_quote(price=110.0, price_basis="bid_ask_mid")
    assert not watcher.handle_open_gap("1514", mid_only, DAY, 3.0)
    assert not watcher.handle_open_gap("1514", gap_quote(105.0, day="2026-11-24"), DAY, 3.0)  # 舊日報價
    assert not watcher.handle_open_gap("1514", None, DAY, 3.0)
    assert sent == []
    assert watcher.handle_open_gap("1514", gap_quote(105.0), DAY, 3.0)  # 中間價沒有佔掉今天的判斷


def test_open_gap_disabled_by_zero_threshold(tmp_path):
    sent = []
    assert not SmileWatcher(tmp_path, sent.append).handle_open_gap("1514", gap_quote(110.0), DAY, 0)
    assert sent == [] and not (tmp_path / "state.json").exists()


def test_load_open_gap_pct(tmp_path):
    from bot.smile_watch import load_open_gap_pct
    path = tmp_path / "smile_watch.json"
    assert load_open_gap_pct(path) == 3.0
    path.write_text('{"targets": []}', encoding="utf-8")
    assert load_open_gap_pct(path) == 3.0
    path.write_text('{"open_gap_alert_pct": 0, "targets": []}', encoding="utf-8")
    assert load_open_gap_pct(path) == 0.0
    path.write_text('{"open_gap_alert_pct": 2.5, "targets": []}', encoding="utf-8")
    assert load_open_gap_pct(path) == 2.5
    for bad in ('{"open_gap_alert_pct": -1}', '{"open_gap_alert_pct": "x"}'):
        path.write_text(bad, encoding="utf-8")
        with pytest.raises(ValueError):
            load_open_gap_pct(path)


def test_read_other_holdings(tmp_path):
    from bot.smile_watch import read_other_holdings
    assert read_other_holdings(tmp_path) == {}
    path = tmp_path / "data" / "smile_watch" / "holdings.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"holdings": [{"symbol": "1514", "shares": 4000},
                                             {"symbol": "00878", "shares": 250},
                                             {"symbol": "2412", "shares": 0}]}), encoding="utf-8")
    assert read_other_holdings(tmp_path) == {"1514": 4000.0, "00878": 250.0}


def test_telegram_failure_does_not_block_local_notify(tmp_path):
    from bot.smile_watch import make_notify_all
    local = []

    def telegram(_text):
        raise RuntimeError("telegram down")

    watcher = SmileWatcher(tmp_path, make_notify_all([telegram, local.append]))
    assert watcher.handle_open_gap("1514", gap_quote(103.5), DAY, 3.0)
    assert len(local) == 1 and "持股開盤跳空 1514" in local[0]


def test_notify_all_paused_sends_nothing_and_logs(caplog):
    import logging
    from bot.smile_watch import make_notify_all
    sent = []
    logger = logging.getLogger("test-notify-paused")
    with caplog.at_level(logging.WARNING, logger=logger.name):
        make_notify_all([sent.append], logger, paused=lambda: True)("第一行\n第二行")
    assert sent == []
    assert "盯盤通知暫停中，未送出：第一行｜第二行" in caplog.text


def test_notify_all_not_paused_or_paused_raises_still_sends():
    from bot.smile_watch import make_notify_all
    sent = []
    make_notify_all([sent.append], paused=lambda: False)("a")

    def broken():
        raise OSError("control file")

    make_notify_all([sent.append], paused=broken)("b")
    assert sent == ["a", "b"]


def test_state_drops_malformed_entries_and_merges_todays_alert_log(tmp_path):
    """狀態檔被改壞（鍵與欄位被截斷）時不重複提醒：格式不對的丟掉、今天的提醒從 alerts.jsonl 補回。"""
    import json as _json
    from bot.smile_watch import OPEN_GAP_SIGNAL, SmileWatcher
    from bot.utils import now_tw

    today = now_tw().date().isoformat()
    (tmp_path / "state.json").write_text(_json.dumps({
        "0093": {"d": "2026-11-", "signals": [], "open_gap_checked": True},
        "1": {"d": "2026", "signals": ["open_g"]},
        "0050": {"day": today, "signals": [], "open_gap_checked": True},
    }), encoding="utf-8")
    (tmp_path / "alerts.jsonl").write_text(
        _json.dumps({"signal": OPEN_GAP_SIGNAL, "symbol": "00935", "day": today}) + "\n"
        + _json.dumps({"signal": "stop_near", "symbol": "1514", "ts": today + "T09:30:00+08:00"}) + "\n"
        + _json.dumps({"signal": OPEN_GAP_SIGNAL, "symbol": "1513", "day": "2020-01-02"}) + "\n"
        + "not json\n", encoding="utf-8")
    sent = []
    watcher = SmileWatcher(tmp_path, notify=sent.append)
    assert set(watcher._alerted) == {"0050", "00935", "1514"}
    assert watcher._alerted["1514"]["signals"] == ["stop_near"]
    quote = {"quote_date": today, "open": 110.0, "prev_close": 100.0}
    assert watcher.handle_open_gap("00935", quote, today, 3.0) is False and sent == []
    assert watcher.open_gap_pending(["0050", "00935", "1513"], today) == ["1513"]
    assert watcher.handle_open_gap("1513", quote, today, 3.0) is True and len(sent) == 1


def test_open_gap_below_threshold_is_logged(tmp_path, caplog):
    import logging
    watcher = SmileWatcher(tmp_path, None, logging.getLogger("t-gap"))
    with caplog.at_level(logging.INFO, logger="t-gap"):
        assert not watcher.handle_open_gap("1514", gap_quote(101.0), DAY, 3.0)
    assert "1514 開盤跳空已判斷" in caplog.text and "+1.00%" in caplog.text
