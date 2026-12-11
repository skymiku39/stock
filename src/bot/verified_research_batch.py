"""Resumable, serial research of an exact backlog using replayed official rows."""
import argparse
import csv
import hashlib
import io
import json
from pathlib import Path
from urllib.parse import urlparse

from bot.evidence import make_evidence, persist_evidence_items
from bot.source_registry import SourceRegistry, resolve_source_document_path
from bot.utils import now_tw
from bot.research_symbols import sec_symbol, supported_ticker


def write_json(path, value):
    from bot.runtime_state import atomic_json
    atomic_json(path, value)


def model_view(batch):
    """Payload sent to the model. Only evidence_id and row are kept per source:
    the model copies values from row, and validate_report matches on evidence_id.
    Wrapper metadata (ids, hashes, urls, cutoffs) stays in the stored inputs.json."""
    view = []
    for item in batch:
        clean = {k: v for k, v in item.items() if k != 'sources'}
        clean['sources'] = [{'evidence_id': s['evidence_id'], 'row': s['row']} for s in item['sources']]
        view.append(clean)
    return view


def dedupe_sec_issuers(foreign, inputs, exclusions):
    """Research one input per SEC issuer: 'TSM' and 'TSM US' share a symbol."""
    kept = {}
    for ticker in foreign:
        symbol = sec_symbol(ticker)
        if symbol is None or not inputs.get(ticker):
            continue
        if symbol in kept:
            inputs[ticker] = []
            exclusions.append({'ticker': ticker, 'duplicate_of': kept[symbol],
                               'reason': f'same SEC issuer as {kept[symbol]}; researched once'})
        else:
            kept[symbol] = ticker


def backlog(run):
    batch = run.get('auto_research_batch', {})
    selected = set(batch.get('selected_tickers', [])) - set(batch.get('no_result_tickers', []))
    selected = {t for t in selected if not any(str(error).startswith(f'auto_research_{t}:') for error in run.get('errors', []))}
    return list(dict.fromkeys(t for t in run['focus_tickers'] if t not in selected))


def matching_rows(raw, ticker):
    if not isinstance(raw, list):
        return []
    keys = ('公司代號', '證券代號', 'Code', 'SecuritiesCompanyCode')
    return [r for r in raw if isinstance(r, dict) and
            any(str(r.get(k, '')).strip() == ticker for k in keys)]


def company_rows(source, content):
    if source.source.startswith(('monthly_revenue_history_', 'quarterly_financials_history_')) or source.source in {'monthly_revenue_comparative', 'issuer_quarterly_pdf'}:
        from bot.financial_history import source_rows
        return source_rows(source, content)
    if source.source == 'dividend_tpex' and source.mime_type == 'text/csv':
        reader = csv.DictReader(io.StringIO(content.decode('utf-8-sig')), strict=True)
        if not reader.fieldnames or '公司代號' not in reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise ValueError('invalid official dividend CSV headers')
        rows = list(reader)
        if any(None in row or any(v is None for v in row.values()) for row in rows):
            raise ValueError('invalid official dividend CSV row width')
        return rows
    return json.loads(content)


def _financial_period(row):
    if row.get('資料年月'):
        return str(row['資料年月'])
    if '季別' in row or 'Season' in row:
        return str(row.get('年度', row.get('Year', ''))) + 'Q' + str(row.get('季別', row.get('Season', '')))
    return str(row.get('股利年度') or row.get('股利所屬年(季)度') or row.get('股利所屬年度') or '')


