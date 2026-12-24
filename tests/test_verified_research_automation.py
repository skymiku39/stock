import json
from types import SimpleNamespace

import pytest

from bot.official_release_discovery import release_links, publication
from bot.source_registry import SourceRegistry, resolve_source_document_path
from bot.verified_research_audit import exclusive_run, verify_saved
from bot.verified_research_batch import main


def test_discovery_ranks_releases_and_rejects_other_hosts():
    html = '''<a href="/ir/items/tannshinn2025Q3.pdf">old</a>
    <a href="https://evil.example/tannshinn2099Q4.pdf">bad</a>
    <a href="/ir/items/tannshinn2026Q1.pdf">new</a>'''
    assert release_links(html, 'https://www.ibiden.com/ir/', '4062 JP') == [
        'https://www.ibiden.com/ir/items/tannshinn2026Q1.pdf',
        'https://www.ibiden.com/ir/items/tannshinn2025Q3.pdf']
    assert publication('July. 30. 2026 Q2 Results')[1].isoformat() == '2026-07-30'
    assert publication('Neubiberg, 5 August 2026')[1].isoformat() == '2026-08-05'
    # 三星電機 2026Q3 封面的月份是縮寫；同一段文字有完整月份時仍以完整月份為準。
    assert publication('Oct. 28. 2026 Q3 2026 Earnings Result SEMCO') == ('Oct. 28. 2026', publication('October 28, 2026')[1])
    assert publication('Sep 30 2026 results, published November 13, 2026')[1].isoformat() == '2026-11-13'
    # Recruit 網頁版把日期的兩位數拆開；要認得它，不能跳到後面的期末日。
    split = publication('Tokyo, November 1 1, 2026 - results for the six months ended September 30, 2026')
    assert split == ('November 1 1, 2026', publication('November 11, 2026')[1])
    assert publication('April 1, 2026 to September 30, 2026')[1].isoformat() == '2026-04-01'
    assert publication('July 3, 2026')[1].isoformat() == '2026-07-03'
    with pytest.raises(ValueError):
        publication('unknown date')


def test_concurrent_runs_are_rejected_and_lock_released(tmp_path):
    with exclusive_run(tmp_path):
        with pytest.raises(RuntimeError):
            with exclusive_run(tmp_path):
                pass
    with exclusive_run(tmp_path):
        pass


def test_unattended_retries_resumes_audits_and_quarantines_invalid_inputs(tmp_path, monkeypatch):
    from bot import config, llm_analyzer
    with SourceRegistry(tmp_path) as registry:
        source = registry.capture_document('monthly_revenue_上市', json.dumps([
            {'公司代號': '2330', '營收': '100', '資料年月': '11509'}]),
            source_url='https://openapi.twse.com.tw/v1/opendata/t187ap05_L', suffix='json')
        raw_path = resolve_source_document_path(tmp_path, source)
    monkeypatch.setattr(config, 'Settings', lambda **kw: SimpleNamespace(gemini_api_key='', gemini_model='test'))
    monkeypatch.setattr(llm_analyzer, 'GeminiClient', lambda **kw: SimpleNamespace(enabled=True))
    calls = []
    def generate(prompt, *, metadata, inputs_json, **kwargs):
        batch = json.loads(inputs_json); calls.append(batch)
        with SourceRegistry(tmp_path) as registry:
            run_id = 'test-' + str(len(calls))
            registry.db.conn.execute("INSERT INTO llm_runs(run_id,status,metadata_json) VALUES (?,'ok',?)",
                                     (run_id, json.dumps(metadata)))
            for eid in metadata['evidence_ids']:
                registry.db.conn.execute('INSERT INTO llm_run_evidence(run_id,evidence_id) VALUES (?,?)', (run_id,eid))
            registry.db.conn.commit()
        reports = [{'ticker': i['ticker'], 'summary': 'limited', 'limitations': ['historical'],
                    'observations': [{'evidence_id': i['sources'][0]['evidence_id'], 'field': '營收',
                                      'value': 'wrong' if len(calls)==1 else '100'}]} for i in batch]
        return json.dumps({'reports':reports}), {'test':True}
    monkeypatch.setattr(llm_analyzer, 'gemini_call', generate)
    out = tmp_path / 'output'
    args = ['--root',str(tmp_path),'--tickers','2330','--output-dir',str(out),'--execute']
    assert main(args) == 3
    assert len(calls)==2
    summary=json.loads((out/'verification-summary.json').read_text(encoding='utf-8'))
    assert not summary['complete'] and summary['reports_complete']
    assert summary['research_completed'] == 0 and summary['counts']=={'completed':1}
    assert main(args)==3 and len(calls)==2
    next_run = list(args)
    next_run[next_run.index('--output-dir') + 1] = str(tmp_path / 'another-run')
    assert main(next_run)==3 and len(calls)==2
    report=json.loads((out/'reports/2330.json').read_text(encoding='utf-8'))
    report['input_receipt']='missing'
    with pytest.raises(ValueError): verify_saved(tmp_path,report,report['input'])
    raw_path.write_text('[]',encoding='utf-8')
    assert main(args)==3 and len(calls)==2
    assert not (out/'reports/2330.json').exists()
    assert list((out/'attempts').glob('*/reports/2330.json'))
    assert not json.loads((out/'verification-summary.json').read_text(encoding='utf-8'))['complete']


def test_sec_failure_does_not_block_non_us_collection(tmp_path, monkeypatch):
    from bot import foreign_research_sources as foreign, official_release_discovery as discovery
    monkeypatch.delenv('SEC_USER_AGENT', raising=False)
    def missing(ticker, fetch, cutoff):
        raise ValueError('official index changed')
    monkeypatch.setattr(discovery, 'collect_official', missing)
    inputs, excluded = foreign.collect(tmp_path, ['AAPL US','4062 JP'])
    assert inputs == {'AAPL US':[], '4062 JP':[]}
    assert len(excluded)==2
    assert 'SEC_USER_AGENT' in next(e['reason'] for e in excluded if e['ticker']=='AAPL US')
    assert 'index changed' in next(e['reason'] for e in excluded if e['ticker']=='4062 JP')


def test_missing_selected_tickers_return_to_backlog():
    from bot.verified_research_batch import backlog
    assert backlog({'focus_tickers':['2330','2317'],'auto_research_batch':{
        'selected_tickers':['2330'],'no_result_tickers':['2330']}})==['2330','2317']


def test_help_does_not_need_lock_and_busy_run_returns_distinct_status(tmp_path):
    with exclusive_run(tmp_path):
        with pytest.raises(SystemExit) as exc:
            main(['--root',str(tmp_path),'--help'])
        assert exc.value.code == 0
        assert main(['--root',str(tmp_path),'--tickers','2330']) == 4


def test_discovery_rejects_future_release_before_model_input(monkeypatch):
    from bot import official_release_discovery as discovery, foreign_research_sources as foreign
    monkeypatch.setattr(discovery, 'PdfReader', lambda raw:SimpleNamespace(pages=[SimpleNamespace(extract_text=lambda:'August 4, 2050')]))
    monkeypatch.setattr(foreign, 'official_text', lambda *a,**kw:'August 4, 2050')
    def fetch(url, source):
        content=b'<a href="/ir/items/tannshinn2050Q1.pdf">new</a>' if source=='foreign_official_index' else b'%PDF test'
        return SimpleNamespace(document_id='fixture'),content
    with pytest.raises(ValueError,match='future'):
        discovery.collect_official('4062 JP',fetch,'2026-10-16')


