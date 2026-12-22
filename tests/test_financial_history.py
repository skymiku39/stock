from types import SimpleNamespace
import json

import pytest

from bot.financial_history import months_between, quarterly_rows, revenue_rows, source_rows
from bot.fundamentals_fetcher import (
    FundamentalSnapshot, MonthlyRevenue, _parse_one_revenue, _parse_quarterly_raw, _decumulate_quarterlies,
)


def test_monthly_history_preserves_official_period_amount_and_unit():
    raw = ('\ufeff公司代號,資料年月,營業收入-當月營收,營業收入-去年當月營收\n'
           '2330,114/9,330981542,251872622\n').encode('utf-8')
    row = _parse_one_revenue(revenue_rows(raw)[0])
    assert (row.ticker, row.year, row.month, row.revenue) == ('2330', 2025, 9, 330981542)
    assert row.revenue_last_year == 251872622


@pytest.mark.parametrize('period,amount', [('114/13', '10'), ('garbage', '10'), ('11409', '--'), ('11409', 'nan')])
def test_missing_or_invalid_financial_values_are_not_zero(period, amount):
    assert _parse_one_revenue({'公司代號': '2330', '資料年月': period, '當月營收': amount}) is None


def test_yoy_streak_stops_at_missing_month():
    snapshot = FundamentalSnapshot('2330', revenues=[
        MonthlyRevenue('2330', year=2025, month=7, yoy=10),
        MonthlyRevenue('2330', year=2025, month=9, yoy=10),
    ])
    assert snapshot.revenue_yoy_streak() == 1


def _income_html():
    return '''<h2>上市公司第一季資料</h2><p>截至該季止之累計金額。單位：新台幣仟元</p>
    <table class="hasBorder"><tr><th>公司 代號</th><th>公司名稱</th><th>營業收入</th>
    <th>營業毛利（毛損）</th><th>營業毛利（毛損）淨額</th><th>營業利益（損失）</th>
    <th>本期淨利（淨損）</th><th>基本每股盈餘（元）</th></tr>
    <tr><td>2330</td><td>台積電</td><td>839,253,664</td><td>493,395,076</td>
    <td>493,395,076</td><td>407,080,808</td><td>360,732,661</td><td>13.95</td></tr></table>'''.encode('utf-8')


def test_quarterly_history_retains_ytd_values_and_replays_from_raw_html():
    source = SimpleNamespace(source='quarterly_financials_history_sii',
                             metadata_json=json.dumps({'year': 2025, 'quarter': 1, 'market': 'sii'}))
    rows = source_rows(source, _income_html())
    parsed = _parse_quarterly_raw(rows[0], '2330')
    assert parsed['cum_revenue'] == 839253664
    assert parsed['cum_eps'] == 13.95
    item = _decumulate_quarterlies('2330', [parsed])[0]
    assert (item.year, item.quarter, item.gross_margin, item.operating_margin) == (2025, 1, 58.79, 48.51)


def test_quarterly_rejects_other_requested_quarter():
    with pytest.raises(ValueError, match='does not match'):
        quarterly_rows(_income_html(), 2025, 2, 'sii')


def test_margin_uses_net_gross_profit_after_unrealized_adjustments():
    parsed = _parse_quarterly_raw({'公司代號': '2317', '年度': '114', '季別': '1',
        '營業收入': '1000', '營業毛利（毛損）': '150', '營業毛利（毛損）淨額': '120',
        '基本每股盈餘（元）': '1.25'}, '2317')
    assert _decumulate_quarterlies('2317', [parsed])[0].gross_margin == 12


def test_month_range_includes_year_boundary():
    assert months_between('2024-12', '2025-02') == [(2024, 12), (2025, 1), (2025, 2)]


# --- throttle / retry for _fetch (fake session and sleep; no network) ---
import requests

from bot.financial_history import _fetch
from bot.source_registry import SourceRegistry

_CSV = '公司代號,資料年月,營業收入-當月營收\n2330,114/9,100\n'.encode('utf-8')


class _Resp:
    def __init__(self, status=200, content=_CSV):
        self.status_code, self.content = status, content

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f'HTTP {self.status_code}', response=self)


class _Session:
    def __init__(self, *items):
        self.items, self.calls = list(items), 0

    def get(self, url, timeout=None):
        self.calls += 1
        item = self.items.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _runs(registry, source):
    return [r[0] for r in registry.db.conn.execute(
        'SELECT status FROM ingestion_runs WHERE source=? ORDER BY started_at', (source,))]


def _call(registry, session, sleeps, parser=lambda raw: raw, **kw):
    return _fetch(registry, session, 'monthly_revenue_history_sii', '2025-09', 'http://x/a.csv', {},
                  parser, sleep=sleeps.append, **kw)


