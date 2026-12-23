"""結構初始化裡的全文索引筆數檢查不能掃整張 content 表（2026-12-23 握鎖 41 秒的根因）。"""
import sqlite3

import pytest

from bot.stock_db import StockDB


def _fts5_available() -> bool:
    try:
        sqlite3.connect(":memory:").execute("CREATE VIRTUAL TABLE t USING fts5(x)")
        return True
    except sqlite3.OperationalError:
        return False


pytestmark = pytest.mark.skipif(not _fts5_available(), reason="SQLite build without FTS5")


def _conn():
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.execute("CREATE TABLE research_chunks (chunk_id TEXT PRIMARY KEY, document_id TEXT, text TEXT)")
    conn.execute("CREATE TABLE memory_items (memory_id TEXT PRIMARY KEY, content TEXT, summary TEXT, "
                 "keywords TEXT, subject TEXT)")
    return conn


def _traced(conn, call):
    seen = []
    conn.set_trace_callback(seen.append)
    try:
        call(conn)
    finally:
        conn.set_trace_callback(None)
    return [" ".join(sql.split()) for sql in seen]


def test_docsize_count_matches_the_full_count_through_inserts_and_deletes():
    conn = _conn()
    StockDB._ensure_research_fts(conn)
    for i in range(5):
        conn.execute("INSERT INTO research_chunks VALUES (?,?,?)", (f"c{i}", "d", f"營收 成長 {i}"))
    conn.execute("DELETE FROM research_chunks WHERE chunk_id = 'c1'")
    conn.execute("UPDATE research_chunks SET text = '毛利率' WHERE chunk_id = 'c2'")
    full = conn.execute("SELECT COUNT(*) FROM research_chunks_fts").fetchone()[0]
    assert StockDB._fts_row_count(conn, "research_chunks_fts") == full == 4


def test_startup_check_does_not_read_the_fts_content_tables():
    conn = _conn()
    StockDB._ensure_research_fts(conn)
    StockDB._ensure_memory_fts(conn)
    conn.execute("INSERT INTO research_chunks VALUES ('c1', 'd', '營收')")
    conn.execute("INSERT INTO memory_items VALUES ('m1', '內容', '', '', '')")

    statements = _traced(conn, StockDB._ensure_research_fts) + _traced(conn, StockDB._ensure_memory_fts)

    assert any("research_chunks_fts_docsize" in sql for sql in statements)
    assert any("memory_items_fts_docsize" in sql for sql in statements)
    assert not [sql for sql in statements if "_fts_content" in sql]
    assert "SELECT COUNT(*) FROM research_chunks_fts" not in statements
    assert "SELECT COUNT(*) FROM memory_items_fts" not in statements
    # 筆數一致時不重建
    assert not [sql for sql in statements if "rebuild" in sql or sql.startswith("DELETE FROM memory_items_fts")]


def test_memory_index_is_still_rebuilt_when_it_is_out_of_step():
    conn = _conn()
    conn.execute("INSERT INTO memory_items VALUES ('m1', '台積電 法說', '', '', '')")
    conn.execute("INSERT INTO memory_items VALUES ('m2', '聯發科 營收', '', '', '')")
    StockDB._ensure_memory_fts(conn)          # 索引是後來才建的：0 筆對 2 筆
    assert StockDB._fts_row_count(conn, "memory_items_fts") == 2
    assert conn.execute("SELECT memory_id FROM memory_items_fts WHERE memory_items_fts MATCH '聯發科'").fetchone()[0] == "m2"


def test_tables_without_docsize_fall_back_to_the_full_count():
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.execute("CREATE VIRTUAL TABLE plain_fts USING fts5(body, columnsize=0)")
    conn.execute("INSERT INTO plain_fts(body) VALUES ('a'), ('b'), ('c')")
    assert StockDB._fts_row_count(conn, "plain_fts") == 3