def test_publication_date_is_the_standalone_cover_line_not_the_period_end(monkeypatch):
    # 愛德萬 FY2026 2Q 封面（E_FR_FY2026_2Q.pdf）：期末日排在發布日前面，原本把 9/30 當成發布日。
    from bot import official_release_discovery as discovery, foreign_research_sources as foreign
    lines = ['FY2026 Second Quarter (Semi-Annual) Consolidated Financial Results',
             '(Period ended September 30, 2026)', 'October 28, 2026', 'Company Name : Advantest Corporation',
             'Stock Code Number : 6857', 'Net sales 100 Basic earnings per share 1']
    monkeypatch.setattr(discovery, 'PdfReader',
                        lambda raw:SimpleNamespace(pages=[SimpleNamespace(extract_text=lambda:'\n'.join(lines))]))
    monkeypatch.setattr(foreign, 'official_text', lambda *a,**kw:' '.join(lines))
    monkeypatch.setitem(foreign.OFFICIAL_IDENTITIES, '6857 JP', ('www.advantest.com', '6857', 'Advantest Corporation'))
    def fetch(url, source):
        content = (b'<a href="/document/E_FR_FY2026_2Q.pdf">2Q</a>' if source == 'foreign_official_index'
                   else b'%PDF test')
        return SimpleNamespace(document_id=url, content_hash='hash', url=url), content
    try:
        entry = discovery.collect_official('6857 JP', fetch, '2026-12-23')
    except ValueError as exc:                       # 期別等後段欄位不是這個測試要驗的
        pytest.fail(f'unexpected: {exc}')
    assert entry['publication_date'] == '2026-10-28' and entry['row']['publication_excerpt'] == 'October 28, 2026'


# Cover-page excerpts from Infineon's own releases (infpr202608-125e, infpr2026-11.025e).
IFX_Q3_COVER = ('Q3 FY 2026: Revenue €4.172 billion, Segment Result €797 million, Segment Result Margin '
                '19.1 percent – Neubiberg, 5 August 2026 – Infineon Technologies AG today announced results '
                'for the third quarter of the 2026 fiscal year, ended 30 June 2026.')
IFX_Q4_COVER = ('– Q4 FY 2026: Revenue of €4.706 billion, Segment Result of €1.119 billion, Segment Result '
                'Margin of 23.8 percent – FY 2026: Revenue of €16.353 billion, up 12 percent year on year '
                'Neubiberg, 10 November 2026 – Infineon Technologies AG today announced its results for the '
                'fourth quarter and fiscal year 2026, both of which ended on 30 September 2026.')


def collect_ifx(monkeypatch, cover):
    from bot import official_release_discovery as discovery, foreign_research_sources as foreign
    monkeypatch.setattr(discovery, 'PdfReader', lambda raw:SimpleNamespace(pages=[SimpleNamespace(extract_text=lambda:cover)]))
    monkeypatch.setattr(foreign, 'official_text', lambda *a,**kw:cover + ' ticker symbol: IFX Infineon')
    table = json.dumps({'data':[{'rowData':[{'value':'Press Release <a href="/press/infpr202611-025e.pdf">pdf</a>'}]}]})
    def fetch(url, source):
        if source == 'foreign_official_issuer':
            content = b'%PDF test'
        elif 'dataApi' in url:
            content = table
        else:
            content = b'<div data-component="generictable" data-api="/dataApi/table.json"></div>'
        return SimpleNamespace(document_id=url, content_hash='hash', url=url), content
    return discovery.collect_official('IFX GY', fetch, '2026-12-17')


def test_ifx_quarter_and_fiscal_year_end_releases_are_both_recognized(monkeypatch):
    q3 = collect_ifx(monkeypatch, IFX_Q3_COVER)['row']
    assert q3['financial_excerpt'] == ('Q3 FY 2026: Revenue €4.172 billion, Segment Result €797 million, '
                                       'Segment Result Margin 19.1 percent')
    assert q3['period_excerpt'] == 'third quarter of the 2026 fiscal year, ended 30 June 2026'
    q4_entry = collect_ifx(monkeypatch, IFX_Q4_COVER)
    assert q4_entry['publication_date'] == '2026-11-10'
    q4 = q4_entry['row']
    assert q4['financial_excerpt'] == ('Q4 FY 2026: Revenue of €4.706 billion, Segment Result of €1.119 billion, '
                                       'Segment Result Margin of 23.8 percent')
    assert q4['period_excerpt'] == 'fourth quarter and fiscal year 2026, both of which ended on 30 September 2026'


def test_unrecognized_release_text_raises_a_clear_error(monkeypatch):
    with pytest.raises(ValueError, match='release text not recognized'):
        collect_ifx(monkeypatch, 'Neubiberg, 10 November 2026 – Annual Report 2026')


def test_forced_refresh_never_falls_back_to_previous_success(tmp_path, monkeypatch):
    import requests
    from bot import foreign_research_sources as foreign
    monkeypatch.setenv('SEC_USER_AGENT','Research test@example.com')
    monkeypatch.setattr(foreign.time,'sleep',lambda _:None)
    calls=[];fail=[False]
    directory={'fields':['cik','name','ticker','exchange'],'data':[[1,'Issuer','AAA','Nasdaq']]}
    submissions={'cik':1,'tickers':['AAA'],'exchanges':['Nasdaq'],'filings':{'recent':{'accessionNumber':['a']}}}
    facts={'cik':1,'entityName':'Issuer','facts':{'us-gaap':{'Assets':{'units':{'USD':[
        {'val':100,'end':'2026-01-01','filed':'2026-02-01','accn':'a'}]}}}}}
    class Session:
        def mount(self,*args):pass
        def get(self,url,**kwargs):
            calls.append(url)
            if fail[0]:raise requests.ConnectionError('offline')
            value=facts if '/companyfacts/' in url else submissions if '/submissions/' in url else directory
            return SimpleNamespace(content=json.dumps(value).encode(),status_code=200,url=url,
                                   json=lambda:value,raise_for_status=lambda:None)
    monkeypatch.setattr(foreign.requests,'Session',Session)
    data,excluded=foreign.collect(tmp_path,['AAA US'])
    assert data['AAA US'] and not excluded and len(calls)==3
    data,excluded=foreign.collect(tmp_path,['AAA US'])
    assert data['AAA US'] and len(calls)==3
    fail[0]=True
    data,excluded=foreign.collect(tmp_path,['AAA US'],refresh=True)
    assert not data['AAA US'] and excluded and len(calls)==4
    data,excluded=foreign.collect(tmp_path,['AAA US'],cache_dir=tmp_path/'another-day')
    assert not data['AAA US'] and excluded and len(calls)==5


def test_long_official_rows_do_not_overwrite_each_others_evidence(tmp_path, monkeypatch):
    import copy
    from bot import foreign_research_sources as foreign, official_release_discovery as discovery
    with SourceRegistry(tmp_path) as registry:
        source=registry.capture_document('foreign_official_issuer',b'fixture',
            source_url='https://www.ibiden.com/report',suffix='html')
    entry={'format':'official_excerpt','source_document_id':source.document_id,'identity_source_id':source.document_id,
           'url':source.url,'row':{'financial_excerpt':'a'*700+'one'}}
    monkeypatch.setattr(discovery,'collect_official',lambda *a:copy.deepcopy(entry))
    monkeypatch.setattr(foreign,'validate_entry',lambda *a:None)
    first,_=foreign.collect(tmp_path,['4062 JP'])
    entry['row']['financial_excerpt']='a'*700+'two'
    second,_=foreign.collect(tmp_path,['4062 JP'])
    old_id=first['4062 JP'][0]['evidence_id'];new_id=second['4062 JP'][0]['evidence_id']
    assert old_id!=new_id
    with SourceRegistry(tmp_path) as registry:
        assert 'one' in registry.db.get_evidence(old_id).excerpt
        assert 'two' in registry.db.get_evidence(new_id).excerpt


