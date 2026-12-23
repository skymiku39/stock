"""舊日誌清理（bot.log_cleanup）的測試；只操作 tmp_path。"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from bot import log_cleanup
from bot.config import Settings


def _file(path: Path, age_days: float, size: int = 10) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    mtime = time.time() - age_days * 86400
    os.utime(path, (mtime, mtime))
    return path


@pytest.fixture
def project(tmp_path) -> Path:
    (tmp_path / "src" / "bot").mkdir(parents=True)  # --root 要像專案根目錄才會執行
    return tmp_path


def test_deletes_only_old_files_including_subdirectories(tmp_path) -> None:
    log = tmp_path / "log"
    old = _file(log / "old.log", 40, size=3)
    nested = _file(log / "sub" / "deep" / "old.log", 31, size=4)
    new = _file(log / "new.log", 29)

    result = log_cleanup.cleanup(log, 30)

    assert result == {"deleted": 2, "bytes": 7, "skipped": 0, "kept": 1}
    assert not old.exists() and not nested.exists()
    assert new.exists()
    assert nested.parent.is_dir()  # 空目錄留著


@pytest.mark.parametrize("days", [0, -1])
def test_non_positive_days_is_disabled(tmp_path, days) -> None:
    old = _file(tmp_path / "log" / "old.log", 400)

    result = log_cleanup.cleanup(tmp_path / "log", days)

    assert result == {"deleted": 0, "bytes": 0, "skipped": 0, "kept": 0, "disabled": True}
    assert old.exists()


def test_dry_run_counts_without_deleting(tmp_path) -> None:
    old = _file(tmp_path / "log" / "old.log", 40, size=5)

    result = log_cleanup.cleanup(tmp_path / "log", 30, dry_run=True)

    assert result == {"deleted": 1, "bytes": 5, "skipped": 0, "kept": 0}
    assert old.exists()


def test_refuses_directory_not_named_log(tmp_path) -> None:
    old = _file(tmp_path / "data" / "old.log", 40)

    with pytest.raises(ValueError):
        log_cleanup.cleanup(tmp_path / "data", 30)
    assert old.exists()


def test_does_not_follow_linked_directory(tmp_path) -> None:
    outside = _file(tmp_path / "outside" / "old.log", 40)
    log = tmp_path / "log"
    log.mkdir()
    link = log / "linked"
    try:
        import _winapi
        _winapi.CreateJunction(str(outside.parent), str(link))
    except ImportError:
        link.symlink_to(outside.parent, target_is_directory=True)

    result = log_cleanup.cleanup(log, 30)

    assert result["deleted"] == 0
    assert outside.exists()


def test_delete_failure_is_counted_as_skipped(tmp_path, monkeypatch) -> None:
    locked = _file(tmp_path / "log" / "locked.log", 40)
    _file(tmp_path / "log" / "old.log", 40, size=2)
    original = Path.unlink

    def unlink(self, *args, **kwargs):
        if self.name == "locked.log":
            raise PermissionError("in use")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)

    result = log_cleanup.cleanup(tmp_path / "log", 30)

    assert result == {"deleted": 1, "bytes": 2, "skipped": 1, "kept": 0}
    assert locked.exists()


def test_cli_exits_zero_and_prints_summary(project, tmp_path, capsys) -> None:
    old = _file(tmp_path / "log" / "old.log", 40)

    assert log_cleanup.main(["--root", str(tmp_path), "--days", "30", "--dry-run"]) == 0
    assert "會刪除 1 個" in capsys.readouterr().out
    assert old.exists()

    assert log_cleanup.main(["--root", str(tmp_path), "--days", "30"]) == 0
    assert "已刪除 1 個" in capsys.readouterr().out
    assert not old.exists()


def test_cli_without_days_uses_setting(project, tmp_path, monkeypatch) -> None:
    old = _file(tmp_path / "log" / "old.log", 40)
    monkeypatch.delenv("LOG_RETENTION_DAYS", raising=False)

    assert log_cleanup.main(["--root", str(tmp_path)]) == 0
    assert old.exists()  # 預設 0：不清理

    (tmp_path / ".env").write_text("LOG_RETENTION_DAYS=30\n", encoding="utf-8")
    assert log_cleanup.main(["--root", str(tmp_path)]) == 0
    assert not old.exists()


def test_cli_exits_zero_on_error(project, tmp_path, monkeypatch, capsys) -> None:
    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(log_cleanup, "cleanup", boom)

    assert log_cleanup.main(["--root", str(tmp_path), "--days", "30"]) == 0
    assert "boom" in capsys.readouterr().err


@pytest.mark.parametrize("days, expected", [(-1, False), (0, False), (30, True)])
def test_scheduler_job_depends_on_retention_days(tmp_path, days, expected) -> None:
    from bot.scheduler import Scheduler

    settings = Settings(symbols=["2330"], log_retention_days=days, _env_file=None)  # type: ignore[call-arg]
    jobs = {j.name: j for j in Scheduler(settings, project_root=tmp_path, dry_run=True).jobs}

    assert ("log_cleanup" in jobs) is expected
    if expected:
        assert jobs["log_cleanup"].interval_min == 1440
        assert jobs["log_cleanup"].extra_args == ["--root", str(tmp_path)]


def test_llm_calls_directory_is_never_cleaned(tmp_path) -> None:
    log = tmp_path / "log"
    top = _file(log / "llm_calls" / "llm_calls_2026-01-01.jsonl", 400)
    deep = _file(log / "llm_calls" / "archive" / "old.jsonl", 400)
    other = _file(log / "sub" / "llm_calls" / "old.log", 400)  # 只排除 log 正下方的那個

    assert log_cleanup.cleanup(log, 30)["deleted"] == 1
    assert top.exists() and deep.exists() and not other.exists()


def test_cli_refuses_root_without_project_source(tmp_path, capsys) -> None:
    old = _file(tmp_path / "log" / "old.log", 40)

    assert log_cleanup.main(["--root", str(tmp_path), "--days", "30"]) == 2
    assert "拒絕清理" in capsys.readouterr().err
    assert old.exists()
