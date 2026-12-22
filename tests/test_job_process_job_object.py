"""排程器的工作子行程放進 KILL_ON_JOB_CLOSE job object：排程器被強制結束時子行程一併結束。"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time

import pytest

from bot import job_process
from bot.config import Settings
from bot.job_process import ChildProcessJob, create_child_process_job, run_with_deadline
from bot.scheduler import Scheduler

windows_only = pytest.mark.skipif(os.name != "nt", reason="job object 只在 Windows 使用")


class FakeApi:
    def __init__(self, *, fail_create=False, fail_assign=False):
        self.fail_create = fail_create
        self.fail_assign = fail_assign
        self.calls = []

    def create_kill_on_close_job(self):
        self.calls.append(("create",))
        if self.fail_create:
            raise OSError(5, "access denied")
        return 42

    def assign(self, handle, pid):
        self.calls.append(("assign", handle, pid))
        if self.fail_assign:
            raise OSError(5, "nested job not allowed")

    def resume(self, pid):
        self.calls.append(("resume", pid))

    def close(self, handle):
        self.calls.append(("close", handle))


class FakeProc:
    def __init__(self, pid):
        self.pid = pid


class FakeLogger:
    def __init__(self):
        self.warnings, self.debugs = [], []

    def warning(self, msg, *args):
        self.warnings.append(msg % args)

    def debug(self, msg, *args):
        self.debugs.append(msg % args)


def test_every_child_is_assigned_then_resumed(monkeypatch):
    monkeypatch.setattr(job_process, "_is_windows", lambda: True)
    api = FakeApi()
    job = create_child_process_job(FakeLogger(), api=api)
    assert isinstance(job, ChildProcessJob)
    for pid in (101, 102, 103):
        assert job.adopt(FakeProc(pid)) is True
    assert api.calls == [("create",),
                         ("assign", 42, 101), ("resume", 101),
                         ("assign", 42, 102), ("resume", 102),
                         ("assign", 42, 103), ("resume", 103)]


def test_assign_failure_only_warns_and_still_resumes(monkeypatch):
    monkeypatch.setattr(job_process, "_is_windows", lambda: True)
    api, logger = FakeApi(fail_assign=True), FakeLogger()
    job = create_child_process_job(logger, api=api)
    assert job.adopt(FakeProc(7)) is False
    assert job.adopt(FakeProc(8)) is False
    assert ("resume", 7) in api.calls and ("resume", 8) in api.calls
    assert len(logger.warnings) == 1 and "PID 7" in logger.warnings[0]   # 之後的失敗不重複警告
    assert job.assign_failures == 2


def test_job_creation_failure_falls_back_to_no_job(monkeypatch):
    monkeypatch.setattr(job_process, "_is_windows", lambda: True)
    logger = FakeLogger()
    assert create_child_process_job(logger, api=FakeApi(fail_create=True)) is None
    assert logger.warnings and "job object" in logger.warnings[0]


def test_non_windows_never_touches_the_api(monkeypatch, tmp_path):
    monkeypatch.setattr(job_process, "_is_windows", lambda: False)
    api = FakeApi()
    assert create_child_process_job(FakeLogger(), api=api) is None
    assert api.calls == []

    class ExplodingJob:
        def adopt(self, proc):
            raise AssertionError("adopt must not be called off Windows")

    with (tmp_path / "job.log").open("w") as log:
        rc = run_with_deadline([sys.executable, "-c", "pass"], cwd=tmp_path, env=None,
                               stdout=log, timeout=30, child_job=ExplodingJob())
    assert rc == 0


@windows_only
def test_run_with_deadline_adopts_suspended_child_before_it_runs(tmp_path):
    marker = tmp_path / "ran"
    real = job_process._Kernel32JobApi()
    adopted = []

    class RecordingJob:
        def adopt(self, proc):
            adopted.append((proc.pid, marker.exists()))
            time.sleep(0.5)
            real.resume(proc.pid)
            return True

    with (tmp_path / "job.log").open("w") as log:
        rc = run_with_deadline([sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"],
                               cwd=tmp_path, env=None, stdout=log, timeout=30, child_job=RecordingJob())
    assert rc == 0
    assert len(adopted) == 1
    assert adopted[0][1] is False, "child must stay suspended until it has been adopted"
    assert marker.exists()


@windows_only
def test_adopt_error_terminates_the_suspended_child(tmp_path, monkeypatch):
    procs = []
    actual_popen = subprocess.Popen

    def record(*args, **kwargs):
        procs.append(actual_popen(*args, **kwargs))
        return procs[-1]

    monkeypatch.setattr(subprocess, "Popen", record)

    class BrokenJob:
        def adopt(self, proc):
            raise OSError("ResumeThread failed")

    with (tmp_path / "job.log").open("w") as log:
        with pytest.raises(OSError):
            run_with_deadline([sys.executable, "-c", "import time; time.sleep(60)"],
                              cwd=tmp_path, env=None, stdout=log, timeout=30, child_job=BrokenJob())
    assert procs[0].poll() is not None


def _scheduler(tmp_path, **kwargs):
    return Scheduler(Settings(_env_file=None, symbols=["2330"]), project_root=tmp_path, **kwargs)


def test_scheduler_run_creates_job_and_passes_it_to_every_job(tmp_path, monkeypatch):
    sentinel = object()
    created = []
    monkeypatch.setattr("bot.scheduler.create_child_process_job",
                        lambda logger: created.append(logger) or sentinel)
    seen = []
    monkeypatch.setattr("bot.scheduler.run_with_deadline", lambda *a, **k: seen.append(k["child_job"]) or 0)
    sch = _scheduler(tmp_path)
    jobs, sch.jobs = sch.jobs, []
    sch.run()   # 沒有工作時直接結束，但 job object 已在啟動時建立
    assert created == [sch.logger] and sch._child_job is sentinel
    for job in jobs[:2]:
        sch._run_job(job)
    assert seen == [sentinel] * len(jobs[:2])


def test_dry_run_scheduler_does_not_create_job(tmp_path, monkeypatch):
    monkeypatch.setattr("bot.scheduler.create_child_process_job",
                        lambda logger: pytest.fail("dry-run must not create a job object"))
    sch = _scheduler(tmp_path, dry_run=True)
    sch.jobs = []
    sch.run()
    assert sch._child_job is None


_PARENT = textwrap.dedent("""
    import subprocess, sys, time
    from pathlib import Path
    from bot.job_process import create_child_process_job, run_with_deadline
    import threading

    pid_file = Path(sys.argv[1])
    job = create_child_process_job()
    assert job is not None, "job object creation failed"
    child = ("import os, subprocess, sys, time; from pathlib import Path; "
             "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']); "
             "Path(sys.argv[1]).write_text(f'{os.getpid()} {g.pid}'); time.sleep(120)")
    def launch():
        with open(pid_file.with_suffix('.log'), 'w') as log:
            run_with_deadline([sys.executable, '-c', child, str(pid_file)], cwd='.', env=None,
                              stdout=log, timeout=300, child_job=job)
    threading.Thread(target=launch, daemon=True).start()
    time.sleep(300)
