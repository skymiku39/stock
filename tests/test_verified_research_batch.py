import hashlib
import json

import pytest

from bot.source_registry import SourceRegistry, resolve_source_document_path
from bot.verified_research_batch import (
    MODEL_VIEWS, backlog, collect, dedupe_sec_issuers, matching_rows, model_view, model_view_v1, model_view_v2,
    revalidate, validate_report,
)


def test_model_view_v2_keeps_only_evidence_and_row_and_leaves_stored_input_intact():
    item = {'ticker': 'TSM', 'analysis': {'version': 1, 'input_fingerprint': 'abc', 'status': 'limited'},
            'sources': [{'evidence_id': 'e1', 'row': {'val': 100, 'concept': 'Assets'},
                         'source_document_id': 'doc', 'sha256': 'f' * 64, 'url': 'https://x',
                         'retrieved_at': '2026-12-11T00:00:00+08:00', 'identity': 'CIK1'}]}
    view = model_view_v2([item])
    assert view[0]['sources'] == [{'evidence_id': 'e1', 'row': {'val': 100, 'concept': 'Assets'}}]
    assert view[0]['analysis'] == {'status': 'limited'} and view[0]['ticker'] == 'TSM'
    # The full source record is still there for validation and the audit trail.
    assert item['sources'][0]['sha256'] == 'f' * 64
    assert item['analysis']['input_fingerprint'] == 'abc'


def _sec(eid, **row):
    base = {'issuer': 'Taiwan Semiconductor', 'accn': '0001', 'CIK': 1046179,
            'taxonomy': 'us-gaap', 'concept': 'Assets', 'unit': 'USD', 'val': 100, 'end': '2026-09-30'}
    return {'evidence_id': eid, 'format': 'sec_fact', 'row': {**base, **row}}


def test_model_view_v2_drops_sec_identifiers_and_lists_one_issuer_once():
    item = {'ticker': 'TSM', 'sources': [_sec('e1'), _sec('e2', val=90, end='2025-09-30')]}
    view = model_view_v2([item])[0]
    assert view['issuer'] == 'Taiwan Semiconductor'
    assert view['sources'][0]['row'] == {'concept': 'Assets', 'unit': 'USD', 'val': 100, 'end': '2026-09-30'}
    # 兩個發行人時 issuer 留在每一列，不放到 item 上
    mixed = {'ticker': 'X', 'sources': [_sec('e1'), _sec('e2', issuer='Other')]}
    view = model_view_v2([mixed])[0]
    assert 'issuer' not in view and view['sources'][1]['row']['issuer'] == 'Other'
    assert 'accn' not in view['sources'][1]['row']
    # 非 SEC 列原封不動（包括任何名為 accn 的欄位）
    domestic = {'ticker': '2330', 'sources': [{'evidence_id': 'd', 'row': {'accn': 'keep', '營收': '1'}}]}
    assert model_view_v2([domestic])[0]['sources'][0]['row'] == {'accn': 'keep', '營收': '1'}


def test_model_view_v2_drops_monthly_revenue_comparisons_the_row_already_states():
    row = {'資料年月': '11510', '營業收入-當月營收': '110', '營業收入-上月營收': '100',
           '營業收入-上月比較增減(%)': '10.00', '營業收入-去年當月營收': '88'}   # 沒有年增百分比欄
    mom = {'metric': 'monthly_revenue', 'comparison': 'month_over_month', 'change_pct': 10.0,
           'evidence_ids': ['d1']}
    yoy = {'metric': 'monthly_revenue', 'comparison': 'year_over_year', 'change_pct': 25.0,
           'evidence_ids': ['d1']}
    sec = {'metric': 'Assets', 'comparison': 'year_over_year', 'change_pct': 11.111111111,
           'evidence_ids': ['e1', 'e2']}
    item = {'ticker': '2330', 'analysis': {'comparisons': [mom, yoy, sec], 'missing': []},
            'sources': [{'evidence_id': 'd1', 'row': row}]}
    comparisons = model_view_v2([item])[0]['analysis']['comparisons']
    # 月增已在 row 裡 → 拿掉；年增 row 沒有百分比 → 保留；其他比較保留、百分比取兩位
    assert comparisons == [yoy, {**sec, 'change_pct': 11.11}]
    assert item['analysis']['comparisons'][2]['change_pct'] == 11.111111111   # 存檔的完整版不動


