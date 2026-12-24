import copy

import pytest

from bot.research_analysis import analyze, input_fingerprint, validate_analysis


def fact(value, start, end, *, unit='USD', concept='Revenues', evidence='fact'):
    return {'format': 'sec_fact', 'evidence_id': evidence, 'source_document_id': 'source',
            'row': {'taxonomy': 'us-gaap', 'concept': concept, 'unit': unit,
                    'start': start, 'end': end, 'filed': '2026-08-01', 'val': value}}


def test_growth_requires_matching_units_and_period_length():
    item = {'ticker': 'AAA', 'sources': [
        fact(150, '2026-04-01', '2026-06-30', evidence='new'),
        fact(100, '2025-04-01', '2025-06-30', evidence='prior'),
        fact(500, '2025-01-01', '2025-06-30', evidence='ytd'),
        fact(600, '2025-04-01', '2025-06-30', unit='TWD', evidence='fx'),
    ]}
    analysis = analyze(item)
    assert len(analysis['comparisons']) == 1
    comparison = analysis['comparisons'][0]
    assert comparison['change_pct'] == 50
    assert comparison['comparison'] == 'year_over_year'
    assert comparison['evidence_ids'] == ['new', 'prior']
    assert not analysis['research_ready']
    assert 'valuation' in analysis['missing']


def test_zero_base_remains_undefined_and_changed_calculation_is_rejected():
    item = {'sources': [fact(10, '2026-04-01', '2026-06-30'),
                        fact(0, '2025-04-01', '2025-06-30')]}
    analysis = analyze(item)
    assert analysis['comparisons'][0]['change_pct'] is None
    broken = copy.deepcopy(analysis)
    broken['comparisons'][0]['change_pct'] = 0
    with pytest.raises(ValueError, match='calculations'):
        validate_analysis({'analysis': broken}, item)


def test_single_excerpt_and_one_fund_price_are_not_complete_research():
    excerpt = {'sources': [{'format': 'official_excerpt', 'source_document_id': 's',
                           'row': {'financial_excerpt': 'Profit 100'}}]}
    assert analyze(excerpt)['status'] == 'limited'
    fund = {'sources': [
        {'format': 'twse_fund_profile', 'source_document_id': 's', 'row': {'基金代號': '0050'}},
        {'format': 'twse_fund_price', 'source_document_id': 's', 'evidence_id': 'p',
         'row': {'日期': '115/10/01', '收盤價': '100'}},
    ]}
    assert 'price_comparison' in analyze(fund)['missing']
    fund['sources'].append({'format': 'twse_fund_price', 'source_document_id': 's', 'evidence_id': 'p2',
                            'row': {'日期': '115/10/02', '收盤價': '105'}})
    analysis = analyze(fund)
    assert analysis['comparisons'][0]['change_pct'] == 5
    assert not analysis['research_ready']  # price change is not holdings/NAV research


def test_vendor_aliases_with_identical_financials_count_once():
    sources = [fact(100, '2026-04-01', '2026-06-30')]
    assert input_fingerprint({'ticker': 'AAA', 'sources': sources}) == input_fingerprint(
        {'ticker': 'AAA US', 'sources': sources})


def test_tpex_native_valuation_row_matches_issuer_and_research_objective():
    from bot.verified_research_batch import matching_rows
    raw = {'SecuritiesCompanyCode': '6488', 'PriceEarningRatio': '27.38', 'PriceBookRatio': '2.79'}
    assert matching_rows([raw], '6488') == [raw]
    assert matching_rows([raw], '2330') == []
    item = {'ticker': '6488', 'sources': [{'source_document_id': 'official-tpex', 'row': raw}]}
    assert 'valuation' not in analyze(item)['missing']
    assert 'financial_history' in analyze(item)['missing']


def test_material_fingerprint_ignores_daily_noise_but_not_financial_changes():
    # 2026-12-22 → 12-23：232 檔台股的輸入只差出表日期、每日估值與來源檔識別碼，卻全部重送模型。
    from bot.research_analysis import material_fingerprint

    def item(report_date='1151221', pe='8.41', revenue='100', doc='doc-a', valuation=True):
        sources = [{'evidence_id': 'e-rev-' + doc, 'source_document_id': doc,
                    'row': {'出表日期': report_date, '公司代號': '2362', '資料年月': '11511', '營業收入-當月營收': revenue}}]
        if valuation:
            sources.append({'evidence_id': 'e-val-' + doc, 'source_document_id': doc + '-v',
                            'row': {'Date': report_date, 'Code': '2362', 'PEratio': pe, 'PBratio': '0.47'}})
        return {'ticker': '2362', 'sources': sources}

    base = material_fingerprint(item())
    assert material_fingerprint(item(report_date='1151222', pe='8.60', doc='doc-b')) == base
    assert input_fingerprint(item(report_date='1151222', pe='8.60', doc='doc-b')) != input_fingerprint(item())
    assert material_fingerprint(item(revenue='101')) != base             # 財務數字變了
    assert material_fingerprint(item(valuation=False)) != base           # 估值從有變沒有
    assert material_fingerprint(item(pe='')) == base                     # 仍有股價淨值比，研究目標不變
    assert material_fingerprint({**item(), 'ticker': '2363'}) != base
    # 櫃買季報列的出表日期欄位叫 Date（期間在 Year／Season）：2026-12-23 → 12-24 有 34 檔只差這一欄
    def otc(day, revenue='22111870.00'):
        return {'ticker': '8415', 'sources': [{'evidence_id': 'q' + day, 'source_document_id': 'd' + day, 'row': {
            'Date': day, 'Year': '115', 'Season': '3', 'SecuritiesCompanyCode': '8415', '營業收入': revenue}}]}
    assert material_fingerprint(otc('1151222')) == material_fingerprint(otc('1151223'))
    assert material_fingerprint(otc('1151222')) != material_fingerprint(otc('1151223', revenue='1'))
    # 有 format 的來源（基金、國外）不套用：出表日期不同就算不同
    fund = lambda day: {'ticker': '0050', 'sources': [{'format': 'twse_fund_profile', 'evidence_id': 'p',
                        'source_document_id': 's', 'row': {'出表日期': day, '基金代號': '0050'}}]}
    assert material_fingerprint(fund('1151222')) != material_fingerprint(fund('1151223'))
    # 國外來源的列不套用估值規則：欄位一變就算改變
    sec = {'ticker': 'AAA', 'sources': [fact(150, '2026-04-01', '2026-06-30')]}
    changed = {'ticker': 'AAA', 'sources': [fact(151, '2026-04-01', '2026-06-30')]}
    assert material_fingerprint(sec) != material_fingerprint(changed)
