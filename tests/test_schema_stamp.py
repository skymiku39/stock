"""別的行程檢查過的資料庫結構不必重做，也就不必拿寫入鎖；有任何改變就要重新完整檢查。"""
import sqlite3

import pytest

from bot import stock_db
from bot.stock_db import StockDB


@pytest.fixture
def passes(monkeypatch, tmp_path):
    runs, original = [], StockDB._run_schema_init
    monkeypatch.setattr(StockDB, "_run_schema_init", lambda self: runs.append(1) or original(self))

    def reopen():
        """模擬新的行程：清掉這個行程記得的結果再開一次，回傳跑了幾次完整檢查。"""
        stock_db._SCHEMA_VERIFIED.clear()
        runs.clear()
        StockDB.open(root=tmp_path).close()
        return len(runs)
    return reopen


def _path(root):
    return stock_db.default_db_path(root)


def test_a_new_process_opens_while_another_holds_the_writer(passes, tmp_path):
    assert passes() == 1
    writer = sqlite3.connect(_path(tmp_path), isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        assert passes() == 0
    finally:
        writer.execute("ROLLBACK")
        writer.close()


def test_changed_schema_code_or_receipt_is_checked_again(passes, tmp_path, monkeypatch):
    passes()
    conn = sqlite3.connect(_path(tmp_path))
    conn.execute("DROP INDEX idx_memory_events_memory")
    conn.commit()
    assert passes() == 1 and passes() == 0
    assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='idx_memory_events_memory'").fetchone()
    monkeypatch.setattr(stock_db, "_SCHEMA_CODE_DIGEST", "別的版本")
    assert passes() == 1 and passes() == 0
    conn.execute("UPDATE schema_migrations SET checksum = 'x' WHERE version = (SELECT MAX(version) FROM schema_migrations)")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        passes()


def test_a_failed_check_leaves_no_stamp(passes, tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(StockDB, "_ensure_memory_fts", staticmethod(lambda conn: 1 / 0))
        with pytest.raises(ZeroDivisionError):
            passes()
    assert passes() == 1
