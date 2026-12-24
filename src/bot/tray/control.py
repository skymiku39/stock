"""系統匣的管理動作：排程器啟停、手動收集、Kill Switch、登入時自動啟動。

都是純函式（外部指令與登錄檔經參數注入），方便測試；不 import bot.tray.status，避免循環 import。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import List, Optional

from bot.runtime_state import read_json

SCHEDULER_TASK = "SkyMiku Stock Daily Scheduler"
AUTOSTART_VALUE = "StockLabTray"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
WATCH_JOB = "smile_watch"
STREAM_JOB = "quote_stream"   # 永豐串流：整個交易時段都在跑，和盯盤一樣不能擋住重啟
CHAT_JOB = "discord_chat"     # Discord 聊天室互動：全天常駐
COLLECTION_JOBS = ("daily_inputs", "collection", "research")
BUSY_EXIT_CODE = 4  # 背景已有人在收集（bot.daily_collection 的忙碌結束碼）
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class ControlError(RuntimeError):
    """訊息直接給使用者看（中文）。"""


def run_powershell(script: str, timeout: float = 60.0,
                   runner=subprocess.run) -> "tuple[int, str, str]":
    try:
        done = runner(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-Command", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, creationflags=_NO_WINDOW)
    except subprocess.TimeoutExpired as exc:
        raise ControlError("PowerShell 執行逾時") from exc
    except OSError as exc:
        raise ControlError(f"無法執行 PowerShell：{exc}") from exc
    return done.returncode, done.stdout or "", done.stderr or ""


def _last_line(text: str) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1] if lines else ""


# ---- 排程器 ----------------------------------------------------------------
def _scheduler_status(root) -> dict:
    data = read_json(Path(root) / "data" / "scheduler_status.json")
    return data if isinstance(data, dict) else {}


def running_jobs(root) -> List[str]:
    jobs = _scheduler_status(root).get("jobs")
    if not isinstance(jobs, dict):
        return []
    return sorted(name for name, job in jobs.items()
                  if isinstance(job, dict) and job.get("state") == "running")


def blocking_jobs(root) -> List[str]:
    """會擋住停止排程器的工作。盯盤排除：它整個交易時段都在跑，每輪最多 50 分鐘才自己結束，
    算進去的話盤中就永遠不能重啟。"""
    return [name for name in running_jobs(root) if name not in (WATCH_JOB, STREAM_JOB, CHAT_JOB)]


def scheduler_pid(root) -> Optional[int]:
    try:
        pid = int(_scheduler_status(root).get("pid"))
    except (TypeError, ValueError):
        return None
    return pid if pid > 0 else None


def start_scheduler(*, ps=run_powershell) -> None:
    code, _out, err = ps(f"Start-ScheduledTask -TaskName '{SCHEDULER_TASK}'")
    if code != 0:
        raise ControlError(f"啟動排程器失敗：{_last_line(err) or f'結束碼 {code}'}")


def stop_scheduler(root, *, wait_seconds: float = 30.0, ps=run_powershell) -> None:
    busy = blocking_jobs(root)
    if busy:
        raise ControlError(f"有工作正在執行：{'、'.join(busy)}，等它們結束再試")
    pid = scheduler_pid(root)
    script = f"Stop-ScheduledTask -TaskName '{SCHEDULER_TASK}'\n"
    if pid is not None:
        script += (
            f"$deadline = (Get-Date).AddSeconds({wait_seconds})\n"
            f"while ((Get-Process -Id {pid} -ErrorAction SilentlyContinue) -and "
            f"(Get-Date) -lt $deadline) {{ Start-Sleep -Milliseconds 500 }}\n"
            f"if (Get-Process -Id {pid} -ErrorAction SilentlyContinue) "
            f"{{ Write-Output 'STILL_RUNNING'; exit 2 }}\n")
    code, _out, err = ps(script, timeout=wait_seconds + 30)
    if code == 2:
        raise ControlError(f"排程器程序還沒結束（pid {pid}）")
    if code != 0:
        raise ControlError(f"停止排程器失敗：{_last_line(err) or f'結束碼 {code}'}")


def restart_scheduler(root, *, ps=run_powershell) -> None:
    stop_scheduler(root, ps=ps)
    start_scheduler(ps=ps)


# ---- 手動收集 --------------------------------------------------------------
def collection_commands(root, python: Optional[Path] = None) -> List[List[str]]:
    if python is None:
        candidate = Path(sys.executable).with_name("python.exe")  # pythonw 沒有標準輸出
        python = candidate if candidate.exists() else Path(sys.executable)
    return [[str(python), "-m", "bot.daily_collection", "--root", str(root)],
            [str(python), "-m", "bot.daily_research", "--root", str(root), "--collect-only"]]


def run_collection(root, *, runner=subprocess.run, timeout: float = 1800.0) -> str:
    busy = [name for name in blocking_jobs(root) if name in COLLECTION_JOBS]
    if busy:
        raise ControlError(f"背景正在收集（{'、'.join(busy)}），不用再手動跑")
    root = Path(root)
    log_path = root / "log" / "tray_collect.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    codes = []
    with log_path.open("ab") as log:
        for command in collection_commands(root):
            try:
                done = runner(command, cwd=str(root), stdout=log, stderr=subprocess.STDOUT,
                              stdin=subprocess.DEVNULL, timeout=timeout, creationflags=_NO_WINDOW)
            except subprocess.TimeoutExpired as exc:
                raise ControlError("收集逾時，已中止") from exc
            codes.append(done.returncode)
    if all(code == 0 for code in codes):
        return "收集完成"
    if BUSY_EXIT_CODE in codes:
        return "背景正在收集，這次略過"
    bad = next(code for code in codes if code != 0)
    return f"收集結束，結束碼 {bad}（看 log/tray_collect.log）"


# ---- Kill Switch ------------------------------------------------------------
def kill_switch_paths(root) -> dict:
    from bot.risk_guard import KILL_SWITCH_FILENAME
    root = Path(root)
    return {"正式": root / "data" / KILL_SWITCH_FILENAME,
            "模擬": root / "data" / "simulation" / "data" / KILL_SWITCH_FILENAME}


def kill_switch_engaged(root) -> List[str]:
    """只看旗標檔在不在：不建立資料夾、不載入 Settings（每 15 秒會被呼叫）。"""
    return [label for label, path in kill_switch_paths(root).items() if path.exists()]


def _guards(root):
    from bot.config import Settings
    from bot.risk_guard import RiskGuard
    settings = Settings()
    return (RiskGuard(settings=settings, project_root=Path(root)),
            RiskGuard(settings=settings, project_root=Path(root) / "data" / "simulation"))


def engage_kill_switch(root, reason: str = "tray_manual") -> None:
    for guard in _guards(root):  # 正式與模擬一起，同儀表板
        guard.engage_kill_switch(reason)


def release_kill_switch(root) -> None:
    for guard in _guards(root):
        guard.release_kill_switch()


# ---- 登入時自動啟動（HKCU Run，不需要系統管理員）-------------------------------
def autostart_command(root, python: Optional[Path] = None) -> str:
    python = python or Path(sys.executable).with_name("pythonw.exe")
    return f'"{python}" -m bot.tray --root "{root}"'


def _winreg(reg):
    if reg is not None:
        return reg
    try:
        import winreg
    except ImportError:
        return None
    return winreg


def autostart_enabled(reg=None) -> bool:
    reg = _winreg(reg)
    if reg is None:
        return False
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_READ) as key:
            reg.QueryValueEx(key, AUTOSTART_VALUE)
        return True
    except OSError:  # FileNotFoundError 也是 OSError：沒有這個值或機碼
        return False


def set_autostart(root, enabled: bool, reg=None) -> None:
    reg = _winreg(reg)
    if reg is None:
        raise ControlError("只有 Windows 能設定登入時自動啟動")
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_SET_VALUE) as key:
            if enabled:
                reg.SetValueEx(key, AUTOSTART_VALUE, 0, reg.REG_SZ, autostart_command(root))
            else:
                try:
                    reg.DeleteValue(key, AUTOSTART_VALUE)
                except FileNotFoundError:
                    pass  # 本來就沒有，不算錯
    except OSError as exc:
        raise ControlError(f"寫入登錄檔失敗：{exc}") from exc
