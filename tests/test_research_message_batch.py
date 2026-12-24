"""每日研究的 Message Batches 路徑（#125）：全部用假的批次 client，不連網、不呼叫任何計費 API。"""
from __future__ import annotations

import datetime as dt
import json
import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot import claude_batch, verified_research_batch as vrb
from bot.config import Settings
from bot.source_registry import SourceRegistry
from bot.utils import now_tw
from bot.verified_research_batch import write_json

TZ = now_tw().tzinfo
TICKERS = ('1101', '2330', '2454')
PROMPTS = Path(__file__).resolve().parents[1] / 'prompts'


def at(hour, minute=0, day=17):
    return dt.datetime(2026, 12, day, hour, minute, tzinfo=TZ)


class FakeBatches:
    """``client.messages.batches`` 的替身：記下每次呼叫，結果由測試指定。"""

    def __init__(self, clock):
        self.clock = clock
        self.created, self.canceled, self.retrieved, self.batches = [], [], [], {}
        self.rows = {}           # batch id → 結果列（依測試給的順序回傳）
        self.listed = 0
        self.options = []        # with_options 的參數（create 要關掉自動重試）

    def create(self, *, requests):
        batch_id = f'msgbatch_{len(self.created) + 1}'
        self.created.append(requests)
        self.batches[batch_id] = SimpleNamespace(
            id=batch_id, processing_status='in_progress', created_at=self.clock[0],
            request_counts=SimpleNamespace(processing=len(requests), succeeded=0, errored=0, canceled=0, expired=0))
        return self.batches[batch_id]

    def retrieve(self, batch_id):
        self.retrieved.append(batch_id)
        return self.batches[batch_id]

    def results(self, batch_id):
        assert self.batches[batch_id].processing_status == 'ended', 'results before the batch ended'
        return iter(self.rows.get(batch_id, []))

    def cancel(self, batch_id):
        self.canceled.append(batch_id)
        if batch_id in self.batches:
            self.batches[batch_id].processing_status = 'canceling'
        return SimpleNamespace(id=batch_id, processing_status='canceling')

    def list(self, limit=20):
        self.listed += 1
        return iter(sorted(self.batches.values(), key=lambda b: b.created_at, reverse=True))

    def end(self, batch_id, rows):
        self.batches[batch_id].processing_status = 'ended'
        self.rows[batch_id] = rows


def _message(text, *, stop_reason='end_turn', input_tokens=40000, output_tokens=12000):
    return SimpleNamespace(model='claude-opus-5-5', stop_reason=stop_reason, stop_details=None,
                           usage=SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens,
                                                 cache_read_input_tokens=0, cache_creation_input_tokens=0),
                           content=[SimpleNamespace(type='text', text=text)] if text else [])


def succeeded(cid, text, **kw):
    return SimpleNamespace(custom_id=cid, result=SimpleNamespace(type='succeeded', message=_message(text, **kw)))


def errored(cid, error_type, message='boom'):
    return SimpleNamespace(custom_id=cid, result=SimpleNamespace(
        type='errored', error=SimpleNamespace(type='error', error=SimpleNamespace(type=error_type, message=message))))


def ended_as(cid, kind):
    return SimpleNamespace(custom_id=cid, result=SimpleNamespace(type=kind))


def good_reply(root, entry):
    """依那一批的輸入收據產生會通過驗證的回覆。"""
    sent = json.loads(vrb._receipt_variables(root, entry['receipt'])['inputs_json'])
    return json.dumps({'reports': [
        {'ticker': v['ticker'], 'summary': 'limited', 'limitations': ['historical'],
         'observations': [{'evidence_id': v['sources'][0]['evidence_id'], 'field': '營收', 'value': '100'}]}
        for v in sent]})