def test_selected_ticker_exception_is_retryable_without_including_other_symbols():
    from bot.verified_research_batch import backlog
    assert backlog({'focus_tickers':['2330','2317'],'auto_research_batch':{
        'selected_tickers':['2330','2317']},'errors':['auto_research_2330: unavailable']})==['2330']


def test_collection_crash_cannot_leave_previous_success_current(tmp_path, monkeypatch):
    from bot import verified_research_batch as batch
    out=tmp_path/'output';out.mkdir()
    (out/'verification-summary.json').write_text('{"complete":true}',encoding='utf-8')
    def crash(*args,**kwargs):raise RuntimeError('simulated collection crash')
    monkeypatch.setattr(batch,'collect',crash)
    with pytest.raises(RuntimeError,match='simulated collection crash'):
        main(['--root',str(tmp_path),'--tickers','2330','--output-dir',str(out)])
    status=json.loads((out/'verification-summary.json').read_text(encoding='utf-8'))
    assert status['complete'] is False and status['phase']=='collecting'
    archived=list((out/'attempts').glob('*-previous-verification.json'))
    assert len(archived)==1 and json.loads(archived[0].read_text())['complete']


def test_refused_or_truncated_batch_fails_alone_and_later_batches_still_run(tmp_path, monkeypatch):
    from bot import config, llm_analyzer, verified_research_batch
    with SourceRegistry(tmp_path) as registry:
        registry.capture_document('monthly_revenue_上市', json.dumps([
            {'公司代號': t, '營收': '100', '資料年月': '11509'} for t in ('1101', '2330', '2454')]),
            source_url='https://openapi.twse.com.tw/v1/opendata/t187ap05_L', suffix='json')
    monkeypatch.setattr(config, 'Settings', lambda **kw: SimpleNamespace(gemini_api_key='', gemini_model='test'))
    monkeypatch.setattr(llm_analyzer, 'GeminiClient', lambda **kw: SimpleNamespace(enabled=True))
    calls, progress = [], []

    def generate(prompt, *, metadata, inputs_json, **kwargs):
        batch = json.loads(inputs_json)
        ticker = batch[0]['ticker']
        calls.append(ticker)
        if ticker == '1101':
            return None, {'error': 'refusal: 模型拒絕回答（unspecified）', 'error_kind': 'content'}
        if ticker == '2330':
            return '{"reports": [{"ticker": "2330", "summ', {'truncated': True, 'stop_reason': 'max_tokens'}
        with SourceRegistry(tmp_path) as registry:
            registry.db.conn.execute("INSERT INTO llm_runs(run_id,status,metadata_json) VALUES ('ok-run','ok',?)",
                                     (json.dumps(metadata),))
            for eid in metadata['evidence_ids']:
                registry.db.conn.execute("INSERT INTO llm_run_evidence(run_id,evidence_id) VALUES ('ok-run',?)", (eid,))
            registry.db.conn.commit()
        reports = [{'ticker': i['ticker'], 'summary': 'limited', 'limitations': ['historical'],
                    'observations': [{'evidence_id': i['sources'][0]['evidence_id'], 'field': '營收',
                                      'value': '100'}]} for i in batch]
        return json.dumps({'reports': reports}), {}
    monkeypatch.setattr(llm_analyzer, 'gemini_call', generate)
    monkeypatch.setattr(verified_research_batch, 'on_batch',
                        lambda state: progress.append({t: r['status'] for t, r in state['results'].items()}))
    out = tmp_path / 'output'
    assert verified_research_batch._main(['--root', str(tmp_path), '--tickers', '1101', '2330', '2454',
                                          '--output-dir', str(out), '--batch-size', '1', '--execute']) == 2
    assert calls == ['1101', '2330', '2454']                 # 拒答不再把後面的批次全部標成被擋
    results = json.loads((out / 'status.json').read_text(encoding='utf-8'))['results']
    assert results['1101']['status'] == 'failed' and results['1101']['reason'].startswith('refusal')
    assert results['2330']['status'] == 'failed' and 'truncated' in results['2330']['reason']
    assert results['2454']['status'] == 'completed'
    assert not (out / 'reports/1101.json').exists() and not (out / 'reports/2330.json').exists()
    assert json.loads((out / 'reports/2454.json').read_text(encoding='utf-8'))['conclusions_verified'] is False
    assert [p['2454'] for p in progress] == ['pending', 'pending', 'completed']   # 每批結束回報一次


def _rejection_fixture(tmp_path, monkeypatch, bad):
    """三檔同一批；bad(標的, 第幾次呼叫) 為真時回錯的值（會被驗證拒收）。回傳 (每次送出的標的清單, 參數, 輸出目錄)。"""
    from bot import config, llm_analyzer
    with SourceRegistry(tmp_path) as registry:
        registry.capture_document('monthly_revenue_上市', json.dumps([
            {'公司代號': t, '營收': '100', '資料年月': '11509'} for t in ('1101', '2330', '2454')]),
            source_url='https://openapi.twse.com.tw/v1/opendata/t187ap05_L', suffix='json')
    monkeypatch.setattr(config, 'Settings', lambda **kw: SimpleNamespace(gemini_api_key='', gemini_model='test'))
    monkeypatch.setattr(llm_analyzer, 'GeminiClient', lambda **kw: SimpleNamespace(enabled=True))
    calls = []

    def generate(prompt, *, metadata, inputs_json, **kwargs):
        batch = json.loads(inputs_json)
        calls.append([i['ticker'] for i in batch])
        with SourceRegistry(tmp_path) as registry:
            run_id = 'cap-' + str(len(calls))
            registry.db.conn.execute("INSERT INTO llm_runs(run_id,status,metadata_json) VALUES (?,'ok',?)",
                                     (run_id, json.dumps(metadata)))
            for eid in metadata['evidence_ids']:
                registry.db.conn.execute('INSERT INTO llm_run_evidence(run_id,evidence_id) VALUES (?,?)', (run_id, eid))
            registry.db.conn.commit()
        reports = [{'ticker': i['ticker'], 'summary': 'limited', 'limitations': ['historical'],
                    'observations': [{'evidence_id': i['sources'][0]['evidence_id'], 'field': '營收',
                                      'value': 'wrong' if bad(i['ticker'], len(calls)) else '100'}]} for i in batch]
        return json.dumps({'reports': reports}), {}
    monkeypatch.setattr(llm_analyzer, 'gemini_call', generate)
    out = tmp_path / 'output'
    args = ['--root', str(tmp_path), '--tickers', '1101', '2330', '2454', '--output-dir', str(out), '--execute']
    return calls, args, out


