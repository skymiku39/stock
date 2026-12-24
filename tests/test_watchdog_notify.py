import datetime as dt
import json
from types import SimpleNamespace

import pytest

from bot import scheduler_watchdog as watchdog, watchdog_notify
from bot.watchdog_notify import STATE_REL, plan, run

NOW = dt.datetime(2026, 12, 23, 10, 20, tzinfo=dt.timezone(dt.timedelta(hours=8)))


def _state(status, reason='process absent', action='start'):
    return {'status': status, 'reason': reason, 'action': action}


class Channel:
    def __init__(self, ok=True, enabled=True, error=None):
        self.ok, self.enabled, self.error, self.sent = ok, enabled, error, []

    def send_plain(self, text):
        self.sent.append(text)
        if self.error:
            raise self.error
        return self.ok


@pytest.mark.parametrize('status', ['healthy', 'skipped'])
def test_normal_services_without_record_send_nothing(status):
    assert plan({'scheduler': _state(status)}, {}, NOW) == ('', {})


def test_new_problem_is_announced_with_both_services():
    text, records = plan({'model': _state('blocked', 'x' * 200, 'none'),
                          'scheduler': _state('recovering', 'process\nabsent')}, {}, NOW)
    lines = text.splitlines()
    assert lines[0] == '看門狗｜10:20'
    assert lines[1] == f"- 模型服務：blocked（{'x' * 160}；動作 none）"
    assert lines[2] == '- 排程器：recovering（process absent；動作 start）'
    assert records['scheduler'] == {'status': 'recovering', 'notified_at': NOW.isoformat(timespec='seconds')}


def test_same_status_is_quiet_until_24_hours_and_status_change_is_announced():
    services = {'scheduler': _state('cooldown')}
    _, records = plan(services, {}, NOW)
    text, kept = plan(services, records, NOW + dt.timedelta(hours=23, minutes=59))
    assert text == '' and kept == records
    text, reminded = plan(services, records, NOW + dt.timedelta(hours=24))
    assert 'cooldown' in text and reminded['scheduler']['notified_at'] != records['scheduler']['notified_at']
    text, changed = plan({'scheduler': _state('blocked')}, records, NOW + dt.timedelta(minutes=2))
    assert 'blocked' in text and changed['scheduler']['status'] == 'blocked'


def test_recovery_is_announced_once():
    _, records = plan({'scheduler': _state('recovering')}, {}, NOW)
    text, after = plan({'scheduler': _state('healthy')}, records, NOW)
    assert text == '看門狗｜10:20\n- 排程器：已恢復正常' and after == {}
    assert plan({'scheduler': _state('healthy')}, after, NOW)[0] == ''


def _records(root):
    return json.loads((root / STATE_REL).read_text(encoding='utf-8'))['services']


def test_run_sends_to_enabled_channels_and_one_success_is_enough(tmp_path):
    telegram, discord = Channel(error=RuntimeError('boom')), Channel()
    services = {'scheduler': _state('recovering')}
    text = run(tmp_path, services, settings=SimpleNamespace(), telegram=telegram, discord=discord, now=NOW)
    assert telegram.sent == discord.sent == [text]
    assert _records(tmp_path)['scheduler']['status'] == 'recovering'
    disabled = Channel(enabled=False)
    run(tmp_path, {'scheduler': _state('healthy')}, settings=SimpleNamespace(),
        telegram=disabled, discord=Channel(), now=NOW)
    assert disabled.sent == [] and _records(tmp_path) == {}


def test_all_channels_failing_keeps_the_old_record_and_resends(tmp_path):
    def tick(status, ok):
        channel = Channel(ok=ok)
        run(tmp_path, {'scheduler': _state(status)}, settings=SimpleNamespace(),
            telegram=channel, discord=Channel(enabled=False), now=NOW)
        return channel.sent

    assert tick('recovering', False)
    assert not (tmp_path / STATE_REL).exists()
    assert tick('recovering', True)
    assert not tick('recovering', True)
    assert tick('healthy', False)                       # 恢復沒送到：保留紀錄
    assert _records(tmp_path)['scheduler']['status'] == 'recovering'
    assert tick('healthy', True) and _records(tmp_path) == {}


def _fake_run(status='degraded'):
    return lambda root, **kw: {'status': status, 'services': {'scheduler': _state('recovering')}}


@pytest.mark.parametrize('status, code', [('ok', 0), ('degraded', 3)])
def test_notification_error_does_not_change_watchdog_output(tmp_path, monkeypatch, capsys, status, code):
    def explode(*args, **kwargs):
        raise RuntimeError('secret detail')

    monkeypatch.setattr(watchdog, 'run', _fake_run(status))
    monkeypatch.setattr(watchdog_notify, 'run', explode)
    assert watchdog.main(['--root', str(tmp_path)]) == code
    out = capsys.readouterr()
    assert json.loads(out.out) == _fake_run(status)(None)
    assert out.err == '看門狗通知失敗：RuntimeError\n'