@pytest.fixture
def env(tmp_path, monkeypatch):
    from bot import config, llm_analyzer
    shutil.copytree(PROMPTS, tmp_path / 'prompts')
    with SourceRegistry(tmp_path) as registry:
        registry.capture_document('monthly_revenue_上市', json.dumps([
            {'公司代號': t, '營收': '100', '資料年月': '11509'} for t in TICKERS]),
            source_url='https://openapi.twse.com.tw/v1/opendata/t187ap05_L', suffix='json')
    clock = [at(1)]
    monkeypatch.setattr(vrb, 'now_tw', lambda: clock[0])
    options = {'claude_api_batch': True}
    monkeypatch.setattr(config, 'Settings', lambda **kw: Settings(
        _env_file=None, llm_provider='claude', anthropic_api_key='test-key-not-real', **options))
    fake = FakeBatches(clock)
    sdk_calls = []

    def sdk_for(client):
        sdk_calls.append(client)
        sdk = SimpleNamespace(messages=SimpleNamespace(batches=fake))

        def with_options(**kw):
            fake.options.append(kw)
            return sdk
        sdk.with_options = with_options
        return sdk
    monkeypatch.setattr(claude_batch, 'sdk_for', sdk_for)
    sync_calls, refuse = [], set()

    def generate(prompt, *, metadata, inputs_json, **kwargs):   # 同步路徑（有後援模型）的替身
        batch = json.loads(inputs_json)
        sync_calls.append([i['ticker'] for i in batch])
        if refuse & {i['ticker'] for i in batch}:
            return None, {'error': 'refusal: 模型拒絕回答（unspecified）', 'error_kind': 'content'}
        with SourceRegistry(tmp_path) as registry:
            run_id = 'sync-' + str(len(sync_calls))
            registry.db.conn.execute("INSERT INTO llm_runs(run_id,status,metadata_json) VALUES (?,'ok',?)",
                                     (run_id, json.dumps(metadata)))
            for eid in metadata['evidence_ids']:
                registry.db.conn.execute('INSERT INTO llm_run_evidence(run_id,evidence_id) VALUES (?,?)', (run_id, eid))
            registry.db.conn.commit()
        reports = [{'ticker': i['ticker'], 'summary': 'limited', 'limitations': ['historical'],
                    'observations': [{'evidence_id': i['sources'][0]['evidence_id'], 'field': '營收',
                                      'value': '100'}]} for i in batch]
        return json.dumps({'reports': reports}), {}
    monkeypatch.setattr(llm_analyzer, 'gemini_call', generate)
    out = tmp_path / 'data/daily_research/2026-12-17/verified'
    args = ['--root', str(tmp_path), '--tickers', *TICKERS, '--output-dir', str(out), '--batch-size', '1',
            '--execute', '--message-batch']
    return SimpleNamespace(root=tmp_path, clock=clock, fake=fake, sync=sync_calls, out=out, args=args,
                           options=options, sdk_calls=sdk_calls, refuse=refuse)


def pending(env):
    return json.loads((env.out / vrb.PENDING_BATCH_FILE).read_text(encoding='utf-8'))


def results(env):
    return json.loads((env.out / 'status.json').read_text(encoding='utf-8'))['results']


def runs(env):
    con = sqlite3.connect(env.root / 'data/stock.db')
    rows = [(status, json.loads(md)) for status, md in
            con.execute("SELECT status, metadata_json FROM llm_runs WHERE run_id LIKE 'llm:%' ORDER BY rowid")]
    con.close()
    return rows


def test_switch_off_never_touches_the_batch_api(env):
    env.options['claude_api_batch'] = False
    assert vrb._main(env.args) == 3      # 研究條件不足（只有一筆月營收），但報告都完成
    assert env.sync == [['1101'], ['2330'], ['2454']]
    assert env.sdk_calls == [] and not (env.out / vrb.PENDING_BATCH_FILE).exists()


def test_only_daily_research_asks_for_a_batch(env):
    # 開關打開，但呼叫端（auto_research、手動 CLI）沒有給 --message-batch：一律同步，不送批次
    assert vrb._main([a for a in env.args if a != '--message-batch']) == 3
    assert env.sync == [['1101'], ['2330'], ['2454']]
    assert env.sdk_calls == [] and not (env.out / vrb.PENDING_BATCH_FILE).exists()


def test_daily_research_passes_the_batch_flag(tmp_path, monkeypatch):
    from bot import daily_research as daily, data_pipeline, verified_research_batch
    monkeypatch.setattr(daily, 'collect_daily_inputs', lambda *a: {'complete': True, 'errors': []})
    monkeypatch.setattr(daily, 'Settings', lambda **kw: SimpleNamespace(llm_enabled=True))
    monkeypatch.setattr(daily, 'tracked_tickers', lambda *a: ['2330'])
    monkeypatch.setattr(daily, 'refresh_official', lambda *a: [])
    monkeypatch.setattr(data_pipeline, 'run_full_pipeline', lambda *a: SimpleNamespace(
        run_id='source', errors=[], warnings=[], focus_tickers=[]))
    calls = []
    monkeypatch.setattr(verified_research_batch, 'main', lambda args: calls.append(args) or 3)
    daily.run_daily(tmp_path)
    assert '--message-batch' in calls[0]


