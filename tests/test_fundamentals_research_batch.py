from __future__ import annotations

import json
from pathlib import Path

from bot.fundamentals_research_batch import materialize_all_fundamentals
from bot.source_registry import SourceRegistry
from bot.stock_db import StockDB


def _register(root: Path, source: str, rows: list[dict], *, retrieved_at="2026-09-20T08:00:00+08:00") -> None:
    db = StockDB.open(root=root)
    try:
        registry = SourceRegistry(root, db=db)
        registry.register_document(
            source,
            json.dumps(rows, ensure_ascii=False).encode("utf-8"),
            kind="http_response",
            url=f"https://example.test/{source}",
            retrieved_at=retrieved_at,
            quality_status="ok",
            suffix="json",
        )
    finally:
        db.close()


def test_materialize_all_fundamentals_builds_exact_chains(tmp_path: Path) -> None:
    _register(
        tmp_path,
        "monthly_revenue_twse",
        [{
            "公司代號": "2330",
            "公司名稱": "台積電",
            "資料年月": "11508",
            "營業收入-當月營收": "1000",
            "營業收入-去年同月營收": "800",
            "營業收入-去年同月增減(%)": "25",
            "營業收入-上月比較增減(%)": "5",
            "營業收入-當月累計營收": "7000",
            "營業收入-前期比較增減(%)": "20",
        }],
    )
    _register(
        tmp_path,
        "valuation_twse",
        [{
            "Code": "2330",
            "Name": "台積電",
            "Date": "20260918",
            "PEratio": "20",
            "PBratio": "5",
            "DividendYield": "1.2",
            "FinancialYear": "2025",
        }],
    )
    _register(
        tmp_path,
        "quarterly_financials_twse_ci",
        [{
            "公司代號": "2330",
            "年度": "115",
            "季別": "2",
            "營業收入": "2000",
            "營業毛利": "1000",
            "營業利益": "800",
            "本期淨利": "700",
            "每股盈餘": "10",
        }],
    )

    first = materialize_all_fundamentals(tmp_path, limit_per_domain=1)
    assert first["failed"] == 0
    assert first["attempted"] == 3

    db = StockDB.open(root=tmp_path)
    try:
        assert db.get_monthly_revenue("2330", "2026-08")
        assert db.get_valuation("2330", "2026-09-18")
        assert db.get_quarterly_report("2330", "2026Q2")
        assert db.conn.execute(
            "SELECT COUNT(*) FROM evidence_items WHERE source_document_id != ''"
        ).fetchone()[0] == 3
        assert db.conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] >= 3
    finally:
        db.close()

    second = materialize_all_fundamentals(tmp_path, limit_per_domain=1)
    assert second["failed"] == 0
    assert second["attempted"] == 3


def test_materialize_all_fundamentals_materializes_dividend_archive(tmp_path: Path) -> None:
    _register(
        tmp_path,
        "dividend_twse",
        [
            {
                "公司代號": "2330",
                "股利年度": "115",
                "股東配發-盈餘分配之現金股利(元/股)": "2",
                "股東配發-盈餘轉增資配股(元/股)": "0",
            },
            {
                "公司代號": "2330",
                "股利年度": "115",
                "股東配發-盈餘分配之現金股利(元/股)": "3",
                "股東配發-盈餘轉增資配股(元/股)": "0",
            },
        ],
    )

    result = materialize_all_fundamentals(tmp_path, limit_per_domain=1)
    assert result["failed"] == 0
    assert result["attempted"] == 1
    assert result["dividend_history"]["rows_seen"] == 2

    db = StockDB.open(root=tmp_path)
    try:
        rows = db.get_dividend_history("2330", 2026)
        assert len(rows) == 1
        assert rows[0].cash_dividend == 5
        assert rows[0].source_date == ""
        assert rows[0].retrieved_at == "2026-09-20T08:00:00+08:00"
        assert rows[0].source_record_id.startswith("source-doc:")
        assert db.conn.execute(
            "SELECT COUNT(*) FROM evidence_items WHERE kind='dividend_history'"
        ).fetchone()[0] == 1
    finally:
        db.close()


