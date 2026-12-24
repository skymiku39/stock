"""Raw-first materialization for full-market fundamental datasets.

The normal refresh queue materializes only requested tickers.  This module
provides the complementary batch path: take the latest *exact* raw source
documents already registered in ``SourceDB``, parse every row, and write the
canonical/research/evidence/claim chain without guessing a document by URL or
cache filename.

No network access happens here.  A separate fetcher must first capture the
raw response; this boundary makes the batch operation deterministic and
replayable.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from bot.fundamentals_fetcher import (
    DividendRecord,
    _decumulate_quarterlies,
    _parse_dividend,
    _parse_one_revenue,
    _parse_quarterly_raw,
    _parse_tpex_dividend_csv,
    _parse_valuation,
)
from bot.db_write_pacer import WriterPacer as _WriterPacer, _PACER as _SHARED_PACER
from bot.dividend_research import dividend_already_recorded, materialize_dividend_slice
from bot.monthly_revenue_research import (
    materialize_monthly_revenue_slice,
    year_month_from_parts,
)
from bot.quarterly_research import materialize_quarterly_slice, quarterly_already_recorded
from bot.source_registry import resolve_source_document_path
from bot.stock_db import (
    DividendHistory,
    QuarterlyReport,
    SourceDocumentRow,
    StockDB,
    ValuationDaily,
)
from bot.utils import get_logger
from bot.valuation_research import materialize_valuation_slice, valuation_already_recorded


@dataclass
class BatchStats:
    """Counters for one or more deterministic materialization passes."""

    source_documents: int = 0
    unusable_source_documents: int = 0
    rows_seen: int = 0
    attempted: int = 0
    ok: int = 0
    reused: int = 0
    stale_skipped: int = 0
    skipped: int = 0
    failed: int = 0
    errors: List[str] = field(default_factory=list)

    def absorb(self, status: str, *, error: str = "") -> None:
        state = str(status or "failed")
        if state in {"ok", "reused"}:
            setattr(self, state, int(getattr(self, state)) + 1)
        elif state == "stale_skipped":
            self.stale_skipped += 1
        elif state == "skipped":
            self.skipped += 1
        else:
            self.failed += 1
            if error and len(self.errors) < 20:
                self.errors.append(str(error)[:500])

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# 整批具體化是一筆接一筆的短寫入交易，中間幾乎沒有空檔，會把其他行程的寫入餓死（2026-12-10
# 的 daily_inputs）。讓出的實作已移到共用的 bot.db_write_pacer，StockDB.transaction() 也會在
# 交易邊界自動讓出；這裡保留原本的名稱與顯式讓出點，行為不變。
_PACER = _SHARED_PACER


def yield_to_other_writers() -> None:
    """相容的薄包裝：別處仍從這裡 import。實作在 bot.db_write_pacer。"""
    _PACER.tick()


# 切片寫入遇到資料庫被鎖時，稍等再試的次數與間隔。
LOCK_RETRIES = 3
LOCK_RETRY_SECONDS = 2.0


def _retry_when_locked(call: Callable[[], Any], *, sleep: Callable[[float], None] = time.sleep) -> Any:
    """切片回報 ``database is locked`` 時稍等再試；其他結果（含其他原因的失敗）原樣回傳。

    每日研究把「實體化有任何一筆失敗」當成官方資料沒收齊，下一輪會把四個全市場端點重抓、
    整批重新實體化（2026-12-18 月營收一輪 7,938 筆裡 4 筆被鎖，那天因此重跑了好幾輪，
    每輪十幾分鐘的連續寫入又讓別的工作更容易被鎖）。切片本身可以重做：已經寫好的會回 reused。
    """
    result = call()
    for _ in range(LOCK_RETRIES):
        if str(getattr(result, "status", "")) != "failed":
            break
        error = str(getattr(result, "error", "")).lower()
        if "database is locked" not in error and "database is busy" not in error:
            break
        sleep(LOCK_RETRY_SECONDS)
        result = call()
    return result


def _latest_documents(db: StockDB, source_prefix: str, *, include_history: bool = False) -> List[SourceDocumentRow]:
    """Newest revisions first; optionally retain archives of older periods."""
    rows = db.conn.execute(
        """
        SELECT document_id FROM source_documents
        WHERE source LIKE ? AND kind = 'http_response'
        ORDER BY retrieved_at DESC, document_id DESC
        """,
        (f"{source_prefix}%",),
    ).fetchall()
    seen: Set[str] = set()
    out: List[SourceDocumentRow] = []
    for row in rows:
        document = db.get_source_document(str(row[0]))
        if document is None or (not include_history and document.source in seen):
            continue
        seen.add(document.source)
        out.append(document)
    return out


def _raw_rows(root: Path, source: SourceDocumentRow) -> List[Dict[str, Any]]:
    """原始檔的各列；季報會先校正錯位的欄名，並略過加減對不起來的列。"""
    from bot.income_statement_check import SOURCE_PREFIX, checked_rows

    rows = _archived_rows(root, source)
    return checked_rows(rows, source.source) if source.source.startswith(SOURCE_PREFIX) else rows


def _archived_rows(root: Path, source: SourceDocumentRow) -> List[Dict[str, Any]]:
    """Read and hash-check one exact raw archive document."""
    path = resolve_source_document_path(root, source)
    if not path.is_file():
        raise FileNotFoundError(source.content_path)
    raw = path.read_bytes()
    if source.content_hash:
        digest = hashlib.sha256(raw).hexdigest()
        if digest != source.content_hash:
            raise ValueError(
                f"raw hash mismatch for {source.document_id}: "
                f"expected {source.content_hash[:12]} got {digest[:12]}"
            )
    if source.source.startswith(('monthly_revenue_history_', 'quarterly_financials_history_')) or source.source in {'monthly_revenue_comparative', 'issuer_quarterly_pdf'}:
        from bot.financial_history import source_rows
        return source_rows(source, raw)
    payload = json.loads(raw.decode("utf-8"))
    if isinstance(payload, dict) and isinstance(payload.get("rows"), list):
        payload = payload["rows"]
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict):
        return [payload]
    raise ValueError(f"raw payload is not an object/list: {source.document_id}")


def _dividend_raw_rows(root: Path, source: SourceDocumentRow) -> List[Dict[str, Any]]:
    """Read one exact TWSE JSON or TPEx CSV dividend archive."""
    path = resolve_source_document_path(root, source)
    if not path.is_file():
        raise FileNotFoundError(source.content_path)
    raw = path.read_bytes()
    if source.content_hash:
        digest = hashlib.sha256(raw).hexdigest()
        if digest != source.content_hash:
            raise ValueError(
                f"raw hash mismatch for {source.document_id}: "
                f"expected {source.content_hash[:12]} got {digest[:12]}"
            )
    if source.source == "dividend_tpex" or path.suffix.lower() == ".csv":
        return _parse_tpex_dividend_csv(raw.decode("utf-8-sig"))
    payload = json.loads(raw.decode("utf-8-sig"))
    if isinstance(payload, dict) and isinstance(payload.get("rows"), list):
        payload = payload["rows"]
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict):
        return [payload]
    raise ValueError(f"raw dividend payload is not an object/list: {source.document_id}")


def _coverage(item: DividendRecord) -> int:
    """這筆年度合計涵蓋幾期；整年收齊（或來源沒有標示期間）最大。"""
    return item.periods.count("、") + 1 if item.coverage_note else 99


def _materialize_dividend(
    root: Path,
    db: StockDB,
    *,
    limit: int = 0,
    include_history: bool = False,
    logger: logging.Logger,
) -> BatchStats:
    """Materialize the newest exact full-market dividend archives.

    The public endpoints contain multiple rows for one symbol/year (for
    example quarterly distributions).  They are aggregated by that key while
    retaining the exact source document that supplied the rows.  If a key
    unexpectedly spans multiple source documents, it is skipped instead of
    guessing a representative provenance ID.
    """
    stats = BatchStats()
    grouped: Dict[Tuple[str, int], DividendRecord] = {}
    source_ids: Dict[Tuple[str, int], Set[str]] = {}
    source_names: Dict[Tuple[str, int], str] = {}
    for source in _latest_documents(db, "dividend_", include_history=include_history):
        stats.source_documents += 1
        if source.quality_status not in {"ok", "partial"}:
            stats.unusable_source_documents += 1
            continue
        try:
            rows = _dividend_raw_rows(root, source)
        except Exception as exc:
            stats.absorb("failed", error=f"{source.document_id}: {exc}")
            continue
        stats.rows_seen += len(rows)
        snapshot: Dict[Tuple[str, int], DividendRecord] = {}
        for raw in rows:
            symbol = str(
                raw.get("公司代號") or raw.get("股票代號") or raw.get("Code") or ""
            ).strip()
            if not symbol:
                stats.skipped += 1
                continue
            enriched = dict(raw)
            enriched.update({
                "_source_document_id": source.document_id,
                "_source_url": source.url,
                # as_of is the source data period.  retrieved_at is only the
                # local capture timestamp and must never be promoted to
                # canonical source_date when the source omitted its period.
                "_source_date": source.as_of,
                "_retrieved_at": source.retrieved_at,
                "_quality_status": source.quality_status,
            })
            parsed = _parse_dividend(enriched, symbol)
            if parsed is None or parsed.year <= 0:
                stats.skipped += 1
                continue
            key = (parsed.ticker, parsed.year)
            if key in snapshot:
                snapshot[key].add(parsed)
            else:
                snapshot[key] = parsed
        # Distributions are summed within one snapshot, never across repeated
        # snapshots.  The endpoint only keeps about a year of resolutions, so a
        # newer snapshot may have dropped earlier quarters: prefer the one that
        # covers more periods, and the newest among equals.
        for key, item in snapshot.items():
            current = grouped.get(key)
            if current is not None and source_names[key] == source.source:
                if _coverage(item) <= _coverage(current):
                    stats.skipped += 1
                    continue
                source_ids[key] = set()
            if current is None or source_names[key] == source.source:
                grouped[key], source_names[key] = item, source.source
            source_ids.setdefault(key, set()).add(source.document_id)

    for key in sorted(grouped):
        if limit > 0 and stats.attempted >= limit:
            break
        source_documents = source_ids.get(key, set())
        item = grouped[key]
        if len(source_documents) != 1 or not item.source_document_id:
            stats.skipped += 1
            stats.errors.append(
                f"{key[0]}:{key[1]} spans multiple or missing exact source documents"
            )
            continue
        item.cash_dividend = round(item.cash_dividend, 4)
        item.stock_dividend = round(item.stock_dividend, 4)
        canonical = DividendHistory(
            symbol=item.ticker,
            year=item.year,
            cash_dividend=item.cash_dividend,
            stock_dividend=item.stock_dividend,
            ex_dividend_date=item.ex_dividend_date,
            ex_right_date=item.ex_right_date,
            fill_date=item.fill_date,
            fill_days=item.fill_days,
            payout_ratio=item.payout_ratio,
            note=item.coverage_note,
            source_url=item.source_url,
            source_date=item.source_date,
            retrieved_at=item.retrieved_at,
            quality_status=item.quality_status,
            source_record_id=item.source_document_id,
        )
        stats.attempted += 1
        if dividend_already_recorded(root, db, canonical):
            stats.absorb("reused")
            continue
        db.upsert_dividend_history(canonical)
        result = _retry_when_locked(lambda: materialize_dividend_slice(root=root, dividend=canonical, db=db))
        stats.absorb(result.status, error=result.error)
        _PACER.tick()
    logger.info("full-market dividend materialize: %s", stats.to_dict())
    return stats


def _normalize_valuation_row(raw: Dict[str, Any], source: SourceDocumentRow) -> Dict[str, Any]:
    """Map TPEx's native fields to the common valuation parser contract."""
    if source.source == "valuation_tpex":
        return {
            "Code": raw.get("SecuritiesCompanyCode"),
            "Name": raw.get("CompanyName"),
            "PEratio": raw.get("PriceEarningRatio"),
            "PBratio": raw.get("PriceBookRatio"),
            "DividendYield": raw.get("YieldRatio"),
            "Date": raw.get("Date") or raw.get("資料日期") or "",
            "_source_url": source.url,
            "_retrieved_at": source.retrieved_at,
            "_quality_status": source.quality_status,
            "_source_document_id": source.document_id,
        }
    row = dict(raw)
    row.update({
        "_source_url": source.url,
        "_retrieved_at": source.retrieved_at,
        "_quality_status": source.quality_status,
        "_source_document_id": source.document_id,
    })
    return row