def test_submit_poll_then_retrieve_out_of_order_and_write_audited_reports(env):
    from bot.llm_log import usage_for_date
    from bot.verified_research_audit import verify_saved
    assert vrb._main(env.args) == 3
    assert env.sync == [] and len(env.fake.created) == 1
    assert env.fake.options == [{'max_retries': 0}]      # 建立批次不讓 SDK 自動重送
    requests = env.fake.created[0]
    assert [r['custom_id'].rsplit('-', 1)[1] for r in requests] == ['001', '002', '003']
    params = requests[0]['params']
    assert set(params) == {'model', 'max_tokens', 'thinking', 'output_config', 'messages'}   # 沒有 stream／fallbacks
    assert params['model'] == 'claude-haiku-5-5' and params['max_tokens'] == 64000   # 研究專用模型
    assert params['thinking'] == {'type': 'adaptive'} and params['output_config'] == {'effort': 'high'}
    state = pending(env)
    assert state['status'] == 'submitted' and state['batch_id'] == 'msgbatch_1' and state['date'] == '2026-12-17'
    entry = state['requests'][requests[0]['custom_id']]
    assert entry['tickers'] == ['1101'] and entry['receipt'] and len(entry['prompt_sha256']) == 64
    assert {r['status'] for r in results(env).values()} == {'waiting_batch'}
    first_retry = results(env)['1101']['next_retry_at']
    assert first_retry == at(1, 10).timestamp()

    env.clock[0] = at(1, 10)                         # 還沒結束：只查狀態，不再送
    assert vrb._main(env.args) == 3
    assert len(env.fake.created) == 1 and env.fake.retrieved == ['msgbatch_1'] and env.sync == []

    env.clock[0] = at(1, 40)                         # 結束：結果順序和送出時相反
    env.fake.end('msgbatch_1', [succeeded(r['custom_id'], good_reply(env.root, state['requests'][r['custom_id']]))
                                for r in reversed(requests)])
    assert vrb._main(env.args) == 3
    assert env.sync == [] and {r['status'] for r in results(env).values()} == {'completed'}
    assert pending(env)['status'] == 'retrieved'
    for ticker in TICKERS:
        report = json.loads((env.out / 'reports' / (ticker + '.json')).read_text(encoding='utf-8'))
        verify_saved(env.root, report, report['input'])
    recorded = runs(env)
    assert len(recorded) == 3 and all(status == 'ok' for status, _ in recorded)
    usage = recorded[0][1]['usage']
    assert usage['processing'] == 'batch' and usage['batch_id'] == 'msgbatch_1'
    assert usage['input_tokens'] == 40000 and usage['served_model'] == 'claude-opus-5-5'
    assert recorded[0][1]['input_source_document_id'] and recorded[0][1]['evidence_ids']
    assert len(list((env.root / 'log/llm_calls').glob('*.jsonl'))) == 1
    total = usage_for_date(env.root, now_tw().date().isoformat())
    assert total['priced_batch']['calls'] == 3

    env.clock[0] = at(2)                             # 之後的輪次：不再送批次、也不重送已完成的
    assert vrb._main(env.args) == 3
    assert len(env.fake.created) == 1 and env.sync == []


def test_refusal_is_resent_once_through_the_synchronous_path(env):
    vrb._main(env.args)
    state, requests = pending(env), env.fake.created[0]
    env.clock[0] = at(1, 30)
    env.fake.end('msgbatch_1', [
        succeeded(requests[0]['custom_id'], '', stop_reason='refusal'),
        succeeded(requests[1]['custom_id'], good_reply(env.root, state['requests'][requests[1]['custom_id']])),
        succeeded(requests[2]['custom_id'], good_reply(env.root, state['requests'][requests[2]['custom_id']]))])
    assert vrb._main(env.args) == 3
    assert env.sync == [['1101']]                    # 只有拒答的那一批改走同步，而且只送一次
    assert {r['status'] for r in results(env).values()} == {'completed'}
    refused = [md for status, md in runs(env) if status == 'failed']
    assert len(refused) == 1 and refused[0]['usage']['stop_reason'] == 'refusal'   # 拒答也有用量（有計費）
    counts = json.loads((env.out / vrb.REJECTED_COUNTS_FILE).read_text(encoding='utf-8')) \
        if (env.out / vrb.REJECTED_COUNTS_FILE).exists() else {'counts': {}}
    assert not counts['counts'].get('1101')


