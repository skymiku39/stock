"""單一實例鎖（bot.process_lock）與盯盤、串流的重複啟動防護：不連網、不登入券商、不送通知。"""
import json
import os
from pathlib import Path

import pytest

from bot import quote_stream as qs
from bot import smile_watch as sw
from bot.process_lock import ProcessLock, busy_message


def test_lock_is_exclusive_records_pid_and_can_be_reacquired(tmp_path):
    path = tmp_path / "data" / ".x.lock"
    first, second = ProcessLock(path), ProcessLock(path)
    assert first.acquire()
    try:
        assert not second.acquire()
        assert second.holder_pid() == os.getpid()
        assert f"PID {os.getpid()}" in busy_message("測試", second)
    finally:
        first.release()
    assert second.holder_pid() is None          # 釋放時清掉 PID
    assert second.acquire()
    second.release()


def test_scheduler_lock_keeps_its_path(tmp_path):
    from bot.scheduler import _ProcessLock
    lock = _ProcessLock(tmp_path)
    assert lock.path == tmp_path / "data" / ".scheduler.lock"
    assert lock.acquire()
    try:
        assert not _ProcessLock(tmp_path).acquire()
    finally:
        lock.release()


# ---- smile_watch ----
@pytest.fixture
def watch_cfg(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sw.watch_control, "watch_paused", lambda root: False)
    cfg = tmp_path / "smile_watch.json"
    cfg.write_text(json.dumps({"targets": [{"symbol": "1514", "reference": 105}]}), encoding="utf-8")
    calls = []

    def fake_watch(args, targets, root, logger):   # 取代登入券商與輪詢報價的主體
        calls.append(args.out_dir)
        return 7

    monkeypatch.setattr(sw, "_watch", fake_watch)
    return cfg, tmp_path / "out", calls


def test_second_smile_watch_exits_without_connecting(watch_cfg, caplog):
    cfg, out, calls = watch_cfg
    holder = ProcessLock(out / sw.LOCK_NAME)
    assert holder.acquire()
    try:
        assert sw.main(["--config", str(cfg), "--out-dir", str(out)]) == 0
    finally:
        holder.release()
    assert calls == []
    assert f"PID {os.getpid()}" in caplog.text
    # 釋放後可以正常啟動，跑完也會放掉鎖
    assert sw.main(["--config", str(cfg), "--out-dir", str(out)]) == 7
    assert calls == [str(out)]
    assert holder.acquire()
    holder.release()


def test_smile_watch_once_does_not_take_the_lock(watch_cfg):
    cfg, out, calls = watch_cfg
    holder = ProcessLock(out / sw.LOCK_NAME)
    assert holder.acquire()
    try:
        assert sw.main(["--config", str(cfg), "--out-dir", str(out), "--once"]) == 7
    finally:
        holder.release()
    assert calls == [str(out)]


def test_watcher_temp_file_name_has_pid(tmp_path, monkeypatch):
    replaced = []
    original = Path.replace

    def spy(self, target):
        replaced.append(self.name)
        return original(self, target)

    monkeypatch.setattr(Path, "replace", spy)
    watcher = sw.SmileWatcher(tmp_path)
    watcher._write(tmp_path / "state.json", {"a": 1})
    assert replaced == [f"state.json.{os.getpid()}.tmp"]
    assert json.loads((tmp_path / "state.json").read_text(encoding="utf-8")) == {"a": 1}
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


# ---- quote_stream ----
class _NoLogin:
    def __init__(self, *args, **kwargs):
        raise AssertionError("拿不到鎖時不應該建立券商連線")


def test_second_quote_stream_exits_without_login(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(qs, "StreamSession", _NoLogin)
    holder = ProcessLock(tmp_path / qs.LOCK_REL)
    assert holder.acquire()
    try:
        code = qs.main(["2002", "--root", str(tmp_path), "--seconds", "60", "--no-archive"])
    finally:
        holder.release()
    assert code == 0                                # 排程器把 0 當成正常結束，下一分鐘再試
    out = json.loads(capsys.readouterr().out)
    assert f"PID {os.getpid()}" in out["skipped"]


def test_quote_stream_status_ignores_the_lock(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(qs, "StreamSession", _NoLogin)
    holder = ProcessLock(tmp_path / qs.LOCK_REL)
    assert holder.acquire()
    try:
        assert qs.main(["--root", str(tmp_path), "--status"]) == 1   # 沒有狀態檔＝沒在跑
    finally:
        holder.release()
    assert json.loads(capsys.readouterr().out)["running"] is False