def test_rejected_output_stops_for_the_day_after_the_limit_without_dragging_the_batch(tmp_path, monkeypatch, capsys):
    from bot import verified_research_batch as batch
    assert batch.REJECTED_OUTPUT_DAILY_LIMIT == 2
    calls, args, out = _rejection_fixture(tmp_path, monkeypatch, bad=lambda ticker, n: ticker == '2330')
    # 第一輪：整批送一次，立即重試只重送被拒收的那一檔；用完 2 次後回 3（不是 2，不再當成失敗重試）
    assert main(args) == 3
    assert calls == [['1101', '2330', '2454'], ['2330']]
    results = json.loads((out / 'status.json').read_text(encoding='utf-8'))['results']
    assert results['1101']['status'] == results['2454']['status'] == 'completed'
    assert results['2330']['status'] == 'rejected_output' and results['2330']['capped'] is True
    assert results['2330']['rejected_today'] == 2
    assert 'observation is not an exact source field' in results['2330']['reason']
    assert '當天已拒收 2 次，停到隔天' in results['2330']['reason']
    saved = json.loads((out / batch.REJECTED_COUNTS_FILE).read_text(encoding='utf-8'))
    assert saved['date'] == batch.now_tw().date().isoformat() and list(saved['counts']) == ['2330']
    assert [e['count'] for e in saved['counts']['2330'].values()] == [2]
    capsys.readouterr()
    # 之後的每一輪：剩下的只有已達上限的標的 → 不建立模型用戶端、不呼叫模型、結束碼 3、留一行日誌
    monkeypatch.setattr('bot.llm_analyzer.GeminiClient',
                        lambda **kw: pytest.fail('no model client when everything left is capped'))
    for _ in range(2):
        assert main(args) == 3
    assert len(calls) == 2
    assert 'Skip 2330: output rejected 2 times today' in capsys.readouterr().out
    summary = json.loads((out / 'verification-summary.json').read_text(encoding='utf-8'))
    assert not summary['complete'] and summary['counts'] == {'completed': 2, 'rejected_output': 1}
    assert summary['results']['2330']['capped'] is True


def test_rejected_output_count_restarts_on_new_input_and_on_the_next_day(tmp_path, monkeypatch):
    from bot import verified_research_batch as batch
    calls, args, out = _rejection_fixture(tmp_path, monkeypatch, bad=lambda ticker, n: ticker == '2330')
    assert main(args) == 3 and main(args) == 3
    assert sum('2330' in c for c in calls) == 2
    # 資料更新：2330 多了一期 → 輸入指紋改變 → 重新計數，再送 2 次後又停
    with SourceRegistry(tmp_path) as registry:
        registry.capture_document('monthly_revenue_上市', json.dumps([
            {'公司代號': '2330', '營收': '120', '資料年月': '11510'}]),
            source_url='https://openapi.twse.com.tw/v1/opendata/t187ap05_L', suffix='json')
    assert main(args) == 3 and main(args) == 3
    assert sum('2330' in c for c in calls) == 4
    path = out / batch.REJECTED_COUNTS_FILE
    saved = json.loads(path.read_text(encoding='utf-8'))
    assert sorted(e['count'] for e in saved['counts']['2330'].values()) == [2, 2]   # 兩個指紋各自計數
    # 隔天：計數檔是前一天的 → 重新計數
    saved['date'] = '2000-01-01'
    path.write_text(json.dumps(saved), encoding='utf-8')
    assert main(args) == 3 and main(args) == 3
    assert sum('2330' in c for c in calls) == 6
    saved = json.loads(path.read_text(encoding='utf-8'))
    assert saved['date'] == batch.now_tw().date().isoformat()
    assert [e['count'] for e in saved['counts']['2330'].values()] == [2]


def test_rejections_across_changing_inputs_stop_at_the_ticker_limit(tmp_path, monkeypatch, capsys):
    # 2026-12-21：0050 的輸入每輪都不同，「同一份輸入 2 次」的上限數不到，被拒收 42 次、多送 40 次模型。
    from bot import verified_research_batch as batch
    assert batch.TICKER_REJECTED_DAILY_LIMIT == 4
    calls, args, out = _rejection_fixture(tmp_path, monkeypatch, bad=lambda ticker, n: ticker == '2330')

    def new_data(period, revenue):
        with SourceRegistry(tmp_path) as registry:
            registry.capture_document('monthly_revenue_上市', json.dumps([
                {'公司代號': '2330', '營收': revenue, '資料年月': period}]),
                source_url='https://openapi.twse.com.tw/v1/opendata/t187ap05_L', suffix='json')
    assert main(args) == 3
    new_data('11510', '120')
    assert main(args) == 3
    assert sum('2330' in c for c in calls) == 4            # 兩份輸入各 2 次
    results = json.loads((out / 'status.json').read_text(encoding='utf-8'))['results']
    assert results['2330']['capped'] is True and results['2330']['rejected_today'] == 4
    assert '當天不同輸入合計已拒收 4 次，停到隔天' in results['2330']['reason']
    capsys.readouterr()
    new_data('11511', '130')                               # 第三份輸入：指紋是新的，但這一檔當天已用完
    main(args)                                             # 其他標的照常送，2330 不再送
    assert sum('2330' in c for c in calls) == 4
    assert 'Skip 2330: output rejected 4 times today across inputs' in capsys.readouterr().out
    results = json.loads((out / 'status.json').read_text(encoding='utf-8'))['results']
    assert results['2330']['status'] == 'rejected_output' and results['2330']['capped'] is True
    # 隔天重新計數
    path = out / batch.REJECTED_COUNTS_FILE
    saved = json.loads(path.read_text(encoding='utf-8'))
    saved['date'] = '2000-01-01'
    path.write_text(json.dumps(saved), encoding='utf-8')
    assert batch.rejected_total(batch.load_rejected_counts(out, batch.now_tw().date().isoformat()), '2330') == 0


def test_row_whose_2000th_character_is_a_space_still_verifies(tmp_path, monkeypatch):
    # 存檔的摘錄截到 2,000 字後會去掉結尾空白；驗證端沒去空白時，這種列永遠對不上。
    # 0050 的持股明細 2026-12-19、12-21 就是這樣，12-21 被拒收 42 次。
    calls, args, out = _rejection_fixture(tmp_path, monkeypatch, bad=lambda ticker, n: False)
    padded = {'zz_note': 'x' * 1984, '公司代號': '2330', '營收': '100', '資料年月': '11509'}
    encoded = json.dumps(padded, ensure_ascii=False, sort_keys=True)
    assert len(encoded) > 2000 and encoded[1999] == ' ' and encoded[1998] != ' '
    with SourceRegistry(tmp_path) as registry:
        registry.capture_document('monthly_revenue_上市', json.dumps([
            padded, {'公司代號': '1101', '營收': '100', '資料年月': '11509'},
            {'公司代號': '2454', '營收': '100', '資料年月': '11509'}]),
            source_url='https://openapi.twse.com.tw/v1/opendata/t187ap05_L', suffix='json')
    main(args)
    results = json.loads((out / 'status.json').read_text(encoding='utf-8'))['results']
    assert results['2330']['status'] == 'completed', results['2330']
    assert len(calls) == 1 and not (out / 'rejected-output-counts.json').exists()
    with SourceRegistry(tmp_path) as registry:
        lengths = [r[0] for r in registry.db.conn.execute(
            "SELECT length(excerpt) FROM evidence_items WHERE excerpt LIKE '%zz_note%'")]
    assert lengths == [1999]                                 # 存檔確實少一個字


def test_one_rejection_below_the_limit_keeps_the_existing_retry(tmp_path, monkeypatch):
    calls, args, out = _rejection_fixture(tmp_path, monkeypatch, bad=lambda ticker, n: ticker == '2454' and n == 1)
    assert main(args) == 3                                  # 第二次通過：報告齊全（研究條件不足所以是 3）
    assert calls == [['1101', '2330', '2454'], ['2454']]
    results = json.loads((out / 'status.json').read_text(encoding='utf-8'))['results']
    assert {r['status'] for r in results.values()} == {'completed'}