def test_errored_and_expired_requests_follow_the_counting_rules(env):
    vrb._main(env.args)
    requests = env.fake.created[0]
    env.clock[0] = at(1, 30)
    env.fake.end('msgbatch_1', [
        errored(requests[0]['custom_id'], 'invalid_request_error', 'bad request'),
        errored(requests[1]['custom_id'], 'overloaded_error'),
        ended_as(requests[2]['custom_id'], 'expired')])
    assert vrb._main(env.args) == 2
    assert env.sync == []
    status = results(env)
    assert status['1101']['status'] == 'failed' and status['1101']['failed_today'] == 1
    assert 'invalid_request_error' in status['1101']['reason']
    assert status['2330']['status'] == 'failed' and status['2330']['not_counted'] and status['2330']['failed_today'] == 0
    assert status['2454']['status'] == 'failed' and status['2454']['not_counted']
    counts = json.loads((env.out / vrb.REJECTED_COUNTS_FILE).read_text(encoding='utf-8'))['counts']
    assert set(counts) == {'1101'}
    assert vrb._main(env.args) == 3                  # 下一輪：重送一律走同步，不再送批次
    assert sorted(env.sync) == [['1101'], ['2330'], ['2454']] and len(env.fake.created) == 1


def test_deadline_cancels_the_batch_and_the_rest_go_synchronous(env):
    vrb._main(env.args)
    state, requests = pending(env), env.fake.created[0]
    env.clock[0] = at(7, 31)
    assert vrb._main(env.args) == 3                  # 要求取消，等處理中的請求結束
    assert env.fake.canceled == ['msgbatch_1'] and env.sync == []
    assert results(env)['1101']['next_retry_at'] == at(7, 32).timestamp()
    env.clock[0] = at(7, 33)
    env.fake.end('msgbatch_1', [
        succeeded(requests[0]['custom_id'], good_reply(env.root, state['requests'][requests[0]['custom_id']])),
        ended_as(requests[1]['custom_id'], 'canceled'), ended_as(requests[2]['custom_id'], 'canceled')])
    assert vrb._main(env.args) == 3
    assert env.fake.canceled == ['msgbatch_1']       # 只取消一次
    assert env.sync == [['2330'], ['2454']]          # 取消的部分改走同步；已完成的不重送
    assert {r['status'] for r in results(env).values()} == {'completed'}


def test_a_batch_that_does_not_end_after_cancel_is_abandoned(env):
    vrb._main(env.args)
    env.clock[0] = at(7, 31)
    vrb._main(env.args)
    env.clock[0] = at(7, 31) + dt.timedelta(seconds=vrb.BATCH_CANCEL_GRACE_SECONDS)
    assert vrb._main(env.args) == 3
    assert pending(env)['status'] == 'abandoned'
    assert env.sync == [['1101'], ['2330'], ['2454']]


def test_no_batch_after_the_deadline(env):
    env.clock[0] = at(8)
    assert vrb._main(env.args) == 3
    assert env.fake.created == [] and pending(env)['status'] == 'skipped'
    assert env.sync == [['1101'], ['2330'], ['2454']]
    env.clock[0] = at(9)                             # 之後的輪次也不再找批次
    vrb._main(env.args)
    assert env.fake.listed == 1


def test_lost_state_file_recovers_the_batch_from_list_without_resubmitting(env):
    vrb._main(env.args)
    state, requests = pending(env), env.fake.created[0]
    (env.out / vrb.PENDING_BATCH_FILE).unlink()
    env.clock[0] = at(1, 10)
    assert vrb._main(env.args) == 3                  # 還在處理：找回來繼續等
    assert len(env.fake.created) == 1 and env.sync == []
    recovered = pending(env)
    assert recovered['batch_id'] == 'msgbatch_1' and recovered['recovered'] and recovered['verified'] is False
    env.clock[0] = at(1, 30)
    env.fake.end('msgbatch_1', [succeeded(r['custom_id'], good_reply(env.root, state['requests'][r['custom_id']]))
                                for r in requests])
    assert vrb._main(env.args) == 3                  # 對應從輸入收據找回
    assert len(env.fake.created) == 1 and env.sync == []
    assert {r['status'] for r in results(env).values()} == {'completed'}


def test_uncertain_create_is_checked_with_list_before_any_resubmission(env, monkeypatch):
    real_create = claude_batch.create

    def lost_reply(sdk, requests, *, model=''):
        real_create(sdk, requests, model=model)      # 批次其實建立了，但回應沒收到
        raise claude_batch.BatchError('unreachable: APIConnectionError')
    monkeypatch.setattr(claude_batch, 'create', lost_reply)
    assert vrb._main(env.args) == 3
    assert pending(env)['status'] == 'submitting'
    monkeypatch.setattr(claude_batch, 'create', real_create)
    env.clock[0] = at(1, 10)
    assert vrb._main(env.args) == 3
    state = pending(env)
    assert len(env.fake.created) == 1 and state['batch_id'] == 'msgbatch_1' and state['verified'] is True


