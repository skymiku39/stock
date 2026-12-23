"""月營收更正重抓（每日收集的一步）：假來源、暫存資料庫，不連網。"""
import datetime as dt
import json
from types import SimpleNamespace

import pytest
import requests

from bot import daily_collection as collection
from bot import financial_history as fh
from bot.source_registry import SourceRegistry
from bot.stock_db import MonthlyRevenue as DbMonthlyRevenue

TZ = dt.timezone(dt.timedelta(hours=8))
# 表頭取自 MOPS t21sc03_115_10.csv（2026-12-10 下載）
HEADER = ('出表日期,資料年月,公司代號,公司名稱,產業別,營業收入-當月營收,營業收入-上月營收,營業收入-去年當月營收,'
          '營業收入-上月比較增減(%),營業收入-去年同月增減(%),累計營業收入-當月累計營收,累計營業收入-去年累計營收,'
          '累計營業收入-前期比較增減(%),備註')


def _csv(roc_month, rows):
    """rows: (代號, 當月營收, 月增%, 年增%, 累計, 累計年增%)"""
    lines = [HEADER]
    for symbol, revenue, mom, yoy, cumulative, cum_yoy in rows:
        lines.append(f'"115/12/10","{roc_month}","{symbol}","公司","業","{revenue}","1","1",'
                     f'"{mom}","{yoy}","{cumulative}","1","{cum_yoy}","-"')
    return ('﻿' + '\n'.join(lines) + '\n').encode('utf-8')


class _Resp:
    def __init__(self, content, status=200):
        self.content, self.status_code = content, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f'HTTP {self.status_code}', response=self)


class _Session:
    """依網址結尾回應；值是 bytes（200）、整數（HTTP 狀態）或例外。"""

    def __init__(self, pages):
        self.pages, self.urls = pages, []

    def get(self, url, timeout=None):
        self.urls.append(url)
        page = self.pages[url.split('/nas/t21/')[1]]
        if isinstance(page, Exception):
            raise page
        return _Resp(b'', page) if isinstance(page, int) else _Resp(page)


def _seed(root, rows):
    with SourceRegistry(root) as registry:
        for symbol, ym, revenue, cumulative in rows:
            registry.db.upsert_monthly_revenue(DbMonthlyRevenue(
                symbol=symbol, year_month=ym, revenue=revenue, yoy_pct=5.0, mom_pct=1.0,
                cumulative=cumulative, cum_yoy_pct=2.0, source_url='openapi',
                retrieved_at='2099-01-01T00:00:00+08:00'))       # 比重抓還新：不能因此被判成 stale_skipped


def _stored(root, symbol, ym):
    with SourceRegistry(root) as registry:
        return registry.db.conn.execute(
            'SELECT revenue, cumulative, source_url FROM monthly_revenue WHERE symbol=? AND year_month=?',
            (symbol, ym)).fetchone()


PAGES = {
    # 6472 的 10 月被更正（1989583 → 1975135）；2330 沒變；9999 資料庫沒有
    'sii/t21sc03_115_10.csv': _csv('115/10', [('6472', 1975135, 1.0, 5.0, 19000000, 2.0),
                                              ('2330', 100, 1.0, 5.0, 1000, 2.0),
                                              ('9999', 7, 1.0, 5.0, 70, 2.0)]),
    'otc/t21sc03_115_10.csv': _csv('115/10', [('6488', 50, 1.0, 5.0, 500, 2.0)]),
    'sii/t21sc03_115_11.csv': _csv('115/11', [('2330', 120, 1.0, 5.0, 1120, 2.0)]),
    'otc/t21sc03_115_11.csv': _csv('115/11', [('6488', 60, 1.0, 5.0, 560, 2.0)]),
}
SEED = [('6472', '2026-10', 1989583.0, 19014448.0), ('2330', '2026-10', 100.0, 1000.0),
        ('6488', '2026-10', 50.0, 500.0), ('2330', '2026-11', 120.0, 1120.0)]