def _materialize_monthly_revenue(
    root: Path,
    db: StockDB,
    *,
    limit: int = 0,
    include_history: bool = False,
    logger: logging.Logger,
) -> BatchStats:
    stats = BatchStats()
    seen: Set[Tuple[str, str]] = set()
    for source in _latest_documents(db, "monthly_revenue_", include_history=include_history):
        stats.source_documents += 1
        if source.quality_status not in {"ok", "partial"}:
            stats.unusable_source_documents += 1
            continue
        try:
            rows = _raw_rows(root, source)
        except Exception as exc:
            stats.absorb("failed", error=f"{source.document_id}: {exc}")
            continue
        stats.rows_seen += len(rows)
        for raw in rows:
            parsed = _parse_one_revenue(raw)
            if parsed is None or parsed.year <= 0 or parsed.month <= 0:
                stats.skipped += 1
                continue
            key = (parsed.ticker, year_month_from_parts(parsed.year, parsed.month))
            if key in seen:
                stats.skipped += 1
                continue
            seen.add(key)
            if limit > 0 and stats.attempted >= limit:
                return stats
            stats.attempted += 1
            result = _retry_when_locked(lambda: materialize_monthly_revenue_slice(
                root=root,
                source_document_id=source.document_id,
                symbol=parsed.ticker,
                year_month=key[1],
                revenue=parsed.revenue,
                yoy_pct=parsed.yoy,
                mom_pct=parsed.mom,
                cumulative=parsed.cum_revenue,
                cum_yoy_pct=parsed.cum_yoy,
                source_url=source.url,
                published_at=source.published_at,
                retrieved_at=source.retrieved_at,
                quality_status=source.quality_status,
                db=db,
            ))
            stats.absorb(result.status, error=result.error)
            _PACER.tick()
    logger.info("full-market monthly revenue materialize: %s", stats.to_dict())
    return stats