def test_billing_error_on_create_blocks_without_synchronous_calls(env, monkeypatch):
    def broke(*a, **kw):
        raise claude_batch.BatchError('billing: HTTP 400: Your credit balance is too low', 400)
    monkeypatch.setattr(claude_batch, 'create', broke)
    assert vrb._main(env.args) == 3
    assert env.sync == [] and {r['status'] for r in results(env).values()} == {'blocked'}
    assert pending(env)['status'] == 'submit_failed'
    availability = json.loads((env.root / 'data/llm_availability.json').read_text(encoding='utf-8'))
    assert availability['status'] == 'blocked' and availability['error_kind'] == 'billing'
    env.clock[0] = at(1, 30)                         # 熔斷期間不再嘗試送出
    monkeypatch.setattr(claude_batch, 'create', lambda *a, **kw: pytest.fail('submitted while blocked'))
    assert vrb._main(env.args) == 3 and env.sync == []


def test_a_batch_left_from_another_day_is_canceled_and_today_starts_fresh(env):
    write_json(env.out / vrb.PENDING_BATCH_FILE, {'date': '2026-12-16', 'status': 'submitted',
                                                  'batch_id': 'msgbatch_old', 'requests': {}})
    assert vrb._main(env.args) == 3
    assert env.fake.canceled == ['msgbatch_old']
    assert pending(env)['date'] == '2026-12-17' and pending(env)['batch_id'] == 'msgbatch_1'
    assert list((env.out / 'attempts').glob('*-previous-pending-batch.json'))


def test_batch_cost_is_half_price(tmp_path):
    from bot import llm_analyzer
    from bot.llm_log import LlmCallLogger, add_cost, usage_for_date
    prompt = SimpleNamespace(id='verified_research_batch', version='1')
    base = {'model': 'claude-opus-5-5', 'stop_reason': 'end_turn', 'input_tokens': 1_000_000,
            'output_tokens': 100_000}
    for extra in ({}, {'processing': 'batch', 'batch_id': 'msgbatch_1'}):
        llm_analyzer.record_call(prompt, model='claude-opus-5-5', rendered='p', text='ok', meta={**base, **extra},
                                 record_metadata={'task': 'verified_research_batch'},
                                 call_logger=LlmCallLogger(root=tmp_path), root=tmp_path)
    total = add_cost(usage_for_date(tmp_path, now_tw().date().isoformat()), {'input': 4.0, 'output': 20.0})
    assert total['input_tokens'] == 2_000_000                 # token 照實記
    assert total['estimated_cost_usd'] == 6.0 + 3.0           # 原價 6 美元；批次那次半價 3 美元


def test_daily_research_waits_for_the_batch_without_notifying(tmp_path, monkeypatch):
    from bot import daily_research as daily, data_pipeline, research_notify, verified_research_batch
    monkeypatch.setattr(daily, 'collect_daily_inputs', lambda *a: {'complete': True, 'errors': []})
    monkeypatch.setattr(daily, 'now_tw', lambda: at(1))
    monkeypatch.setattr(daily, 'Settings', lambda **kw: SimpleNamespace(llm_enabled=True))
    monkeypatch.setattr(daily, 'tracked_tickers', lambda *a: ['2330', '2454'])
    monkeypatch.setattr(daily, 'refresh_official', lambda *a: [])
    monkeypatch.setattr(data_pipeline, 'run_full_pipeline', lambda *a: SimpleNamespace(
        run_id='source', errors=[], warnings=[], focus_tickers=[]))
    retry = at(1, 10).timestamp()

    def verified(args):
        out = Path(args[args.index('--output-dir') + 1])
        write_json(out / 'verification-summary.json', {'results': {
            t: {'status': 'waiting_batch', 'batch_id': 'msgbatch_1', 'next_retry_at': retry} for t in ('2330', '2454')}})
        return 3
    monkeypatch.setattr(verified_research_batch, 'main', verified)
    assert daily.run_daily(tmp_path) == 3
    status = json.loads((tmp_path / 'data/daily_research/2026-12-17/status.json').read_text(encoding='utf-8'))
    assert status['phase'] == 'waiting_batch' and status['outcome'] == 'waiting_batch'
    assert status['next_retry_epoch'] == retry and status['waiting_batch'] == 2
    sent = []
    monkeypatch.setattr(research_notify, 'notify', lambda root, state: sent.append(state))
    daily._notify(tmp_path)
    assert sent == []