def test_history_keeps_old_periods_and_latest_revision_without_double_counting(tmp_path):
    for day, month, revenue, dividend in [("20", "11508", "100", "2"),
                                          ("21", "11508", "120", "3"),
                                          ("22", "11509", "150", "3")]:
        retrieved = f"2026-09-{day}T08:00:00+08:00"
        _register(tmp_path, "monthly_revenue_twse", [{
            "公司代號": "2330", "資料年月": month, "營業收入-當月營收": revenue,
        }], retrieved_at=retrieved)
        _register(tmp_path, "dividend_twse", [{
            "公司代號": "2330", "股利年度": "115",
            "股東配發-盈餘分配之現金股利(元/股)": dividend,
        }], retrieved_at=retrieved)
    result = materialize_all_fundamentals(tmp_path, include_history=True)
    assert result["failed"] == 0
    db = StockDB.open(root=tmp_path)
    try:
        assert db.get_monthly_revenue("2330", "2026-08")[0].revenue == 120
        assert db.get_monthly_revenue("2330", "2026-09")[0].revenue == 150
        assert db.get_dividend_history("2330", 2026)[0].cash_dividend == 3
        assert db.conn.execute("SELECT count(*) FROM monthly_revenue").fetchone()[0] == 2
        assert all(not e.published_at for e in db.list_evidence(limit=100)
                   if e.kind == "monthly_revenue")
    finally:
        db.close()


def test_history_skips_known_blocked_archives_but_keeps_bad_valid_source_failure(tmp_path):
    with SourceRegistry(tmp_path) as registry:
        for source, quality in [('monthly_revenue_twse', 'invalid'), ('valuation_twse', 'ok')]:
            registry.register_document(source, b'<html>access denied</html>',
                kind='http_response', quality_status=quality, suffix='json')
    result = materialize_all_fundamentals(tmp_path, include_history=True)
    assert result['monthly_revenue']['unusable_source_documents'] == 1
    assert result['monthly_revenue']['failed'] == 0
    assert result['valuation']['failed'] == 1


def _result(status, error=""):
    from types import SimpleNamespace
    return SimpleNamespace(status=status, error=error)


def test_locked_slice_is_retried_in_place():
    from bot import fundamentals_research_batch as batch
    outcomes = [_result("failed", "OperationalError: database is locked"),
                _result("failed", "OperationalError: database is locked"), _result("ok")]
    sleeps = []
    result = batch._retry_when_locked(lambda: outcomes.pop(0), sleep=sleeps.append)
    assert result.status == "ok" and not outcomes
    assert sleeps == [batch.LOCK_RETRY_SECONDS] * 2


def test_lock_retry_gives_up_and_leaves_other_failures_alone():
    from bot import fundamentals_research_batch as batch
    calls, sleeps = [], []

    def always_locked():
        calls.append(1)
        return _result("failed", "OperationalError: database is locked")

    assert batch._retry_when_locked(always_locked, sleep=sleeps.append).status == "failed"
    assert len(calls) == batch.LOCK_RETRIES + 1 and len(sleeps) == batch.LOCK_RETRIES

    other = [_result("failed", "ValueError: bad period")]
    assert batch._retry_when_locked(lambda: other.pop(0), sleep=sleeps.append).error == "ValueError: bad period"
    assert len(sleeps) == batch.LOCK_RETRIES
    fine = [_result("reused")]
    assert batch._retry_when_locked(lambda: fine.pop(0), sleep=sleeps.append).status == "reused"
    assert len(sleeps) == batch.LOCK_RETRIES


def test_materialization_survives_a_transient_lock(tmp_path: Path, monkeypatch) -> None:
    # 2026-12-18：月營收 7,938 筆裡 4 筆被鎖，整批被判定失敗、下一輪全部重跑。
    from bot import fundamentals_research_batch as batch
    _register(tmp_path, "dividend_twse", [{
        "公司代號": "2330", "股利年度": "115",
        "股東配發-盈餘分配之現金股利(元/股)": "2", "股東配發-盈餘轉增資配股(元/股)": "0"}])
    real, attempts = batch.materialize_dividend_slice, []

    def locked_once(**kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            return _result("failed", "OperationalError: database is locked")
        return real(**kwargs)

    monkeypatch.setattr(batch, "materialize_dividend_slice", locked_once)
    monkeypatch.setattr(batch, "LOCK_RETRY_SECONDS", 0.0)

    result = materialize_all_fundamentals(tmp_path, limit_per_domain=1)

    assert len(attempts) == 2
    assert result["failed"] == 0 and result["dividend_history"]["ok"] == 1
