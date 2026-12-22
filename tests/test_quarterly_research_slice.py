import json
from pathlib import Path

from bot.fundamentals_fetcher import fetch_quarterly_financials
from bot.stock_db import StockDB


PAYLOAD = [{
    "公司代號": "2330",
    "年度": "115",
    "季別": "2",
    "營業收入": "1000000",
    "營業毛利": "400000",
    "營業利益": "200000",
    "本期淨利": "150000",
    "每股盈餘": "5.00",
}]


class FakeResponse:
    status_code = 200

    def __init__(self):
        self.content = json.dumps(PAYLOAD, ensure_ascii=False).encode("utf-8")

    def json(self):
        return PAYLOAD


class FakeSession:
    def get(self, url, timeout=20):
        return FakeResponse()


def test_quarterly_refresh_wires_raw_canonical_research_and_claims(tmp_path: Path):
    rows = fetch_quarterly_financials(
        "2330", root=tmp_path, session=FakeSession(),
    )

    assert len(rows) == 1
    assert rows[0].source_document_id.startswith("source-doc:")
    assert rows[0].quality_status == "ok"

    db = StockDB.open(root=tmp_path)
    canonical = db.get_quarterly_report("2330", "2026Q2")
    assert len(canonical) == 1
    assert canonical[0].source_record_id == rows[0].source_document_id
    assert db.get_source_document(rows[0].source_document_id) is not None

    evidence = [
        item for item in db.list_evidence(limit=1000)
        if item.kind == "quarterly_report"
    ]
    assert len(evidence) == 1
    assert evidence[0].source_document_id == rows[0].source_document_id
    assert json.loads(evidence[0].excerpt)["period_basis"] == "year_to_date"
    assert "累計" in json.loads(evidence[0].excerpt)["note"]
    assert db.conn.execute(
        "SELECT COUNT(*) FROM claims WHERE run_id LIKE 'quarterly-slice:%'"
    ).fetchone()[0] == 6


def test_quarterly_refresh_is_idempotent_with_cached_raw_metadata(tmp_path: Path):
    first = fetch_quarterly_financials(
        "2330", root=tmp_path, session=FakeSession(),
    )
    second = fetch_quarterly_financials(
        "2330", root=tmp_path, session=FakeSession(),
    )

    assert first[0].source_document_id == second[0].source_document_id
    db = StockDB.open(root=tmp_path)
    assert db.conn.execute(
        "SELECT COUNT(*) FROM quarterly_report WHERE symbol='2330'"
    ).fetchone()[0] == 1
    assert db.conn.execute(
        "SELECT COUNT(*) FROM evidence_items WHERE kind='quarterly_report'"
    ).fetchone()[0] == 1


def test_canonical_keeps_year_to_date_when_prior_quarter_is_cached(tmp_path: Path):
    """快取裡有同年 Q1 時，回傳值是單季，但 quarterly_report 仍要存累計值。"""
    cache = tmp_path / "data" / "fundamentals" / "2330"
    cache.mkdir(parents=True)
    q1 = {"year": 2026, "quarter": 1, "sector": "", "cum_revenue": 400000.0,
          "cum_gross": 160000.0, "cum_op_income": 80000.0, "cum_net_income": 60000.0,
          "cum_eps": 2.0, "source_document_id": "", "source_url": "",
          "retrieved_at": "", "quality_status": "ok"}
    (cache / "quarterlies_raw.json").write_text(json.dumps([q1]), encoding="utf-8")

    rows = fetch_quarterly_financials("2330", root=tmp_path, session=FakeSession())

    by_period = {f"{r.year}Q{r.quarter}": r for r in rows}
    assert by_period["2026Q2"].revenue == 600000.0      # 回傳：單季
    assert by_period["2026Q2"].eps == 3.0
    db = StockDB.open(root=tmp_path)
    try:
        q2 = db.get_quarterly_report("2330", "2026Q2")[0]
        assert q2.revenue == 1000000.0                   # 資料庫：年初至當季累計
        assert q2.eps == 5.0
        assert q2.op_margin == 20.0
        assert "累計" in q2.note
        assert db.get_quarterly_report("2330", "2026Q1")[0].revenue == 400000.0
    finally:
        db.close()


def _cached_raw(year, quarter, *, revenue, eps, retrieved_at):
    return {"year": year, "quarter": quarter, "sector": "", "cum_revenue": revenue,
            "cum_gross": None if revenue is None else revenue * 0.4,
            "cum_op_income": None if revenue is None else revenue * 0.2,
            "cum_net_income": 100000.0, "cum_eps": eps,
            "source_document_id": "", "source_url": "https://example.test/mops",
            "retrieved_at": retrieved_at, "quality_status": "ok"}


def _seed_cache_and_db(tmp_path: Path, cached: list, reports: list) -> None:
    from bot.stock_db import QuarterlyReport

    cache = tmp_path / "data" / "fundamentals" / "2330"
    cache.mkdir(parents=True)
    (cache / "quarterlies_raw.json").write_text(json.dumps(cached), encoding="utf-8")
    db = StockDB.open(root=tmp_path)
    try:
        for fields in reports:
            db.upsert_quarterly_report(QuarterlyReport(symbol="2330", **fields))
    finally:
        db.close()


