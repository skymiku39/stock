from bot.scheduler_watchdog import decide


def test_missing_service_starts_and_budget_is_bounded():
    prior = {}
    for now in (1000, 1130, 1260):
        prior = decide({'alive': False}, prior, now)
        assert prior['action'] == 'start'
    prior = decide({'alive': False}, prior, 1390)
    assert prior['action'] == 'none' and prior['cooldown_until'] == 3190
    assert decide({'alive': False}, prior, 1800)['action'] == 'none'


def test_stale_process_needs_two_checks_and_valid_identity():
    observation = {'alive': True, 'created_epoch': 1, 'heartbeat_epoch': 10}
    first = decide(observation, {}, 1000)
    assert first['status'] == 'suspect'
    assert decide(observation, first, 1120)['action'] == 'restart'
    assert decide({**observation, 'identity_error': True}, first, 1120)['status'] == 'blocked'
    assert decide({**observation, 'ambiguous': True}, first, 1120)['action'] == 'none'


def test_startup_grace_and_active_jobs_prevent_stop():
    assert decide({'alive': True, 'created_epoch': 950}, {}, 1000)['status'] == 'starting'
    assert decide({'alive': False}, {'last_start_request': 950}, 1000)['status'] == 'starting'
    for field, expected in [('owned_job_active', 'waiting_for_job'), ('unconfirmed_job', 'blocked')]:
        assert decide({'alive': True, field: True}, {}, 1000)['status'] == expected


def test_responsive_model_with_quota_error_is_not_restarted():
    assert decide({'alive': True, 'responsive': True, 'quota_blocked': True}, {}, 1000)['status'] == 'healthy'


def test_fresh_scheduler_with_active_work_is_healthy_and_does_not_restart():
    observation = {'alive': True, 'created_epoch': 1, 'heartbeat_epoch': 990, 'owned_job_active': True}
    state = decide(observation, {}, 1000)
    assert state['status'] == 'healthy' and state['action'] == 'none'


def test_fresh_wrapper_heartbeat_cannot_hide_an_unresponsive_model():
    observation = {'alive': True, 'created_epoch': 1, 'heartbeat_epoch': 990, 'responsive': False}
    first = decide(observation, {}, 1000)
    assert first['status'] == 'suspect' and first['action'] == 'none'
    assert decide(observation, first, 1120)['action'] == 'restart'