def test_damaged_rejection_counts_are_treated_as_zero_with_a_warning(tmp_path, monkeypatch, capsys):
    from bot import verified_research_batch as batch
    today = batch.now_tw().date().isoformat()
    path = tmp_path / batch.REJECTED_COUNTS_FILE
    for text in ('{not json', '[1, 2]', json.dumps({'date': today}),
                 json.dumps({'date': today, 'counts': {'2330': {'fp': {'count': 'many'}}}}),
                 json.dumps({'date': today, 'counts': {'2330': ['x']}})):
        path.write_text(text, encoding='utf-8')
        assert batch.load_rejected_counts(tmp_path, today) == {}
        assert 'rejected-output counts restart from 0' in capsys.readouterr().out
    path.write_text(json.dumps({'date': '2000-01-01', 'counts': 'old'}), encoding='utf-8')
    assert batch.load_rejected_counts(tmp_path, today) == {}       # 別天的檔案不是損毀，不警告
    assert capsys.readouterr().out == ''
    # 整個流程：已達上限後計數檔壞掉 → 當成 0，再送 2 次後重新停住，檔案也重寫成可讀的
    calls, args, out = _rejection_fixture(tmp_path, monkeypatch, bad=lambda ticker, n: ticker == '2330')
    assert main(args) == 3 and len(calls) == 2
    (out / batch.REJECTED_COUNTS_FILE).write_text('{broken', encoding='utf-8')
    assert main(args) == 3 and main(args) == 3
    assert calls[2:] == [['2330'], ['2330']]
    assert 'rejected-output counts restart from 0' in capsys.readouterr().out
    saved = json.loads((out / batch.REJECTED_COUNTS_FILE).read_text(encoding='utf-8'))
    assert [e['count'] for e in saved['counts']['2330'].values()] == [2]


def _failure_fixture(tmp_path, monkeypatch, outcome):
    """三檔同一批；outcome(第幾次呼叫, 該批標的) 回傳 (raw, info) 或丟例外。回傳 (每次送出的標的清單, 參數, 輸出目錄)。"""
    from bot import config, llm_analyzer
    with SourceRegistry(tmp_path) as registry:
        registry.capture_document('monthly_revenue_上市', json.dumps([
            {'公司代號': t, '營收': '100', '資料年月': '11509'} for t in ('1101', '2330', '2454')]),
            source_url='https://openapi.twse.com.tw/v1/opendata/t187ap05_L', suffix='json')
    monkeypatch.setattr(config, 'Settings', lambda **kw: SimpleNamespace(gemini_api_key='', gemini_model='test'))
    monkeypatch.setattr(llm_analyzer, 'GeminiClient', lambda **kw: SimpleNamespace(enabled=True))
    calls = []

    def generate(prompt, *, metadata, inputs_json, **kwargs):
        calls.append([i['ticker'] for i in json.loads(inputs_json)])
        return outcome(len(calls), calls[-1])
    monkeypatch.setattr(llm_analyzer, 'gemini_call', generate)
    out = tmp_path / 'output'
    args = ['--root', str(tmp_path), '--tickers', '1101', '2330', '2454', '--output-dir', str(out), '--execute']
    return calls, args, out


def test_failed_batches_stop_for_the_day_after_the_limit(tmp_path, monkeypatch, capsys):
    from bot import verified_research_batch as batch
    assert batch.FAILED_OUTPUT_DAILY_LIMIT == 3

    def outcome(n, tickers):
        if n == 1:
            return None, {'error': 'refusal: 模型拒絕回答（unspecified）', 'error_kind': 'content'}
        if n == 2:
            return '{"reports": [{"tic', {'truncated': True, 'stop_reason': 'max_tokens'}
        raise RuntimeError('connection reset')
    calls, args, out = _failure_fixture(tmp_path, monkeypatch, outcome)
    # 第一輪：整批失敗兩次（立即重試一次），每檔各計 2 次，還沒到上限 → 2（照原本的失敗重試）
    assert main(args) == 2
    assert calls == [['1101', '2330', '2454']] * 2
    results = json.loads((out / 'status.json').read_text(encoding='utf-8'))['results']
    assert {r['status'] for r in results.values()} == {'failed'} and not any(r.get('capped') for r in results.values())
    assert {r['failed_today'] for r in results.values()} == {2}
    # 第二輪：第三次失敗用完當天次數 → 每檔都標成已達上限，結束碼 3，而且不再立即重試
    assert main(args) == 3
    assert calls == [['1101', '2330', '2454']] * 3
    results = json.loads((out / 'status.json').read_text(encoding='utf-8'))['results']
    for result in results.values():
        assert result['status'] == 'failed' and result['capped'] is True and result['failed_today'] == 3
        assert 'connection reset' in result['reason'] and '當天已失敗 3 次，停到隔天' in result['reason']
    saved = json.loads((out / batch.REJECTED_COUNTS_FILE).read_text(encoding='utf-8'))
    assert sorted(saved['counts']) == ['1101', '2330', '2454']
    for entries in saved['counts'].values():
        assert [(e['count'], e['failed_count']) for e in entries.values()] == [(0, 3)]
    capsys.readouterr()
    # 之後的每一輪：剩下的都已達上限 → 不建立模型用戶端、不呼叫模型、結束碼 3
    monkeypatch.setattr('bot.llm_analyzer.GeminiClient',
                        lambda **kw: pytest.fail('no model client when everything left is capped'))
    for _ in range(2):
        assert main(args) == 3
    assert len(calls) == 3
    assert 'Skip 2330: model call failed 3 times today' in capsys.readouterr().out
    summary = json.loads((out / 'verification-summary.json').read_text(encoding='utf-8'))
    assert not summary['complete'] and summary['counts'] == {'failed': 3}
    assert all(r['capped'] is True for r in summary['results'].values())
    # 隔天：計數檔是前一天的 → 重新計數，再送模型
    saved['date'] = '2000-01-01'
    (out / batch.REJECTED_COUNTS_FILE).write_text(json.dumps(saved), encoding='utf-8')
    monkeypatch.setattr('bot.llm_analyzer.GeminiClient', lambda **kw: SimpleNamespace(enabled=True))
    assert main(args) == 2 and len(calls) == 5


def test_local_database_lock_before_the_model_call_is_not_a_counted_failure(tmp_path, monkeypatch, capsys):
    # 2026-12-23 01:17：別的工作握著寫入鎖，兩批在送模型前就 database is locked。
    # 這不花模型費用，也不是輸入的問題；計入上限的話一天鎖三次就整天不研究。
    import sqlite3
    from bot import verified_research_batch as batch
    calls, args, out = _rejection_fixture(tmp_path, monkeypatch, bad=lambda ticker, n: False)
    real = batch.revalidate
    monkeypatch.setattr(batch, 'revalidate',
                        lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError('database is locked')))
    for _ in range(batch.FAILED_OUTPUT_DAILY_LIMIT):
        assert main(args) == 2                               # 可重試的失敗
    assert calls == []
    results = json.loads((out / 'status.json').read_text(encoding='utf-8'))['results']
    assert all(r['status'] == 'failed' and r['local_busy'] and not r.get('capped') for r in results.values())
    assert not (out / batch.REJECTED_COUNTS_FILE).exists()   # 沒有記任何次數
    assert 'local database busy before the model call' in capsys.readouterr().out
    monkeypatch.setattr(batch, 'revalidate', real)           # 鎖放開後照常研究
    main(args)
    assert calls == [['1101', '2330', '2454']]
    results = json.loads((out / 'status.json').read_text(encoding='utf-8'))['results']
    assert {r['status'] for r in results.values()} == {'completed'}


def test_lock_after_the_model_call_still_counts(tmp_path, monkeypatch):
    # 已經送出模型之後才出錯：錢花了，照舊計入上限。
    import sqlite3
    from bot import llm_analyzer, verified_research_batch as batch
    calls, args, out = _rejection_fixture(tmp_path, monkeypatch, bad=lambda ticker, n: False)

    def generate(prompt, **kwargs):
        calls.append('called')
        raise sqlite3.OperationalError('database is locked')
    monkeypatch.setattr(llm_analyzer, 'gemini_call', generate)
    assert main(args + ['--max-attempts', '1']) == 2
    saved = json.loads((out / batch.REJECTED_COUNTS_FILE).read_text(encoding='utf-8'))
    assert [e['failed_count'] for v in saved['counts'].values() for e in v.values()] == [1, 1, 1]