@pytest.mark.parametrize('day, months', [
    (dt.date(2026, 12, 12), ['2026-10', '2026-11']),      # 申報期限加緩衝過了：前兩個月
    (dt.date(2026, 12, 11), ['2026-09', '2026-10']),      # 還沒到 12 日：仍是上一期
    (dt.date(2027, 1, 12), ['2026-11', '2026-12']),
    (dt.date(2027, 2, 3), ['2026-11', '2026-12']),
])
def test_refresh_months_follow_the_filing_deadline(day, months):
    assert fh.revenue_refresh_months(day) == months


def test_refresh_overwrites_only_rows_that_differ(tmp_path):
    _seed(tmp_path, SEED)
    cache = tmp_path / 'data/fundamentals/6472/monthly_revenue.json'
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps([{'year': 2026, 'month': 9, 'revenue': 1.0},
                                 {'year': 2026, 'month': 10, 'revenue': 1989583.0}]), encoding='utf-8')
    session = _Session(PAGES)
    result = fh.refresh_market_revenue(tmp_path, ['2026-10', '2026-11'], session=session, sleep=lambda s: None)
    assert result['errors'] == [] and len(result['done']) == 4 and len(session.urls) == 4
    assert [(c['symbol'], c['period'], c['old_revenue'], c['new_revenue']) for c in result['changes']] == [
        ('6472', '2026-10', 1989583.0, 1975135.0)]
    assert set(result['changes'][0]['fields']) == {'revenue', 'cumulative'}
    assert result['compared'] == 4 and result['not_in_db'] == 2          # 9999、6488 的 11 月不新增
    revenue, cumulative, url = _stored(tmp_path, '6472', '2026-10')
    assert (revenue, cumulative) == (1975135.0, 19000000.0) and url.endswith('sii/t21sc03_115_10.csv')
    assert _stored(tmp_path, '2330', '2026-10')[2] == 'openapi'          # 沒有差異的列不動
    assert _stored(tmp_path, '9999', '2026-10') is None and _stored(tmp_path, '6488', '2026-11') is None
    cached = {(r['year'], r['month']): r['revenue'] for r in json.loads(cache.read_text(encoding='utf-8'))}
    assert cached == {(2026, 9): 1.0, (2026, 10): 1975135.0}
    assert not (tmp_path / 'data/fundamentals/2330').exists()            # 沒有快取檔的不建立


def test_step_runs_once_per_filing_period_and_retries_only_failures(tmp_path):
    _seed(tmp_path, SEED)
    now = dt.datetime(2026, 12, 12, 9, tzinfo=TZ)
    broken = dict(PAGES, **{'otc/t21sc03_115_11.csv': 503})
    first = fh.refresh_revenue_corrections(tmp_path, now=now, session=_Session(broken),
                                           sleep=lambda s: None, retries=0)
    assert first['status'] == 'failed' and '2026-11 otc' in first['error']
    assert first['overwritten'] == 1 and first['sample'] == ['6472 2026-10 營收 1,989,583→1,975,135']
    assert _stored(tmp_path, '6472', '2026-10')[0] == 1975135.0          # 其他月份照做
    state = json.loads((tmp_path / fh.REVENUE_REFRESH_STATE_REL).read_text(encoding='utf-8'))
    assert state['cycle'] == '2026-11' and len(state['done']) == 3 and 'completed_at' not in state

    retry = _Session(PAGES)
    second = fh.refresh_revenue_corrections(tmp_path, now=now + dt.timedelta(hours=1), session=retry,
                                            sleep=lambda s: None)
    assert second['status'] == 'ok' and second['overwritten'] == 0
    assert [u.split('/nas/t21/')[1] for u in retry.urls] == ['otc/t21sc03_115_11.csv']   # 只重試失敗的

    idle = _Session({})
    third = fh.refresh_revenue_corrections(tmp_path, now=now + dt.timedelta(days=20), session=idle)
    assert third['status'] == 'ok' and third['skipped'] == 'already_done' and idle.urls == []
    assert third['overwritten'] == 1                                      # 這一期累計覆寫的筆數

    # 下一期（1 月 12 日起）重新做，月份往後移一個月
    january = {'sii/t21sc03_115_11.csv': PAGES['sii/t21sc03_115_11.csv'],
               'otc/t21sc03_115_11.csv': PAGES['otc/t21sc03_115_11.csv'],
               'sii/t21sc03_115_12.csv': _csv('115/12', [('2330', 130, 1.0, 5.0, 1250, 2.0)]),
               'otc/t21sc03_115_12.csv': _csv('115/12', [('6488', 70, 1.0, 5.0, 630, 2.0)])}
    session = _Session(january)
    fourth = fh.refresh_revenue_corrections(tmp_path, now=dt.datetime(2027, 1, 12, 9, tzinfo=TZ),
                                            session=session, sleep=lambda s: None)
    assert fourth['status'] == 'ok' and fourth['months'] == ['2026-11', '2026-12'] and len(session.urls) == 4