def test_fetch_retries_503_then_succeeds(tmp_path):
    sleeps = []
    session = _Session(_Resp(503), requests.ConnectionError('boom'), _Resp(200))
    with SourceRegistry(tmp_path) as registry:
        document, rows = _call(registry, session, sleeps, delay_seconds=2.0, retries=3)
        assert rows == _CSV and session.calls == 3
        assert _runs(registry, 'monthly_revenue_history_sii') == ['succeeded']
    # pre-request delay on every attempt, plus exponential backoff before each retry
    assert sleeps == [2.0, 2.0, 2.0, 4.0, 2.0]


def test_fetch_does_not_retry_404(tmp_path):
    sleeps = []
    session = _Session(_Resp(404))
    with SourceRegistry(tmp_path) as registry:
        with pytest.raises(requests.HTTPError):
            _call(registry, session, sleeps, delay_seconds=2.0, retries=3)
        assert session.calls == 1 and sleeps == [2.0]
        assert _runs(registry, 'monthly_revenue_history_sii') == ['failed']


def test_fetch_does_not_retry_parser_error(tmp_path):
    sleeps = []
    session = _Session(_Resp(200))

    def bad(raw):
        raise ValueError('content invalid')
    with SourceRegistry(tmp_path) as registry:
        with pytest.raises(ValueError, match='content invalid'):
            _call(registry, session, sleeps, parser=bad, delay_seconds=2.0, retries=3)
        assert session.calls == 1 and sleeps == [2.0]
        assert _runs(registry, 'monthly_revenue_history_sii') == ['failed']


def test_fetch_exhausts_retries_and_fails_once(tmp_path):
    sleeps = []
    session = _Session(_Resp(500), _Resp(429))
    with SourceRegistry(tmp_path) as registry:
        with pytest.raises(requests.HTTPError):
            _call(registry, session, sleeps, retries=1)
        assert session.calls == 2 and sleeps == [1.0]
        assert _runs(registry, 'monthly_revenue_history_sii') == ['failed']


def test_fetch_reuse_raw_does_not_sleep(tmp_path):
    sleeps = []
    with SourceRegistry(tmp_path) as registry:
        _call(registry, _Session(_Resp(200)), sleeps, delay_seconds=2.0)
        sleeps.clear()
        session = _Session()
        document, rows = _call(registry, session, sleeps, delay_seconds=2.0, retries=3)
        assert rows == _CSV and session.calls == 0 and sleeps == []


# --- #60：--symbols-file 與 --allow-missing ---
from bot import financial_history as fh

_JAN = '公司代號,資料年月,營業收入-當月營收,營業收入-去年當月營收\n2330,114/1,100,90\n'.encode('utf-8')


class _MonthSession:
    def __init__(self, status=200):
        self.status = status

    def get(self, url, timeout=None):
        return _Resp(self.status, _JAN)


def _backfill(tmp_path, session, **kw):
    return fh.backfill_history(tmp_path, ['2330', '2303'], '2025-01', '2025-01', markets=('sii',),
                               session=session, sleep=lambda s: None, **kw)


def test_without_allow_missing_missing_company_is_an_error(tmp_path):
    result = _backfill(tmp_path, _MonthSession())
    assert [m['symbol'] for m in result['monthly']] == ['2330']
    assert result['errors'] == [{'domain': 'monthly', 'symbol': '2303', 'period': '2025-01',
                                 'error': 'missing company data'}]
    assert result['complete'] is False and 'missing' not in result


def test_allow_missing_records_gaps_separately(tmp_path):
    result = _backfill(tmp_path, _MonthSession(), allow_missing=True)
    assert result['errors'] == [] and result['complete'] is True
    assert result['missing'] == [{'domain': 'monthly', 'symbol': '2303', 'period': '2025-01',
                                  'error': 'missing company data'}]


def test_allow_missing_still_fails_on_request_errors(tmp_path):
    result = _backfill(tmp_path, _MonthSession(status=404), allow_missing=True)
    assert result['complete'] is False
    assert [e['market'] for e in result['errors']] == ['sii']
    assert {m['symbol'] for m in result['missing']} == {'2330', '2303'}


def test_symbols_file_reads_lowprice_universe_json_all_rows(tmp_path):
    path = tmp_path / 'latest.json'
    path.write_text(json.dumps({'rows': [{'symbol': '2002', 'liquidity_pass': True},
                                         {'symbol': '2845', 'liquidity_pass': False}]}), encoding='utf-8')
    assert fh.load_symbols_file(path) == ['2002', '2845']