def test_blocked_model_does_not_count_towards_the_failure_limit(tmp_path, monkeypatch):
    from bot import verified_research_batch as batch
    for kind, error in (('quota', 'rate limit: slow down'), ('billing', 'billing: HTTP 400: credit balance'),
                        ('provider', 'HTTP 529: Overloaded'), ('authentication', 'authentication: bad key')):
        calls, args, out = _failure_fixture(
            tmp_path / kind, monkeypatch,
            lambda n, tickers, kind=kind, error=error: (None, {'error': error, 'error_kind': kind,
                                                               'next_retry_at': 4102444800}))
        for _ in range(4):                                  # 超過上限的輪數：每一輪都照常送、照常被擋
            assert main(args) == 3
        assert len(calls) == 4
        results = json.loads((out / 'status.json').read_text(encoding='utf-8'))['results']
        assert {r['status'] for r in results.values()} == {'blocked'}
        assert not any(r.get('capped') for r in results.values())
        assert not (out / batch.REJECTED_COUNTS_FILE).exists()


def test_failure_and_rejection_counts_share_one_file_and_old_files_still_load(tmp_path, capsys):
    from bot import verified_research_batch as batch
    today = batch.now_tw().date().isoformat()
    # 12-10 的舊格式（沒有 failed_count）照樣讀得進來，拒收次數不變、失敗次數當成 0
    old = {'date': today, 'limit': 2, 'counts': {'2330': {'fp': {'count': 2, 'last_reason': 'bad'}}}}
    (tmp_path / batch.REJECTED_COUNTS_FILE).write_text(json.dumps(old), encoding='utf-8')
    counts = batch.load_rejected_counts(tmp_path, today)
    assert counts == old['counts']
    assert batch.record_failure(tmp_path, today, counts, '2330', 'fp', 'boom') == 1
    assert batch.record_failure(tmp_path, today, counts, '1101', 'fp2', 'boom') == 1
    saved = json.loads((tmp_path / batch.REJECTED_COUNTS_FILE).read_text(encoding='utf-8'))
    assert saved['counts']['2330']['fp']['count'] == 2 and saved['counts']['2330']['fp']['failed_count'] == 1
    assert saved['counts']['1101']['fp2']['count'] == 0 and saved['counts']['1101']['fp2']['last_failed_reason'] == 'boom'
    assert batch.load_rejected_counts(tmp_path, today) == saved['counts']
    assert batch.record_rejection(tmp_path, today, counts, '1101', 'fp2', 'bad') == 1   # 兩種次數互不影響
    assert counts['1101']['fp2']['failed_count'] == 1
    assert batch.capped_failure({'count': 0, 'failed_count': 3, 'last_failed_reason': 'boom'}) == {
        'status': 'failed', 'capped': True, 'failed_today': 3, 'reason': 'boom；當天已失敗 3 次，停到隔天'}
    # 失敗次數壞掉 → 整個檔當成 0 並警告
    saved['counts']['2330']['fp']['failed_count'] = 'many'
    (tmp_path / batch.REJECTED_COUNTS_FILE).write_text(json.dumps(saved), encoding='utf-8')
    capsys.readouterr()
    assert batch.load_rejected_counts(tmp_path, today) == {}
    assert 'rejected-output counts restart from 0' in capsys.readouterr().out


def _reuse_fixture(tmp_path, monkeypatch, days=90):
    """一檔 2362：月營收＋每日估值。回傳 (calls, 參數產生器, capture)。

    這份資料湊不齊研究條件，所以 main 回 3（報告完成、研究條件未齊備），和既有測試相同。
    """
    from bot import config, llm_analyzer
    monkeypatch.setattr(config, 'Settings', lambda **kw: SimpleNamespace(
        gemini_api_key='', gemini_model='test', research_reuse_unchanged_days=days))
    monkeypatch.setattr(llm_analyzer, 'GeminiClient', lambda **kw: SimpleNamespace(enabled=True))
    calls = []

    def capture(report_date, revenue='100', pe='8.41', dividend='2.0'):
        # 取得時間都是今天（每日研究帶 --require-collected-today），用出表日期排先後：
        # 同一秒內連續存檔時，「最新一份」的順序才不會靠運氣。
        from bot.verified_research_batch import now_tw
        stamp = f'{now_tw().date().isoformat()}T00:{report_date[-2:]}:00+08:00'
        with SourceRegistry(tmp_path) as registry:
            registry.capture_document('monthly_revenue_上市', json.dumps([
                {'出表日期': report_date, '公司代號': '2362', '營收': revenue, '資料年月': '11511'}]),
                source_url='https://openapi.twse.com.tw/v1/opendata/t187ap05_L', suffix='json', retrieved_at=stamp)
            registry.capture_document('dividend_twse', json.dumps([
                {'出表日期': report_date, '公司代號': '2362', '股利年度': '114', '現金股利': dividend}]),
                source_url='https://openapi.twse.com.tw/v1/opendata/t187ap45_L', suffix='json', retrieved_at=stamp)
            registry.capture_document('valuation_上市', json.dumps([
                {'Date': report_date, 'Code': '2362', 'PEratio': pe, 'PBratio': '0.47'}]),
                source_url='https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL', suffix='json',
                retrieved_at=stamp)

    def generate(prompt, *, metadata, inputs_json, **kwargs):
        batch = json.loads(inputs_json)
        calls.append([i['ticker'] for i in batch])
        with SourceRegistry(tmp_path) as registry:
            run_id = 'reuse-' + str(len(calls))
            registry.db.conn.execute("INSERT INTO llm_runs(run_id,status,metadata_json) VALUES (?,'ok',?)",
                                     (run_id, json.dumps(metadata)))
            for eid in metadata['evidence_ids']:
                registry.db.conn.execute('INSERT INTO llm_run_evidence(run_id,evidence_id) VALUES (?,?)', (run_id, eid))
            registry.db.conn.commit()
        reports = []
        for i in batch:
            source = next(s for s in i['sources'] if '營收' in s['row'])
            reports.append({'ticker': i['ticker'], 'summary': 'limited', 'limitations': ['historical'],
                            'observations': [{'evidence_id': source['evidence_id'], 'field': '營收',
                                              'value': source['row']['營收']}]})
        return json.dumps({'reports': reports}), {}
    monkeypatch.setattr(llm_analyzer, 'gemini_call', generate)

    def args(name):
        # 每日研究實際傳的參數組合
        return ['--root', str(tmp_path), '--tickers', '2362', '--output-dir', str(tmp_path / name),
                '--require-collected-today', '--execute', '--reuse-unchanged']
    return calls, args, capture


def _age_cache(tmp_path, days):
    """把整個快取往前移 days 天（目錄名與報告的 generated_at 都移）；回傳原本「今天」那個目錄的新位置。"""
    import datetime as dt
    root = tmp_path / 'data/verified_research_cache'
    moved = None
    for folder in sorted(d for d in root.iterdir() if d.is_dir()):       # 舊的先移，才不會撞名
        moved = root / (dt.date.fromisoformat(folder.name) - dt.timedelta(days=days)).isoformat()
        folder.rename(moved)
        for path in moved.glob('*.json'):
            report = json.loads(path.read_text(encoding='utf-8'))
            stamp = dt.datetime.fromisoformat(report['generated_at']) - dt.timedelta(days=days)
            report['generated_at'] = stamp.isoformat()
            if 'carried_forward' in report:
                report['carried_forward']['from_generated_at'] = report['generated_at']
            path.write_text(json.dumps(report, ensure_ascii=False), encoding='utf-8')
    return moved


