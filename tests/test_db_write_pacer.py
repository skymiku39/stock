"""連續寫入的行程要在交易邊界讓出寫入鎖（bot.db_write_pacer＋StockDB.transaction）。

2026-12-10：整批寫入一筆接一筆握著寫入鎖，其他行程等滿 busy_timeout 就回 database is locked。
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from bot.db_write_pacer import WriterPacer
from bot.stock_db import StockDB


def _pacer(clock, sleeps, **kwargs) -> WriterPacer:
    return WriterPacer(every=2.0, pause=0.25, clock=lambda: clock[0], sleep=sleeps.append, **kwargs)


def _transaction(pacer: WriterPacer, clock, *, start: float, seconds: float) -> bool:
    clock[0] = start + seconds
    return pacer.record(start)


def test_back_to_back_transactions_rest_once_the_writer_was_held_long_enough():
    clock, sleeps = [0.0], []
    pacer = _pacer(clock, sleeps)
    assert _transaction(pacer, clock, start=0.0, seconds=0.9) is False
    assert _transaction(pacer, clock, start=0.9, seconds=0.9) is False
    assert _transaction(pacer, clock, start=1.8, seconds=0.3) is True      # 累積 2.1 秒
    pacer.rest()
    assert sleeps == [0.25]
    assert _transaction(pacer, clock, start=2.1, seconds=1.0) is False     # 讓出後重新累計


def test_a_natural_gap_between_transactions_counts_as_having_yielded():
    clock, sleeps = [0.0], []
    pacer = _pacer(clock, sleeps)
    assert _transaction(pacer, clock, start=0.0, seconds=1.5) is False
    # 兩筆交易之間隔了 0.3 秒（抓資料、解析），其他行程已經有空檔。
    assert _transaction(pacer, clock, start=1.8, seconds=1.5) is False
    # 緊接著再寫才會累積到門檻。
    assert _transaction(pacer, clock, start=3.3, seconds=0.6) is True


def test_one_long_transaction_rests_right_after_it_commits():
    clock, sleeps = [0.0], []
    pacer = _pacer(clock, sleeps)
    assert _transaction(pacer, clock, start=0.0, seconds=5.0) is True


def test_zero_pause_disables_pacing():
    clock = [0.0]
    pacer = WriterPacer(every=2.0, pause=0.0, clock=lambda: clock[0], sleep=lambda _s: pytest.fail("slept"))
    assert _transaction(pacer, clock, start=0.0, seconds=60.0) is False
    pacer.wait_quiet()


def test_another_thread_waits_out_the_rest_before_starting_a_transaction():
    """同行程另一條執行緒若趁讓出時接著寫，其他行程還是沒有空檔。"""
    clock, sleeps = [0.0], []
    pacer = _pacer(clock, sleeps)
    assert _transaction(pacer, clock, start=0.0, seconds=2.0) is True
    clock[0] = 2.1
    pacer.wait_quiet()
    assert sleeps == [pytest.approx(0.15)]
    clock[0] = 2.3
    pacer.wait_quiet()
    assert len(sleeps) == 1


def _always_rest(db: StockDB, on_rest) -> None:
    db._write_pacer = WriterPacer(every=0.0, pause=0.25, sleep=on_rest)


def test_rest_happens_after_commit_with_the_writer_released(tmp_path: Path):
    db = StockDB.open(path=tmp_path / "pace.db")
    seen = []

    def on_rest(seconds: float) -> None:
        assert not db.conn.in_transaction
        # 另一條連線此刻不必等就能寫入，而且看得到剛提交的資料。
        other = sqlite3.connect(str(db.path), isolation_level=None, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            seen.append((seconds, other.execute(
                "SELECT COUNT(*) FROM sync_meta WHERE table_name LIKE 'pace-%'").fetchone()[0]))
            other.execute("INSERT INTO sync_meta(table_name) VALUES ('pace-other')")
            other.execute("COMMIT")
        finally:
            other.close()

    _always_rest(db, on_rest)
    try:
        with db.transaction(immediate=True) as conn:
            conn.execute("INSERT INTO sync_meta(table_name) VALUES ('pace-1')")
            conn.execute("INSERT INTO sync_meta(table_name) VALUES ('pace-2')")
        assert seen == [(0.25, 2)]
    finally:
        db.close()


def test_nested_transactions_never_rest_inside_the_outer_one(tmp_path: Path):
    db = StockDB.open(path=tmp_path / "nested.db")
    rests = []
    _always_rest(db, lambda _s: rests.append(db.conn.in_transaction))
    try:
        with db.transaction(immediate=True) as conn:
            for name in ("n-1", "n-2", "n-3"):
                with db.transaction() as inner:       # savepoint
                    inner.execute("INSERT INTO sync_meta(table_name) VALUES (?)", (name,))
                assert rests == []
            conn.execute("INSERT INTO sync_meta(table_name) VALUES ('n-4')")
        assert rests == [False]
    finally:
        db.close()


def test_failed_transaction_rolls_back_whole_and_does_not_rest(tmp_path: Path):
    db = StockDB.open(path=tmp_path / "rollback.db")
    rests = []
    _always_rest(db, rests.append)
    try:
        with pytest.raises(RuntimeError):
            with db.transaction(immediate=True) as conn:
                conn.execute("INSERT INTO sync_meta(table_name) VALUES ('r-1')")
                with db.transaction() as inner:
                    inner.execute("INSERT INTO sync_meta(table_name) VALUES ('r-2')")
                raise RuntimeError("boom")
        assert rests == []
        assert db.conn.execute("SELECT COUNT(*) FROM sync_meta WHERE table_name LIKE 'r-%'").fetchone()[0] == 0
    finally:
        db.close()


def test_database_objects_on_one_path_share_a_pacer(tmp_path: Path):
    first = StockDB.open(path=tmp_path / "shared.db")
    second = StockDB.open(path=tmp_path / "shared.db")
    other = StockDB.open(path=tmp_path / "other.db")
    try:
        assert first._write_pacer is second._write_pacer
        assert first._write_pacer is not other._write_pacer
    finally:
        first.close(), second.close(), other.close()


_WRITER = """
import sys, time
from pathlib import Path
import bot.db_write_pacer as pacing
pacing.WRITER_YIELD_EVERY_SECONDS = 0.3
pacing.WRITER_YIELD_SECONDS = 0.25
from bot.stock_db import StockDB
db = StockDB.open(path=Path(sys.argv[1]))
end = time.perf_counter() + float(sys.argv[2])
print("ready", flush=True)
while time.perf_counter() < end:
    with db.transaction(immediate=True) as conn:
        conn.execute("INSERT OR REPLACE INTO sync_meta(table_name) VALUES ('bulk')")
        time.sleep(0.02)
