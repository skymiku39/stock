"""Resumable, serial research of an exact backlog using replayed official rows."""
import argparse
import csv
import hashlib
import io
import json
import re
from pathlib import Path
from urllib.parse import urlparse

from bot.evidence import make_evidence, persist_evidence_items
from bot.prompt_inputs import complete_summary, dumps, research_view, restore_observations, sent_evidence_ids
from bot.source_registry import SourceRegistry, resolve_source_document_path
from bot.utils import now_tw
from bot.research_symbols import sec_symbol, supported_ticker


# 每批結束後呼叫 on_batch(state)。每日研究用它把進度寫回當天的 status.json；
# 用模組屬性而不是 main() 的參數，命令列介面與既有呼叫端都不用改。
on_batch = None


def write_json(path, value):
    from bot.runtime_state import atomic_json
    atomic_json(path, value)


# 同一份輸入（同一個輸入指紋）當天被驗證拒收滿這個次數後，停到隔天，不再送給模型。
# 一輪內的立即重試（--max-attempts）也算次數；資料更新（指紋改變）或換日後重新計數。
REJECTED_OUTPUT_DAILY_LIMIT = 2
REJECTED_COUNTS_FILE = 'rejected-output-counts.json'
# 同一檔當天不分輸入指紋的拒收總上限。為什麼另外要有這個：0050 的輸入每一輪都不同（指紋一直變），
# 上面那個「同一份輸入」的上限永遠數不到 2——2026-12-21 它被拒收 42 次（每次都是
# stored evidence does not match the original model input），當天 96 次模型呼叫裡 40 次是它重送。
# 4 次＝容許資料更新兩次、每次立即重試一次。
TICKER_REJECTED_DAILY_LIMIT = 4
# 同一份輸入當天「失敗」（整批被模型拒答、輸出在 max_tokens 截斷、執行例外）滿這個次數後，同樣停到隔天。
# 整批失敗時該批每一檔各計一次。模型被擋（blocked：服務不可用、限流、熔斷）不計入——那不是這份輸入的問題。
# 次數記在同一個計數檔、同一筆紀錄的 failed_count 欄位（舊檔沒有這個欄位，當成 0）。
FAILED_OUTPUT_DAILY_LIMIT = 3


def load_rejected_counts(out, today):
    """讀輸出目錄裡當天的拒收次數：{標的: {輸入指紋: {'count': n, 'last_reason': ...}}}。

    檔案不存在或是別天的 → 空的。檔案損毀 → 當成 0 並印警告：最壞只是每檔多送
    REJECTED_OUTPUT_DAILY_LIMIT 次；反過來當成「已達上限」會讓一個壞檔停掉整天的研究。
    """
    path = Path(out) / REJECTED_COUNTS_FILE
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if data.get('date') != today:
            return {}
        counts = data['counts']
        for entries in counts.values():
            for entry in entries.values():
                for value in (entry['count'], entry.get('failed_count', 0)):
                    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                        raise ValueError('count is not a non-negative integer')
        return counts
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f'WARNING: {path} unreadable ({type(exc).__name__}: {exc}); '
              'rejected-output counts restart from 0', flush=True)
        return {}


def rejected_entry(counts, ticker, fingerprint):
    return counts.get(ticker, {}).get(fingerprint, {'count': 0})


def local_database_busy(exc):
    """本機 SQLite 被別的行程鎖住（等了 busy timeout 還拿不到）。"""
    import sqlite3
    return isinstance(exc, sqlite3.OperationalError) and any(w in str(exc).lower() for w in ('locked', 'busy'))


def rejected_total(counts, ticker):
    """這一檔當天各份輸入被拒收的次數合計。"""
    return sum(entry.get('count', 0) for entry in counts.get(ticker, {}).values())


def capped_ticker_result(counts, ticker):
    """不分輸入、當天拒收總次數已達上限的結果；欄位與 capped_result 相同。"""
    entries = sorted(counts.get(ticker, {}).values(), key=lambda e: str(e.get('last_rejected_at') or ''))
    reason = str(entries[-1].get('last_reason') or 'rejected output') if entries else 'rejected output'
    total = rejected_total(counts, ticker)
    return {'status': 'rejected_output', 'capped': True, 'rejected_today': total,
            'reason': f"{reason}；當天不同輸入合計已拒收 {total} 次，停到隔天"}


class ModelOutputFailure(ValueError):
    """模型這一次的輸出本身不能用（拒答、在 max_tokens 截斷）：換模型重送有機會改善。"""


def record_rejection(out, today, counts, ticker, fingerprint, reason, model_fault=False):
    """記一次拒收並立刻寫檔（行程中斷也不會少算）；回傳這份輸入當天累計的次數。

    model_fault：這次是模型寫的內容不合格（不是本機的來源稽核對不上）；重送時據此升級模型。
    """
    entry = counts.setdefault(ticker, {}).setdefault(fingerprint, {'count': 0})
    entry.update(count=entry['count'] + 1, last_reason=reason, last_rejected_at=now_tw().isoformat())
    if model_fault:
        entry['model_fault'] = True
    try:
        write_json(Path(out) / REJECTED_COUNTS_FILE,
                   {'date': today, 'limit': REJECTED_OUTPUT_DAILY_LIMIT, 'counts': counts})
    except OSError as exc:  # 寫不進去只影響之後的行程；這個行程內仍照記憶體裡的次數
        print(f'WARNING: cannot write {REJECTED_COUNTS_FILE}: {exc}', flush=True)
    return entry['count']


def record_failure(out, today, counts, ticker, fingerprint, reason, model_fault=False):
    """記一次失敗（拒答、截斷、執行例外）並立刻寫檔；回傳這份輸入當天累計的失敗次數。

    model_fault：拒答或截斷（模型的輸出不能用）；本機的執行例外不算。重送時據此升級模型。
    """
    entry = counts.setdefault(ticker, {}).setdefault(fingerprint, {'count': 0})
    entry.update(failed_count=entry.get('failed_count', 0) + 1, last_failed_reason=reason,
                 last_failed_at=now_tw().isoformat())
    if model_fault:
        entry['model_fault'] = True
    try:
        write_json(Path(out) / REJECTED_COUNTS_FILE,
                   {'date': today, 'limit': REJECTED_OUTPUT_DAILY_LIMIT, 'counts': counts})
    except OSError as exc:
        print(f'WARNING: cannot write {REJECTED_COUNTS_FILE}: {exc}', flush=True)
    return entry['failed_count']


def capped_failure(entry):
    """失敗已達上限的結果：沿用 failed，另外標 capped，呼叫端據此不重送、不當成失敗重試。"""
    reason = str(entry.get('last_failed_reason') or 'failed')
    count = entry.get('failed_count', 0)
    return {'status': 'failed', 'capped': True, 'failed_today': count,
            'reason': f"{reason}；當天已失敗 {count} 次，停到隔天"}


def capped_result(entry):
    """已達上限的結果：沿用 rejected_output，另外標 capped，呼叫端據此不重送、不當成失敗重試。"""
    reason = str(entry.get('last_reason') or 'rejected output')
    return {'status': 'rejected_output', 'capped': True, 'rejected_today': entry['count'],
            'reason': f"{reason}；當天已拒收 {entry['count']} 次，停到隔天"}


def model_view_v1(batch):
    """2026-12-11 版的送出內容。舊的輸入收據是用它存的，稽核時仍要認得。"""
    view = []
    for item in batch:
        clean = {k: v for k, v in item.items() if k != 'sources'}
        clean['sources'] = [{'evidence_id': s['evidence_id'], 'row': s['row']} for s in item['sources']]
        view.append(clean)
    return view


# SEC 列裡對摘要沒有用、模型也不該引用的識別欄位
SEC_ROW_DROP = ('accn', 'CIK', 'taxonomy')
# 月營收比較 → row 裡交易所已給的同一個百分比欄位；row 有這欄時比較就是重複
MONTHLY_PCT_FIELD = {'month_over_month': '營業收入-上月比較增減(%)',
                     'year_over_year': '營業收入-去年同月增減(%)'}