def test_scheduler_comes_back_at_the_batch_poll_time(tmp_path, monkeypatch):
    from bot.scheduler import Scheduler
    start = dt.datetime(2026, 12, 17, 1, 0)
    clock = [start.timestamp()]
    monkeypatch.setattr('bot.scheduler.time.time', lambda: clock[0])
    monkeypatch.setattr('bot.scheduler.now_tw', lambda: dt.datetime.fromtimestamp(clock[0]))
    monkeypatch.setattr('bot.scheduler.run_with_deadline', lambda *a, **k: 3)
    path = tmp_path / 'data/daily_research' / start.date().isoformat() / 'status.json'
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({'outcome': 'waiting_batch', 'next_retry_epoch': clock[0] + 600}), encoding='utf-8')
    settings = Settings(_env_file=None, scheduler_daily_all_enabled=True, scheduler_market_hours_only=False)
    sch = Scheduler(settings, project_root=tmp_path)
    job = next(j for j in sch.jobs if j.name == 'research')
    job.consecutive_failures = 1
    assert sch._run_job(job) == 3
    assert job.consecutive_failures == 0 and job.waiting_batch and job.next_retry_epoch == clock[0] + 600
    now = dt.datetime.fromtimestamp(clock[0])
    clock[0] += 599
    assert not sch._job_eligible(job, now, once=False)
    clock[0] += 1                                    # 10 分鐘後就回來查，不必等 30 分鐘的間隔
    assert sch._job_eligible(job, now, once=False)
    status = json.loads(sch.status_path.read_text(encoding='utf-8'))
    assert status['jobs']['research']['state'] == 'waiting'
    reloaded = Scheduler(settings, project_root=tmp_path)
    assert next(j for j in reloaded.jobs if j.name == 'research').waiting_batch


def test_batch_api_errors_wait_before_the_deadline_and_fall_back_after_it(env, monkeypatch):
    def down(*a, **kw):
        raise claude_batch.BatchError('unreachable: APIConnectionError')
    monkeypatch.setattr(claude_batch, 'recent', down)
    assert vrb._main(env.args) == 3                  # 還沒到截止時間：不知道有沒有送過，先等，不送同步
    assert env.sync == [] and env.fake.created == []
    assert {r['status'] for r in results(env).values()} == {'waiting_batch'}
    for attempt in range(1, vrb.BATCH_LOOKUP_ERROR_LIMIT):   # 截止後先重試幾輪
        env.clock[0] = at(7, 45 + attempt)
        assert vrb._main(env.args) == 3
        assert pending(env)['status'] == 'lookup_failed' and pending(env)['api_errors'] == attempt
        assert env.sync == []
    env.clock[0] = at(7, 59)
    assert vrb._main(env.args) == 3
    assert pending(env)['status'] == 'abandoned' and env.sync == [['1101'], ['2330'], ['2454']]


def test_retrieve_errors_after_the_deadline_never_abandon_a_submitted_batch(env, monkeypatch):
    vrb._main(env.args)
    real_retrieve = claude_batch.retrieve

    def down(*a, **kw):
        raise claude_batch.BatchError('unreachable: APITimeoutError')
    monkeypatch.setattr(claude_batch, 'retrieve', down)
    env.clock[0] = at(8)
    assert vrb._main(env.args) == 3
    assert pending(env)['status'] == 'submitted' and env.sync == [] and env.fake.canceled == []
    monkeypatch.setattr(claude_batch, 'retrieve', real_retrieve)
    env.clock[0] = at(8, 5)
    assert vrb._main(env.args) == 3                  # 恢復後才取消
    assert env.fake.canceled == ['msgbatch_1'] and env.sync == []


def test_failed_cancel_is_retried_and_never_abandoned_before_it_succeeds(env, monkeypatch):
    vrb._main(env.args)
    real_cancel = claude_batch.cancel

    def refuse(*a, **kw):
        raise claude_batch.BatchError('HTTP 500: internal error', 500)
    monkeypatch.setattr(claude_batch, 'cancel', refuse)
    env.clock[0] = at(7, 31)
    assert vrb._main(env.args) == 3
    assert 'cancel_requested_at' not in pending(env)
    env.clock[0] = at(7, 31) + dt.timedelta(seconds=vrb.BATCH_CANCEL_GRACE_SECONDS + 60)
    assert vrb._main(env.args) == 3                  # 還沒取消成功：不放手、不走同步
    assert pending(env)['status'] == 'submitted' and env.sync == []
    monkeypatch.setattr(claude_batch, 'cancel', real_cancel)
    env.clock[0] += dt.timedelta(minutes=1)
    assert vrb._main(env.args) == 3
    assert env.fake.canceled == ['msgbatch_1'] and pending(env)['cancel_requested_at'] == env.clock[0].isoformat()


