"""效能修正後的稽核結果必須與原本完全相同。

``build_audit_fixture`` 建一個小型專案，同時涵蓋：空內文、只有空白（含 Unicode
空白）的內文、大量 U+FFFD 的內文、孤兒 claim、孤兒 claim_evidence、hash 不符與
遺失的 raw、未解決的 source run（raw_hash 對到多份／零份文件）。下面的期望值是用
效能修正前的實作（origin/master e8fa02a）對同一個 fixture 跑出來的。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from bot.source_audit_cli import audit_project
from bot.source_registry import SourceRegistry
from bot.stock_db import EvidenceItemRow, LlmDailyReportRow, SourceRun, StockDB


_LONG_TEXT = "營收成長" * 1500  # 6000 字，沒有 U+FFFD，也不是空白

# (document_id 後綴, canonical_text)；document_id 決定 findings 的順序。
_RESEARCH_TEXTS = (
    ("a-normal", "正常的研究內文"),
    ("b-empty", ""),
    ("c-ascii-space", "  \t\n\r\x0b\x0c "),
    ("d-unicode-space", "　  \x85\xa0   \x1c\x1d\x1e\x1f"),
    ("e-nul", "\x00"),
    ("f-space-nul-space", " \x00 "),
    ("g-replacement-heavy", "  ��亂碼�  "),
    ("h-replacement-light", "�" + "正常" * 200),
    ("i-long", _LONG_TEXT),
    ("j-long-spaces", " " * 5000),
    ("k-zero-width", "​"),  # 零寬空格不是 Python 的空白
)


def build_audit_fixture(root: Path) -> None:
    """建立涵蓋各種邊界情況的小型專案（只寫 root 底下）。"""
    with SourceRegistry(root) as registry:
        good = registry.capture_document("fixture", b"good raw", suffix="txt")
        tampered = registry.capture_document("fixture", b"original raw", suffix="txt")
        missing = registry.capture_document("fixture", b"will be deleted", suffix="txt")
        shared = registry.capture_document("fixture", b"shared raw bytes", suffix="json")
        registry.materialize_research_document(
            good.document_id, "good document", document_type="fixture", symbol="2317",
        )
        registry.materialize_research_document(
            tampered.document_id, "tampered document", document_type="fixture", symbol="2303",
        )
        registry.materialize_research_document(
            missing.document_id, "missing document", document_type="fixture", symbol="2454",
        )
        db = registry.db
        db.upsert_evidence(EvidenceItemRow(
            evidence_id="fixture:tampered", source="fixture",
            source_document_id=tampered.document_id, excerpt="t", quality_status="ok",
        ))
        db.upsert_evidence(EvidenceItemRow(
            evidence_id="fixture:good", source="fixture",
            source_document_id=good.document_id, excerpt="g", quality_status="ok",
        ))
        packets = [
            {"id": "fixture:good", "source_document_id": good.document_id,
             "provenance_status": "exact"},
            {"id": "fixture:tampered", "source_document_id": tampered.document_id,
             "provenance_status": "exact"},
        ]
        db.upsert_llm_daily_report(LlmDailyReportRow(
            report_type="daily", report_date="2026-11-02", quality_status="ok",
            evidence_json=json.dumps(packets),
        ))
        shared_hash = hashlib.sha256(b"shared raw bytes").hexdigest()
        for run in (
            SourceRun(run_id="run-1-hash-two-docs", source="fixture", status="ok",
                      row_count=1, raw_hash=shared_hash),
            SourceRun(run_id="run-2-hash-none", source="fixture", status="failed",
                      raw_hash="f" * 64),
            SourceRun(run_id="run-3-no-hash", source="fixture", status="ok"),
            SourceRun(run_id="run-4-padded-hash", source="fixture", status="ok",
                      raw_hash=f"  {shared_hash}  "),
            SourceRun(run_id="run-5-linked", source="fixture", status="ok",
                      details_json=json.dumps({"document_ids": [good.document_id]})),
        ):
            db.record_source_run(run)
        good_id = good.document_id
        shared_id = shared.document_id

    db_path = root / "data" / "stock.db"
    conn = sqlite3.connect(db_path)
    try:
        # 同一個 raw hash 再登錄一份 manifest，排序在原文件之前。
        conn.execute(
            "INSERT INTO source_documents (document_id, source, content_path, content_hash) "
            "SELECT 'source-doc:0-duplicate', source, content_path, content_hash "
            "FROM source_documents WHERE document_id=?",
            (shared_id,),
        )
        for suffix, text in _RESEARCH_TEXTS:
            conn.execute(
                "INSERT INTO research_documents "
                "(document_id, document_type, source_document_id, canonical_text) "
                "VALUES (?, 'fixture', ?, ?)",
                (f"research:{suffix}", good_id, text),
            )
        # 非 text 型別的 canonical_text（BLOB）。
        conn.execute(
            "INSERT INTO research_documents "
            "(document_id, document_type, source_document_id, canonical_text) "
            "VALUES ('research:l-blob', 'fixture', ?, X'20')",
            (good_id,),
        )
        conn.executemany(
            "INSERT INTO claims (claim_id, run_id, text) VALUES (?, '', ?)",
            [("claim-linked", "ok"), ("claim-orphan-1", "x"), ("claim-orphan-2", "y")],
        )
        conn.executemany(
            "INSERT INTO claim_evidence (claim_id, evidence_id) VALUES (?, ?)",
            [
                ("claim-linked", "fixture:good"),
                ("claim-missing", "fixture:good"),       # claim 不存在
                ("claim-linked", "fixture:missing"),     # evidence 不存在
            ],
        )
        conn.commit()
    finally:
        conn.close()

    (root / tampered.content_path).write_bytes(b"tampered after registration")
    (root / missing.content_path).unlink()


def _codes_by_document(report: dict, code: str) -> list[str]:
    return [
        item["document_id"]
        for item in report["database"]["research"]["findings"]
        if item["code"] == code
    ]


def test_audit_results_match_pre_optimization_baseline(tmp_path: Path) -> None:
    build_audit_fixture(tmp_path)

    report = audit_project(tmp_path)
    database = report["database"]

    assert _codes_by_document(report, "research_text_empty") == [
        "research:b-empty",
        "research:c-ascii-space",
        "research:d-unicode-space",
        "research:j-long-spaces",
    ]
    assert _codes_by_document(report, "research_text_encoding_suspect") == [
        "research:g-replacement-heavy",
    ]
    assert database["research"]["documents_checked"] == 15
    assert len(_codes_by_document(report, "research_raw_hash_mismatch")) == 1
    assert len(_codes_by_document(report, "research_raw_missing")) == 1

    orphans = database["integrity"]["orphan_counts"]
    assert orphans["claims_without_evidence"] == 2
    assert orphans["claim_evidence"] == 2

    assert report["raw_archive"]["checked"] == 4  # 5 份 manifest，1 份遺失
    assert len(report["raw_archive"]["missing"]) == 1
    assert len(report["raw_archive"]["mismatched"]) == 1

    unresolved = {item["run_id"]: item for item in database["unresolved_source_runs"]}
    assert sorted(unresolved) == [
        "run-1-hash-two-docs", "run-2-hash-none", "run-3-no-hash", "run-4-padded-hash",
    ]
    two_docs = unresolved["run-1-hash-two-docs"]["raw_hash_exact_document_ids"]
    assert len(two_docs) == 2 and two_docs[0] == "source-doc:0-duplicate"
    assert two_docs == sorted(two_docs)
    assert unresolved["run-4-padded-hash"]["raw_hash_exact_document_ids"] == two_docs
    assert unresolved["run-2-hash-none"]["raw_hash_exact_document_ids"] == []
    assert unresolved["run-3-no-hash"]["raw_hash_exact_document_ids"] == []

    assert database["llm_daily_reports_with_unresolved_evidence"] == 1
    finding = database["llm_daily_report_findings"][0]["unresolved_items"]
    assert finding == [{
        "index": 1, "evidence_id": "fixture:tampered",
        "reasons": ["raw_archive_not_replayable"],
    }]


def test_claims_without_evidence_fast_path_keeps_original_count(tmp_path: Path) -> None:
    db = StockDB.open(root=tmp_path)
    db.close()
    db_path = tmp_path / "data" / "stock.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO claims (claim_id, run_id, text) VALUES ('c1', '', 'x')")
        conn.execute("INSERT INTO claim_evidence (claim_id, evidence_id) VALUES ('c1', 'e1')")
        conn.commit()
    finally:
        conn.close()
    assert audit_project(tmp_path)["database"]["integrity"]["orphan_counts"][
        "claims_without_evidence"] == 0

    conn = sqlite3.connect(db_path)
    try:
        # 非 INTEGER 的 PRIMARY KEY 在 SQLite 可以是 NULL，且可以有多筆；
        # 原本的 NOT EXISTS 每筆都算，EXCEPT 會把它們併成一筆。報告要維持原本口徑。
        conn.execute("INSERT INTO claims (claim_id, run_id, text) VALUES (NULL, '', 'a')")
        conn.execute("INSERT INTO claims (claim_id, run_id, text) VALUES (NULL, '', 'b')")
        conn.commit()
    finally:
        conn.close()
    assert audit_project(tmp_path)["database"]["integrity"]["orphan_counts"][
        "claims_without_evidence"] == 2


def test_sql_whitespace_set_matches_python_strip() -> None:
    from bot.research_audit import _PY_WHITESPACE

    expected = "".join(ch for ch in map(chr, range(0x110000)) if ch.isspace())
    assert _PY_WHITESPACE == expected
    # 每個字元都要被 str.strip() 去掉，SQLite trim(X, Y) 也要給出同樣結果。
    conn = sqlite3.connect(":memory:")
    try:
        for ch in expected:
            assert (ch * 3).strip() == ""
            assert conn.execute("SELECT trim(?, ?)", (ch * 3, expected)).fetchone()[0] == ""
            text = f"{ch}字{ch}"
            assert conn.execute("SELECT trim(?, ?)", (text, expected)).fetchone()[0] == text.strip()
    finally:
        conn.close()


def test_raw_hash_cache_shares_digests_and_remembers_errors(tmp_path: Path) -> None:
    import pytest

    from bot.raw_hash_cache import RawHashCache

    first = tmp_path / "a.bin"
    first.write_bytes(b"a" * (3 * 1024 * 1024 + 7))  # 跨越多個讀取區塊
    second = tmp_path / "b.bin"
    second.write_bytes(b"")
    absent = tmp_path / "absent.bin"
    cache = RawHashCache(workers=4)
    cache.prefetch([first.resolve(), second.resolve(), absent.resolve(), first.resolve()])
    assert absent.resolve() not in cache  # 不是檔案的路徑不預先記錄
    assert cache.sha256(first.resolve()) == hashlib.sha256(first.read_bytes()).hexdigest()
    assert cache.sha256(second.resolve()) == hashlib.sha256(b"").hexdigest()
    first.write_bytes(b"changed")
    # 同一次執行內沿用已算好的值；新的快取（下一次稽核）一定重新讀檔。
    assert cache.sha256(first.resolve()) == hashlib.sha256(b"a" * (3 * 1024 * 1024 + 7)).hexdigest()
    assert RawHashCache().sha256(first.resolve()) == hashlib.sha256(b"changed").hexdigest()
    with pytest.raises(OSError):
        cache.sha256(absent.resolve())
    with pytest.raises(OSError):
        cache.sha256(absent.resolve())
