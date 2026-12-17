"""Durable registration receipts; replay never infers historical provenance."""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict
import hashlib
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from bot.stock_db import SourceDocumentRow, StockDB, default_db_path


def write_receipt(root: Path, row: SourceDocumentRow) -> str:
    payload = json.dumps({"version": 1, "document": asdict(row)},
                         ensure_ascii=False, sort_keys=True).encode("utf-8")
    receipt_id = hashlib.sha256(payload).hexdigest()
    directory = root / "data" / "source_registration_receipts"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{receipt_id}.json"
    if path.exists():
        if path.read_bytes() != payload:
            raise ValueError("registration receipt content mismatch")
        return receipt_id
    fd, name = tempfile.mkstemp(dir=directory, suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return receipt_id


def commit_registration(db: StockDB, receipt_id: str, row: SourceDocumentRow,
                        *, replay: bool = False) -> None:
    """Manifest, exact run links and acknowledgement share one transaction.

    Replay preserves an existing manifest and all run statuses/errors/dates.
    A receipt acknowledges registration, not successful parsing or ingestion.
    """
    # Reserve the writer before reading; WAL read-to-write upgrades can
    # fail with SQLITE_BUSY_SNAPSHOT without honoring busy_timeout.
    with db.transaction(immediate=True) as conn:
        existing = db.get_source_document(row.document_id)
        if existing and existing.content_hash != row.content_hash:
            raise ValueError("manifest hash conflict")
        if not replay or existing is None:
            db.upsert_source_document(row)
        if row.ingestion_run_id:
            run = db.get_ingestion_run(row.ingestion_run_id)
            if run is None or run.source != row.source:
                raise ValueError("registration ingestion is missing or mismatched")
            for table, column, run_id in (
                ("ingestion_runs", "metadata_json", run.run_id),
                ("source_runs", "details_json", run.source_run_id or run.run_id),
            ):
                stored = conn.execute(f"SELECT {column} FROM {table} WHERE run_id=?",
                                      (run_id,)).fetchone()
                if stored is None:
                    raise ValueError(f"registration {table} link is missing")
                metadata = json.loads(stored[0] or "{}")
                ids = metadata.setdefault("document_ids", [])
                if not isinstance(ids, list):
                    raise ValueError("invalid document_ids metadata")
                if row.document_id not in ids:
                    ids.append(row.document_id)
                conn.execute(f"UPDATE {table} SET {column}=? WHERE run_id=?",
                             (json.dumps(metadata, ensure_ascii=False), run_id))
        conn.execute("INSERT OR IGNORE INTO source_registration_receipts VALUES (?,?,?)",
                     (receipt_id, row.document_id, row.ingestion_run_id))


def recover_registrations(root: Path, *, apply: bool = False, verify_registered: bool = False) -> dict:
    """Preview uses SQLite mode=ro and never initializes schema or cloud cache."""
    root = Path(root).resolve()
    # 先列 raw 再讀資料庫：收集程序先寫 raw、再登錄 manifest。預覽要跑十幾分鐘，
    # 最後才列 raw 的話，期間新寫入且已登錄的檔案會被誤列為 unresolved（2026-11-17 有 15 個）。
    raw_listing = sorted(str(p.relative_to(root)).replace("\\", "/")
                         for p in (root / "data" / "raw").rglob("*") if p.is_file())
    path = default_db_path(root)
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) if path.exists() else None
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")} if conn else set()
    acknowledged = {r[0] for r in conn.execute("SELECT receipt_id FROM source_registration_receipts")} if "source_registration_receipts" in tables else set()
    registered = {str(r[0]).replace("\\", "/") for r in conn.execute("SELECT content_path FROM source_documents")} if "source_documents" in tables else set()
    # 已登錄且已確認的收據：資料庫有同一份文件（hash 相同）並已有確認紀錄。
    registered_hashes = {r[0]: r[1] for r in conn.execute("SELECT document_id, content_hash FROM source_documents")} if "source_documents" in tables else {}
    report = {"dry_run": not apply, "receipts": [], "applied": 0,
              "unresolved_raw": [], "policy": "exact_receipt_and_hash_only",
              "registered_hash_check": "verified" if verify_registered else "skipped"}

    def is_registered(receipt: Path, row: SourceDocumentRow) -> bool:
        return receipt.stem in acknowledged and registered_hashes.get(row.document_id) == row.content_hash
    provable_paths: set[str] = set()
    candidates = []
    absent_documents = set()
    from bot.source_registry import _safe_part, is_source_document_replayable
    # 同一份 raw 常被多份收據引用；以 (路徑, hash) 快取重算 SHA-256 的結果。
    # 為什麼：8 萬份收據逐份重算，正式資料上預覽要跑好幾分鐘還沒結束。
    replayable_cache: dict[tuple[str, str], bool] = {}

    def replayable(row: SourceDocumentRow) -> bool:
        key = (str(row.content_path), str(row.content_hash))
        if key not in replayable_cache:
            replayable_cache[key] = is_source_document_replayable(root, row)
        return replayable_cache[key]

    raw_root = (root / "data" / "raw").resolve()  # 固定路徑只算一次

    def parse_receipt(receipt: Path, payload: bytes) -> SourceDocumentRow:
        if hashlib.sha256(payload).hexdigest() != receipt.stem:
            raise ValueError("receipt hash mismatch")
        data = json.loads(payload)
        if data.get("version") != 1:
            raise ValueError("unsupported receipt version")
        row = SourceDocumentRow(**data["document"])
        if row.document_id != f"source-doc:{_safe_part(row.source)}:{row.content_hash}":
            raise ValueError("document identity mismatch")
        return row

    def prefetch(batch: list, pool: ThreadPoolExecutor) -> None:
        """平行預先算好這批收據需要的 raw hash，結果與逐份計算相同。"""
        pending = {}
        for receipt, payload in batch:
            if isinstance(payload, Exception):
                continue
            try:
                row = parse_receipt(receipt, payload)
                (root / row.content_path).resolve().relative_to(raw_root)
            except Exception:
                continue
            key = (str(row.content_path), str(row.content_hash))
            if not verify_registered and is_registered(receipt, row):
                continue  # 已登錄的不預先算 hash
            if row.retrieved_at and key not in replayable_cache and key not in pending:
                pending[key] = row
        futures = {key: pool.submit(is_source_document_replayable, root, row)
                   for key, row in pending.items()}
        for key, future in futures.items():
            try:
                replayable_cache[key] = future.result()
            except Exception:
                pass  # 主迴圈會自己重算並照原本方式處理例外

    def read_batches(pool: ThreadPoolExecutor, batch_size: int = 2000):
        # 分批讀收據並預先平行算 hash，避免一次把 24 萬份收據都留在記憶體。
        for start in range(0, len(receipt_paths), batch_size):
            batch = []
            for receipt in receipt_paths[start:start + batch_size]:
                try:
                    batch.append((receipt, receipt.read_bytes()))
                except OSError as exc:
                    batch.append((receipt, exc))
            prefetch(batch, pool)
            yield from batch

    pool = ThreadPoolExecutor(max_workers=8)
    try:
        # 在 try 內列出收據：glob 失敗時 finally 仍會關閉連線（與改版前相同）。
        receipt_paths = sorted((root / "data" / "source_registration_receipts").glob("*.json"))
        for receipt, payload in read_batches(pool):
            item = {"receipt_id": receipt.stem, "state": "unresolved"}
            try:
                if isinstance(payload, Exception):
                    raise payload
                row = parse_receipt(receipt, payload)
                raw_path = (root / row.content_path).resolve()
                raw_path.relative_to(raw_root)
                if not row.retrieved_at or (verify_registered or not is_registered(receipt, row)) and not replayable(row):
                    raise ValueError("raw missing, hash mismatch, or retrieval date absent")
                if row.ingestion_run_id:
                    ingestion = conn.execute("SELECT source, source_run_id FROM ingestion_runs WHERE run_id=?",
                                             (row.ingestion_run_id,)).fetchone() if conn else None
                    if not ingestion or ingestion[0] != row.source:
                        raise ValueError("ingestion missing or mismatched")
                    source_run = conn.execute("SELECT source FROM source_runs WHERE run_id=?",
                                              (ingestion[1] or row.ingestion_run_id,)).fetchone()
                    if not source_run or source_run[0] != row.source:
                        raise ValueError("source run missing or mismatched")
                existing = conn.execute("SELECT content_hash FROM source_documents WHERE document_id=?",
                                        (row.document_id,)).fetchone() if "source_documents" in tables else None
                if existing and existing[0] != row.content_hash:
                    raise ValueError("manifest hash conflict")
                provable_paths.add(row.content_path.replace("\\", "/"))
                item.update(document_id=row.document_id, ingestion_run_id=row.ingestion_run_id,
                            state="registered" if receipt.stem in acknowledged and existing else "recoverable")
                if item["state"] == "recoverable":
                    candidates.append((item, row))
                    if not existing:
                        absent_documents.add(row.document_id)
            except (ValueError, TypeError, KeyError, OSError, sqlite3.Error) as exc:
                item["reason"] = str(exc)
            report["receipts"].append(item)
    finally:
        pool.shutdown()
        if conn:
            conn.close()
    # Multiple original attempts for an absent manifest cannot be ordered by
    # filename/hash. Keep all receipts and require an explicit resolution.
    candidate_counts = Counter(row.document_id for _, row in candidates)
    ambiguous = {doc_id for doc_id in absent_documents if candidate_counts[doc_id] > 1}
    for item, row in candidates:
        if row.document_id in ambiguous:
            item.update(state="unresolved", reason="multiple original registrations for absent manifest")
            provable_paths.discard(row.content_path.replace("\\", "/"))
    candidates = [(item, row) for item, row in candidates if item["state"] == "recoverable"]
    if apply and candidates:
        db = StockDB.open(root=root)
        try:
            for item, row in candidates:
                try:
                    # apply 前重新確認，不用預覽階段的快取。
                    if not is_source_document_replayable(root, row):
                        raise ValueError("raw changed after preview")
                    commit_registration(db, item["receipt_id"], row, replay=True)
                    item["state"] = "applied"
                    registered.add(row.content_path.replace("\\", "/"))
                    report["applied"] += 1
                except (ValueError, TypeError, sqlite3.Error) as exc:
                    item.update(state="unresolved", reason=str(exc))
        finally:
            db.close()
    known = registered | provable_paths
    report["unresolved_raw"] = [p for p in raw_listing if p not in known]
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Preview exact raw registration recovery; no source inference")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--verify-registered", action="store_true",
                        help="已登錄的收據也重算 raw hash（預設跳過，raw 正確性交給資料稽核）")
    parser.add_argument("--summary", action="store_true",
                        help="只輸出各狀態筆數與未解決的前 20 筆（正式資料有 8 萬多份收據）")
    args = parser.parse_args(argv)
    report = recover_registrations(args.root, apply=args.apply, verify_registered=args.verify_registered)
    print(json.dumps(summarize(report) if args.summary else report, ensure_ascii=False, indent=2))
    return 2 if report["unresolved_raw"] or any(r["state"] == "unresolved" for r in report["receipts"]) else 0


def summarize(report: dict, *, sample: int = 20) -> dict:
    unresolved = [r for r in report["receipts"] if r["state"] == "unresolved"]
    return {
        "dry_run": report["dry_run"],
        "policy": report["policy"],
        "registered_hash_check": report.get("registered_hash_check"),
        "applied": report["applied"],
        "receipt_states": dict(Counter(r["state"] for r in report["receipts"])),
        "unresolved_reasons": dict(Counter(r.get("reason", "") for r in unresolved)),
        "unresolved_receipts_sample": unresolved[:sample],
        "unresolved_raw_count": len(report["unresolved_raw"]),
        "unresolved_raw_sample": report["unresolved_raw"][:sample],
    }


if __name__ == "__main__":
    raise SystemExit(main())