""")


def _kernel32():
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.OpenProcess.restype = wintypes.HANDLE
    k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.WaitForSingleObject.restype = wintypes.DWORD
    k.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    return k


def _exits_within(k, handle, seconds):
    """行程是否在 seconds 秒內結束；沒結束就由測試自己收掉（handle 在結束父行程前就開好，不會誤殺別人）。"""
    exited = k.WaitForSingleObject(handle, int(seconds * 1000)) == 0
    if not exited:
        k.TerminateProcess(handle, 1)
    return exited


@windows_only
@pytest.mark.slow
def test_killing_the_owner_kills_children_and_grandchildren(tmp_path):
    k = _kernel32()
    pid_file = tmp_path / "pids.txt"
    src = os.path.dirname(os.path.dirname(job_process.__file__))
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [src, os.environ.get("PYTHONPATH")]))}
    parent = subprocess.Popen([sys.executable, "-c", _PARENT, str(pid_file)], cwd=tmp_path, env=env,
                              creationflags=subprocess.CREATE_NO_WINDOW)
    handles = []
    try:
        deadline = time.monotonic() + 30
        while not (pid_file.exists() and pid_file.read_text().strip()) and time.monotonic() < deadline:
            assert parent.poll() is None, "parent exited early"
            time.sleep(0.1)
        for pid in map(int, pid_file.read_text().split()):
            handle = k.OpenProcess(0x00100000 | 0x0001, False, pid)  # SYNCHRONIZE | PROCESS_TERMINATE
            assert handle, f"cannot open PID {pid}"
            handles.append(handle)
        assert all(k.WaitForSingleObject(h, 0) != 0 for h in handles), "children must be alive before the kill"
        parent.kill()   # TerminateProcess：信號處理程式不會跑，和 Stop-ScheduledTask 的強制結束相同
        parent.wait(timeout=10)
        child, grandchild = (_exits_within(k, h, 5) for h in handles)
        assert child, "child survived its owner"
        assert grandchild, "grandchild survived its owner"
    finally:
        if parent.poll() is None:
            parent.kill()
        for h in handles:
            k.TerminateProcess(h, 1)
            k.CloseHandle(h)