def _materialize_valuation(
    root: Path,
    db: StockDB,
    *,
    limit: int = 0,
    include_history: bool = False,
    logger: logging.Logger,
) -> BatchStats:
    stats = BatchStats()
    seen: Set[Tuple[str, str]] = set()
    for source in _latest_documents(db, "valuation_", include_history=include_history):
        stats.source_documents += 1
        if source.quality_status not in {"ok", "partial"}:
            stats.unusable_source_documents += 1
            continue
        try:
            rows = _raw_rows(root, source)
        except Exception as exc:
            stats.absorb("failed", error=f"{source.document_id}: {exc}")
            continue
        stats.rows_seen += len(rows)
        for raw in rows:
            parsed = _parse_valuation(_normalize_valuation_row(raw, source))
            if parsed is None or not parsed.ticker or not parsed.date:
                stats.skipped += 1
                continue
            key = (parsed.ticker, parsed.date)
            if key in seen:
                stats.skipped += 1
                continue
            seen.add(key)
            if limit > 0 and stats.attempted >= limit:
                return stats
            stats.attempted += 1
            canonical = ValuationDaily(
                symbol=parsed.ticker,
                as_of=parsed.date,
                pe_ratio=parsed.pe_ratio,
                pb_ratio=parsed.pb_ratio,
                dividend_yield=parsed.dividend_yield,
                dividend_year=parsed.dividend_year,
                source_url=parsed.source_url,
                source_date=parsed.source_date,
                retrieved_at=parsed.retrieved_at,
                quality_status=parsed.quality_status,
                source_record_id=parsed.source_document_id,
            )
            if valuation_already_recorded(root, db, canonical):
                stats.absorb("reused")
                continue
            db.upsert_valuation(canonical)
            result = _retry_when_locked(lambda: materialize_valuation_slice(root=root, valuation=canonical, db=db))
            stats.absorb(result.status, error=result.error)
            _PACER.tick()
    logger.info("full-market valuation materialize: %s", stats.to_dict())
    return stats