def test_main_notifies_except_with_no_notify_observe_only_or_maintenance(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(watchdog_notify, 'run', lambda root, services: calls.append(services))
    monkeypatch.setattr(watchdog, 'run', _fake_run())
    for flag in ('--no-notify', '--observe-only'):
        assert watchdog.main(['--root', str(tmp_path), flag]) == 3
    assert calls == []
    assert watchdog.main(['--root', str(tmp_path)]) == 3
    assert calls == [{'scheduler': _state('recovering')}]
    monkeypatch.setattr(watchdog, 'run', lambda root, **kw: {'status': 'maintenance'})
    assert watchdog.main(['--root', str(tmp_path)]) == 0
    assert len(calls) == 1


@pytest.mark.parametrize('status', sorted(watchdog_notify.QUIET_STATUSES))
def test_transitional_statuses_neither_alarm_nor_recover(status):
    # 沒有紀錄：不發
    assert plan({'scheduler': _state(status)}, {}, NOW) == ('', {})
    # 通知過異常之後進入過渡狀態：不當成恢復，紀錄留著，等回到正常才發恢復
    record = {'scheduler': {'status': 'recovering', 'notified_at': NOW.isoformat()}}
    later = NOW + dt.timedelta(minutes=1)
    assert plan({'scheduler': _state(status)}, record, later) == ('', record)
    text, records = plan({'scheduler': _state('healthy')}, record, later)
    assert '排程器：已恢復正常' in text and records == {}


def test_default_discord_only_messages_the_owner(tmp_path, monkeypatch):
    from bot.discord_notify import DiscordNotifier

    used = []
    monkeypatch.setattr(DiscordNotifier, "send_plain", lambda self, text: used.append(self) or True)
    settings = SimpleNamespace(discord_bot_token="T", discord_user_id="42,43", discord_channel_ids="700")
    run(tmp_path, {'scheduler': _state('recovering')}, settings=settings, telegram=Channel(), now=NOW)
    assert [(n.user_ids, n.channel_ids) for n in used] == [(["42"], [])]


def _drive(statuses, minutes=2):
    """每 minutes 分鐘一輪，回傳有送出訊息的那幾輪。"""
    records, sent = {}, []
    for i, status in enumerate(statuses):
        text, records = plan({'scheduler': _state(status)}, records, NOW + dt.timedelta(minutes=minutes * i))
        if text:
            sent.append(i)
    return sent


def test_alternating_recovering_and_cooldown_is_announced_twice():
    assert _drive(['recovering', 'starting', 'cooldown'] * 20) == [0, 2]
    assert _drive(['cooldown', 'recovering'] * 20) == [0]
    # 24 小時後照常提醒一次，不因為狀態交替而重算
    assert _drive(['recovering', 'cooldown'] * 25, minutes=60) == [0, 1, 25, 49]


def test_blocked_is_announced_once_per_episode():
    # 啟動指令失敗時 blocked 與 cooldown／recovering 會輪流出現，同一段異常只發第一次
    assert _drive(['recovering', 'blocked', 'blocked', 'recovering', 'blocked', 'cooldown', 'blocked']) == [0, 1, 5]
    # 恢復後重新計算
    assert _drive(['recovering', 'cooldown', 'healthy', 'recovering', 'cooldown']) == [0, 1, 2, 3, 4]


def test_quiet_status_change_is_saved(tmp_path):
    channel = Channel()
    for status in ('blocked', 'recovering', 'blocked'):
        run(tmp_path, {'scheduler': _state(status)}, settings=SimpleNamespace(),
            telegram=channel, discord=Channel(enabled=False), now=NOW)
    assert len(channel.sent) == 1 and _records(tmp_path)['scheduler']['status'] == 'blocked'


def test_record_is_written_before_the_next_channel(tmp_path):
    class Killed(BaseException):
        """模擬行程在送第二個頻道時被結束。"""

    services = {'scheduler': _state('recovering')}
    telegram = Channel()
    with pytest.raises(Killed):
        run(tmp_path, services, settings=SimpleNamespace(), telegram=telegram,
            discord=Channel(error=Killed()), now=NOW)
    assert _records(tmp_path)['scheduler']['status'] == 'recovering'
    run(tmp_path, services, settings=SimpleNamespace(), telegram=telegram, discord=Channel(), now=NOW)
    assert len(telegram.sent) == 1


@pytest.mark.parametrize('ok', [True, False])
def test_send_budget_skips_remaining_channel_and_starts_with_it_next_time(tmp_path, ok):
    seconds = [0.0]

    class Slow(Channel):
        def send_plain(self, text):
            seconds[0] += watchdog_notify.SEND_BUDGET_SECONDS
            return super().send_plain(text)

    def tick(status, telegram, discord):
        run(tmp_path, {'scheduler': _state(status)}, settings=SimpleNamespace(),
            telegram=telegram, discord=discord, now=NOW, clock=lambda: seconds[0])

    telegram, discord = Slow(ok=ok), Channel()
    tick('recovering', telegram, discord)
    assert len(telegram.sent) == 1 and discord.sent == []
    assert ('scheduler' in _records(tmp_path)) is ok
    order = []
    telegram.send_plain = lambda text: order.append('telegram') or True
    discord.send_plain = lambda text: order.append('discord') or True
    tick('blocked', telegram, discord)
    assert order == ['discord', 'telegram']
    tick('healthy', telegram, discord)
    assert order[2:] == ['telegram', 'discord'] and _records(tmp_path) == {}
