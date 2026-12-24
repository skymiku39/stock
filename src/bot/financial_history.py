"""Fetch and replay official MOPS historical revenue and YTD income statements.

Original CSV/HTML bytes are retained. Periods are explicit request parameters;
retrieval time is never substituted for a financial period or publication date.
"""
from __future__ import annotations

import argparse
import csv
from dataclasses import asdict
import hashlib
import io
import json
from pathlib import Path
import re
import time
from urllib.parse import urlencode

from bs4 import BeautifulSoup
import requests

from bot.fundamentals_fetcher import _parse_one_revenue, _parse_quarterly_raw, _decumulate_quarterlies
from bot.income_statement_check import checked_rows
from bot.runtime_state import atomic_json
from bot.source_registry import SourceRegistry, resolve_source_document_path
from bot.stock_db import QuarterlyReport


HOST = 'https://mopsov.twse.com.tw'


def revenue_rows(content: bytes) -> list[dict]:
    reader = csv.DictReader(io.StringIO(content.decode('utf-8-sig')), strict=True)
    required = {'公司代號', '資料年月', '營業收入-當月營收'}
    if not reader.fieldnames or not required.issubset(reader.fieldnames):
        raise ValueError('official revenue CSV headers missing')
    if len(set(reader.fieldnames)) != len(reader.fieldnames):
        raise ValueError('duplicate revenue CSV header')
    rows = list(reader)
    if not rows or any(None in row or any(v is None for v in row.values()) for row in rows):
        raise ValueError('empty or malformed revenue CSV')
    return rows


def quarterly_rows(content: bytes, year: int, quarter: int, market: str) -> list[dict]:
    soup = BeautifulSoup(content, 'lxml')
    text = soup.get_text(' ', strip=True)
    market_label = {'sii': '上市', 'otc': '上櫃'}[market]
    quarter_label = {1: '第一季', 2: '第二季', 3: '第三季', 4: '第四季'}[quarter]
    headings = ' '.join(node.get_text(' ', strip=True) for node in soup.find_all(['h2', 'h3', 'h4']))
    if market_label not in headings or quarter_label not in headings:
        raise ValueError('MOPS response market/quarter does not match request')
    if '累計金額' not in text or '新台幣仟元' not in text:
        raise ValueError('MOPS response missing cumulative basis or currency unit')
    result = []
    seen = set()
    for table in soup.select('table.hasBorder'):
        headers = None
        for tr in table.find_all('tr'):
            if tr.find_parent('table') is not table:
                continue
            cells = tr.find_all(['th', 'td'], recursive=False)
            values = [re.sub(r'\s+', '', cell.get_text()) for cell in cells]
            if values and values[0] == '公司代號':
                headers = values
                continue
            if not headers or not values or not re.fullmatch(r'\d{4,6}', values[0]):
                continue
            if len(values) != len(headers):
                raise ValueError('MOPS income statement row width mismatch')
            if values[0] in seen:
                raise ValueError('duplicate company in income statement')
            row = dict(zip(headers, values))
            if not any(key.startswith('基本每股盈餘') for key in row):
                raise ValueError('MOPS income statement missing EPS')
            row.update(年度=str(year - 1911), 季別=str(quarter))
            seen.add(values[0])
            result.append(row)
    if not result:
        raise ValueError('MOPS income statement contains no company data')
    return result


def source_rows(source, content: bytes) -> list[dict]:
    if source.source == 'monthly_revenue_comparative':
        return comparative_revenue_rows(content)
    if source.source == 'issuer_quarterly_pdf':
        from bot.issuer_financials import reviewed_pdf_rows
        return reviewed_pdf_rows(content, json.loads(source.metadata_json))
    if source.source.startswith('monthly_revenue_history_'):
        return revenue_rows(content)
    if source.source.startswith('quarterly_financials_history_'):
        meta = json.loads(source.metadata_json)
        return quarterly_rows(content, int(meta['year']), int(meta['quarter']), meta['market'])
    payload = json.loads(content)
    return payload.get('rows', [payload]) if isinstance(payload, dict) else payload