def _materialize_quarterly(
    root: Path,
    db: StockDB,
    *,
    limit: int = 0,
    include_history: bool = False,
    logger: logging.Logger,
) -> BatchStats:
    stats = BatchStats()
    seen: Set[Tuple[str, str]] = set()
    for source in _latest_documents(db, "quarterly_financials_", include_history=include_history):
        stats.source_documents += 1
        if source.quality_status not in {"ok", "partial"}:
            stats.unusable_source_documents += 1
            continue
        try:
            rows = _raw_rows(root, source)
        except Exception as exc:
            stats.absorb("failed", error=f"{source.document_id}: {exc}")
            continue
        stats.rows_seen += len(rows)
        for raw in rows:
            symbol = str(raw.get("公司代號") or raw.get("SecuritiesCompanyCode") or "").strip()
            if not symbol:
                stats.skipped += 1
                continue
            enriched = dict(raw)
            enriched.update({
                "_source_document_id": source.document_id,
                "_source_url": source.url,
                "_retrieved_at": source.retrieved_at,
                "_quality_status": source.quality_status,
            })
            parsed = _parse_quarterly_raw(enriched, symbol)
            if parsed is None:
                stats.skipped += 1
                continue
            quarterlies = _decumulate_quarterlies(symbol, [parsed])
            if not quarterlies:
                stats.skipped += 1
                continue
            item = quarterlies[0]
            period = f"{item.year}Q{item.quarter}"
            key = (symbol, period)
            if key in seen:
                stats.skipped += 1
                continue
            seen.add(key)
            if limit > 0 and stats.attempted >= limit:
                return stats
            stats.attempted += 1
            report = QuarterlyReport(
                symbol=item.ticker,
                period=period,
                eps=item.eps,
                revenue=item.revenue,
                gross_margin=item.gross_margin,
                op_margin=item.operating_margin,
                net_margin=item.net_margin,
                note=item.note,
                source_url=item.source_url,
                source_date=item.source_date,
                retrieved_at=item.retrieved_at,
                quality_status=item.quality_status,
                source_record_id=item.source_document_id,
            )
            if quarterly_already_recorded(root, db, report):
                stats.absorb("reused")
                continue
            db.upsert_quarterly_report(report)
            result = _retry_when_locked(lambda: materialize_quarterly_slice(root=root, report=report, db=db))
            stats.absorb(result.status, error=result.error)
            _PACER.tick()
    logger.info("full-market quarterly materialize: %s", stats.to_dict())
    return stats