def test_wrong_period_or_network_error_changes_nothing(tmp_path):
    _seed(tmp_path, SEED)
    pages = {'sii/t21sc03_115_10.csv': PAGES['sii/t21sc03_115_11.csv'],   # 回了別的月份：整份拒收
             'otc/t21sc03_115_10.csv': requests.ConnectionError('offline')}
    result = fh.refresh_market_revenue(tmp_path, ['2026-10'], session=_Session(pages), sleep=lambda s: None)
    assert result['done'] == [] and result['changes'] == []
    assert [e['market'] for e in result['errors']] == ['sii', 'otc']
    assert _stored(tmp_path, '6472', '2026-10')[0] == 1989583.0


def test_daily_collection_step_failure_does_not_block_complete(tmp_path, monkeypatch):
    from bot import watchlist
    assert 'revenue_refresh' in collection.ONCE_A_DAY
    clock = [dt.datetime(2026, 12, 12, 10, tzinfo=TZ)]
    monkeypatch.setattr(collection, 'now_tw', lambda: clock[0])
    monkeypatch.setattr(watchlist, 'load', lambda root: SimpleNamespace(items=[]))
    for name in ('news', 'ex_rights', 'shareholding', 'trading_alerts', 'odd_lot', 'balance_sheet'):
        monkeypatch.setattr(collection, f'collect_{name}', lambda *a: {'status': 'ok'})
    monkeypatch.setattr(collection, 'collect_material_news', lambda root, force=False: {'status': 'ok'})
    monkeypatch.setattr(collection, 'collect_price', lambda *a: {
        'status': 'ok', 'source_date': '2026-12-11', 'close': 1.0, 'retrieved_at': 'x', 'source_url': 'u'})
    monkeypatch.setattr(collection, 'extended_price_symbols', lambda root: [])
    monkeypatch.setattr(collection, 'collect_rss_archive', lambda root, tracked=(): {
        'status': 'ok', 'collected_at': clock[0].isoformat(), 'feeds_total': 1, 'feeds_seen': 1})
    monkeypatch.setattr(collection, 'crosscheck_prices', lambda root, date, expected=(): {'status': 'ok'})
    outcomes = [ValueError('mops down'), {'status': 'ok', 'overwritten': 2, 'months': ['2026-10', '2026-11'],
                                          'sample': ['6472 2026-10 營收 1→2']}]
    calls = []

    def refresh(root):
        calls.append(root)
        value = outcomes.pop(0)
        if isinstance(value, Exception):
            raise value
        return value
    monkeypatch.setattr(fh, 'refresh_revenue_corrections', refresh)
    settings = SimpleNamespace(symbols=['2330'])
    first = collection.collect_daily_inputs(tmp_path, settings)
    assert first['revenue_refresh']['status'] == 'failed' and first['complete']
    second = collection.collect_daily_inputs(tmp_path, settings)
    assert second['revenue_refresh']['overwritten'] == 2
    collection.collect_daily_inputs(tmp_path, settings)
    assert calls == [tmp_path, tmp_path]                                  # 成功後當天不再呼叫
    summary = collection.write_daily_summary(tmp_path, {'date': second['date'], 'daily_inputs': second})
    assert '月營收更正重抓（2026-10、2026-11）：覆寫 2 列' in summary.read_text(encoding='utf-8')