def test_report_echoing_the_trimmed_analysis_is_not_rejected():
    from bot.research_analysis import analyze
    row = {'資料年月': '11510', '營業收入-當月營收': '110', '營業收入-上月營收': '100',
           '營業收入-上月比較增減(%)': '10.00'}
    item = {'ticker': '2330', 'sources': [{'evidence_id': 'd1', 'source_document_id': 'doc', 'row': row}]}
    item['analysis'] = analyze(item)
    shown = model_view_v2([item])[0]['analysis']
    assert shown != item['analysis']
    report = {'ticker': '2330', 'summary': 's', 'limitations': ['l'], 'analysis': shown,
              'observations': [{'evidence_id': 'd1', 'field': '資料年月', 'value': '11510'}]}
    validate_report(report, item)                       # 抄回看到的精簡版：通過
    validate_report({**report, 'analysis': item['analysis']}, item)   # 完整版：照舊通過
    with pytest.raises(ValueError):                     # 竄改過的：照舊拒收
        validate_report({**report, 'analysis': {**shown, 'status': 'ready'}}, item)


def test_audit_still_accepts_receipts_saved_with_the_previous_view():
    item = {'ticker': 'TSM', 'analysis': {'version': 1, 'input_fingerprint': 'abc'},
            'sources': [_sec('e1')]}
    assert MODEL_VIEWS[0] is model_view and {model_view_v1, model_view_v2} < set(MODEL_VIEWS)
    old = model_view_v1([item])[0]
    assert old['analysis'] == item['analysis'] and old['sources'][0]['row'] == item['sources'][0]['row']
    assert old != model_view([item])[0]


def test_same_sec_issuer_is_researched_once():
    inputs = {'TSM': [{'evidence_id': 'a'}], 'TSM US': [{'evidence_id': 'b'}],
              '6787 JP': [{'evidence_id': 'c'}], 'TTWO': [{'evidence_id': 'd'}]}
    exclusions = []
    dedupe_sec_issuers(['TSM', 'TSM US', '6787 JP', 'TTWO'], inputs, exclusions)
    assert inputs['TSM'] == [{'evidence_id': 'a'}] and inputs['TSM US'] == []
    assert inputs['6787 JP'] and inputs['TTWO']
    assert exclusions == [{'ticker': 'TSM US', 'duplicate_of': 'TSM',
                           'reason': 'same SEC issuer as TSM; researched once'}]


def test_backlog_is_exact_and_deduplicated():
    assert backlog({'focus_tickers': ['1', '2', '2', '3'],
                    'auto_research_batch': {'selected_tickers': ['1']}}) == ['2', '3']


def test_exact_company_identity_not_name_substring():
    raw = [{'公司代號': '2330', '備註': '2382'}, {'Code': '2382', 'PEratio': ''}]
    assert matching_rows(raw, '2382') == [raw[1]]
    assert matching_rows(raw, '238') == []


def test_collection_retains_comparable_periods_without_duplicate_revisions(tmp_path):
    with SourceRegistry(tmp_path) as registry:
        for day, period, revenue in [('01','11508','100'), ('02','11508','110'), ('03','11509','120')]:
            registry.register_document('monthly_revenue_twse',
                json.dumps([{'公司代號':'2330','資料年月':period,'營業收入-當月營收':revenue}]).encode(),
                kind='http_response', quality_status='ok', suffix='json',
                url='https://openapi.twse.com.tw/v1/opendata/t187ap05_L',
                retrieved_at=f'2026-10-{day}T00:00:00+08:00')
    inputs, excluded = collect(tmp_path, ['2330'])
    assert not excluded
    assert [(e['row']['資料年月'],e['row']['營業收入-當月營收']) for e in inputs['2330']] == [('11509','120'), ('11508','110')]
    assert inputs['2330'][1]['historical'] is True
    revalidate(tmp_path, [{'ticker':'2330','sources':inputs['2330']}])