def test_symbols_file_reads_plain_text(tmp_path):
    path = tmp_path / 'symbols.txt'
    path.write_text('\ufeff2002\n\n2845  # 遠東銀\n2002\n', encoding='utf-8')
    assert fh.load_symbols_file(path) == ['2002', '2845']


def test_main_symbols_file_and_allow_missing_are_passed_through(tmp_path, monkeypatch):
    seen = {}

    def fake(root, symbols, start, end, **kw):
        seen.update(symbols=symbols, allow_missing=kw['allow_missing'])
        seen['keep'] = kw['keep_existing']
        out = {'monthly': [], 'quarterly': [], 'errors': [], 'complete': True}
        if kw['allow_missing']:
            out['missing'] = [{'symbol': '2845'}]
        if kw['keep_existing']:
            out['kept'] = []
        return out

    monkeypatch.setattr(fh, 'backfill_history', fake)
    path = tmp_path / 'symbols.txt'
    path.write_text('2002\n2845\n', encoding='utf-8')
    out = tmp_path / 'out.json'
    assert fh.main(['--root', str(tmp_path), '--symbols-file', str(path), '--start', '2025-01',
                    '--end', '2025-01', '--output', str(out), '--allow-missing', '--keep-existing']) == 0
    assert seen == {'symbols': ['2002', '2845'], 'allow_missing': True, 'keep': True}
    assert fh.main(['--root', str(tmp_path), '--symbols', '2330', '--start', '2025-01',
                    '--end', '2025-01', '--output', str(out)]) == 0
    assert seen == {'symbols': ['2330'], 'allow_missing': False, 'keep': False}
    with pytest.raises(SystemExit):
        fh.main(['--root', str(tmp_path), '--symbols', '2330', '--symbols-file', str(path),
                 '--start', '2025-01', '--end', '2025-01', '--output', str(out)])


# --- #60：keep_existing 不覆蓋既有資料 ---
import json as _json

from bot.stock_db import MonthlyRevenue as DbMonthlyRevenue


def _seed_existing(root):
    with SourceRegistry(root) as registry:
        registry.db.upsert_monthly_revenue(DbMonthlyRevenue(
            symbol='2330', year_month='2025-01', revenue=55.0, source_url='old', retrieved_at='2025-02-10'))
        before = registry.db.conn.execute(
            "SELECT * FROM monthly_revenue WHERE symbol='2330' AND year_month='2025-01'").fetchone()
    path = root / 'data/fundamentals/2330/monthly_revenue.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_json.dumps([{'year': 2025, 'month': 1, 'revenue': 55.0}]), encoding='utf-8')
    return tuple(before), path


def _row(root):
    with SourceRegistry(root) as registry:
        return tuple(registry.db.conn.execute(
            "SELECT * FROM monthly_revenue WHERE symbol='2330' AND year_month='2025-01'").fetchone())


def test_keep_existing_leaves_existing_rows_and_files_untouched(tmp_path):
    before, path = _seed_existing(tmp_path)
    result = _backfill(tmp_path, _MonthSession(), allow_missing=True, keep_existing=True)
    assert _row(tmp_path) == before
    assert _json.loads(path.read_text(encoding='utf-8')) == [{'year': 2025, 'month': 1, 'revenue': 55.0}]
    assert result['kept'] == [{'domain': 'monthly', 'symbol': '2330', 'period': '2025-01'}]
    assert result['monthly'] == [] and result['complete'] is True
    # 已有的期別不算缺
    assert [m['symbol'] for m in result['missing']] == ['2303']


def test_default_still_rewrites_existing_rows(tmp_path):
    before, _ = _seed_existing(tmp_path)
    result = _backfill(tmp_path, _MonthSession(), allow_missing=True)
    assert _row(tmp_path) != before and 'kept' not in result
    assert [m['symbol'] for m in result['monthly']] == ['2330']


def test_symbols_file_reads_symbols_key_objects_and_strings(tmp_path):
    path = tmp_path / 'universe.json'
    path.write_text(json.dumps({'symbols': [{'symbol': '1101', 'name': '台泥'}, {'symbol': '2002'}]}),
                    encoding='utf-8')
    assert fh.load_symbols_file(path) == ['1101', '2002']
    path.write_text(json.dumps({'symbols': ['1101', '2002', '1101']}), encoding='utf-8')
    assert fh.load_symbols_file(path) == ['1101', '2002']


def test_symbols_file_reads_real_config_universes():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / 'config'
    for name in ('lowprice_universe', 'revenue_rule_universe', 'backtest_universe'):
        assert fh.load_symbols_file(root / f'{name}.json')