def test_failed_account_probe_is_not_treated_as_responsive(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from bot import scheduler_watchdog as watchdog, codex_app_server

    monkeypatch.setattr(watchdog.time, 'time', lambda: 1000)
    monkeypatch.setattr(watchdog, 'configured_provider', lambda root: 'codex_app_server')
    monkeypatch.setattr(watchdog, 'driver', lambda *a: {
        'model': {'alive': True, 'created_epoch': 1, 'heartbeat_epoch': 990},
        'scheduler': {'alive': True, 'created_epoch': 1, 'heartbeat_epoch': 990},
    })
    monkeypatch.setattr(codex_app_server, 'CodexAppServerClient', lambda **kw: SimpleNamespace(
        health=lambda **kw: {'reachable': True, 'error': 'account RPC timed out'}))
    state = watchdog.run(tmp_path, observe_only=True)
    assert state['services']['model']['status'] == 'suspect'
    assert state['services']['model']['action'] == 'none'
    assert state['services']['scheduler']['status'] == 'healthy'


def _fake_driver(observations, calls):
    def driver(root, action, service=None, observed=None):
        calls.append((action, service))
        return observations if action == 'inspect' else {}
    return driver


def test_codex_service_is_skipped_when_provider_is_not_codex(tmp_path, monkeypatch):
    """LLM_PROVIDER 不是 codex 時：不探測、不啟動 Codex，Codex 不在也不算降級。每次執行都重讀 .env。"""
    from bot import scheduler_watchdog as watchdog, codex_app_server

    monkeypatch.delenv('LLM_PROVIDER', raising=False)
    monkeypatch.setattr(watchdog.time, 'time', lambda: 1000)
    calls, probes = [], []
    healthy = {'alive': True, 'created_epoch': 1, 'heartbeat_epoch': 990}
    monkeypatch.setattr(watchdog, 'driver', _fake_driver({'model': {'alive': False}, 'scheduler': healthy}, calls))

    class Client:
        def __init__(self, **kw):
            probes.append(kw)

        def health(self, **kw):
            return {'reachable': True}

    monkeypatch.setattr(codex_app_server, 'CodexAppServerClient', Client)
    env = tmp_path / '.env'
    env.write_text('LLM_PROVIDER=claude\n', encoding='utf-8')
    state = watchdog.run(tmp_path)
    model = state['services']['model']
    assert state['status'] == 'ok'
    assert model['status'] == 'skipped' and model['action'] == 'none'
    assert '未使用，略過' in model['reason'] and 'claude' in model['reason']
    assert calls == [('inspect', None)] and not probes          # 沒有啟動 Codex，也沒有探測
    assert not (tmp_path / 'log/watchdog-events.jsonl').exists()

    # 改回 codex：下一次執行就照原本的方式檢查並啟動。
    env.write_text('LLM_PROVIDER=codex_app_server\n', encoding='utf-8')
    state = watchdog.run(tmp_path)
    assert state['status'] == 'degraded'
    assert state['services']['model']['action'] == 'start'
    assert ('start', 'model') in calls


def test_unknown_provider_keeps_the_original_codex_check(tmp_path, monkeypatch):
    from bot import scheduler_watchdog as watchdog

    monkeypatch.setattr(watchdog.time, 'time', lambda: 1000)
    monkeypatch.setattr(watchdog, 'configured_provider', lambda root: None)   # .env 讀不出設定
    monkeypatch.setattr(watchdog, 'driver', _fake_driver(
        {'model': {'alive': False}, 'scheduler': {'alive': True, 'created_epoch': 1, 'heartbeat_epoch': 990}}, []))
    assert watchdog.run(tmp_path, observe_only=True)['services']['model']['action'] == 'start'


def test_unreadable_command_line_is_unidentified_not_absent(tmp_path, monkeypatch):
    """讀不到命令列時不能當成程序不存在：不建議啟動、不重啟、不動用重啟額度。"""
    from bot import scheduler_watchdog as watchdog

    observation = {'alive': False, 'unidentified': True, 'unreadable_processes': 6}
    prior = {'restart_history': [900], 'stale_checks': 1}
    state = decide(observation, prior, 1000)
    assert state['status'] == 'unidentified' and state['action'] == 'none'
    assert '無法辨識' in state['reason']
    assert state['restart_history'] == [900] and 'last_start_request' not in state
    assert decide({'alive': False}, prior, 1000)['action'] == 'start'           # 確定不存在才啟動

    monkeypatch.setattr(watchdog.time, 'time', lambda: 1000)
    monkeypatch.setattr(watchdog, 'configured_provider', lambda root: 'claude')
    calls = []
    monkeypatch.setattr(watchdog, 'driver', _fake_driver({'model': observation, 'scheduler': observation}, calls))
    state = watchdog.run(tmp_path)
    assert state['status'] == 'unidentified'
    assert state['services']['scheduler']['status'] == 'unidentified'
    assert calls == [('inspect', None)]


def test_service_control_script_reports_unreadable_processes_as_unidentified():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / 'scripts/stock_service_control.ps1').read_text(encoding='utf-8-sig')
    assert 'IsNullOrEmpty($_.CommandLine)' in text
    assert 'unidentified=$unidentified' in text
    assert "if ($observations[$Service].unidentified) { throw" in text


def test_file_lock_and_atomic_state(tmp_path):
    from bot.runtime_state import FileLock, atomic_json, read_json
    first, second = FileLock(tmp_path / 'lock'), FileLock(tmp_path / 'lock')
    assert first.acquire() and not second.acquire()
    first.release()
    assert second.acquire()
    second.release()
    atomic_json(tmp_path / 'state.json', {'done': True})
    assert read_json(tmp_path / 'state.json') == {'done': True}
    assert not list(tmp_path.glob('*.tmp'))