def comparative_revenue_rows(content: bytes) -> list[dict]:
    """Replay the explicitly reported prior-year columns, without inventing growth rates."""
    rows = []
    for raw in revenue_rows(content):
        year, month = map(int, raw['資料年月'].split('/'))
        row = {'公司代號': raw['公司代號'], '公司名稱': raw.get('公司名稱', ''),
               '資料年月': f'{year-1}/{month:02d}',
               '營業收入-當月營收': raw['營業收入-去年當月營收'],
               '累計營業收入-當月累計營收': raw['累計營業收入-去年累計營收'],
               '營業收入-去年同月增減(%)': '', '營業收入-上月比較增減(%)': '',
               '累計營業收入-前期比較增減(%)': '',
               '備註': f"取自 {raw['資料年月']} 官方申報的去年同月及去年累計欄；未提供歷史成長率"}
        parsed = _parse_one_revenue(row)
        if parsed is not None:
            rows.append(row)
    return rows


def months_between(start: str, end: str):
    def ordinal(value):
        if not re.fullmatch(r'\d{4}-\d{2}', value):
            raise ValueError('month must be YYYY-MM')
        year, month = map(int, value.split('-'))
        if not 1 <= month <= 12:
            raise ValueError('invalid month')
        return year * 12 + month - 1
    a, b = ordinal(start), ordinal(end)
    if a > b:
        raise ValueError('start month is after end month')
    return [(n // 12, n % 12 + 1) for n in range(a, b + 1)]


def _fetch(registry, session, source, period, url, metadata, parser, *, refresh=False, data=None,
           delay_seconds=0.0, retries=0, sleep=time.sleep):
    if not refresh:
        prior = registry.db.conn.execute(
            'SELECT document_id FROM source_documents WHERE source=? AND as_of=? '
            "AND quality_status='ok' ORDER BY retrieved_at DESC LIMIT 1", (source, period)).fetchone()
        if prior:
            document = registry.db.get_source_document(prior[0])
            raw = resolve_source_document_path(registry.root, document).read_bytes()
            if hashlib.sha256(raw).hexdigest() != document.content_hash:
                raise ValueError('historical raw archive hash mismatch')
            return document, parser(raw)
    run = registry.start_ingestion(source, source_url=url, metadata=metadata)
    try:
        attempt = 0
        while True:
            if delay_seconds > 0:
                sleep(delay_seconds)
            try:
                response = (session.post(url, data=data, timeout=30) if data is not None
                            else session.get(url, timeout=30))
                status = getattr(response, 'status_code', 200)
                if isinstance(status, int) and (status == 429 or status >= 500):
                    raise requests.HTTPError(f'retryable HTTP status {status}', response=response)
                response.raise_for_status()
                break
            except requests.RequestException as exc:
                # Retryable: timeouts, connection errors, 429 and 5xx. Other 4xx
                # surface as HTTPError from raise_for_status and are not retried.
                status = getattr(getattr(exc, 'response', None), 'status_code', None)
                retryable = not (isinstance(status, int) and 400 <= status < 500 and status != 429)
                if not retryable or attempt >= retries:
                    raise
                sleep(max(1.0, delay_seconds * 2 ** attempt))
                attempt += 1
        rows = parser(response.content)
        document = registry.register_document(
            source, response.content, url=url, source_ref=period, as_of=period,
            suffix='html' if data is not None else 'csv',
            mime_type='text/html' if data is not None else 'text/csv',
            ingestion_run_id=run.run_id, metadata=metadata)
        registry.finish_ingestion(run.run_id, status='succeeded', document_count=1)
        return document, rows
    except Exception as exc:
        registry.finish_ingestion(run.run_id, status='failed', error=str(exc))
        raise


def backfill_history(root: Path, symbols: list[str], start: str, end: str, *,
                     markets=('sii', 'otc'), refresh=False, session=None, progress=None, quarterly_end=None,
                     delay_seconds=0.0, retries=0, sleep=None, allow_missing=False, keep_existing=False):
    """allow_missing=True：某公司某期沒有資料（上市前、下市後）記在 result['missing']，不算錯誤；
    complete 只看請求與解析有沒有失敗。預設維持原行為（缺的期別算 errors）。

    keep_existing=True：資料庫已有的 (公司, 期別) 不重寫（monthly_revenue、quarterly_report、
    data/fundamentals 的既有期別都保持原樣），記在 result['kept']；只補缺的期別。"""
    from bot.monthly_revenue_research import materialize_monthly_revenue_slice
    from bot.quarterly_research import materialize_quarterly_slice
    # 回補也是一筆接一筆寫入（2026-12-09 晚上回補時 research、history_fetch 都被鎖到逾時），同樣要讓出寫入鎖。
    from bot.db_write_pacer import yield_to_other_writers
    root = Path(root)
    targets = set(symbols)
    if not targets or any(not re.fullmatch(r'[1-9]\d{3,5}', symbol) for symbol in targets):
        raise ValueError('history requires company symbols (ETF has no company financial statements)')
    periods = months_between(start, end)
    if quarterly_end and not re.fullmatch(r'\d{4}Q[1-4]', quarterly_end):
        raise ValueError('quarterly end must be YYYYQn')
    sess = session or requests.Session()
    result = {'symbols': sorted(targets), 'start': start, 'end': end, 'monthly': [], 'quarterly': [], 'errors': []}
    histories = {symbol: {'monthly': {}, 'quarterly': {}} for symbol in targets}
    with SourceRegistry(root) as registry:
        existing = {'monthly': set(), 'quarterly': set()}
        if keep_existing:
            result['kept'] = []
            for domain, sql in (('monthly', 'SELECT symbol, year_month FROM monthly_revenue'),
                                ('quarterly', 'SELECT symbol, period FROM quarterly_report')):
                existing[domain] = {(s, p) for s, p in registry.db.conn.execute(sql) if s in targets}
        for year, month in periods:
            period = f'{year:04d}-{month:02d}'
            for market in markets:
                try:
                    url = f'{HOST}/nas/t21/{market}/t21sc03_{year - 1911}_{month}.csv'
                    def parse_month(raw):
                        rows = revenue_rows(raw)
                        parsed = [_parse_one_revenue(row) for row in rows]
                        if any(row is None or (row.year, row.month) != (year, month) for row in parsed):
                            raise ValueError('monthly response contains invalid values or wrong period')
                        return rows
                    document, rows = _fetch(registry, sess, 'monthly_revenue_history_' + market, period,
                        url, {'year': year, 'month': month, 'market': market}, parse_month, refresh=refresh,
                        delay_seconds=delay_seconds, retries=retries, sleep=sleep or time.sleep)
                    parsed_rows = [_parse_one_revenue(row) for row in rows]
                    for parsed in parsed_rows:
                        if parsed.ticker not in targets:
                            continue
                        if (parsed.ticker, period) in existing['monthly']:
                            histories[parsed.ticker]['monthly'][period] = asdict(parsed)
                            result['kept'].append({'domain': 'monthly', 'symbol': parsed.ticker, 'period': period})
                            continue
                        item = materialize_monthly_revenue_slice(
                            root=root, db=registry.db, source_document_id=document.document_id,
                            symbol=parsed.ticker, year_month=period, revenue=parsed.revenue,
                            yoy_pct=parsed.yoy, mom_pct=parsed.mom, cumulative=parsed.cum_revenue,
                            cum_yoy_pct=parsed.cum_yoy, source_url=url, retrieved_at=document.retrieved_at)
                        yield_to_other_writers()
                        if item.status not in {'ok', 'reused', 'stale_skipped'}:
                            raise ValueError(item.error)
                        histories[parsed.ticker]['monthly'][period] = asdict(parsed)
                        result['monthly'].append({'symbol': parsed.ticker, 'period': period,
                                                  'source_document_id': document.document_id})
                except Exception as exc:
                    result['errors'].append({'domain': 'monthly', 'period': period, 'market': market, 'error': str(exc)})
            if progress:
                progress({'domain': 'monthly', 'period': period, 'rows': len(result['monthly']), 'errors': len(result['errors'])})
        quarters = sorted({(year, (month - 1) // 3 + 1) for year, month in periods if month % 3 == 0})
        if quarterly_end:
            quarters = [(year, quarter) for year, quarter in quarters if f'{year}Q{quarter}' <= quarterly_end]
        result['quarterly_end'] = quarterly_end or (f'{quarters[-1][0]}Q{quarters[-1][1]}' if quarters else '')
        for year, quarter in quarters:
            period = f'{year}Q{quarter}'
            for market in markets:
                try:
                    data = {'encodeURIComponent': '1', 'step': '1', 'firstin': '1', 'off': '1',
                            'TYPEK': market, 'year': str(year - 1911), 'season': f'{quarter:02d}'}
                    url = f'{HOST}/mops/web/ajax_t163sb04?' + urlencode(data)
                    document, rows = _fetch(registry, sess, 'quarterly_financials_history_' + market, period,
                        url, {'year': year, 'quarter': quarter, 'market': market, 'request_method': 'POST'},
                        lambda raw: quarterly_rows(raw, year, quarter, market), refresh=refresh, data=data,
                        delay_seconds=delay_seconds, retries=retries, sleep=sleep or time.sleep)
                    for raw in checked_rows(rows, document.source):
                        symbol = raw['公司代號']
                        if symbol not in targets:
                            continue
                        raw = {**raw, '_source_document_id': document.document_id, '_source_url': url,
                               '_retrieved_at': document.retrieved_at, '_quality_status': 'ok'}
                        parsed = _parse_quarterly_raw(raw, symbol)
                        if parsed is None:
                            raise ValueError('invalid historical quarterly company row')
                        histories[symbol]['quarterly'][period] = parsed
                        if (symbol, period) in existing['quarterly']:
                            result['kept'].append({'domain': 'quarterly', 'symbol': symbol, 'period': period})
                            continue
                        # Canonical facts preserve the source's YTD basis. Snapshot code can
                        # derive single-quarter deltas separately from the complete raw history.
                        item = _decumulate_quarterlies(symbol, [parsed])[0]
                        report = QuarterlyReport(symbol=symbol, period=period, eps=item.eps, revenue=item.revenue,
                            gross_margin=item.gross_margin, op_margin=item.operating_margin, net_margin=item.net_margin,
                            note=item.note, source_url=url, source_date=period, retrieved_at=document.retrieved_at,
                            quality_status='ok', source_record_id=document.document_id)
                        registry.db.upsert_quarterly_report(report)
                        sliced = materialize_quarterly_slice(root=root, db=registry.db, report=report)
                        yield_to_other_writers()
                        if sliced.status not in {'ok', 'reused'}:
                            raise ValueError(sliced.error)
                        result['quarterly'].append({'symbol': symbol, 'period': period,
                                                    'source_document_id': document.document_id})
                except Exception as exc:
                    result['errors'].append({'domain': 'quarterly', 'period': period, 'market': market, 'error': str(exc)})
            if progress:
                progress({'domain': 'quarterly', 'period': period, 'rows': len(result['quarterly']), 'errors': len(result['errors'])})
    for symbol, history in histories.items():
        for domain, filename, key in (
            ('monthly', 'monthly_revenue.json', lambda row: f"{row['year']:04d}-{row['month']:02d}"),
            ('quarterly', 'quarterlies_raw.json', lambda row: f"{row['year']}Q{row['quarter']}"),
        ):
            path = root / 'data/fundamentals' / symbol / filename
            previous = json.loads(path.read_text(encoding='utf-8')) if path.exists() else []
            merged = {key(row): row for row in previous}
            if keep_existing:
                added = {k: v for k, v in history[domain].items() if k not in merged}
                merged.update(added)
            else:
                added = history[domain]
                merged.update(added)
            if added:
                atomic_json(path, [merged[k] for k in sorted(merged)])
    gaps = result.setdefault('missing', []) if allow_missing else result['errors']
    for symbol in sorted(targets):
        for year, month in periods:
            period = f'{year:04d}-{month:02d}'
            if period not in histories[symbol]['monthly']:
                gaps.append({'domain': 'monthly', 'symbol': symbol, 'period': period, 'error': 'missing company data'})
        for year, quarter in quarters:
            period = f'{year}Q{quarter}'
            if period not in histories[symbol]['quarterly']:
                gaps.append({'domain': 'quarterly', 'symbol': symbol, 'period': period, 'error': 'missing company data'})
    result['complete'] = not result['errors']
    return result


# ---- 月營收更正重抓（每日收集的一步；每個申報期只做一次） ----
REVENUE_REFRESH_MONTHS = 2             # 申報期限過後重抓「前幾個月」（12 月 12 日起：10 月、11 月）
REVENUE_REFRESH_STATE_REL = 'data/daily_research/revenue-refresh.json'   # 標記檔：哪一期、哪些月份已做過
REVENUE_REFRESH_DELAY_SECONDS = 3.0    # 每個請求前的間隔（與回補工具的預設相同）
REVENUE_REFRESH_RETRIES = 2
REVENUE_REFRESH_LOG_ROWS = 10          # 日誌與每日收集結果只列前幾筆覆寫；完整清單在標記檔
REVENUE_REFRESH_KEEP_CHANGES = 500     # 標記檔最多保留幾筆覆寫紀錄
_REVENUE_FIELDS = (('revenue', 'revenue', 0.5), ('cumulative', 'cum_revenue', 0.5),
                   ('yoy_pct', 'yoy', 0.005), ('mom_pct', 'mom', 0.005), ('cum_yoy_pct', 'cum_yoy', 0.005))


def _revenue_differs(old, new, tolerance):
    if old is None or new is None:
        return (old is None) != (new is None)
    return abs(float(old) - float(new)) > tolerance


def refresh_market_revenue(root: Path, months, *, markets=('sii', 'otc'), session=None,
                           delay_seconds=0.0, retries=0, sleep=None, skip=()):
    """重抓 months（['YYYY-MM', ...]）的全市場月營收彙總檔，覆寫資料庫裡數字不同的列。

    一個月、一個市場是一個請求（MOPS `t21sc03_<民國年>_<月>.csv` 涵蓋該市場所有公司），一律重新下載
    （不用舊快取，所以不會被判成 stale_skipped）。只改資料庫已有、而且營收／累計營收／年增／月增／
    累計年增任一欄不同的列；資料庫沒有的公司不新增（那是每日收集與回補的事）。
    skip：已經做完的 'YYYY-MM:market'。某個月某個市場失敗只記在 errors，其他照做。
    """
    from bot.monthly_revenue_research import materialize_monthly_revenue_slice
    from bot.db_write_pacer import yield_to_other_writers
    root = Path(root)
    sess = session or requests.Session()
    result = {'done': [], 'changes': [], 'errors': [], 'compared': 0, 'not_in_db': 0}
    with SourceRegistry(root) as registry:
        for year, month in (tuple(map(int, value.split('-'))) for value in months):
            period = f'{year:04d}-{month:02d}'
            for market in markets:
                key = f'{period}:{market}'
                if key in skip:
                    continue
                try:
                    url = f'{HOST}/nas/t21/{market}/t21sc03_{year - 1911}_{month}.csv'

                    def parse_month(raw):
                        rows = revenue_rows(raw)
                        parsed = [_parse_one_revenue(row) for row in rows]
                        if any(row is None or (row.year, row.month) != (year, month) for row in parsed):
                            raise ValueError('monthly response contains invalid values or wrong period')
                        return rows
                    document, rows = _fetch(registry, sess, 'monthly_revenue_history_' + market, period,
                        url, {'year': year, 'month': month, 'market': market, 'purpose': 'correction_refresh'},
                        parse_month, refresh=True, delay_seconds=delay_seconds, retries=retries,
                        sleep=sleep or time.sleep)
                    stored = {row[0]: row[1:] for row in registry.db.conn.execute(
                        'SELECT symbol, revenue, cumulative, yoy_pct, mom_pct, cum_yoy_pct '
                        'FROM monthly_revenue WHERE year_month=?', (period,))}
                    for parsed in (_parse_one_revenue(row) for row in rows):
                        old = stored.get(parsed.ticker)
                        if old is None:
                            result['not_in_db'] += 1
                            continue
                        result['compared'] += 1
                        changed = [name for (name, attr, tol), before in zip(_REVENUE_FIELDS, old)
                                   if _revenue_differs(before, getattr(parsed, attr), tol)]
                        if not changed:
                            continue
                        # 剛下載的官方彙總檔就是要取代舊值，不受「既有列比較新」的保護擋下。
                        item = materialize_monthly_revenue_slice(
                            root=root, db=registry.db, source_document_id=document.document_id,
                            symbol=parsed.ticker, year_month=period, revenue=parsed.revenue,
                            yoy_pct=parsed.yoy, mom_pct=parsed.mom, cumulative=parsed.cum_revenue,
                            cum_yoy_pct=parsed.cum_yoy, source_url=url, retrieved_at=document.retrieved_at,
                            allow_stale_overwrite=True)
                        yield_to_other_writers()
                        if item.status not in {'ok', 'reused'}:
                            raise ValueError(f'{parsed.ticker} {period}: {item.status} {item.error}')
                        _merge_revenue_cache(root, parsed)
                        result['changes'].append({
                            'symbol': parsed.ticker, 'period': period, 'market': market, 'fields': changed,
                            'old_revenue': old[0], 'new_revenue': parsed.revenue,
                            'old_cumulative': old[1], 'new_cumulative': parsed.cum_revenue,
                            'source_document_id': document.document_id})
                    result['done'].append(key)
                except Exception as exc:
                    result['errors'].append({'period': period, 'market': market,
                                             'error': f'{type(exc).__name__}: {exc}'})
    return result


def _merge_revenue_cache(root: Path, parsed) -> None:
    """data/fundamentals/<代號>/monthly_revenue.json 已有的話，同一個月也換成更正後的數字。"""
    path = Path(root) / 'data/fundamentals' / parsed.ticker / 'monthly_revenue.json'
    if not path.exists():
        return
    try:
        previous = json.loads(path.read_text(encoding='utf-8'))
        merged = {f"{row['year']:04d}-{row['month']:02d}": row for row in previous}
    except (OSError, ValueError, KeyError, TypeError):
        return      # 快取壞掉不影響資料庫的更正；下次每日抓取會重建
    merged[f'{parsed.year:04d}-{parsed.month:02d}'] = asdict(parsed)
    atomic_json(path, [merged[k] for k in sorted(merged)])


def revenue_refresh_months(today) -> list[str]:
    """今天該重抓的月份：申報期限（含緩衝）已過的最新一個月，往前共 REVENUE_REFRESH_MONTHS 個月。"""
    from bot.data_freshness import latest_due_revenue_month
    year, month = map(int, latest_due_revenue_month(today).split('-'))
    last = year * 12 + month - 1
    return [f'{n // 12:04d}-{n % 12 + 1:02d}' for n in range(last - REVENUE_REFRESH_MONTHS + 1, last + 1)]


def format_revenue_change(change: dict) -> str:
    def amount(value):
        return '無' if value is None else f'{float(value):,.0f}'
    text = f"{change['symbol']} {change['period']} 營收 {amount(change.get('old_revenue'))}→{amount(change.get('new_revenue'))}"
    if 'revenue' not in (change.get('fields') or ['revenue']):
        text += f"（營收沒變，更正的是 {'、'.join(change['fields'])}）"
    return text


def refresh_revenue_corrections(root: Path, *, now=None, session=None, sleep=None,
                                delay_seconds=REVENUE_REFRESH_DELAY_SECONDS, retries=REVENUE_REFRESH_RETRIES):
    """每日收集的「月營收更正重抓」：每個申報期（每月 12 日起）第一次執行時重抓前兩個月，做完就記在標記檔。

    公司事後更正舊月份的營收時，每日流程（OpenAPI 只有最新一個月）不會更新；這一步用 MOPS 全市場彙總檔
    補上。同一期已做完就不連線；有月份／市場失敗時回 status=failed，下次執行只重試沒做完的。
    """
    from bot.utils import get_logger, now_tw
    log = get_logger('revenue_refresh')
    root = Path(root)
    now = now or now_tw()
    months = revenue_refresh_months(now.date())
    cycle = months[-1]
    wanted = [f'{month}:{market}' for month in months for market in ('sii', 'otc')]
    path = root / REVENUE_REFRESH_STATE_REL
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict) or state.get('cycle') != cycle:
        state = {'cycle': cycle, 'months': months, 'done': [], 'changes': []}
    done = [key for key in state.get('done') or [] if key in wanted]
    summary = {'cycle': cycle, 'months': months, 'collected_at': now.isoformat()}
    if len(done) == len(wanted):
        return {**summary, 'status': 'ok', 'skipped': 'already_done', 'completed_at': state.get('completed_at'),
                'overwritten': len(state.get('changes') or [])}
    result = refresh_market_revenue(root, months, session=session, delay_seconds=delay_seconds,
                                    retries=retries, sleep=sleep, skip=done)
    done = [key for key in wanted if key in set(done) | set(result['done'])]
    changes = (list(state.get('changes') or []) + result['changes'])[-REVENUE_REFRESH_KEEP_CHANGES:]
    state.update(done=done, changes=changes, attempted_at=now.isoformat(),
                 errors=result['errors'])
    complete = len(done) == len(wanted)
    if complete:
        state['completed_at'] = now.isoformat()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(path, state)
    sample = [format_revenue_change(change) for change in result['changes'][:REVENUE_REFRESH_LOG_ROWS]]
    more = len(result['changes']) - len(sample)
    log.info('月營收更正重抓 %s：比對 %d 列，覆寫 %d 列%s%s；資料庫沒有的 %d 列不新增；完成 %d/%d',
             '、'.join(months), result['compared'], len(result['changes']),
             '：' + '；'.join(sample) if sample else '', f'（另有 {more} 列，見 {REVENUE_REFRESH_STATE_REL}）' if more > 0 else '',
             result['not_in_db'], len(done), len(wanted))
    for error in result['errors']:
        log.warning('月營收更正重抓 %s %s 失敗：%s', error['period'], error['market'], error['error'])
    out = {**summary, 'status': 'ok' if complete else 'failed', 'compared': result['compared'],
           'overwritten': len(result['changes']), 'not_in_db': result['not_in_db'],
           'sample': sample, 'done': done}
    if not complete:
        out['error'] = '；'.join(f"{e['period']} {e['market']}: {e['error']}" for e in result['errors']) or 'incomplete'
    return out


def load_symbols_file(path: Path) -> list[str]:
    """JSON（lowprice_universe 的輸出，取 rows 的所有代號，不只通過流動性的；也接受 config 名單檔的 symbols 鍵）或純文字一行一個代號。"""
    text = Path(path).read_text(encoding='utf-8-sig')
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict):
        if data.get('rows') is not None:
            symbols = [str(row['symbol']).strip() for row in data['rows']]
        else:  # config/*_universe.json：symbols 元素可能是字串或含 symbol 的物件
            symbols = [str(row.get('symbol') if isinstance(row, dict) else row).strip()
                       for row in data.get('symbols') or []]
    elif isinstance(data, list):
        symbols = [str(row.get('symbol') if isinstance(row, dict) else row).strip() for row in data]
    else:
        symbols = [line.split('#', 1)[0].strip() for line in text.splitlines()]
    symbols = list(dict.fromkeys(s for s in symbols if s))
    if not symbols:
        raise ValueError(f'no symbols in {path}')
    return symbols


def main(argv=None):
    from bot.cli_encoding import configure_console
    configure_console()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path.cwd())
    chosen = parser.add_mutually_exclusive_group(required=True)
    chosen.add_argument('--symbols', help='Comma-separated company symbols')
    chosen.add_argument('--symbols-file', type=Path,
                        help='data/lowprice_universe/latest.json (all rows) or a text file with one symbol per line')
    parser.add_argument('--start', required=True)
    parser.add_argument('--end', required=True)
    parser.add_argument('--refresh', action='store_true')
    parser.add_argument('--keep-existing', action='store_true',
                        help='Do not rewrite company periods already in the database; only fill gaps')
    parser.add_argument('--quarterly-end', help='Explicit last required quarterly period, e.g. 2026Q2')
    parser.add_argument('--delay-seconds', type=float, default=3.0)
    parser.add_argument('--retries', type=int, default=3)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--allow-missing', action='store_true',
                        help='Record company periods without data (before listing, after delisting) in missing, not errors')
    args = parser.parse_args(argv)
    symbols = load_symbols_file(args.symbols_file) if args.symbols_file else args.symbols.split(',')
    result = backfill_history(args.root.resolve(), symbols, args.start, args.end,
                              refresh=args.refresh, quarterly_end=args.quarterly_end,
                              delay_seconds=args.delay_seconds, retries=args.retries,
                              progress=lambda row: print(json.dumps(row), flush=True),
                              allow_missing=args.allow_missing, keep_existing=args.keep_existing)
    atomic_json(args.output, result)
    summary = {'complete': result['complete'], 'monthly': len(result['monthly']),
               'quarterly': len(result['quarterly']), 'errors': result['errors']}
    if args.allow_missing:
        summary['missing'] = len(result['missing'])
    if args.keep_existing:
        summary['kept'] = len(result['kept'])
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if result['complete'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
