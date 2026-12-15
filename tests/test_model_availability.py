from types import SimpleNamespace

from bot.model_availability import ModelAvailability
from bot.runtime_state import FileLock, atomic_json, read_json


def client():
    calls = []
    return SimpleNamespace(url='ws://127.0.0.1:4500', model='gpt-6-sol', effort='max', timeout=300,
        health=lambda **kw: {'available': True, 'authenticated': True},
        generate=lambda text: (calls.append(text) or 'report', {}), calls=calls)


def test_quota_stops_subsequent_calls_across_instances(tmp_path, monkeypatch):
    c = client()
    c.generate = lambda text: (c.calls.append(text) or '', {'error': 'usage limit'})
    c.health = lambda **kw: {'available': True, 'next_retry_epoch': 5000}
    monkeypatch.setattr('bot.model_availability.time.time', lambda: 1000)
    assert ModelAvailability(tmp_path, c).generate('first')[1]['error_kind'] == 'quota'
    assert ModelAvailability(tmp_path, c).generate('second')[1]['deferred']
    assert c.calls == ['first']
    assert read_json(tmp_path / 'data/llm_availability.json')['next_retry_at'] == 5000


def test_probe_failure_does_not_generate_and_recovery_is_serial(tmp_path, monkeypatch):
    c = client()
    c.health = lambda **kw: {'available': False, 'quota_blocked': True, 'next_retry_epoch': 5000}
    monkeypatch.setattr('bot.model_availability.time.time', lambda: 1000)
    assert ModelAvailability(tmp_path, c).generate('blocked')[1]['deferred']
    assert not c.calls
    monkeypatch.setattr('bot.model_availability.time.time', lambda: 5001)
    c.health = lambda **kw: {'available': True}
    gate = ModelAvailability(tmp_path, c)
    with FileLock(tmp_path / 'data/.llm-call.lock'):
        assert gate.generate('busy')[1]['error_kind'] == 'busy'
    assert gate.generate('recovered')[0] == 'report'
    assert c.calls == ['recovered']
    assert read_json(gate.path)['status'] == 'available'


def test_empty_response_blocks_and_old_probe_lease_survives_restart(tmp_path, monkeypatch):
    c = client()
    monkeypatch.setattr('bot.model_availability.time.time', lambda: 1000)
    gate = ModelAvailability(tmp_path, c)
    atomic_json(gate.path, {'configuration': gate.key, 'status': 'probing', 'lease_until': 1200})
    assert gate.generate('unfinished')[1]['deferred']
    monkeypatch.setattr('bot.model_availability.time.time', lambda: 1201)
    c.generate = lambda text: ('', {})
    assert 'no usable' in gate.generate('empty')[1]['error']
    assert read_json(gate.path)['status'] == 'blocked'


def test_refusal_is_reported_without_tripping_the_circuit(tmp_path, monkeypatch):
    c = client()
    monkeypatch.setattr('bot.model_availability.time.time', lambda: 1000)
    c.generate = lambda text: (c.calls.append(text) or '', {'error': 'refusal: 模型拒絕回答（cyber）',
                                                            'input_tokens': 9})
    gate = ModelAvailability(tmp_path, c)
    text, info = gate.generate('refused input')
    assert text == '' and info['error_kind'] == 'content' and info['error'].startswith('refusal')
    assert 'next_retry_at' not in info and not info.get('deferred') and info['input_tokens'] == 9
    state = read_json(gate.path)
    assert state['status'] == 'available' and 'lease_until' not in state
    c.generate = lambda text: (c.calls.append(text) or 'report', {})
    assert ModelAvailability(tmp_path, c).generate('next input')[0] == 'report'   # 下一則照常送出
    assert c.calls == ['refused input', 'next input']


def test_billing_error_blocks_for_an_hour_with_a_manual_action_reason(tmp_path, monkeypatch):
    from bot import model_availability
    assert model_availability.BILLING_BLOCK_SECONDS == 3600
    c = client()
    health_calls = []
    c.health = lambda **kw: health_calls.append(kw) or {'available': True, 'authenticated': True,
                                                        'next_retry_epoch': 1000 + 1800}
    c.generate = lambda text: (c.calls.append(text) or '',
                               {'error': 'billing: HTTP 400: Your credit balance is too low'})
    monkeypatch.setattr('bot.model_availability.time.time', lambda: 1000)
    text, info = ModelAvailability(tmp_path, c).generate('first')
    assert info['error_kind'] == 'billing' and info['next_retry_at'] == 1000 + 3600
    assert info['error'].startswith('餘額或帳單問題，需要人工處理') and 'credit balance' in info['error']
    state = read_json(tmp_path / 'data/llm_availability.json')
    assert state['status'] == 'blocked' and state['error_kind'] == 'billing'
    assert state['next_retry_at'] == 4600 and state['reason'].startswith('餘額或帳單問題，需要人工處理')
    assert len(health_calls) == 1                           # 只有呼叫前的那一次；失敗後不靠健康檢查決定重試時間
    # 一小時內不再呼叫；滿一小時後才再試
    monkeypatch.setattr('bot.model_availability.time.time', lambda: 1000 + 1801)
    assert ModelAvailability(tmp_path, c).generate('second')[1]['deferred'] and c.calls == ['first']
    monkeypatch.setattr('bot.model_availability.time.time', lambda: 4601)
    c.generate = lambda text: (c.calls.append(text) or 'report', {})
    assert ModelAvailability(tmp_path, c).generate('third')[0] == 'report'
    # 其他類別的熔斷時間不變（30 分鐘）
    c.generate = lambda text: ('', {'error': 'HTTP 529: Overloaded'})
    info = ModelAvailability(tmp_path, c).generate('fourth')[1]
    assert info['error_kind'] == 'provider' and info['next_retry_at'] == 4601 + 1800