def materialize_all_fundamentals(
    root: Path,
    *,
    limit_per_domain: int = 0,
    include_history: bool = False,
    logger: Optional[logging.Logger] = None,
) -> Dict[str, Any]:
    """Materialize exact raw rows for all four fundamental domains.

    ``limit_per_domain`` is intended for smoke tests; zero means all parsed
    rows.  The returned counters are safe to persist in a pipeline manifest.
    """
    project_root = Path(root).resolve()
    log = logger or get_logger("fundamentals-research-batch", log_dir=project_root / "log")
    db = StockDB.open(root=project_root)
    try:
        domains = {
            "monthly_revenue": _materialize_monthly_revenue(
                project_root, db, limit=limit_per_domain, include_history=include_history, logger=log,
            ).to_dict(),
            "valuation": _materialize_valuation(
                project_root, db, limit=limit_per_domain, include_history=include_history, logger=log,
            ).to_dict(),
            "quarterly": _materialize_quarterly(
                project_root, db, limit=limit_per_domain, include_history=include_history, logger=log,
            ).to_dict(),
            "dividend_history": _materialize_dividend(
                project_root, db, limit=limit_per_domain, include_history=include_history, logger=log,
            ).to_dict(),
        }
        result: Dict[str, Any] = dict(domains)
        result["failed"] = sum(int(value.get("failed", 0)) for value in domains.values())
        result["attempted"] = sum(int(value.get("attempted", 0)) for value in domains.values())
        return result
    finally:
        db.close()


__all__ = ["BatchStats", "materialize_all_fundamentals"]