ANALYSIS_DROP = ('version', 'input_fingerprint')


def _sec_issuer(sources):
    names = {s['row'].get('issuer') for s in sources if s.get('format') == 'sec_fact'}
    return names.pop() if len(names) == 1 and None not in names else None


def _view_row(source, issuer):
    row = source['row']
    if source.get('format') != 'sec_fact':
        return row
    drop = SEC_ROW_DROP + (('issuer',) if issuer is not None else ())
    return {k: v for k, v in row.items() if k not in drop}


def _view_analysis(analysis, sources):
    rows = {s['evidence_id']: s['row'] for s in sources}
    out = {k: v for k, v in analysis.items() if k not in ANALYSIS_DROP}
    comparisons = []
    for comparison in analysis.get('comparisons', []):
        if comparison.get('metric') == 'monthly_revenue':
            field = MONTHLY_PCT_FIELD.get(comparison.get('comparison'))
            ids = comparison.get('evidence_ids') or []
            if field and ids and all(field in rows.get(i, {}) for i in ids):
                continue
        if isinstance(comparison.get('change_pct'), float):
            comparison = {**comparison, 'change_pct': round(comparison['change_pct'], 2)}
        comparisons.append(comparison)
    if 'comparisons' in analysis:
        out['comparisons'] = comparisons
    return out


def model_view_v2(batch):
    """2026-12-16 版的送出內容（舊的輸入收據用它存的，稽核時仍要認得）。

    Only evidence_id and row are kept per source:
    the model copies values from row, and validate_report matches on evidence_id.
    Wrapper metadata (ids, hashes, urls, cutoffs) stays in the stored inputs.json.

    2026-12-16 再瘦身（12-15 的 56 次呼叫共 383 萬字）：
    - 月營收的月增、年增比較拿掉（row 已有交易所公布的同一個百分比，1,000 筆全都有）；
    - SEC 列去掉 accn、CIK、taxonomy；同一檔的 issuer 都相同時只在 item 上放一次；
    - analysis 去掉 version、input_fingerprint；change_pct 取兩位。
    完整的 item（含 analysis）仍存在 inputs.json，驗證與稽核都用完整版。
    """
    view = []
    for item in batch:
        sources = item['sources']
        issuer = _sec_issuer(sources)
        clean = {k: v for k, v in item.items() if k not in ('sources', 'analysis')}
        if issuer is not None:
            clean['issuer'] = issuer
        if 'analysis' in item:
            clean['analysis'] = _view_analysis(item['analysis'], sources)
        clean['sources'] = [{'evidence_id': s['evidence_id'], 'row': _view_row(s, issuer)} for s in sources]
        view.append(clean)
    return view


def model_view(batch):
    """送給模型的內容（2026-12-24 起）：每種資料只給需要的欄位與最近幾期，合成表格。

    欄位、期數與短代號的規則都在 ``bot.prompt_inputs``。完整的 item 仍存在 inputs.json，
    驗證與稽核都用完整版；模型引用的短代號由 ``restore_observations`` 換回 evidence_id。
    """
    return [research_view(item) for item in batch]


def input_payload(batch):
    """一批的送出內容：（prompt 變數, 輸入收據, 實際送出的 evidence_id）。

    收據另外記 evidence_ids：送出內容裡只有短代號，批次結果晚回來時要靠它連結來源。
    """
    variables = {'inputs_json': dumps(model_view(batch))}
    evidence_ids = [e for item in batch for e in sent_evidence_ids(item)]
    receipt = json.dumps({**variables, 'evidence_ids': evidence_ids}, ensure_ascii=False)
    return variables, receipt, evidence_ids


# 稽核時接受的送出版本：新的在前
MODEL_VIEWS = (model_view, model_view_v2, model_view_v1)


def received_evidence_ids(item, sent):
    """收據裡的送出內容（任一版本）讓模型看到這一檔的哪些來源；收據裡沒有這一檔就回 None。"""
    for view in MODEL_VIEWS:
        if view([item])[0] in sent:
            return sent_evidence_ids(item) if view is model_view else [s['evidence_id'] for s in item['sources']]
    return None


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


def ticker_rows(source, raw, ticker):
    """這家公司在原始檔裡的列；季報先校正錯位的欄名，加減對不起來的不送進模型。"""
    from bot.income_statement_check import SOURCE_PREFIX, checked_rows
    rows = matching_rows(raw, ticker)
    return checked_rows(rows, source.source) if source.source.startswith(SOURCE_PREFIX) else rows


def _past_periods_of(source_name, fresh_source_names):
    """這是歷史回補檔，而且同一種資料今天有收到最新一期。

    過去幾期的月營收、季報不會每天重抓（來源名稱也和每日檔不同），只看「今天有沒有收到」會把它們
    全部丟掉：2026-12-24 的 243 檔有 241 檔因此最多只剩 4 個月營收、2 季財報，看不出趨勢。
    """
    kind = next((k for k in ('monthly_revenue_', 'quarterly_financials_')
                 if source_name.startswith(k + 'history_') or source_name == k + 'comparative'), None)
    return kind is not None and any(name.startswith(kind) for name in fresh_source_names)


def _financial_period(row):
    if row.get('資料年月'):
        return str(row['資料年月'])
    if '季別' in row or 'Season' in row:
        return str(row.get('年度', row.get('Year', ''))) + 'Q' + str(row.get('季別', row.get('Season', '')))
    return str(row.get('股利年度') or row.get('股利所屬年(季)度') or row.get('股利所屬年度') or '')


COLLECT_PERIODS = 12


def _period_order(period):
    """期別的先後：``11511``、``115/11``、``115Q3`` 都換成（年, 月或季）。"""
    numbers = [int(n) for n in re.findall(r'\d+', period)]
    if numbers and numbers[0] >= 10000:
        numbers[:1] = divmod(numbers[0], 100)
    return tuple(numbers)


def collect(root, tickers):
    result = {t: [] for t in tickers}
    excluded = []
    with SourceRegistry(root) as registry:
        rows = registry.db.conn.execute(
            "SELECT * FROM source_documents WHERE source LIKE 'monthly_revenue_%' "
            "OR source LIKE 'valuation_%' OR source LIKE 'quarterly_financials_%' "
            "OR source LIKE 'dividend_%' ORDER BY retrieved_at DESC, document_id"
        ).fetchall()
        seen, found = set(), {}
        for row in rows:
            historical = row['source'] in seen
            # Keep comparable financial history; daily valuation uses its latest snapshot.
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
                    by_period = found.setdefault(ticker, {}).setdefault(source.source, {})
                    current = {}
                    for record in ticker_rows(source, raw, ticker):
                        period = _financial_period(record)
                        if period in by_period or (historical and not period):
                            continue    # 同一期以最近一次抓取的為準
                        current.setdefault(period, []).append((source, historical, record))
                    by_period.update(current)
            except (ValueError, OSError, TypeError, csv.Error) as exc:
                excluded.append({'source_document_id': source.document_id, 'reason': str(exc)})
        for ticker, sources in found.items():
            for by_period in sources.values():
                # 依「期別」留最近 12 期，不是依抓取時間：舊年度比較晚才回補時，照抓取時間會把近一年擠掉
                # （2026-12-24：243 份報告沒有一份拿到去年同季，月營收也只剩 4 個月）。
                kept = set(sorted(by_period, key=_period_order, reverse=True)[:COLLECT_PERIODS])
                for period, entries in by_period.items():
                    if period not in kept:
                        continue
                    for source, historical, record in entries:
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
    return result, excluded


def validate_report(report, item):
    from bot.research_analysis import validate_analysis
    if not isinstance(report, dict) or report.get('ticker') != item['ticker']:
        raise ValueError('ticker mismatch')
    # 模型若把看到的 analysis（model_view 的精簡版）原樣抄回，視同沒有改動；
    # 其餘情況（含存檔的完整版）仍須與重新計算的結果完全一致。
    echoed = ('analysis' in report and 'analysis' in item
              and report['analysis'] == _view_analysis(item['analysis'], item['sources']))
    if not echoed:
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
                if entry['row'] not in ticker_rows(source, company_rows(source, raw), item['ticker']):
                    raise ValueError('company row changed before model call')