def test_older_cached_quarter_does_not_overwrite_newer_canonical(tmp_path: Path):
    """快取的舊季別比資料庫舊（例如 8421 2026Q3）：保留資料庫較新的值。"""
    _seed_cache_and_db(
        tmp_path,
        [_cached_raw(2025, 3, revenue=986460.0, eps=0.48,
                     retrieved_at="2026-11-18T11:29:46+08:00")],
        [dict(period="2025Q3", eps=0.48, revenue=1014856.0, gross_margin=21.24,
              op_margin=5.02, net_margin=3.05, note="公開資料自動 (累計，缺前季)",
              retrieved_at="2026-12-17T00:15:05+08:00", quality_status="ok")],
    )

    fetch_quarterly_financials("2330", root=tmp_path, session=FakeSession())

    db = StockDB.open(root=tmp_path)
    try:
        q3 = db.get_quarterly_report("2330", "2025Q3")[0]
        assert q3.revenue == 1014856.0
        assert q3.retrieved_at == "2026-12-17T00:15:05+08:00"
        assert db.get_quarterly_report("2330", "2026Q2")[0].revenue == 1000000.0  # 新抓的季別照寫
    finally:
        db.close()


def test_cached_empty_revenue_does_not_blank_canonical_revenue(tmp_path: Path):
    """快取營收空值（舊解析器存的其他業／保險業，例如 1409 2026Q2）：即使快取時間較晚也不清掉。"""
    _seed_cache_and_db(
        tmp_path,
        [_cached_raw(2025, 2, revenue=None, eps=1.18,
                     retrieved_at="2026-11-06T03:59:13+08:00")],
        [dict(period="2025Q2", eps=1.18, revenue=22040585.0, net_margin=11.33,
              note="公開資料自動 (累計，缺前季)",
              retrieved_at="2026-11-01T00:28:58+08:00", quality_status="ok")],
    )

    fetch_quarterly_financials("2330", root=tmp_path, session=FakeSession())

    db = StockDB.open(root=tmp_path)
    try:
        q2 = db.get_quarterly_report("2330", "2025Q2")[0]
        assert q2.revenue == 22040585.0
        assert q2.net_margin == 11.33
    finally:
        db.close()


def test_same_source_single_quarter_row_is_still_rewritten_to_year_to_date(tmp_path: Path):
    """#97：資料庫是同一份來源解出的單季值、快取是累計原始值，取得時間相同仍要改回累計。"""
    at = "2026-11-10T12:25:25+08:00"
    _seed_cache_and_db(
        tmp_path,
        [_cached_raw(2025, 1, revenue=400000.0, eps=2.0, retrieved_at=at),
         _cached_raw(2025, 2, revenue=1000000.0, eps=5.0, retrieved_at=at)],
        [dict(period="2025Q2", eps=3.0, revenue=600000.0, gross_margin=40.0,
              op_margin=20.0, net_margin=0.0, note="公開資料自動 (單季)",
              retrieved_at=at, quality_status="ok")],
    )

    fetch_quarterly_financials("2330", root=tmp_path, session=FakeSession())

    db = StockDB.open(root=tmp_path)
    try:
        q2 = db.get_quarterly_report("2330", "2025Q2")[0]
        assert q2.revenue == 1000000.0
        assert q2.eps == 5.0
        assert "累計" in q2.note
    finally:
        db.close()


def test_quarterly_published_at_does_not_fallback_to_period(tmp_path: Path) -> None:
    """季報期間只能寫在 as_of；缺發布時間時 published_at 必須空白。"""
    from bot.quarterly_research import materialize_quarterly_slice
    from bot.source_registry import SourceRegistry
    from bot.stock_db import QuarterlyReport

    payload = json.dumps(PAYLOAD, ensure_ascii=False).encode("utf-8")
    with SourceRegistry(tmp_path) as registry:
        source = registry.capture_document(
            "quarterly_twse",
            payload,
            source_ref="quarterly:test",
            suffix="json",
            as_of="2026Q2",
            retrieved_at="2026-09-18T10:00:00+08:00",
            quality_status="ok",
        )
    report = QuarterlyReport(
        symbol="2330",
        period="2026Q2",
        eps=5.0,
        revenue=1000000.0,
        gross_margin=40.0,
        op_margin=20.0,
        net_margin=15.0,
        source_date="2026Q2",
        retrieved_at="2026-09-18T10:00:00+08:00",
        quality_status="ok",
        source_record_id=source.document_id,
    )
    result = materialize_quarterly_slice(root=tmp_path, report=report)
    assert result.status == "ok"
    db = StockDB.open(root=tmp_path)
    try:
        research = db.get_research_document(result.research_document_id)
        evidence = db.get_evidence(result.evidence_id)
        assert research is not None and evidence is not None
        assert research.published_at == ""
        assert evidence.published_at == ""
        assert evidence.as_of == "2026Q2"
        assert evidence.observed_at == "2026Q2"
        assert evidence.retrieved_at == "2026-09-18T10:00:00+08:00"
    finally:
        db.close()
