import pytest

from bot.fundamentals_fetcher import _parse_quarterly_raw, _decumulate_quarterlies
from bot.quarterly_research import _payload, _claims
from bot.stock_db import QuarterlyReport, StockDB
from bot.ask import _financial_value


def test_bank_missing_industry_fields_are_not_zero_and_eps_is_preserved(tmp_path):
    raw = {'公司代號': '2881', '年度': '115', '季別': '2', '淨收益': '172,468,262',
           '本期稅後淨利（淨損）': '97,780,594', '基本每股盈餘（元）': '6.67'}
    item = _decumulate_quarterlies('2881', [_parse_quarterly_raw(raw, '2881')])[0]
    assert item.eps == 6.67 and item.net_income == 97780594
    assert item.revenue is item.gross_margin is item.operating_margin is item.net_margin is None
    db = StockDB.open(root=tmp_path)
    report = QuarterlyReport('2881', '2026Q2', eps=item.eps, revenue=item.revenue,
                             gross_margin=item.gross_margin, note=item.note)
    db.upsert_quarterly_report(report)
    stored = db.get_quarterly_report('2881')[0]
    assert stored.revenue is None and stored.eps == 6.67
    payload = _payload(stored, 'source-doc:bank')
    assert payload['revenue'] is None
    assert not any('營收為' in c['text'] or '毛利率為' in c['text'] for c in _claims(payload))
    assert _financial_value('毛利率', None, '%') == '毛利率未提供／不適用'
    db.close()


def test_reported_zero_margin_is_still_a_real_zero():
    raw = {'公司代號': '2330', '年度': '115', '季別': '1', '營業收入': '100',
           '營業毛利（毛損）淨額': '0', '基本每股盈餘（元）': '0'}
    item = _decumulate_quarterlies('2330', [_parse_quarterly_raw(raw, '2330')])[0]
    assert item.gross_margin == 0 and item.eps == 0
    assert item.operating_margin is None


def test_missing_preceding_value_cannot_be_subtracted_as_zero():
    first = _parse_quarterly_raw({'公司代號':'2330','年度':'115','季別':'1','基本每股盈餘（元）':'1'}, '2330')
    second = _parse_quarterly_raw({'公司代號':'2330','年度':'115','季別':'2','基本每股盈餘（元）':'3','營業收入':'100'}, '2330')
    result = _decumulate_quarterlies('2330',[first,second])[-1]
    assert result.revenue is None and result.eps == 2


def test_annual_eps_cannot_treat_unreported_quarter_as_zero():
    from bot.quarterly import cumulative_eps
    from bot.fundamentals_fetcher import QuarterlyFinancials
    quarters={q:QuarterlyFinancials('2330',year=2026,quarter=q,eps=1 if q<4 else None, note='單季') for q in range(1,5)}
    assert cumulative_eps(quarters,4) is None


def test_first_reported_month_has_no_month_over_month_percentage(tmp_path):
    from bot.fundamentals_fetcher import _parse_one_revenue
    from bot.monthly_revenue_research import build_canonical_payload, _extractive_claims
    from bot.stock_db import MonthlyRevenue
    raw={'公司代號':'7856','資料年月':'114/8','營業收入-當月營收':'100','營業收入-上月比較增減(%)':'-'}
    value=_parse_one_revenue(raw)
    assert value.mom is None
    payload=build_canonical_payload(symbol='7856',year_month='2025-08',revenue=value.revenue,
        yoy_pct=value.yoy,mom_pct=value.mom,source_document_id='original')
    assert payload['mom_pct'] is None
    assert not any('月增率' in claim['text'] for claim in _extractive_claims(payload))
    db=StockDB.open(root=tmp_path)
    db.upsert_monthly_revenue(MonthlyRevenue('7856','2025-08',revenue=100,mom_pct=None))
    assert db.get_monthly_revenue('7856')[0].mom_pct is None
    db.close()


# 「其他業」表頭：OpenAPI t187ap06_L_mim 2026-12-11 的 1409 那一列（欄名與數字照抄）。
MIM_ROW = {"出表日期": "1151211", "年度": "115", "季別": "3", "公司代號": "1409", "公司名稱": "新纖",
           "收入": "33537396.00", "支出": "28738948.00", "繼續營業單位稅前淨利（淨損）": "4798448.00",
           "所得稅費用（利益）": "873761.00", "繼續營業單位本期淨利（淨損）": "3924687.00", "停業單位損益": "",
           "本期淨利（淨損）": "3924687.00", "其他綜合損益": "9937338.00", "本期綜合損益總額": "13862025.00",
           "淨利（淨損）歸屬於母公司業主": "3139858.00", "淨利（淨損）歸屬於共同控制下前手權益": "",
           "淨利（淨損）歸屬於非控制權益": "784829.00", "綜合損益總額歸屬於母公司業主": "13247617.00",
           "綜合損益總額歸屬於共同控制下前手權益": "", "綜合損益總額歸屬於非控制權益": "614408.00",
           "基本每股盈餘（元）": "1.96"}


def test_other_industry_statement_uses_exact_income_column_as_revenue():
    parsed = _parse_quarterly_raw(MIM_ROW, '1409')
    assert parsed['cum_revenue'] == 33537396.0 and parsed['cum_eps'] == 1.96
    assert parsed['cum_gross'] is None and parsed['cum_op_income'] is None     # 這張表沒有毛利、營業利益
    item = _decumulate_quarterlies('1409', [parsed])[0]
    assert item.revenue == 33537396.0 and item.gross_margin is None and item.operating_margin is None
    assert item.net_margin == round(100 * 3924687 / 33537396, 2)
    # MOPS t163sb04 歷史頁的同一張表（千分位逗號、空值是 --）
    html_row = {'公司代號': '1409', '公司名稱': '新纖', '收入': '33,537,396', '支出': '28,738,948',
                '本期淨利（淨損）': '3,924,687', '停業單位損益': '--', '基本每股盈餘（元）': '1.96',
                '年度': '115', '季別': '3'}
    assert _parse_quarterly_raw(html_row, '1409')['cum_revenue'] == 33537396.0


@pytest.mark.parametrize('raw', [
    # 銀行、金控（basi／fh）、證券（bd）的表頭；以及只有「利息收入」「其他收入」這類欄名的列
    {'利息淨收益': '10', '利息以外淨收益': '5', '淨收益': '15', '營業費用': '3'},
    {'收益': '100', '支出及費用': '80', '營業利益': '20', '營業外損益': '1'},
    {'利息收入': '100', '其他收入': '5', '支出': '80'},
    {'收入': '100', '其他收入': '5'},                  # 沒有「支出」欄：不是其他業那張表
])
def test_income_like_columns_of_other_formats_are_not_revenue(raw):
    parsed = _parse_quarterly_raw({'公司代號': '2881', '年度': '115', '季別': '3',
                                   '基本每股盈餘（元）': '1', **raw}, '2881')
    assert parsed['cum_revenue'] is None