# ----------------------------------------------------------------------
# 研究專用模型與自動升級（RESEARCH_CLAUDE_MODEL）
# ----------------------------------------------------------------------
# 為什麼：這個工作是「照抄來源數字加寫摘要」，寫完由 validate_report 逐字驗證。2026-12-24 抽 50 檔試跑，
# Haiku 5.5 50/50 通過驗證、摘要數字對得回來源的比例和 Opus 相當，價格是四十分之一。
# 做法：第一次送出用 RESEARCH_CLAUDE_MODEL；同一檔當天因為「模型的輸出不合格」被擋過
# （validate_report 拒收、拒答、截斷），之後的重送改用 CLAUDE_API_MODEL（原本的模型）。
# 驗證把關品質，便宜模型寫不好的才花貴的錢。
# 不升級的情況：送出前來源變動、本機執行例外、來源稽核（verify_saved）對不上、資料庫被鎖。
# 為什麼：這些換模型也不會好，而失敗是整批 8 檔一起記，照舊規則一次本機問題就把 8 檔送去貴四十倍的模型。
# RESEARCH_CLAUDE_EFFORT：研究專用模型另外的 effort（空白＝沿用 CLAUDE_API_EFFORT）。
# 為什麼：2026-12-24 實測 Haiku 在 effort high 下 2 檔輸出 27,423 tokens，8 檔一批有機會撞 max_tokens 被截斷。
RESEARCH_EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')


def research_client(settings, client, root):
    """研究第一次送出用的用戶端；不分級時（沒設定、提供者不是 Claude、兩個模型相同）就是 client 本身。"""
    model = str(getattr(settings, 'research_claude_model', '') or '').strip()
    if (not model or getattr(client, '_mode', '') != 'claude' or model == getattr(client, 'model', '')
            or not hasattr(settings, 'model_copy')):
        return client
    from bot.llm_analyzer import GeminiClient
    update = {'claude_api_model': model}
    effort = str(getattr(settings, 'research_claude_effort', '') or '').strip().lower()
    if effort in RESEARCH_EFFORTS:
        update['claude_api_effort'] = effort
    elif effort:
        print(f'WARNING: RESEARCH_CLAUDE_EFFORT={effort!r} is not one of {RESEARCH_EFFORTS}; '
              'using CLAUDE_API_EFFORT', flush=True)
    cheap = GeminiClient(api_key=settings.gemini_api_key, model=settings.gemini_model,
                         settings=settings.model_copy(update=update), root=root)
    return cheap if cheap.enabled else client


def needs_escalation(counts, item):
    """這一檔今天因為模型的輸出不合格被擋過（不分輸入指紋）：重送改用原本的模型。"""
    return any(e.get('model_fault') for e in counts.get(item['ticker'], {}).values())


# ----------------------------------------------------------------------
# 資料沒變就沿用前一份報告（RESEARCH_REUSE_UNCHANGED_DAYS）
# ----------------------------------------------------------------------
# 為什麼：2026-12-23 一天 448 檔全部重送（約 US$25），其中 181 檔的輸入和前一天一字不差，
# 另外 232 檔只變了出表日期與每日估值；真的有新財務資料的大約十檔。
# 沿用的報告保留原本的 input、input_receipt、generated_at（稽核照舊對得上當時送出的內容），
# 另外加 carried_forward：今天檢查的時間、今天的輸入指紋、今天的估值列（不經過模型）。
# 只有每日研究會用（--reuse-unchanged 加 --execute）：auto_research 與手動 CLI 是「現在就要一份新的」，
# 而且它們的輸入範圍不同（沒有 --require-collected-today），不該拿到幾十天前的報告。


def _reuse_days(root):
    """沿用的天數上限（0＝停用）。設定讀不到時停用：寧可多送，不要因為設定壞掉而沿用。"""
    try:
        from bot.config import Settings
        return max(0, int(Settings(_env_file=str(Path(root) / '.env')).research_reuse_unchanged_days))
    except Exception as exc:
        print(f'WARNING: cannot read RESEARCH_REUSE_UNCHANGED_DAYS ({type(exc).__name__}: {exc}); '
              'unchanged-input reuse is off for this run', flush=True)
        return 0


# 往回找舊報告時，最多比對幾份「不同的」報告（沿用的副本和它的原件算同一份）。
PRIOR_REPORT_LIMIT = 6


def _prior_reports(cache_root, today, ticker, max_age_days):
    """這一檔在今天以前、年齡上限內各天的快取報告，新的在前。

    不只看最近一份：每月營收更正重抓那天（以及某個官方來源當天沒抓到時）輸入會暫時多幾列或少幾列，
    隔天又回到原樣；只看最近一份的話隔天對不上，會白送第二次。報告是輸入的函數，
    今天的實質內容和哪一份舊報告的輸入相同，那一份就仍然適用。
    """
    from datetime import date, timedelta
    try:
        oldest = (date.fromisoformat(today) - timedelta(days=max_age_days)).isoformat()
        days = sorted((d.name for d in Path(cache_root).iterdir()
                       if d.is_dir() and oldest <= d.name < today), reverse=True)
    except (OSError, ValueError):
        return
    for day in days:
        path = Path(cache_root) / day / (ticker + '.json')
        if path.exists():
            yield path


def carry_forward(root, item, candidates, today, max_age_days):
    """找一份實質內容相同、仍通過稽核的舊報告；找到就回傳加上 carried_forward 的報告，否則 None。

    candidates 依序是今天輸出目錄的報告、今天的快取、今天以前各天的快取（新的在前）。
    讀不到、內容不同、超過年齡、稽核不過的都跳過（呼叫端照常送模型）。資料庫錯誤（sqlite3.Error）
    不在這裡處理：那不是「資料變了」，呼叫端不該因此付費重送。
    """
    from datetime import date
    from bot.research_analysis import is_valuation_row, material_fingerprint
    from bot.verified_research_audit import verify_saved
    if max_age_days <= 0:
        return None
    wanted = material_fingerprint(item)
    seen = set()
    for path in candidates:
        try:
            report = json.loads(Path(path).read_text(encoding='utf-8'))
            stamp = str(report['generated_at'])
            if stamp in seen:           # 沿用的副本：原件（或另一份副本）已經比對過
                continue
            if len(seen) >= PRIOR_REPORT_LIMIT:
                break
            seen.add(stamp)
            age = (date.fromisoformat(today) - date.fromisoformat(stamp[:10])).days
            if not 0 <= age <= max_age_days:
                continue
            if material_fingerprint(report['input']) != wanted:
                continue
            original = {k: v for k, v in report.items() if k != 'carried_forward'}
            verify_saved(root, original, original['input'])
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            continue
        return {**original, 'carried_forward': {
            'checked_at': now_tw().isoformat(), 'from_generated_at': report['generated_at'],
            'material_fingerprint': wanted, 'current_input_fingerprint': item['analysis']['input_fingerprint'],
            'current_valuation': [{'evidence_id': s['evidence_id'], 'row': s['row']}
                                  for s in item['sources'] if is_valuation_row(s)]}}
    return None