def test_raw_replay_rejects_tampering(tmp_path):
    raw = [{'公司代號': '2382', '資料年月': '11509', '營收': '100'}]
    with SourceRegistry(tmp_path) as registry:
        source = registry.capture_document('monthly_revenue_上市', json.dumps(raw),
            source_url='https://openapi.twse.com.tw/v1/opendata/t187ap05_L', suffix='json')
        path = resolve_source_document_path(tmp_path, source)
    inputs, excluded = collect(tmp_path, ['2382', 'NVDA US'])
    assert not excluded and not inputs['NVDA US']
    item = {'ticker': '2382', 'sources': inputs['2382']}
    revalidate(tmp_path, [item])
    path.write_text('[]', encoding='utf-8')
    with pytest.raises(ValueError, match='changed'):
        revalidate(tmp_path, [item])


def test_output_cannot_substitute_other_company_or_numeric_value():
    item = {'ticker': '2382', 'sources': [{'evidence_id': 'a', 'row': {'營收': '100'}}]}
    report = {'ticker': '2382', 'summary': 'limited', 'limitations': ['historical'],
              'observations': [{'evidence_id': 'a', 'field': '營收', 'value': '100'}]}
    validate_report(report, item)
    report['observations'][0]['value'] = 100
    with pytest.raises(ValueError):
        validate_report(report, item)
    report['observations'][0].update(evidence_id='other', value='100')
    with pytest.raises(ValueError):
        validate_report(report, item)


def test_official_csv_replays_exact_strings_and_rejects_changed_value(tmp_path):
    raw = '\ufeff"出表日期","公司代號","現金股利"\n"1151026","1240","3.00000000"\n'
    with SourceRegistry(tmp_path) as registry:
        registry.capture_document('dividend_tpex', raw.encode('utf-8'),
            source_url='https://mopsfin.twse.com.tw/opendata/t187ap45_O.csv',
            suffix='csv', mime_type='text/csv')
    inputs, excluded = collect(tmp_path, ['1240', '124'])
    assert not excluded and not inputs['124']
    assert inputs['1240'][0]['row'] == {'出表日期': '1151026', '公司代號': '1240', '現金股利': '3.00000000'}
    item = {'ticker': '1240', 'sources': inputs['1240']}
    revalidate(tmp_path, [item])
    item['sources'][0]['row']['現金股利'] = '3'
    with pytest.raises(ValueError, match='changed'):
        revalidate(tmp_path, [item])


def test_bare_us_symbols_use_foreign_collector_and_keep_specific_gap(tmp_path, monkeypatch):
    from bot import verified_research_batch as batch, foreign_research_sources as foreign
    domestic_calls, foreign_calls = [], []
    def domestic(root, tickers):
        domestic_calls.append(tickers)
        return {t: [] for t in tickers}, []
    def external(root, tickers, **kwargs):
        foreign_calls.append(tickers)
        return {t: [] for t in tickers}, [{'ticker': t, 'reason': 'fixture identity missing'} for t in tickers]
    monkeypatch.setattr(batch, 'collect', domestic)
    monkeypatch.setattr(foreign, 'collect', external)
    out = tmp_path / 'out'
    assert batch.main(['--root', str(tmp_path), '--tickers', '2330', 'NVDA', 'NBIS UW',
                       '--output-dir', str(out)]) == 3
    assert domestic_calls == [['2330']] and foreign_calls == [['NVDA', 'NBIS UW']]
    result = json.loads((out / 'verification-summary.json').read_text())
    assert result['results']['NVDA']['reason'] == 'fixture identity missing'


@pytest.mark.parametrize("name, fresh, kept", [
    ("quarterly_financials_history_sii", {"quarterly_financials_twse_ci"}, True),
    ("monthly_revenue_history_otc", {"monthly_revenue_tpex"}, True),
    ("monthly_revenue_comparative", {"monthly_revenue_twse"}, True),
    ("quarterly_financials_history_sii", {"monthly_revenue_twse"}, False),   # 今天沒收到最新季報
    ("quarterly_financials_twse_ci", {"quarterly_financials_twse_ci"}, False),
    ("valuation_twse", {"valuation_twse"}, False),
])
def test_past_periods_are_kept_only_with_a_fresh_latest_period(name, fresh, kept):
    from bot.verified_research_batch import _past_periods_of

    assert _past_periods_of(name, fresh) is kept
