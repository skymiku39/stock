"""系統匣管理動作：全部用假的 PowerShell、runner、登錄檔，不碰真正的系統。"""
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot.tray import control


def write_status(root, jobs, pid=None):
    path = root / "data" / "scheduler_status.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"jobs": {name: {"state": state} for name, state in jobs.items()}}
    if pid is not None:
        data["pid"] = pid
    path.write_text(json.dumps(data), encoding="utf-8")


class FakePs:
    def __init__(self, *codes):
        self.codes = list(codes) or [0]
        self.calls = []

    def __call__(self, script, timeout=60.0):
        self.calls.append(script)
        code = self.codes.pop(0) if len(self.codes) > 1 else self.codes[0]
        return code, "", "boom\nlast line" if code else ""


def test_blocking_jobs_excludes_smile_watch(tmp_path):
    write_status(tmp_path, {"smile_watch": "running", "research": "running", "macro": "succeeded"})
    assert control.running_jobs(tmp_path) == ["research", "smile_watch"]
    assert control.blocking_jobs(tmp_path) == ["research"]
    assert control.running_jobs(tmp_path / "missing") == []


def test_scheduler_pid(tmp_path):
    assert control.scheduler_pid(tmp_path) is None
    write_status(tmp_path, {}, pid=1234)
    assert control.scheduler_pid(tmp_path) == 1234


def test_stop_refuses_while_job_running_and_does_not_call_powershell(tmp_path):
    write_status(tmp_path, {"research": "running", "company": "running"})
    ps = FakePs()
    with pytest.raises(control.ControlError, match="有工作正在執行：company、research"):
        control.stop_scheduler(tmp_path, ps=ps)
    assert ps.calls == []


def test_stop_allows_running_smile_watch(tmp_path):
    write_status(tmp_path, {"smile_watch": "running"}, pid=4321)
    ps = FakePs(0)
    control.stop_scheduler(tmp_path, ps=ps)
    assert len(ps.calls) == 1
    assert "Stop-ScheduledTask" in ps.calls[0] and "4321" in ps.calls[0]


def test_stop_exit_code_2_means_process_still_alive(tmp_path):
    write_status(tmp_path, {}, pid=99)
    with pytest.raises(control.ControlError, match=r"還沒結束（pid 99）"):
        control.stop_scheduler(tmp_path, ps=FakePs(2))
    with pytest.raises(control.ControlError, match="last line"):
        control.stop_scheduler(tmp_path, ps=FakePs(1))


def test_start_failure_reports_last_stderr_line():
    with pytest.raises(control.ControlError, match="last line"):
        control.start_scheduler(ps=FakePs(1))


def test_restart_stops_then_starts(tmp_path):
    ps = FakePs(0)
    control.restart_scheduler(tmp_path, ps=ps)
    assert "Stop-ScheduledTask" in ps.calls[0] and "Start-ScheduledTask" in ps.calls[1]
    # 停不下來就不啟動
    ps = FakePs(1)
    write_status(tmp_path, {"research": "running"})
    with pytest.raises(control.ControlError):
        control.restart_scheduler(tmp_path, ps=ps)
    assert ps.calls == []


def test_run_powershell_uses_runner_and_hides_window():
    seen = {}

    def runner(cmd, **kwargs):
        seen.update(cmd=cmd, **kwargs)
        return SimpleNamespace(returncode=3, stdout="o", stderr="e")

    assert control.run_powershell("Get-Date", runner=runner) == (3, "o", "e")
    assert seen["cmd"][-2:] == ["-Command", "Get-Date"] and seen["capture_output"]
    assert seen["creationflags"] == control._NO_WINDOW


def test_collection_commands(tmp_path):
    python = Path("py.exe")
    first, second = control.collection_commands(tmp_path, python)
    assert first == ["py.exe", "-m", "bot.daily_collection", "--root", str(tmp_path)]
    assert second == ["py.exe", "-m", "bot.daily_research", "--root", str(tmp_path), "--collect-only"]
    assert control.collection_commands(tmp_path)[0][0]  # 預設 python 一定有值