# ----------------------------------------------------------------------
# Message Batches（CLAUDE_API_BATCH，#125）：當天第一輪的研究整批送出，半價
# ----------------------------------------------------------------------
# 狀態檔在輸出目錄（每日研究是 data/daily_research/<日期>/verified/）。status：
#   submitting  已寫好請求、正要送出（行程在這之後中斷，下一輪先用 batches.list 確認有沒有送出）
#   submitted   已送出，等結果
#   retrieved   已取回；之後的重送一律走同步
#   submit_failed  送出失敗（確定沒有建立批次），下一輪可以再送
#   lookup_failed  截止時間後 batches.list 一直失敗（計 api_errors 次），還不能確定有沒有送過
#   skipped／foreign  當天不用批次（截止時間已過；找回的批次不是自己的）
#   abandoned  截止時間後已成功取消、等不到結束，改走同步；保留 batch_id，之後每輪仍先取回已完成的結果
#   closed_next_day  隔天才處理到的前一天批次（已取消；結果不採用，因為報告只收當天的）
# processed 記已處理完的 custom_id：取回途中中斷，下一輪不會重記執行紀錄、重複計次。
PENDING_BATCH_FILE = 'pending-batch.json'
# 截止時間後要求取消；處理中的請求做完才會 ended。取消成功後等這麼久還沒結束，就改走同步。
BATCH_CANCEL_GRACE_SECONDS = 900
BATCH_CANCEL_POLL_SECONDS = 60
# 截止時間後還不能確定有沒有送出過批次（list 失敗）時，最多重試幾輪才改走同步
BATCH_LOOKUP_ERROR_LIMIT = 3
# 已送出的批次查詢／取回連續遇到確定性錯誤（4xx，例如 404）幾輪後放手改走同步
BATCH_DEFINITE_ERROR_LIMIT = 3
BATCH_PROMPT_ID = 'verified_research_batch'


def message_batch_enabled(settings, client, requested=False):
    """呼叫端要求（--message-batch，只有每日研究會給）、開關打開、提供者是 Claude API，
    而且 client 真的是 Claude 用戶端時才走批次。

    其他入口（auto_research、手動 CLI）一律同步：它們的輸出目錄每次不同、之後也沒有人來輪詢，
    送出的批次會沒人取回。
    """
    return (requested is True and getattr(settings, 'claude_api_batch', False) is True
            and getattr(settings, 'llm_provider', '') == 'claude'
            and getattr(client, '_mode', '') == 'claude'
            and getattr(client, '_client', None) is not None)


def _batch_deadline(settings, today):
    from datetime import date, datetime
    return datetime.combine(date.fromisoformat(today), settings.claude_api_batch_deadline,
                            tzinfo=now_tw().tzinfo)


def _load_pending_batch(path):
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            raise ValueError('not an object')
        return data
    except (OSError, ValueError) as exc:
        # 讀不到就當成遺失：下一步會用 batches.list 找回，不會直接重送
        print(f'WARNING: {path} unreadable ({type(exc).__name__}: {exc}); looking up batches instead', flush=True)
        return None