def test_an_abandoned_batch_still_supplies_results_that_finish_later(env):
    vrb._main(env.args)
    state, requests = pending(env), env.fake.created[0]
    env.refuse.add('1101')                           # 同步那一次 1101 拒答
    env.clock[0] = at(7, 31)
    vrb._main(env.args)
    env.clock[0] = at(7, 31) + dt.timedelta(seconds=vrb.BATCH_CANCEL_GRACE_SECONDS)
    vrb._main(env.args)
    assert pending(env)['status'] == 'abandoned' and pending(env)['batch_id'] == 'msgbatch_1'
    assert results(env)['1101']['status'] == 'failed'
    env.sync.clear()
    env.fake.end('msgbatch_1', [succeeded(requests[0]['custom_id'],
                                          good_reply(env.root, state['requests'][requests[0]['custom_id']]))]
                 + [ended_as(r['custom_id'], 'canceled') for r in requests[1:]])
    env.clock[0] = at(8)
    vrb._main(env.args)
    assert env.sync == []                            # 1101 用批次已完成的結果，不再同步重送
    assert results(env)['1101']['status'] == 'completed' and pending(env)['status'] == 'retrieved'


@pytest.mark.parametrize('status, definite', [(None, False), (408, False), (429, False), (500, False),
                                              (504, False), (400, True), (403, True), (413, True)])
def test_create_errors_are_only_final_for_client_errors(env, monkeypatch, status, definite):
    def fail(*a, **kw):
        raise claude_batch.BatchError(f'HTTP {status}: nope', status)
    monkeypatch.setattr(claude_batch, 'create', fail)
    assert vrb._main(env.args) == 3
    if definite:
        assert pending(env)['status'] == 'submit_failed' and env.sync == [['1101'], ['2330'], ['2454']]
    else:
        # 可能已經建立：維持 submitting、等下一輪用 batches.list 確認，不走同步
        assert pending(env)['status'] == 'submitting' and env.sync == []
        assert {r['status'] for r in results(env).values()} == {'waiting_batch'}


def test_an_interrupted_retrieval_does_not_record_or_count_twice(env, monkeypatch):
    vrb._main(env.args)
    state, requests = pending(env), env.fake.created[0]
    env.clock[0] = at(1, 30)
    env.fake.end('msgbatch_1', [
        errored(requests[0]['custom_id'], 'invalid_request_error'),
        succeeded(requests[1]['custom_id'], good_reply(env.root, state['requests'][requests[1]['custom_id']])),
        succeeded(requests[2]['custom_id'], good_reply(env.root, state['requests'][requests[2]['custom_id']]))])
    real_record, calls = vrb._record_batch_call, []

    def crash_on_second(*a, **kw):
        calls.append(1)
        if len(calls) == 2:
            raise KeyboardInterrupt        # 行程在取回途中被中斷
        return real_record(*a, **kw)
    monkeypatch.setattr(vrb, '_record_batch_call', crash_on_second)
    with pytest.raises(KeyboardInterrupt):
        vrb._main(env.args)
    assert len(pending(env)['processed']) == 2 and pending(env)['status'] == 'submitted'
    monkeypatch.setattr(vrb, '_record_batch_call', real_record)
    vrb._main(env.args)
    assert pending(env)['status'] == 'retrieved'
    assert len(runs(env)) == 2                       # 每個成功結果各記一次
    counts = json.loads((env.out / vrb.REJECTED_COUNTS_FILE).read_text(encoding='utf-8'))['counts']
    assert [e['failed_count'] for e in counts['1101'].values()] == [1]   # invalid_request 只計一次


def test_yesterdays_unfinished_batch_is_canceled_before_submitting_today(env):
    env.fake.batches['msgbatch_old'] = SimpleNamespace(
        id='msgbatch_old', processing_status='in_progress', created_at=at(23, day=16),
        request_counts=SimpleNamespace(processing=2, succeeded=0, errored=0, canceled=0, expired=0))
    previous = env.root / 'data/daily_research/2026-12-16/verified' / vrb.PENDING_BATCH_FILE
    write_json(previous, {'date': '2026-12-16', 'status': 'submitted', 'batch_id': 'msgbatch_old', 'requests': {}})
    assert vrb._main(env.args) == 3
    assert env.fake.canceled == ['msgbatch_old']
    assert json.loads(previous.read_text(encoding='utf-8'))['status'] == 'closed_next_day'
    assert pending(env)['batch_id'] == 'msgbatch_1'


