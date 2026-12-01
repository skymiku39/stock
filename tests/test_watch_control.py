"""盯盤與通知暫停開關：讀取失敗一律當成沒暫停。"""
import datetime as dt

from bot import watch_control

TZ = dt.timezone(dt.timedelta(hours=8))
NOW = dt.datetime(2026, 12, 2, 10, 0, tzinfo=TZ)


def test_defaults_when_missing(tmp_path):
    assert watch_control.load(tmp_path) == {"watch_paused": False, "notify_paused_until": ""}
    assert not watch_control.watch_paused(tmp_path)
    assert watch_control.notify_paused_until(tmp_path, NOW) is None
    assert not watch_control.control_path(tmp_path).exists()  # 讀取不建檔


def test_save_and_load_roundtrip(tmp_path):
    watch_control.set_watch_paused(tmp_path, True)
    assert watch_control.watch_paused(tmp_path)
    until = NOW + dt.timedelta(hours=1)
    watch_control.set_notify_pause(tmp_path, until)
    assert watch_control.watch_paused(tmp_path)  # 設通知不動盯盤旗標
    assert watch_control.notify_paused_until(tmp_path, NOW) == until
    watch_control.set_notify_pause(tmp_path, None)
    watch_control.set_watch_paused(tmp_path, False)
    assert watch_control.load(tmp_path) == watch_control.DEFAULTS
    assert list(watch_control.control_path(tmp_path).parent.glob("*.tmp")) == []


def test_broken_or_wrong_type_means_not_paused(tmp_path):
    path = watch_control.control_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("{broken", encoding="utf-8")
    assert not watch_control.watch_paused(tmp_path)
    path.write_text("[1, 2]", encoding="utf-8")
    assert not watch_control.watch_paused(tmp_path)
    path.write_text('{"watch_paused": "yes", "notify_paused_until": 5}', encoding="utf-8")
    assert watch_control.load(tmp_path) == watch_control.DEFAULTS
    path.write_text('{"notify_paused_until": "not a time"}', encoding="utf-8")
    assert watch_control.notify_paused_until(tmp_path, NOW) is None


def test_notify_pause_expires(tmp_path):
    until = NOW + dt.timedelta(minutes=30)
    watch_control.set_notify_pause(tmp_path, until)
    assert watch_control.notify_paused_until(tmp_path, NOW) == until
    assert watch_control.notify_paused_until(tmp_path, until) is None  # 剛好到期
    assert watch_control.notify_paused_until(tmp_path, until + dt.timedelta(seconds=1)) is None


def test_naive_time_string_uses_now_timezone(tmp_path):
    watch_control.set_notify_pause(tmp_path, dt.datetime(2026, 12, 2, 11, 0))  # 沒有時區
    got = watch_control.notify_paused_until(tmp_path, NOW)
    assert got is not None and got.tzinfo == TZ and got.hour == 11
    assert watch_control.notify_paused_until(tmp_path, NOW.replace(hour=12)) is None