def collect(root, tickers):
    result = {t: [] for t in tickers}
    excluded = []
    with SourceRegistry(root) as registry:
        rows = registry.db.conn.execute(
            "SELECT * FROM source_documents WHERE source LIKE 'monthly_revenue_%' "
            "OR source LIKE 'valuation_%' OR source LIKE 'quarterly_financials_%' "
            "OR source LIKE 'dividend_%' ORDER BY retrieved_at DESC, document_id"
        ).fetchall()
        seen, periods = set(), {}
        for row in rows:
            historical = row['source'] in seen
            # Keep comparable financial history; daily valuation uses its
            # latest snapshot. Bound input size to twelve observed periods.
            if historical and row['source'].startswith('valuation_'):
                continue
            source = registry.db.get_source_document(row['document_id'])
            try:
                if urlparse(source.url).hostname not in {'openapi.twse.com.tw', 'www.tpex.org.tw', 'mopsfin.twse.com.tw', 'mopsov.twse.com.tw'}:
                    raise ValueError('unsupported official source host')
                if source.quality_status not in {'ok', 'partial'}:
                    continue
                content = resolve_source_document_path(root, source).read_bytes()
                if hashlib.sha256(content).hexdigest() != source.content_hash:
                    raise ValueError('raw hash mismatch')
                raw = company_rows(source, content)
                seen.add(row['source'])
                for ticker in tickers:
                    prior_periods = periods.setdefault((source.source, ticker), set())
                    current_periods = set()
                    for record in matching_rows(raw, ticker):
                        period = _financial_period(record)
                        if period in prior_periods or (historical and not period):
                            continue
                        if period not in current_periods and len(prior_periods | current_periods) >= 12:
                            continue
                        current_periods.add(period)
                        # Keep the exact original values and their original period labels.
                        encoded = json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False)
                        packet = make_evidence('official_company_row', source=source.source,
                            source_ref=source.document_id + ':' + ticker + ':' + hashlib.sha256(encoded.encode()).hexdigest(),
                            title=ticker + ' official source row', url=source.url,
                            excerpt=encoded, as_of=source.as_of, retrieved_at=source.retrieved_at,
                            source_document_id=source.document_id, quality_status=source.quality_status,
                            provenance_status='exact')
                        persist_evidence_items(registry.db, [packet])
                        result[ticker].append({'evidence_id': packet['id'], 'source_document_id': source.document_id,
                            'sha256': source.content_hash, 'url': source.url, 'retrieved_at': source.retrieved_at,
                            'row': record, 'historical': historical})
                    prior_periods.update(current_periods)
            except (ValueError, OSError, TypeError, csv.Error) as exc:
                excluded.append({'source_document_id': source.document_id, 'reason': str(exc)})
    return result, excluded


def validate_report(report, item):
    from bot.research_analysis import validate_analysis
    if not isinstance(report, dict) or report.get('ticker') != item['ticker']:
        raise ValueError('ticker mismatch')
    validate_analysis(report, item)
    if not isinstance(report.get('summary'), str) or not report['summary'].strip():
        raise ValueError('missing summary')
    if not isinstance(report.get('limitations'), list) or not report['limitations']:
        raise ValueError('missing limitations')
    observations = report.get('observations')
    if not isinstance(observations, list) or not observations:
        raise ValueError('missing observations')
    sources = {s['evidence_id']: s['row'] for s in item['sources']}
    for observation in observations:
        row = sources.get(observation.get('evidence_id'), {})
        field = observation.get('field')
        if field not in row or json.dumps(row[field], ensure_ascii=False) != json.dumps(observation.get('value'), ensure_ascii=False):
            raise ValueError('observation is not an exact source field')


def revalidate(root, items):
    from bot.research_analysis import analyze
    with SourceRegistry(root) as registry:
        for item in items:
            if 'analysis' in item and item['analysis'] != analyze(item):
                raise ValueError('input calculations do not match the source rows')
            for entry in item['sources']:
                if entry.get('format'):
                    from bot.foreign_research_sources import validate_entry
                    validate_entry(root, registry.db, item['ticker'], entry)
                    continue
                source = registry.db.get_source_document(entry['source_document_id'])
                if source is None or source.quality_status not in {'ok', 'partial'}:
                    raise ValueError('source became unavailable')
                raw = resolve_source_document_path(root, source).read_bytes()
                if hashlib.sha256(raw).hexdigest() != entry['sha256'] or source.content_hash != entry['sha256']:
                    raise ValueError('source changed before model call')
                if entry['row'] not in matching_rows(company_rows(source, raw), item['ticker']):
                    raise ValueError('company row changed before model call')