def test_unchanged_financial_data_reuses_the_previous_report_without_a_model_call(tmp_path, monkeypatch):
    # 2026-12-23：448 檔全部重送（約 US$25），其中只有十檔上下真的有新的財務資料。
    calls, args, capture = _reuse_fixture(tmp_path, monkeypatch)
    capture('1151221')
    assert main(args('day1')) == 3 and len(calls) == 1
    first = json.loads((tmp_path / 'day1/reports/2362.json').read_text(encoding='utf-8'))
    _age_cache(tmp_path, 1)
    capture('1151222', pe='8.60')                       # 隔天：只有出表日期與估值變了
    assert main(args('day2')) == 3 and len(calls) == 1  # 沒有再送模型
    status = json.loads((tmp_path / 'day2/status.json').read_text(encoding='utf-8'))['results']['2362']
    assert status['status'] == 'completed' and status['carried_forward'] is True
    report = json.loads((tmp_path / 'day2/reports/2362.json').read_text(encoding='utf-8'))
    carried = report.pop('carried_forward')
    first['generated_at'] = report['generated_at']      # _age_cache 把它往前移了一天
    assert report == first                              # 內容、輸入、收據都是原本那一份
    assert carried['current_valuation'][0]['row']['PEratio'] == '8.60'
    assert carried['from_generated_at'] == report['generated_at']
    summary = json.loads((tmp_path / 'day2/verification-summary.json').read_text(encoding='utf-8'))
    assert summary['counts'] == {'completed': 1} and summary['reports_complete']
    assert main(args('day2')) == 3 and len(calls) == 1  # 同一天再跑一輪也不送
    # 沿用過的報告隔天還能再沿用（年齡從模型產生那天起算）
    _age_cache(tmp_path, 1)
    capture('1151223', pe='8.70')
    assert main(args('day3')) == 3 and len(calls) == 1
    # 月營收變了：重送
    _age_cache(tmp_path, 1)
    capture('1151224', revenue='120')
    assert main(args('day4')) == 3 and len(calls) == 2
    report = json.loads((tmp_path / 'day4/reports/2362.json').read_text(encoding='utf-8'))
    assert 'carried_forward' not in report and report['observations'][0]['value'] == '120'


def test_reuse_stops_at_the_age_limit_and_when_switched_off(tmp_path, monkeypatch):
    calls, args, capture = _reuse_fixture(tmp_path, monkeypatch, days=2)
    capture('1151221')
    assert main(args('day1')) == 3 and len(calls) == 1
    _age_cache(tmp_path, 3)                             # 報告已經 3 天，上限 2 天
    capture('1151224')
    assert main(args('day4')) == 3 and len(calls) == 2
    from bot import config
    monkeypatch.setattr(config, 'Settings', lambda **kw: SimpleNamespace(
        gemini_api_key='', gemini_model='test', research_reuse_unchanged_days=0))
    _age_cache(tmp_path, 1)
    capture('1151225')
    assert main(args('day5')) == 3 and len(calls) == 3  # 停用：照舊每天重送


def test_previous_report_that_no_longer_passes_the_audit_is_not_reused(tmp_path, monkeypatch):
    calls, args, capture = _reuse_fixture(tmp_path, monkeypatch)
    capture('1151221')
    assert main(args('day1')) == 3 and len(calls) == 1
    old = _age_cache(tmp_path, 1)
    report = json.loads((old / '2362.json').read_text(encoding='utf-8'))
    report['input_receipt'] = 'missing'                 # 對不回當時送出的內容
    (old / '2362.json').write_text(json.dumps(report, ensure_ascii=False), encoding='utf-8')
    capture('1151222')
    assert main(args('day2')) == 3 and len(calls) == 2


def test_reuse_is_only_for_the_daily_run_and_restarts_on_a_dividend_change(tmp_path, monkeypatch):
    calls, args, capture = _reuse_fixture(tmp_path, monkeypatch)
    capture('1151221')
    assert main(args('day1')) == 3 and len(calls) == 1
    _age_cache(tmp_path, 1)
    capture('1151222', pe='8.60')
    dry = [a for a in args('dry') if a != '--execute']                  # 沒有 --execute：不沿用、不寫報告
    main(dry)
    assert len(calls) == 1 and not (tmp_path / 'dry/reports/2362.json').exists()
    manual = [a for a in args('manual') if a != '--reuse-unchanged']    # auto_research、手動 CLI：要一份新的
    assert main(manual) == 3 and len(calls) == 2
    assert 'carried_forward' not in json.loads((tmp_path / 'manual/reports/2362.json').read_text(encoding='utf-8'))
    _age_cache(tmp_path, 1)
    capture('1151223', dividend='2.5')                                  # 股利變了：重送
    assert main(args('day3')) == 3 and len(calls) == 3


def test_reuse_finds_an_older_report_when_the_input_returns_to_an_earlier_state(tmp_path, monkeypatch):
    # 每月營收更正重抓那天輸入會暫時不同，隔天又回到原樣：只看最近一份的話隔天會白送第二次。
    calls, args, capture = _reuse_fixture(tmp_path, monkeypatch)
    capture('1151221')
    assert main(args('day1')) == 3 and len(calls) == 1
    first = json.loads((tmp_path / 'day1/reports/2362.json').read_text(encoding='utf-8'))
    _age_cache(tmp_path, 1)
    capture('1151222', revenue='999')                   # 當天暫時不同
    assert main(args('day2')) == 3 and len(calls) == 2
    _age_cache(tmp_path, 1)
    capture('1151223')                                  # 回到第一天的內容
    assert main(args('day3')) == 3 and len(calls) == 2  # 沿用第一天那份，不送
    report = json.loads((tmp_path / 'day3/reports/2362.json').read_text(encoding='utf-8'))
    assert report['observations'] == first['observations'] and report['input_receipt'] == first['input_receipt']
    assert report['carried_forward']['from_generated_at'][:10] < report['carried_forward']['checked_at'][:10]


def test_database_error_during_the_unchanged_check_skips_the_model_call(tmp_path, monkeypatch, capsys):
    # 資料庫被鎖不代表資料變了：不送模型（不為沒變的資料付費）、不中斷整輪，下一輪再檢查。
    import sqlite3
    from bot import verified_research_audit as audit, verified_research_batch as batch
    calls, args, capture = _reuse_fixture(tmp_path, monkeypatch)
    capture('1151221')
    assert main(args('day1')) == 3 and len(calls) == 1
    _age_cache(tmp_path, 1)
    capture('1151222', pe='8.60')
    real = audit.verify_saved
    locked = {'on': True}

    def verify(root, report, item):
        if locked['on'] and report['input'] is item:    # 只有沿用檢查是拿報告自己的 input 來驗
            raise sqlite3.OperationalError('database is locked')
        return real(root, report, item)
    monkeypatch.setattr(audit, 'verify_saved', verify)
    assert main(args('day2')) == 3 and len(calls) == 1
    result = json.loads((tmp_path / 'day2/status.json').read_text(encoding='utf-8'))['results']['2362']
    assert result['status'] == 'failed' and result['local_busy'] is True
    assert 'no model call this round' in capsys.readouterr().out
    assert batch.load_rejected_counts(tmp_path / 'day2', batch.now_tw().date().isoformat()) == {}   # 不計入每日失敗上限
    locked['on'] = False
    assert main(args('day2')) == 3 and len(calls) == 1  # 下一輪：資料庫正常，沿用
    result = json.loads((tmp_path / 'day2/status.json').read_text(encoding='utf-8'))['results']['2362']
    assert result['status'] == 'completed' and result['carried_forward'] is True