def _sha256(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _receipt_variables(root, document_id):
    from bot.foreign_research_sources import read_source
    with SourceRegistry(root) as registry:
        _source, raw = read_source(root, registry.db, document_id)
    return json.loads(raw)


def _entry_from_receipt(root, cid, todo):
    """狀態檔遺失時，從 custom_id 找回那一批的輸入收據（source_ref 結尾是 :<attempt_id>:<batch_id>）。"""
    from bot.claude_batch import parse_custom_id
    parsed = parse_custom_id(cid)
    if parsed is None:
        return None
    attempt, batch = parsed
    with SourceRegistry(root) as registry:
        row = registry.db.conn.execute(
            "SELECT document_id FROM source_documents WHERE source='verified_research_input' "
            "AND source_ref LIKE ? ORDER BY created_at DESC LIMIT 1", ('%:' + attempt + ':' + batch,)).fetchone()
    if row is None:
        return None
    sent = json.loads(_receipt_variables(root, row['document_id'])['inputs_json'])
    # 指紋只給現在輸入和收據完全相同的標的；其餘視為資料已變，改走同步
    fingerprints = {i['ticker']: i['analysis']['input_fingerprint'] for i in todo
                    if model_view([i])[0] in sent}
    return {'batch': batch, 'attempt_id': attempt, 'tickers': [v.get('ticker') for v in sent],
            'fingerprints': fingerprints, 'receipt': row['document_id'], 'prompt_sha256': None}


def _record_batch_call(root, entry, text, meta, model):
    """批次結果用同一個記錄函式寫 JSONL 與 llm_runs；prompt 從輸入收據重新渲染。

    回傳 False 表示重新渲染的 prompt 和送出時的雜湊不同（等待期間 prompt 檔被改了）。
    """
    from bot.llm_analyzer import prepare_call, record_call
    receipt = _receipt_variables(root, entry['receipt'])
    variables = {'inputs_json': receipt['inputs_json']}
    evidence_ids = receipt.get('evidence_ids')
    if evidence_ids is None:        # 舊版收據：送出內容裡就有完整的 evidence_id
        evidence_ids = [s['evidence_id'] for view in json.loads(variables['inputs_json']) for s in view['sources']]
    prompt, record_metadata = prepare_call(BATCH_PROMPT_ID, root=root, variables=variables, metadata={
        'task': BATCH_PROMPT_ID, 'evidence_ids': evidence_ids, 'input_source_document_id': entry['receipt']})
    rendered = prompt.render(**dict(variables))
    same = not entry.get('prompt_sha256') or _sha256(rendered) == entry['prompt_sha256']
    if not same:
        record_metadata['prompt_changed_while_pending'] = True
    record_call(prompt, model=model, rendered=rendered, text=text, meta=meta,
                record_metadata=record_metadata, root=root)
    return same


def _recover_batch(sdk, model, today, marker):
    """狀態檔遺失（或停在 submitting）時，用 batches.list 找當天自己送出的批次；找不到回 None。

    已結束的批次看結果的 custom_id 前綴；還在處理的看不到 custom_id：有送出前的紀錄時，
    建立時間與請求數都對得上才認；完全沒有紀錄時保守地認下來（verified=False），
    結束後再看前綴，不是自己的就放手，而且這種批次不會被取消。
    """
    from datetime import datetime, timedelta
    from bot import claude_batch
    tz = now_tw().tzinfo
    prefix = claude_batch.day_prefix(today)
    after = (datetime.fromisoformat(marker['created_after']) - timedelta(minutes=5)) if marker else None
    for found in claude_batch.recent(sdk, model=model):
        created = found.created_at.astimezone(tz)
        if created.date().isoformat() != today or (after is not None and created < after):
            continue
        if found.processing_status == 'ended':
            rows = claude_batch.results(sdk, found.id, model=model)
            if not any(str(getattr(r, 'custom_id', '')).startswith(prefix) for r in rows):
                continue
            verified = True
        elif marker is not None:
            counts = found.request_counts
            total = sum(int(getattr(counts, k, 0) or 0)
                        for k in ('processing', 'succeeded', 'errored', 'canceled', 'expired'))
            if total != len(marker.get('requests') or {}):
                continue
            verified = True
        else:
            verified = False
        return {'date': today, 'status': 'submitted', 'batch_id': found.id, 'recovered': True,
                'verified': verified, 'attempt_id': (marker or {}).get('attempt_id'),
                'created_after': (marker or {}).get('created_after') or created.isoformat(),
                'submitted_at': created.isoformat(), 'requests': (marker or {}).get('requests')}
    return None


def _settle_previous_day(sdk, model, out, today):
    """每日研究的輸出目錄按日期分：跨午夜才回來時讀不到前一天的狀態檔。每一輪都看前一天同名目錄的
    狀態檔，直到它變成終態為止：還沒結束的批次取消掉（結果不採用：報告只收當天的）。

    前一天停在 submitting／lookup_failed（不確定有沒有送出）時，用和今天相同的 batches.list 邏輯找回；
    找得到而且確認是自己的才取消，找不到或無法確認就記一行警告、標成終態，不再每輪重查。
    API 暫時失敗時不改狀態，下一輪再試。
    """
    from datetime import date, timedelta
    from bot import claude_batch
    out = Path(out)
    try:
        if date.fromisoformat(out.parent.name).isoformat() != today:
            return
    except ValueError:
        return                      # 不是 <日期>/<名稱> 的目錄結構（例如手動指定的輸出目錄）
    previous = (date.fromisoformat(today) - timedelta(days=1)).isoformat()
    path = out.parent.parent / previous / out.name / PENDING_BATCH_FILE
    record = _load_pending_batch(path)
    if not record:
        return
    status = record.get('status')
    if status in {'submitting', 'lookup_failed'}:
        marker = record if status == 'submitting' and record.get('created_after') else None
        try:
            found = _recover_batch(sdk, model, previous, marker)
        except claude_batch.BatchError as exc:
            print(f'WARNING: cannot look up the batch from {previous}: {exc}; retrying next round', flush=True)
            return
        if found is None or not found.get('verified'):
            print(f'WARNING: the batch from {previous} could not be confirmed '
                  f'({"not found" if found is None else "unverified " + found["batch_id"]}); '
                  'not canceled, no further checks', flush=True)
            record.update(status='closed_next_day', closed_at=now_tw().isoformat(),
                          reason='previous-day batch could not be confirmed')
            write_json(path, record)
            return
        record.update(batch_id=found['batch_id'], verified=True)
    elif (status not in {'submitted', 'abandoned'} or not record.get('batch_id')
          or record.get('verified', True) is False):
        return
    try:
        info = claude_batch.retrieve(sdk, record['batch_id'], model=model)
        if info.processing_status == 'in_progress':
            claude_batch.cancel(sdk, record['batch_id'], model=model)
    except claude_batch.BatchError as exc:
        print(f'WARNING: cannot close previous-day batch {record["batch_id"]}: {exc}; retrying next round',
              flush=True)
        return
    record.update(status='closed_next_day', closed_at=now_tw().isoformat())
    write_json(path, record)
    print(f'Message batch {record["batch_id"]} from {previous}: closed (results not used)', flush=True)


def run_message_batch(*, root, out, today, attempt_id, source_ref, batch_size, todo, state, settings,
                      client, hooks):
    """每日研究的 Message Batches 階段；回傳 {'action': 'wait', 'next_retry_at'} 或 {'action': 'sync', 'items'}。

    wait：批次還沒結束（或剛送出），呼叫端回 3，排程器在 next_retry_at 再跑。
    sync：批次已處理完（或今天不用批次），items 是這一輪還要走同步的標的（拒答、取消、資料已變）。
    驗證、計次與寫報告都經由 hooks（和同步路徑同一套函式）。
    """
    from datetime import datetime
    from bot import claude_batch
    from bot.claude_client import read_message
    from bot.model_availability import ModelAvailability, error_kind
    claude = client._client
    model = claude.model
    sdk = claude_batch.sdk_for(claude)
    path = Path(out) / PENDING_BATCH_FILE
    now = now_tw()
    deadline = _batch_deadline(settings, today)
    poll = int(settings.claude_api_batch_poll_seconds)
    by_ticker = {item['ticker']: item for item in todo}

    def save(record):
        record['updated_at'] = now_tw().isoformat()
        write_json(path, record)

    def wait(record, seconds, items=None):
        retry_at = now.timestamp() + seconds
        if now < deadline:
            retry_at = min(retry_at, deadline.timestamp() + 1)
        batch_ref = (record or {}).get('batch_id')
        targets = items if items is not None else [
            by_ticker[t] for e in ((record or {}).get('requests') or {}).values()
            for t in e['tickers'] if t in by_ticker] or todo
        for item in targets:
            state['results'][item['ticker']] = {
                'status': 'waiting_batch', 'batch_id': batch_ref, 'next_retry_at': retry_at,
                'input_fingerprint': item['analysis']['input_fingerprint']}
        state['message_batch'] = {'batch_id': batch_ref, 'status': (record or {}).get('status'),
                                  'next_retry_at': retry_at}
        print(f'Message batch {batch_ref or "(not confirmed)"}: waiting; next check at '
              f'{datetime.fromtimestamp(retry_at, now.tzinfo).isoformat()}', flush=True)
        return {'action': 'wait', 'next_retry_at': retry_at}

    def sync(items, reason=''):
        if reason:
            print(f'Message batch: {reason}', flush=True)
        return {'action': 'sync', 'items': list(items)}

    def not_counted(items, reason):
        # 不是這份輸入的問題（伺服器錯誤、過期、沒有結果）：不計次，留給下一輪同步重送
        for item in items:
            failed = rejected_entry_failed(item)
            state['results'][item['ticker']] = {'status': 'failed', 'reason': reason, 'failed_today': failed,
                                                'not_counted': True}

    def rejected_entry_failed(item):
        counts = load_rejected_counts(out, today)
        return rejected_entry(counts, item['ticker'], item['analysis']['input_fingerprint']).get('failed_count', 0)

    def api_trouble(record, exc):
        error = str(exc)
        if error_kind(error) in {'quota', 'billing', 'authentication'}:
            reason, retry, _kind = ModelAvailability(root, claude).record_failure(error)
            hooks['mark_blocked'](todo, reason, retry)
            return sync([], f'blocked: {reason}')
        print(f'Message batch API error: {error}', flush=True)
        if record is not None and record.get('status') == 'submitted':
            # 確定性錯誤（例如換了 workspace 的金鑰，查詢回 404）：等下去也不會好。連續 N 輪就放手改走同步
            if getattr(exc, 'definite', False):
                record['definite_errors'] = int(record.get('definite_errors') or 0) + 1
                if record['definite_errors'] >= BATCH_DEFINITE_ERROR_LIMIT:
                    record.update(status='abandoned', reason=f'batch API kept refusing: {error}')
                    save(record)
                    print(f'ERROR: Message batch {record.get("batch_id")}: {record["definite_errors"]} rounds of '
                          f'{error}; synchronous calls instead (batch id kept)', flush=True)
                    return sync(todo)
                save(record)
            elif record.get('definite_errors'):
                record['definite_errors'] = 0     # 只算連續的確定性錯誤
                save(record)
        if now < deadline:
            return wait(record, poll)
        if record is not None and record.get('status') == 'submitted':
            # 已確認送出：沒有成功取消前不放手（否則批次繼續計費、同步又付一次），下一輪再試
            return wait(record, BATCH_CANCEL_POLL_SECONDS)
        # 還不能確定有沒有送出過（list 失敗）：重試幾輪，仍失敗才改走同步
        record = dict(record or {'date': today, 'status': 'lookup_failed'})
        record['api_errors'] = int(record.get('api_errors') or 0) + 1
        if record['api_errors'] < BATCH_LOOKUP_ERROR_LIMIT:
            save(record)
            return wait(record, BATCH_CANCEL_POLL_SECONDS)
        record.update(status='abandoned', reason=f'batch lookup kept failing after the deadline: {error}')
        save(record)
        return sync(todo, f'API error after the deadline ({error}); synchronous calls instead')

    try:
        _settle_previous_day(sdk, model, out, today)
    except Exception as exc:  # 收拾前一天的批次失敗，不能擋住今天的研究
        print(f'WARNING: previous-day batch check failed: {exc}', flush=True)
    record = _load_pending_batch(path)
    if record is not None and record.get('date') != today:
        # 別天留下的批次（輸出目錄固定時才會遇到）：還在處理就取消，紀錄移到 attempts/，今天重新算第一輪
        if record.get('status') == 'submitted' and record.get('batch_id') and record.get('verified', True):
            try:
                claude_batch.cancel(sdk, record['batch_id'], model=model)
            except claude_batch.BatchError as exc:
                print(f'WARNING: cannot cancel stale batch {record["batch_id"]}: {exc}', flush=True)
        write_json(Path(out) / 'attempts' / (attempt_id + '-previous-' + PENDING_BATCH_FILE), record)
        path.unlink()
        record = None
    if record is None or record.get('status') in {'submitting', 'lookup_failed'}:
        # 狀態檔遺失或送出時中斷：先找有沒有已經送出的批次，絕不重送
        try:
            marker = record if record is not None and record.get('status') == 'submitting' else None
            found = _recover_batch(sdk, model, today, marker)
        except claude_batch.BatchError as exc:
            return api_trouble(record, exc)
        if found is not None:
            print(f'Message batch {found["batch_id"]}: recovered from batches.list', flush=True)
            record = found
            save(record)
        elif record is not None:
            record = None   # 停在 submitting 而 list 找不到：確定沒有建立，可以重送
    if record is None or record.get('status') == 'submit_failed':
        return _submit_message_batch(root=root, out=out, today=today, attempt_id=attempt_id,
                                     source_ref=source_ref, batch_size=batch_size, todo=todo,
                                     settings=settings, claude=claude, sdk=sdk, hooks=hooks, now=now,
                                     deadline=deadline, poll=poll, save=save, wait=wait, sync=sync)
    if record.get('status') == 'abandoned':
        # 已取消、改走同步的批次：之後結束了，還沒完成的標的仍可用它已完成的結果
        if not record.get('batch_id') or record.get('verified', True) is False:
            return sync(todo)
        try:
            info = claude_batch.retrieve(sdk, record['batch_id'], model=model)
        except claude_batch.BatchError as exc:
            return sync(todo, f'cannot check abandoned batch ({exc}); synchronous calls')
        if info.processing_status != 'ended':
            return sync(todo)
    elif record.get('status') != 'submitted':
        return sync(todo)     # 今天的批次已經處理過：重送一律走同步
    else:
        try:
            info = claude_batch.retrieve(sdk, record['batch_id'], model=model)
        except claude_batch.BatchError as exc:
            return api_trouble(record, exc)
    batch_id = record['batch_id']

    def clear_definite_errors():
        if record.get('definite_errors'):
            record['definite_errors'] = 0     # 只算連續的確定性錯誤
            save(record)
    if info.processing_status != 'ended':
        clear_definite_errors()
        if now < deadline:
            return wait(record, poll)
        if record.get('verified', True) is False:
            # 找回來卻認不出是不是自己的批次：不取消別人的東西，直接改走同步
            record.update(status='abandoned', reason='unverified batch still running at the deadline')
            save(record)
            return sync(todo, f'{batch_id} not confirmed as ours; synchronous calls instead')
        if not record.get('cancel_requested_at'):
            try:
                claude_batch.cancel(sdk, batch_id, model=model)
            except claude_batch.BatchError as exc:
                # 取消沒成功：不記取消時間，下一輪再取消；在取消成功前不改走同步
                print(f'WARNING: cannot cancel batch {batch_id}: {exc}; retrying next round', flush=True)
                return wait(record, BATCH_CANCEL_POLL_SECONDS)
            record['cancel_requested_at'] = now.isoformat()
            save(record)
            print(f'Message batch {batch_id}: deadline {deadline.isoformat()} passed; cancel requested', flush=True)
        requested = datetime.fromisoformat(record['cancel_requested_at'])
        if (now - requested).total_seconds() < BATCH_CANCEL_GRACE_SECONDS:
            return wait(record, BATCH_CANCEL_POLL_SECONDS)
        record.update(status='abandoned', reason='canceled batch did not end in time')
        save(record)
        return sync(todo, f'{batch_id} did not end after cancel; synchronous calls instead')
    try:
        rows = claude_batch.results(sdk, batch_id, model=model)
    except claude_batch.BatchError as exc:
        if record.get('status') == 'abandoned':
            return sync(todo, f'cannot read abandoned batch results ({exc}); synchronous calls')
        return api_trouble(record, exc)
    clear_definite_errors()

    requests = record.get('requests')
    started = datetime.fromisoformat(record.get('submitted_at') or record.get('created_after') or now.isoformat())
    latency = max(0, int((now - started).total_seconds() * 1000))
    sync_now, seen = [], set()
    processed = set(record.get('processed') or [])
    for row in rows:
        result = claude_batch.outcome(row)
        cid = result['custom_id']
        entry = (requests or {}).get(cid)
        if entry is None and requests is None and cid.startswith(claude_batch.day_prefix(today)):
            entry = _entry_from_receipt(root, cid, todo)
        if entry is None or cid in seen:
            continue
        seen.add(cid)
        if cid in processed:
            continue        # 上一次取回途中中斷前已處理：不重記執行紀錄、不重複計次
        items = [by_ticker[t] for t in entry['tickers'] if t in by_ticker]
        fresh = [i for i in items if entry['fingerprints'].get(i['ticker']) == i['analysis']['input_fingerprint']]
        stale = [i for i in items if i not in fresh]
        if stale:
            # 等待期間資料更新：這份結果對不上現在的輸入，改走同步（不計次）
            print('Message batch: input changed while pending for ' + ', '.join(i['ticker'] for i in stale), flush=True)
            sync_now.extend(stale)
        label = 'batch-' + str(entry.get('batch'))
        if result['type'] == 'succeeded':
            text, meta = read_message(result['message'], {'sdk': 'claude', 'model': model,
                                                          'effort': claude.effort}, model)
            meta.update(latency_ms=latency, processing='batch', batch_id=batch_id)
            if meta.get('error'):
                meta['error_kind'] = error_kind(meta['error'])
            raw = text if text and not meta.get('error') else None
            try:
                same_prompt = _record_batch_call(root, entry, raw, meta, model)
                write_json(Path(out) / ('response-' + str(entry.get('attempt_id') or record.get('attempt_id'))
                                        + '-' + str(entry.get('batch')) + '.json'), {'raw': raw, 'info': meta})
                if not same_prompt:
                    sync_now.extend(fresh)   # 送出後 prompt 檔改了：這份輸出不採用，改走同步（不計次）
                elif meta.get('error_kind') == 'content':
                    sync_now.extend(fresh)   # 拒答：批次沒有後援模型，立刻改走同步（有後援）重送一次
                elif meta.get('error'):
                    raise ValueError(str(meta['error']))
                else:
                    hooks['accept_reply'](fresh, entry['receipt'], raw, meta)
            except Exception as exc:
                hooks['fail_batch'](fresh, exc)
        elif result['type'] == 'errored':
            reason = f"batch request errored ({result.get('error_type') or 'unknown'}): {result.get('error')}"
            if result.get('error_type') == 'invalid_request_error':
                hooks['fail_batch'](fresh, ValueError(reason))
            else:
                not_counted(fresh, reason)
        elif result['type'] == 'canceled':
            sync_now.extend(fresh)           # 截止時間取消：這一輪改走同步
        else:
            not_counted(fresh, f"batch request {result['type'] or 'ended without a result'}")
        processed.add(cid)
        record['processed'] = sorted(processed)
        save(record)
        hooks['report_progress'](items, label)
    if requests is None and not seen:
        record.update(status='foreign', reason='recovered batch has no request of ours')
        save(record)
        return sync(todo, f'{batch_id} has no request of ours; synchronous calls instead')
    for cid, entry in (requests or {}).items():
        if cid not in seen and cid not in processed:
            not_counted([by_ticker[t] for t in entry['tickers'] if t in by_ticker
                         and entry['fingerprints'].get(t) == by_ticker[t]['analysis']['input_fingerprint']],
                        'no result for this batch request')
    record.update(status='retrieved', retrieved_at=now.isoformat(),
                  counts={k: int(getattr(info.request_counts, k, 0) or 0)
                          for k in ('succeeded', 'errored', 'canceled', 'expired')})
    save(record)
    state['message_batch'] = {'batch_id': batch_id, 'status': 'retrieved'}
    return sync(sync_now)


def _submit_message_batch(*, root, out, today, attempt_id, source_ref, batch_size, todo, settings, claude,
                          sdk, hooks, now, deadline, poll, save, wait, sync):
    from bot import claude_batch
    from bot.llm_analyzer import prepare_call
    from bot.model_availability import ModelAvailability, error_kind
    if now >= deadline:
        save({'date': today, 'status': 'skipped', 'reason': f'after the batch deadline {deadline.isoformat()}'})
        return sync(todo, f'after the deadline {deadline.isoformat()}; synchronous calls today')
    block = ModelAvailability(root, claude).current_block()
    if block is not None:
        reason, retry_at, _kind = block
        hooks['mark_blocked'](todo, reason, retry_at)
        return sync([], f'model blocked: {reason}')
    requests, entries, submitted = [], {}, []
    for offset in range(0, len(todo), batch_size):
        batch = todo[offset:offset + batch_size]
        batch_id = str(offset // batch_size + 1).zfill(3)
        try:
            revalidate(root, batch)
            variables, receipt_text, _evidence_ids = input_payload(batch)
            with SourceRegistry(root) as registry:
                receipt = registry.capture_document('verified_research_input', receipt_text,
                    source_ref=source_ref + ':' + attempt_id + ':' + batch_id, suffix='json', kind='llm_input_snapshot')
            prompt, _metadata = prepare_call(BATCH_PROMPT_ID, root=root, variables=variables, metadata={
                'task': BATCH_PROMPT_ID, 'input_source_document_id': receipt.document_id})
            rendered = prompt.render(**dict(variables))
        except Exception as exc:
            hooks['fail_batch'](batch, exc)
            continue
        cid = claude_batch.custom_id(attempt_id, batch_id)
        requests.append({'custom_id': cid, 'params': claude.build_request(rendered)})
        entries[cid] = {'batch': batch_id, 'attempt_id': attempt_id, 'tickers': [i['ticker'] for i in batch],
                        'fingerprints': {i['ticker']: i['analysis']['input_fingerprint'] for i in batch},
                        'receipt': receipt.document_id, 'prompt_sha256': _sha256(rendered)}
        submitted.extend(batch)
    if not requests:
        return sync([])
    record = {'date': today, 'status': 'submitting', 'attempt_id': attempt_id, 'created_after': now.isoformat(),
              'deadline': deadline.isoformat(), 'requests': entries}
    save(record)
    try:
        created = claude_batch.create(sdk, requests, model=claude.model)
    except claude_batch.BatchError as exc:
        error = str(exc)
        if not exc.definite:
            # 逾時、連線錯誤、5xx、429：伺服器可能已經建立了。維持 submitting，下一輪先用 batches.list 確認
            print(f'Message batch create uncertain ({error}); checking again next round', flush=True)
            return wait(record, poll, submitted)
        record.update(status='submit_failed', reason=error)
        save(record)
        if error_kind(error) in {'quota', 'billing', 'authentication'}:
            reason, retry_at, _kind = ModelAvailability(root, claude).record_failure(error)
            hooks['mark_blocked'](submitted, reason, retry_at)
            return sync([], f'blocked: {reason}')
        return sync(submitted, f'create failed ({error}); synchronous calls instead')
    record.update(status='submitted', batch_id=created.id, submitted_at=now.isoformat())
    save(record)
    print(f'Message batch {created.id}: submitted {len(requests)} requests for {len(submitted)} tickers', flush=True)
    return wait(record, poll, submitted)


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
    parser.add_argument('--reuse-unchanged', action='store_true',
                        help='Daily research only: carry the previous report forward when the financial data is '
                             'unchanged (RESEARCH_REUSE_UNCHANGED_DAYS)')
    parser.add_argument('--message-batch', action='store_true',
                        help='Daily research only: first round via the Message Batches API when CLAUDE_API_BATCH is on')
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
                                and not (entry.get('historical') and source.source in fresh_source_names)
                                and not _past_periods_of(source.source, fresh_source_names)):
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
    today = now_tw().date().isoformat()
    rejected_counts = load_rejected_counts(out, today)
    from bot.research_analysis import analyze
    reuse_days = _reuse_days(root) if args.reuse_unchanged and args.execute else 0
    for ticker in tickers:
        item = {'ticker': ticker, 'sources': inputs[ticker]}
        if ticker in funds:
            item['asset_class'] = 'ETF; fund profile and historical price only, no corporate financial statements'
        item['analysis'] = analyze(item)
        saved = out / 'reports' / (ticker + '.json')
        carried = unavailable = None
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
                if reuse_days:
                    import sqlite3
                    try:
                        carried = carry_forward(root, item, [saved, cache / (ticker + '.json'),
                                                             *_prior_reports(cache.parent, today, ticker, reuse_days)],
                                                today, reuse_days)
                    except sqlite3.Error as exc:
                        unavailable = exc
            if unavailable is not None:
                # 檢查能不能沿用時本機資料庫讀不到（多半是被別的工作鎖住）：這不代表資料變了。
                # 不送模型（那會為沒變的資料付費）、不計入每日失敗上限，標成 failed 讓下一輪再檢查。
                state['results'][ticker] = {'status': 'failed', 'local_busy': True,
                                            'reason': f'unchanged-data check could not read the local database: {unavailable}'}
                print(f'{ticker}: unchanged-data check could not read the local database ({unavailable}); '
                      'no model call this round', flush=True)
            elif carried is not None:
                write_json(saved, carried)
                write_json(cache / (ticker + '.json'), carried)
                state['results'][ticker] = {'status': 'completed', 'reused': True, 'carried_forward': True,
                                            'carried_from': carried['carried_forward']['from_generated_at'],
                                            'evidence_count': len(carried['input']['sources'])}
            elif state['results'].get(ticker, {}).get('status') != 'completed':
                entry = rejected_entry(rejected_counts, ticker, item['analysis']['input_fingerprint'])
                if rejected_total(rejected_counts, ticker) >= TICKER_REJECTED_DAILY_LIMIT:
                    state['results'][ticker] = capped_ticker_result(rejected_counts, ticker)
                    print(f"Skip {ticker}: output rejected {rejected_total(rejected_counts, ticker)} times today "
                          f"across inputs (limit {TICKER_REJECTED_DAILY_LIMIT}); no model call until tomorrow",
                          flush=True)
                elif entry['count'] >= REJECTED_OUTPUT_DAILY_LIMIT:
                    state['results'][ticker] = capped_result(entry)
                    print(f"Skip {ticker}: output rejected {entry['count']} times today for the same input "
                          f"(limit {REJECTED_OUTPUT_DAILY_LIMIT}); no model call until tomorrow or new data",
                          flush=True)
                elif entry.get('failed_count', 0) >= FAILED_OUTPUT_DAILY_LIMIT:
                    state['results'][ticker] = capped_failure(entry)
                    print(f"Skip {ticker}: model call failed {entry['failed_count']} times today for the same input "
                          f"(limit {FAILED_OUTPUT_DAILY_LIMIT}); no model call until tomorrow or new data",
                          flush=True)
                else:
                    pending.append(item)
                    state['results'][ticker] = {'status': 'pending'}
        if item['sources']:
            # 沿用的報告在稽核時要對回它當時送出的輸入，所以 inputs.json 記的是那一份。
            prepared.append(carried['input'] if carried is not None else item)
        if saved.exists() and state['results'][ticker]['status'] != 'completed':
            archived = out / 'attempts' / attempt_id / 'reports' / saved.name
            archived.parent.mkdir(parents=True, exist_ok=True)
            saved.replace(archived)
    write_json(out / 'inputs.json', prepared)
    write_json(out / 'status.json', state)
    summarize(root, out, state)
    reused = sum(r['status'] == 'completed' for r in state['results'].values())
    excluded_count = sum(r['status'] == 'excluded' for r in state['results'].values())
    carried_count = sum(bool(r.get('carried_forward')) for r in state['results'].values())
    print(f'Requested {len(tickers)}; pending {len(pending)}; reused {reused}'
          + (f' (unchanged data, previous report carried forward: {carried_count})' if carried_count else '')
          + f'; excluded {excluded_count}', flush=True)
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

    def accept_reply(batch, receipt_id, raw, info):
        """驗證一批的回覆並寫報告；拒答與截斷整批丟出例外（由 fail_batch 計次）。"""
        # 拒答與截斷只影響這一批：標成失敗（下一輪重試），其餘批次照常進行。
        if info.get('error_kind') == 'content':
            raise ModelOutputFailure(str(info.get('error') or 'model refused this batch'))
        if info.get('truncated'):
            raise ModelOutputFailure('model output truncated at max_tokens; batch not parsed')
        parsed = extract_json(raw or '')
        reports = parsed.get('reports', []) if isinstance(parsed, dict) else []
        revalidate(root, batch)
        for item in batch:
            matches = [r for r in reports if isinstance(r, dict) and r.get('ticker') == item['ticker']]
            model_fault = True      # validate_report 通過以前的拒收都是模型寫的內容不合格
            try:
                if len(matches) != 1:
                    raise ValueError('missing or duplicate ticker output')
                reply = restore_observations(matches[0], item)
                validate_report(reply, item)
                model_fault = False  # 之後是本機的來源稽核與寫檔
                report = {**complete_summary(reply, item), 'input': item, 'input_receipt': receipt_id,
                          'analysis': item['analysis'], 'conclusions_verified': False,
                          'scope': state['scope'], 'generated_at': now_tw().isoformat()}
                verify_saved(root, report, item)
                write_json(out / 'reports' / (item['ticker'] + '.json'), report)
                write_json(cache / (item['ticker'] + '.json'), report)
                state['results'][item['ticker']] = {'status': 'completed', 'evidence_count': len(item['sources'])}
            except (ValueError, TypeError, AttributeError, KeyError, OSError) as exc:
                fingerprint = item['analysis']['input_fingerprint']
                count = record_rejection(out, today, rejected_counts, item['ticker'], fingerprint, str(exc),
                                         model_fault=model_fault)
                if rejected_total(rejected_counts, item['ticker']) >= TICKER_REJECTED_DAILY_LIMIT:
                    state['results'][item['ticker']] = capped_ticker_result(rejected_counts, item['ticker'])
                    print(f"{item['ticker']}: output rejected {rejected_total(rejected_counts, item['ticker'])} "
                          f"times today across inputs (limit {TICKER_REJECTED_DAILY_LIMIT}); stopped until tomorrow",
                          flush=True)
                elif count >= REJECTED_OUTPUT_DAILY_LIMIT:
                    # 這次就用完當天的次數：直接標成已達上限，這一輪不再為它立即重試。
                    state['results'][item['ticker']] = capped_result(
                        rejected_entry(rejected_counts, item['ticker'], fingerprint))
                    print(f"{item['ticker']}: output rejected {count} times today for the same input "
                          f"(limit {REJECTED_OUTPUT_DAILY_LIMIT}); stopped until tomorrow or new data",
                          flush=True)
                else:
                    state['results'][item['ticker']] = {'status': 'rejected_output', 'reason': str(exc),
                                                        'rejected_today': count}

    def fail_batch(batch, exc):
        # 拒答、截斷、執行例外：這一批每一檔各計一次；滿 FAILED_OUTPUT_DAILY_LIMIT 次就停到隔天。
        for item in batch:
            fingerprint = item['analysis']['input_fingerprint']
            count = record_failure(out, today, rejected_counts, item['ticker'], fingerprint, str(exc),
                                   model_fault=isinstance(exc, ModelOutputFailure))
            if count >= FAILED_OUTPUT_DAILY_LIMIT:
                state['results'][item['ticker']] = capped_failure(
                    rejected_entry(rejected_counts, item['ticker'], fingerprint))
                print(f"{item['ticker']}: model call failed {count} times today for the same input "
                      f"(limit {FAILED_OUTPUT_DAILY_LIMIT}); stopped until tomorrow or new data", flush=True)
            else:
                state['results'][item['ticker']] = {'status': 'failed', 'reason': str(exc),
                                                    'failed_today': count}

    def mark_blocked(items, reason, retry_at):
        for item in items:
            state['results'][item['ticker']] = {'status': 'blocked', 'reason': str(reason),
                'input_fingerprint': item['analysis']['input_fingerprint'], 'next_retry_at': retry_at}
        state['model_blocked'] = True
        state['updated_at'] = now_tw().isoformat()
        write_json(out / 'status.json', state)

    def report_progress(batch, batch_id):
        state['updated_at'] = now_tw().isoformat()
        write_json(out / 'status.json', state)
        if on_batch is not None:
            try:
                on_batch(state)
            except Exception as exc:  # 進度回報失敗不能中斷研究
                print(f'progress hook failed: {exc}', flush=True)
        print(f'Batch {batch_id}: ' + str({i['ticker']: state['results'][i['ticker']]['status'] for i in batch}), flush=True)

    first_client = research_client(settings, client, root)
    todo = pending
    if message_batch_enabled(settings, first_client, requested=args.message_batch):
        hooks = {'accept_reply': accept_reply, 'fail_batch': fail_batch, 'mark_blocked': mark_blocked,
                 'report_progress': report_progress}
        step = run_message_batch(root=root, out=out, today=today, attempt_id=attempt_id,
                                 source_ref=args.source_run or 'explicit', batch_size=args.batch_size,
                                 todo=pending, state=state, settings=settings, client=first_client, hooks=hooks)
        if step['action'] == 'wait':
            state['updated_at'] = now_tw().isoformat()
            write_json(out / 'status.json', state)
            summarize(root, out, state)
            return 3
        todo = step['items']
    # 今天因為模型輸出不合格被擋過的標的改用原本的模型；其餘用研究專用模型。兩個模型相同（不分級）時 escalated 是空的。
    # 在批次階段之後才分：批次晚到的結果仍然可以先收下（那些標的就不在 todo 裡了）。
    escalated = [item for item in todo if first_client is not client and needs_escalation(rejected_counts, item)]
    todo = [item for item in todo if not any(item is e for e in escalated)]
    if escalated:
        print(f"Escalating {len(escalated)} tickers whose model output was rejected or unusable to {client.model}: "
              + ', '.join(i['ticker'] for i in escalated), flush=True)
    number, stop = 0, None
    for group_client, group in ((first_client, todo), (client, escalated)):
        if stop is not None:
            mark_blocked(group, *stop)      # 前一組已經被擋（限流、餘額、熔斷）：這一組不再試
            continue
        for offset in range(0, len(group), args.batch_size):
            batch = group[offset:offset + args.batch_size]
            number += 1
            batch_id = str(number).zfill(3)
            reached_model = False
            try:
                revalidate(root, batch)
                variables, receipt_text, evidence_ids = input_payload(batch)
                with SourceRegistry(root) as registry:
                    receipt = registry.capture_document('verified_research_input', receipt_text,
                        source_ref=(args.source_run or 'explicit') + ':' + attempt_id + ':' + batch_id, suffix='json', kind='llm_input_snapshot')
                reached_model = True
                raw, info = gemini_call('verified_research_batch', client=group_client, root=root,
                    metadata={'task': 'verified_research_batch', 'evidence_ids': evidence_ids,
                        'input_source_document_id': receipt.document_id}, **variables)
                write_json(out / ('response-' + attempt_id + '-' + batch_id + '.json'), {'raw': raw, 'info': info})
                if info.get('deferred') or info.get('error_kind') in {'quota', 'billing', 'authentication', 'provider'}:
                    stop = (info.get('error', 'model paused'), info.get('next_retry_at'))
                    mark_blocked(group[offset:], *stop)
                    break
                accept_reply(batch, receipt.document_id, raw, info)
            except Exception as exc:
                if not reached_model and local_database_busy(exc):
                    # 還沒送模型就被本機資料庫的寫入鎖擋下（別的工作正在寫）：沒有花費、也不是這份輸入的問題，
                    # 不計入每日失敗上限——否則一天被鎖三次，這一批就整天不再研究。照樣標成 failed，讓這一輪回 2 重試。
                    for item in batch:
                        state['results'][item['ticker']] = {'status': 'failed', 'reason': str(exc), 'local_busy': True}
                    print(f"Batch {batch_id}: local database busy before the model call ({exc}); "
                          'not counted towards the daily failure limit', flush=True)
                else:
                    fail_batch(batch, exc)
            report_progress(batch, batch_id)
    state['ended_at'] = now_tw().isoformat()
    write_json(out / 'status.json', state)
    summary = summarize(root, out, state)
    # 已達當天拒收或失敗上限的標的不算「可立即重試的失敗」：回 2 會讓 main() 與排程器馬上再跑一次。
    if any(r['status'] in {'failed', 'rejected_output', 'verification_failed'} and not r.get('capped')
           for r in state['results'].values()):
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