def fake_runner(*codes):
    calls = []
    queue = list(codes)

    def runner(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return SimpleNamespace(returncode=queue.pop(0))
    runner.calls = calls
    return runner


def test_run_collection_results(tmp_path):
    runner = fake_runner(0, 0)
    assert control.run_collection(tmp_path, runner=runner) == "收集完成"
    assert len(runner.calls) == 2 and runner.calls[0][1]["cwd"] == str(tmp_path)
    assert (tmp_path / "log" / "tray_collect.log").exists()
    assert control.run_collection(tmp_path, runner=fake_runner(0, 4)) == "背景正在收集，這次略過"
    assert control.run_collection(tmp_path, runner=fake_runner(4, 1)) == "背景正在收集，這次略過"
    assert control.run_collection(tmp_path, runner=fake_runner(0, 7)) == (
        "收集結束，結束碼 7（看 log/tray_collect.log）")


def test_run_collection_timeout_and_busy(tmp_path):
    def slow(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 1)

    with pytest.raises(control.ControlError, match="逾時"):
        control.run_collection(tmp_path, runner=slow)
    write_status(tmp_path, {"daily_inputs": "running"})
    runner = fake_runner(0, 0)
    with pytest.raises(control.ControlError, match="背景正在收集（daily_inputs）"):
        control.run_collection(tmp_path, runner=runner)
    assert runner.calls == []


def test_kill_switch_engaged_only_looks_at_files(tmp_path):
    assert control.kill_switch_engaged(tmp_path) == []
    assert not (tmp_path / "data").exists()  # 不建立任何資料夾
    paths = control.kill_switch_paths(tmp_path)
    assert paths["正式"] == tmp_path / "data" / ".kill_switch"
    assert paths["模擬"] == tmp_path / "data" / "simulation" / "data" / ".kill_switch"
    paths["模擬"].parent.mkdir(parents=True)
    paths["模擬"].write_text("x", encoding="utf-8")
    assert control.kill_switch_engaged(tmp_path) == ["模擬"]
    paths["正式"].write_text("x", encoding="utf-8")
    assert control.kill_switch_engaged(tmp_path) == ["正式", "模擬"]


def test_autostart_command_format(tmp_path):
    command = control.autostart_command(tmp_path, Path("C:/py/pythonw.exe"))
    assert command == f'"{Path("C:/py/pythonw.exe")}" -m bot.tray --root "{tmp_path}"'
    default = control.autostart_command(tmp_path)
    assert default.startswith('"') and "pythonw.exe" in default and default.endswith(f'"{tmp_path}"')


class FakeKey:
    def __init__(self, store):
        self.store = store

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeReg:
    HKEY_CURRENT_USER = "HKCU"
    KEY_READ, KEY_SET_VALUE, REG_SZ = 1, 2, 3

    def __init__(self):
        self.store = {}
        self.opened = []

    def OpenKey(self, hive, path, reserved, access):
        self.opened.append((hive, path))
        return FakeKey(self.store)

    def QueryValueEx(self, key, name):
        if name not in self.store:
            raise FileNotFoundError(name)
        return self.store[name], self.REG_SZ

    def SetValueEx(self, key, name, reserved, kind, value):
        self.store[name] = value

    def DeleteValue(self, key, name):
        if name not in self.store:
            raise FileNotFoundError(name)
        del self.store[name]


def test_autostart_enable_disable_with_fake_registry(tmp_path):
    reg = FakeReg()
    assert not control.autostart_enabled(reg)
    control.set_autostart(tmp_path, True, reg)
    assert control.autostart_enabled(reg)
    assert reg.store[control.AUTOSTART_VALUE] == control.autostart_command(tmp_path)
    assert reg.opened[0] == ("HKCU", control.RUN_KEY)
    control.set_autostart(tmp_path, False, reg)
    assert not control.autostart_enabled(reg)
    control.set_autostart(tmp_path, False, reg)  # 值不存在不算錯


def test_autostart_without_winreg(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "winreg", None)  # import 會丟 ImportError
    assert not control.autostart_enabled()
    with pytest.raises(control.ControlError):
        control.set_autostart(tmp_path, True)