def _main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, default=Path.cwd())
    parser.add_argument('--source-run')
    parser.add_argument('--tickers', nargs='+', help='Explicit ticker list; quote foreign symbols with market suffix')
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--refresh-sources', action='store_true')
    parser.add_argument('--require-collected-today', action='store_true')
    parser.add_argument('--selected-only', action='store_true', help='Respect the daily scheduler ticker budget')
    parser.add_argument('--max-attempts', type=int, default=2)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--foreign', action='store_true', help='Research the exact previously excluded foreign backlog')
    parser.add_argument('--batch-size', type=int, default=8)
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if not 1 <= args.batch_size <= 12:
        parser.error('batch size must be between 1 and 12')
    if args.tickers:
        tickers = list(dict.fromkeys(args.tickers))
    elif args.source_run:
        if Path(args.source_run).name != args.source_run:
            parser.error('source run must be a directory name')
        original = json.loads((root / 'data/pipeline_runs' / args.source_run / 'run.json').read_text(encoding='utf-8'))
        tickers = backlog(original)
        # A selected foreign ticker may have failed the domestic adapter.
        tickers = list(dict.fromkeys(tickers + [t for t in original['focus_tickers'] if ' ' in t]))
        if args.selected_only:
            batch = original.get('auto_research_batch', {})
            missing = set(backlog(original))
            tickers = [t for t in batch.get('selected_tickers', []) if ' ' in t or t in missing]
    else:
        parser.error('provide --source-run or --tickers')
    if any(not supported_ticker(t) for t in tickers):
        parser.error('invalid ticker or market suffix')
    if args.foreign:
        tickers = [t for t in tickers if ' ' in t or sec_symbol(t)]
    out = args.output_dir or root / 'data/verified_research_batches' / (args.source_run or 'explicit') / ('automated-foreign' if args.foreign else 'automated') / now_tw().date().isoformat()
    if not out.is_absolute():
        out = root / out
    attempt_id = now_tw().strftime('%Y%m%d_%H%M%S_%f')
    if (out / 'status.json').exists():
        previous = json.loads((out / 'status.json').read_text(encoding='utf-8'))
        write_json(out / 'attempts' / (attempt_id + '-previous-status.json'), previous)
    if (out / 'verification-summary.json').exists():
        previous_summary = json.loads((out / 'verification-summary.json').read_text(encoding='utf-8'))
        write_json(out / 'attempts' / (attempt_id + '-previous-verification.json'), previous_summary)
    # A crash during collection must not leave yesterday's success as the
    # current attempt's status. Prior accepted results remain in attempts/.
    collecting = {'requested': len(tickers), 'complete': False, 'phase': 'collecting',
                  'started_at': now_tw().isoformat(), 'results': {t: {'status': 'pending'} for t in tickers}}
    write_json(out / 'status.json', collecting)
    write_json(out / 'verification-summary.json', collecting)
    foreign = [t for t in tickers if ' ' in t or sec_symbol(t)]
    inputs, exclusions = collect(root, [t for t in tickers if t not in foreign])
    funds = [t for t in tickers if t.startswith('00') and t.isdigit() and not inputs.get(t)]
    if funds:
        from bot.etf_research_sources import collect as collect_funds
        fund_inputs, fund_exclusions = collect_funds(root, funds)
        inputs.update(fund_inputs)
        exclusions.extend(fund_exclusions)
    if foreign:
        from bot.foreign_research_sources import collect as collect_foreign
        foreign_inputs, foreign_exclusions = collect_foreign(root, foreign, refresh=args.refresh_sources)
        inputs.update(foreign_inputs)
        exclusions.extend(foreign_exclusions)
        dedupe_sec_issuers(foreign, inputs, exclusions)
    if args.require_collected_today:
        from datetime import datetime
        with SourceRegistry(root) as registry:
            for ticker, entries in inputs.items():
                fresh = []
                sources = {e['source_document_id']: registry.db.get_source_document(e['source_document_id']) for e in entries}
                fresh_source_names = set()
                for source in sources.values():
                    try:
                        ts = datetime.fromisoformat(source.retrieved_at)
                        if ts.tzinfo and ts.astimezone(now_tw().tzinfo).date() == now_tw().date():
                            fresh_source_names.add(source.source)
                    except (ValueError, AttributeError, TypeError):
                        pass
                for entry in entries:
                    source = sources[entry['source_document_id']]
                    try:
                        retrieved = datetime.fromisoformat(source.retrieved_at)
                        if retrieved.tzinfo is None:
                            raise ValueError('retrieval timezone missing')
                        if (retrieved.astimezone(now_tw().tzinfo).date() != now_tw().date()
                                and not (entry.get('historical') and source.source in fresh_source_names)):
                            raise ValueError('not collected today')
                        fresh.append(entry)
                    except (ValueError, AttributeError, TypeError) as exc:
                        exclusions.append({'ticker': ticker, 'reason': str(exc),
                                           'source_document_id': entry['source_document_id']})
                inputs[ticker] = fresh
    state = {'source_run': args.source_run, 'requested': len(tickers), 'started_at': now_tw().isoformat(),
             'scope': 'official financial and valuation rows; ETF fund profiles and historical daily prices are not company financial statements; model conclusions unverified',
             'source_exclusions': exclusions, 'results': {}}
    from bot.verified_research_audit import verify_saved, summarize
    cache = root / 'data/verified_research_cache' / now_tw().date().isoformat()
    pending = []
    prepared = []
    from bot.research_analysis import analyze
    for ticker in tickers:
        item = {'ticker': ticker, 'sources': inputs[ticker]}
        if ticker in funds:
            item['asset_class'] = 'ETF; fund profile and historical price only, no corporate financial statements'
        item['analysis'] = analyze(item)
        if item['sources']:
            prepared.append(item)
        saved = out / 'reports' / (ticker + '.json')
        if not item['sources']:
            reasons = list(dict.fromkeys(e['reason'] for e in exclusions if e.get('ticker') == ticker))
            state['results'][ticker] = {'status': 'excluded',
                'reason': '; '.join(reasons) if reasons else 'no verifiable official company row; no model call'}
        else:
            try:
                candidate = saved if saved.exists() else cache / (ticker + '.json')
                report = json.loads(candidate.read_text(encoding='utf-8'))
                verify_saved(root, report, item)
                if candidate != saved:
                    write_json(saved, report)
                write_json(cache / (ticker + '.json'), report)
                state['results'][ticker] = {'status': 'completed', 'reused': True,
                                            'evidence_count': len(item['sources'])}
            except (OSError, ValueError, TypeError, AttributeError, KeyError):
                pending.append(item)
                state['results'][ticker] = {'status': 'pending'}
        if saved.exists() and state['results'][ticker]['status'] != 'completed':
            archived = out / 'attempts' / attempt_id / 'reports' / saved.name
            archived.parent.mkdir(parents=True, exist_ok=True)
            saved.replace(archived)
    write_json(out / 'inputs.json', prepared)
    write_json(out / 'status.json', state)
    summarize(root, out, state)
    reused = sum(r['status'] == 'completed' for r in state['results'].values())
    excluded_count = sum(r['status'] == 'excluded' for r in state['results'].values())
    print(f'Requested {len(tickers)}; pending {len(pending)}; reused {reused}; excluded {excluded_count}', flush=True)
    if not args.execute or not pending:
        summary = summarize(root, out, state)
        if any(r['status'] == 'verification_failed' for r in state['results'].values()):
            return 2
        return 3 if excluded_count or (args.execute and not summary['complete']) else 0
    from bot.config import Settings
    from bot.llm_analyzer import GeminiClient, gemini_call, extract_json
    settings = Settings(_env_file=str(root / '.env'))
    client = GeminiClient(api_key=settings.gemini_api_key, model=settings.gemini_model, settings=settings, root=root)
    if not client.enabled:
        for item in pending:
            state['results'][item['ticker']] = {'status': 'failed', 'reason': 'model unavailable'}
        summarize(root, out, state)
        return 2
    for offset in range(0, len(pending), args.batch_size):
        batch = pending[offset:offset + args.batch_size]
        batch_id = str(offset // args.batch_size + 1).zfill(3)
        try:
            revalidate(root, batch)
            variables = {'inputs_json': json.dumps(model_view(batch), ensure_ascii=False, allow_nan=False)}
            with SourceRegistry(root) as registry:
                receipt = registry.capture_document('verified_research_input', json.dumps(variables, ensure_ascii=False),
                    source_ref=(args.source_run or 'explicit') + ':' + attempt_id + ':' + batch_id, suffix='json', kind='llm_input_snapshot')
            evidence_ids = [s['evidence_id'] for item in batch for s in item['sources']]
            raw, info = gemini_call('verified_research_batch', client=client, root=root,
                metadata={'task': 'verified_research_batch', 'evidence_ids': evidence_ids,
                    'input_source_document_id': receipt.document_id}, **variables)
            write_json(out / ('response-' + attempt_id + '-' + batch_id + '.json'), {'raw': raw, 'info': info})
            if info.get('deferred') or info.get('error_kind') in {'quota', 'authentication', 'provider'}:
                for item in pending[offset:]:
                    state['results'][item['ticker']] = {'status': 'blocked', 'reason': str(info.get('error', 'model paused')),
                        'input_fingerprint': item['analysis']['input_fingerprint'], 'next_retry_at': info.get('next_retry_at')}
                state['model_blocked'] = True
                state['updated_at'] = now_tw().isoformat()
                write_json(out / 'status.json', state)
                break
            parsed = extract_json(raw or '')
            reports = parsed.get('reports', []) if isinstance(parsed, dict) else []
            revalidate(root, batch)
            for item in batch:
                matches = [r for r in reports if isinstance(r, dict) and r.get('ticker') == item['ticker']]
                try:
                    if len(matches) != 1:
                        raise ValueError('missing or duplicate ticker output')
                    validate_report(matches[0], item)
                    report = {**matches[0], 'input': item, 'input_receipt': receipt.document_id,
                              'analysis': item['analysis'], 'conclusions_verified': False,
                              'scope': state['scope'], 'generated_at': now_tw().isoformat()}
                    verify_saved(root, report, item)
                    write_json(out / 'reports' / (item['ticker'] + '.json'), report)
                    write_json(cache / (item['ticker'] + '.json'), report)
                    state['results'][item['ticker']] = {'status': 'completed', 'evidence_count': len(item['sources'])}
                except (ValueError, TypeError, AttributeError, KeyError, OSError) as exc:
                    state['results'][item['ticker']] = {'status': 'rejected_output', 'reason': str(exc)}
        except Exception as exc:
            for item in batch:
                state['results'][item['ticker']] = {'status': 'failed', 'reason': str(exc)}
        state['updated_at'] = now_tw().isoformat()
        write_json(out / 'status.json', state)
        print(f'Batch {batch_id}: ' + str({i['ticker']: state['results'][i['ticker']]['status'] for i in batch}), flush=True)
    state['ended_at'] = now_tw().isoformat()
    write_json(out / 'status.json', state)
    summary = summarize(root, out, state)
    if any(r['status'] in {'failed', 'rejected_output', 'verification_failed'} for r in state['results'].values()):
        return 2
    return 0 if summary['complete'] else 3


def main(argv=None):
    import sys
    argv = list(sys.argv[1:] if argv is None else argv)
    if '--help' in argv or '-h' in argv:
        return _main(argv)
    from bot.verified_research_audit import exclusive_run
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('--root', type=Path, default=Path.cwd())
    parser.add_argument('--max-attempts', type=int, default=2)
    args, _ = parser.parse_known_args(argv)
    if not 1 <= args.max_attempts <= 3:
        parser.error('max attempts must be between 1 and 3')
    try:
        with exclusive_run(args.root.resolve()):
            for attempt in range(args.max_attempts):
                result = _main(argv)
                if result != 2:
                    return result
            return result
    except RuntimeError as exc:
        if str(exc) != 'another verified research process is running':
            raise
        print(str(exc), file=sys.stderr)
        return 4


if __name__ == '__main__':
    raise SystemExit(main())