def _yesterday(env, payload):
    path = env.root / 'data/daily_research/2026-12-16/verified' / vrb.PENDING_BATCH_FILE
    write_json(path, {'date': '2026-12-16', **payload})
    return path


def _old_batch(env, status='in_progress'):
    env.fake.batches['msgbatch_old'] = SimpleNamespace(
        id='msgbatch_old', processing_status=status, created_at=at(23, day=16),
        request_counts=SimpleNamespace(processing=2, succeeded=0, errored=0, canceled=0, expired=0))


def test_yesterdays_batch_is_rechecked_every_round_until_it_is_closed(env, monkeypatch):
    _old_batch(env)
    previous = _yesterday(env, {'status': 'submitted', 'batch_id': 'msgbatch_old', 'requests': {}})
    real_cancel = claude_batch.cancel

    def flaky(sdk, batch_id, *, model=''):
        if batch_id == 'msgbatch_old':
            raise claude_batch.BatchError('unreachable: APITimeoutError')
        return real_cancel(sdk, batch_id, model=model)
    monkeypatch.setattr(claude_batch, 'cancel', flaky)
    assert vrb._main(env.args) == 3                  # 今天的批次照樣送出
    assert pending(env)['status'] == 'submitted'
    assert json.loads(previous.read_text(encoding='utf-8'))['status'] == 'submitted'
    monkeypatch.setattr(claude_batch, 'cancel', real_cancel)
    env.clock[0] = at(1, 10)
    assert vrb._main(env.args) == 3                  # 今天已是 submitted，前一天的仍會再處理
    assert env.fake.canceled == ['msgbatch_old']
    assert json.loads(previous.read_text(encoding='utf-8'))['status'] == 'closed_next_day'
    env.clock[0] = at(1, 20)
    vrb._main(env.args)
    assert env.fake.canceled == ['msgbatch_old']     # 變成終態後不再查


def test_yesterdays_uncertain_submission_is_looked_up_and_canceled_when_confirmed(env):
    _old_batch(env)
    previous = _yesterday(env, {'status': 'submitting', 'created_after': at(22, 59, day=16).isoformat(),
                                'requests': {'vr-a-001': {}, 'vr-a-002': {}}})
    assert vrb._main(env.args) == 3
    assert env.fake.canceled == ['msgbatch_old']
    closed = json.loads(previous.read_text(encoding='utf-8'))
    assert closed['status'] == 'closed_next_day' and closed['batch_id'] == 'msgbatch_old'


def test_yesterdays_unconfirmable_batch_is_closed_with_a_warning(env, capsys):
    previous = _yesterday(env, {'status': 'lookup_failed', 'api_errors': 2})
    assert vrb._main(env.args) == 3
    assert env.fake.canceled == []
    assert json.loads(previous.read_text(encoding='utf-8'))['status'] == 'closed_next_day'
    assert 'could not be confirmed' in capsys.readouterr().out
    listed = env.fake.listed
    env.clock[0] = at(1, 10)
    vrb._main(env.args)
    assert env.fake.listed == listed                 # 不再每輪重查前一天


def test_definite_errors_on_a_submitted_batch_give_up_after_three_rounds(env, monkeypatch, capsys):
    vrb._main(env.args)

    def gone(*a, **kw):
        raise claude_batch.BatchError('HTTP 404: batch not found', 404)
    monkeypatch.setattr(claude_batch, 'retrieve', gone)
    for minute in (10, 20):
        env.clock[0] = at(1, minute)
        assert vrb._main(env.args) == 3
        assert pending(env)['status'] == 'submitted' and env.sync == []
    env.clock[0] = at(1, 30)
    assert vrb._main(env.args) == 3
    state = pending(env)
    assert state['status'] == 'abandoned' and state['batch_id'] == 'msgbatch_1'
    assert env.sync == [['1101'], ['2330'], ['2454']]
    assert 'ERROR: Message batch msgbatch_1' in capsys.readouterr().out


def test_only_consecutive_definite_errors_count(env, monkeypatch):
    vrb._main(env.args)
    errors = iter([claude_batch.BatchError('HTTP 404: nope', 404), claude_batch.BatchError('HTTP 404: nope', 404),
                   claude_batch.BatchError('unreachable: APITimeoutError'),
                   claude_batch.BatchError('HTTP 404: nope', 404)])

    def flaky(*a, **kw):
        raise next(errors)
    monkeypatch.setattr(claude_batch, 'retrieve', flaky)
    for minute in (10, 20, 30, 40):
        env.clock[0] = at(1, minute)
        vrb._main(env.args)
    assert pending(env)['status'] == 'submitted' and pending(env)['definite_errors'] == 1 and env.sync == []