db.close()
"""


def test_second_process_can_write_while_another_writes_continuously(tmp_path: Path):
    """真的開兩個行程：一方連續寫入 3 秒，另一方期間每次寫入都要在一秒內成功。

    寫入方每筆交易握著寫入鎖 20 毫秒、交易之間只隔幾十微秒，而且寫得少、不會觸發 WAL
    checkpoint（checkpoint 期間寫入鎖是放開的，會意外給出空檔）——這是批次一筆接一筆寫入的
    最壞情形。不讓出時等待方每 100 毫秒輪詢一次幾乎撞不進去，要等寫入方整個跑完；讓出後每
    0.3 秒就有 0.25 秒空檔。
    """
    path = tmp_path / "contended.db"
    db = StockDB.open(path=path)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    writer = subprocess.Popen([sys.executable, "-c", _WRITER, str(path), "3"], cwd=Path.cwd(), env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                              errors="replace")
    waits = []
    try:
        assert writer.stdout.readline().strip() == "ready", writer.stderr.read()
        time.sleep(0.2)                                   # 讓寫入方先進入連續寫入
        index = 0
        while writer.poll() is None:
            started = time.perf_counter()
            with db.transaction(immediate=True) as conn:
                conn.execute("INSERT INTO sync_meta(table_name) VALUES (?)", (f"contender-{index}",))
            if writer.poll() is None:
                waits.append(time.perf_counter() - started)
            index += 1
            time.sleep(0.02)
        assert writer.wait(timeout=20) == 0, writer.stderr.read()
    finally:
        if writer.poll() is None:
            writer.kill()
        writer.stdout.close(), writer.stderr.close()
        db.close()
    assert len(waits) >= 15, waits
    assert max(waits) < 1.0, sorted(waits)[-5:]


def test_long_write_transaction_logs_who_held_the_lock(tmp_path: Path, caplog):
    """握鎖太久要在握鎖的行程留下紀錄：被擋的一方只看得到 database is locked。"""
    import logging
    db = StockDB.open(path=tmp_path / "slow.db")
    clock = [0.0]
    db._write_pacer = WriterPacer(every=1e9, pause=0.0, clock=lambda: clock[0])
    try:
        with caplog.at_level(logging.WARNING):
            with db.transaction(immediate=True) as conn:        # 短交易：不記
                conn.execute("INSERT INTO sync_meta(table_name) VALUES ('fast')")
                clock[0] += 14.0
            assert not [r for r in caplog.records if "held the database" in r.getMessage()]
            with db.transaction(immediate=True) as conn:        # 巢狀只算最外層，記一次
                with db.transaction() as inner:
                    inner.execute("INSERT INTO sync_meta(table_name) VALUES ('slow')")
                    clock[0] += 40.0
            with pytest.raises(RuntimeError):                    # 失敗回復的交易一樣握過鎖
                with db.transaction(immediate=True):
                    clock[0] += 20.0
                    raise RuntimeError("boom")
        messages = [r.getMessage() for r in caplog.records if "held the database" in r.getMessage()]
        assert len(messages) == 2
        assert "40.0s" in messages[0] and "20.0s" in messages[1]
        assert "test_db_write_pacer.py" in messages[0]           # 指得出呼叫端
        assert "test_long_write_transaction_logs_who_held_the_lock" in messages[0]
        assert db.conn.execute("SELECT COUNT(*) FROM sync_meta WHERE table_name IN ('fast','slow')").fetchone()[0] == 2
    finally:
        db.close()