# ---- 研究專用模型與自動升級（RESEARCH_CLAUDE_MODEL）----

class _TierSettings(SimpleNamespace):
    def model_copy(self, update):
        return _TierSettings(**{**self.__dict__, **update})


def _tier_fixture(tmp_path, monkeypatch, bad, research_model='cheap'):
    """_rejection_fixture 加上分級設定；回傳 (每次呼叫的 (模型, 標的清單), 參數, 輸出目錄)。"""
    from bot import config, llm_analyzer
    calls, args, out = _rejection_fixture(tmp_path, monkeypatch, bad)
    monkeypatch.setattr(config, 'Settings', lambda **kw: _TierSettings(
        gemini_api_key='', gemini_model='test', claude_api_model='strong', research_claude_model=research_model))
    monkeypatch.setattr(llm_analyzer, 'GeminiClient', lambda **kw: SimpleNamespace(
        enabled=True, _mode='claude', model=kw['settings'].claude_api_model))
    inner, models = llm_analyzer.gemini_call, []

    def generate(prompt, *, client, **kwargs):
        models.append(client.model)
        return inner(prompt, **kwargs)
    monkeypatch.setattr(llm_analyzer, 'gemini_call', generate)
    return (lambda: list(zip(models, calls))), args, out


def test_first_attempt_uses_the_research_model_and_a_rejected_ticker_is_retried_on_the_main_model(
        tmp_path, monkeypatch, capsys):
    # 便宜模型把 2330 寫錯（第 1 次呼叫）；重送改用原本的模型就通過，其他兩檔不重送
    seen, args, out = _tier_fixture(tmp_path, monkeypatch, bad=lambda ticker, n: ticker == '2330' and n == 1)
    assert main(args) == 3      # 測試資料研究條件不齊備 → 3；報告都完成
    assert seen() == [('cheap', ['1101', '2330', '2454']), ('strong', ['2330'])]
    results = json.loads((out / 'status.json').read_text(encoding='utf-8'))['results']
    assert {r['status'] for r in results.values()} == {'completed'}
    assert 'Escalating 1 tickers whose model output was rejected or unusable to strong: 2330' in capsys.readouterr().out


def test_blank_or_identical_research_model_keeps_everything_on_the_main_model(tmp_path, monkeypatch):
    for index, research_model in enumerate(('', 'strong')):
        root = tmp_path / str(index)
        root.mkdir()
        seen, args, _ = _tier_fixture(root, monkeypatch, bad=lambda ticker, n: ticker == '2330' and n == 1,
                                      research_model=research_model)
        main(args)
        assert seen() == [('strong', ['1101', '2330', '2454']), ('strong', ['2330'])]


def test_a_failed_batch_is_retried_on_the_main_model(tmp_path, monkeypatch):
    from bot import llm_analyzer
    seen, args, out = _tier_fixture(tmp_path, monkeypatch, bad=lambda ticker, n: False)
    inner = llm_analyzer.gemini_call

    def generate(prompt, *, client, **kwargs):
        if client.model == 'cheap':
            return None, {'error': 'refusal: 模型拒絕回答（unspecified）', 'error_kind': 'content'}
        return inner(prompt, client=client, **kwargs)
    monkeypatch.setattr(llm_analyzer, 'gemini_call', generate)
    main(args)
    assert seen() == [('strong', ['1101', '2330', '2454'])]     # 便宜模型那次沒有進到內層替身
    results = json.loads((out / 'status.json').read_text(encoding='utf-8'))['results']
    assert {r['status'] for r in results.values()} == {'completed'}


def test_a_truncated_batch_is_retried_on_the_main_model(tmp_path, monkeypatch):
    from bot import llm_analyzer
    seen, args, out = _tier_fixture(tmp_path, monkeypatch, bad=lambda ticker, n: False)
    inner = llm_analyzer.gemini_call

    def generate(prompt, *, client, **kwargs):
        if client.model == 'cheap':
            return '{"reports": [', {'truncated': True}
        return inner(prompt, client=client, **kwargs)
    monkeypatch.setattr(llm_analyzer, 'gemini_call', generate)
    main(args)
    assert seen() == [('strong', ['1101', '2330', '2454'])]


def test_a_local_failure_does_not_escalate_the_batch(tmp_path, monkeypatch, capsys):
    # 模型回覆之後本機出錯（不是模型的輸出不合格）：照樣計失敗、立即重試，但重試留在研究專用模型
    from bot import llm_analyzer, verified_research_batch as batch
    seen, args, out = _tier_fixture(tmp_path, monkeypatch, bad=lambda ticker, n: False)
    inner, state = llm_analyzer.gemini_call, {'n': 0}

    def generate(prompt, *, client, **kwargs):
        state['n'] += 1
        if state['n'] == 1:
            raise RuntimeError('disk hiccup after the call')
        return inner(prompt, client=client, **kwargs)
    monkeypatch.setattr(llm_analyzer, 'gemini_call', generate)
    main(args)
    assert seen() == [('cheap', ['1101', '2330', '2454'])]
    assert 'Escalating' not in capsys.readouterr().out
    counts = batch.load_rejected_counts(out, batch.now_tw().date().isoformat())
    assert all(e['failed_count'] == 1 and 'model_fault' not in e for t in counts.values() for e in t.values())
    results = json.loads((out / 'status.json').read_text(encoding='utf-8'))['results']
    assert {r['status'] for r in results.values()} == {'completed'}


def test_a_source_audit_rejection_does_not_escalate(tmp_path, monkeypatch, capsys):
    # validate_report 通過、之後的來源稽核（verify_saved）對不上：換模型也不會好，重送留在研究專用模型
    from bot import verified_research_audit as audit
    seen, args, out = _tier_fixture(tmp_path, monkeypatch, bad=lambda ticker, n: False)
    real, state = audit.verify_saved, {'n': 0}

    def verify(root, report, item):
        if report['ticker'] == '2330':
            state['n'] += 1
            if state['n'] == 1:
                raise ValueError('evidence links missing')
        return real(root, report, item)
    monkeypatch.setattr(audit, 'verify_saved', verify)
    monkeypatch.setattr('bot.verified_research_batch.verify_saved', verify, raising=False)
    main(args)
    assert seen() == [('cheap', ['1101', '2330', '2454']), ('cheap', ['2330'])]
    assert 'Escalating' not in capsys.readouterr().out


def test_research_effort_applies_only_to_the_research_model(monkeypatch, capsys):
    from bot import llm_analyzer, verified_research_batch as batch
    built = []
    monkeypatch.setattr(llm_analyzer, 'GeminiClient', lambda **kw: built.append(kw['settings']) or SimpleNamespace(
        enabled=True, _mode='claude', model=kw['settings'].claude_api_model))
    main_client = SimpleNamespace(_mode='claude', model='strong')

    def settings(effort):
        return _TierSettings(gemini_api_key='', gemini_model='test', claude_api_model='strong',
                             claude_api_effort='high', research_claude_model='cheap', research_claude_effort=effort)
    assert batch.research_client(settings('Medium'), main_client, '.').model == 'cheap'
    assert built[-1].claude_api_effort == 'medium'
    batch.research_client(settings(''), main_client, '.')
    assert built[-1].claude_api_effort == 'high'
    batch.research_client(settings('turbo'), main_client, '.')     # 不認得的值：警告並沿用主設定
    assert built[-1].claude_api_effort == 'high'
    assert 'RESEARCH_CLAUDE_EFFORT' in capsys.readouterr().out
