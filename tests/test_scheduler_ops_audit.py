"""排程器運維體檢（2026-12-10）的回歸測試：設定過期、失敗原因、途中換版、單一工作出錯。"""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

from bot.config import Settings
from bot.runtime_state import scheduler_restart_reasons
from bot.scheduler import Scheduler

NOW = dt.datetime(2026, 12, 10, 10, 0)


def _scheduler(tmp_path, **overrides):
    values = dict(_env_file=None, symbols=["2330"], scheduler_market_hours_only=False,
                  scheduler_daily_all_enabled=True)
    values.update(overrides)
    return Scheduler(Settings(**values), project_root=tmp_path)  # type: ignore[arg-type]


def _job(sch, name):
    return next(j for j in sch.jobs if j.name == name)


def _status(sch):
    return json.loads(sch.status_path.read_text(encoding="utf-8"))


def _touch_later(path: Path, seconds: float = 30.0) -> None:
    stamp = path.stat().st_mtime + seconds
    os.utime(path, (stamp, stamp))


def test_model_recovery_probe_follows_env_changed_after_start(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("LLM_PROVIDER=codex_app_server\n", encoding="utf-8")
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    sch = Scheduler(Settings(_env_file=str(env), symbols=["2330"]), project_root=tmp_path)  # type: ignore[call-arg]
    seen = []
    monkeypatch.setattr("bot.model_recovery.refresh_blocked_model",
                        lambda root, settings: seen.append(settings.llm_provider) or 0.0)
    research = _job(sch, "research")
    sch._job_eligible(research, NOW, once=False)
    sch._write_status("running")
    assert seen == ["codex_app_server"]
    assert _status(sch)["config"]["env_changed_since_start"] is False

    env.write_text("LLM_PROVIDER=claude\n", encoding="utf-8")
    _touch_later(env)
    sch._job_eligible(research, NOW, once=False)
    sch._write_status("running")
    assert seen[-1] == "claude"                       # 探測用新提供者，不會蓋掉它的「被擋」紀錄
    assert sch.settings.llm_provider == "codex_app_server"   # 工作清單等仍是啟動時的設定
    status = _status(sch)
    assert status["config"]["env_changed_since_start"] is True
    assert status["config"]["started_epoch"] > 0


def test_unreadable_env_keeps_previous_settings(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("LLM_PROVIDER=codex_app_server\n", encoding="utf-8")
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    sch = Scheduler(Settings(_env_file=str(env), symbols=["2330"]), project_root=tmp_path)  # type: ignore[call-arg]
    env.write_text("LLM_PROVIDER=not-a-provider\n", encoding="utf-8")
    _touch_later(env)
    assert sch._live_settings() is sch.settings


def test_model_probe_error_does_not_break_eligibility(tmp_path, monkeypatch):
    sch = _scheduler(tmp_path)

    def boom(root, settings):
        raise RuntimeError("probe exploded")

    monkeypatch.setattr("bot.model_recovery.refresh_blocked_model", boom)
    assert sch._job_eligible(_job(sch, "research"), NOW, once=False) is True


def test_one_job_dispatch_error_does_not_starve_later_jobs(tmp_path, monkeypatch):
    sch = _scheduler(tmp_path, scheduler_run_on_start=False)
    dispatched = []

    def dispatch(job, now):
        dispatched.append(job.name)
        if job is sch.jobs[-1]:
            sch.stop()
        if job is sch.jobs[0]:
            raise RuntimeError("bad job")

    monkeypatch.setattr(sch, "_dispatch", dispatch)
    monkeypatch.setattr("bot.scheduler.code_identity", lambda root: {})
    assert sch.run() == 0
    assert dispatched == [j.name for j in sch.jobs]


def test_busy_exit_records_which_lock_and_job(tmp_path, monkeypatch):
    monkeypatch.setattr("bot.scheduler.run_with_deadline", lambda *a, **k: 4)
    sch = _scheduler(tmp_path)
    research, collection = _job(sch, "research"), _job(sch, "collection")
    assert research._lock.acquire(blocking=False)     # 研究正在跑
    try:
        assert sch._run_job(collection, NOW) == 4
    finally:
        research._lock.release()
    entry = _status(sch)["jobs"]["collection"]
    assert entry["state"] == "busy" and collection.consecutive_failures == 0
    assert ".scheduler.lock" in entry["error"] and "research" in entry["error"]
    log_text = Path(entry["log_path"]).read_text(encoding="utf-8")
    assert "busy" in log_text and "research" in log_text

    assert sch._run_job(_job(sch, "daily_inputs"), NOW) == 4
    entry = _status(sch)["jobs"]["daily_inputs"]
    assert ".daily-inputs.lock" in entry["error"] and "手動" in entry["error"]


def test_blocked_exit_records_reason_from_research_status(tmp_path, monkeypatch):
    monkeypatch.setattr("bot.scheduler.run_with_deadline", lambda *a, **k: 3)
    monkeypatch.setattr("bot.scheduler.now_tw", lambda: NOW)
    path = tmp_path / "data/daily_research" / NOW.date().isoformat() / "status.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"outcome": "blocked", "error": "Model blocked 3 symbols: quota"}),
                    encoding="utf-8")
    sch = _scheduler(tmp_path)
    research = _job(sch, "research")
    research.consecutive_failures = 2
    assert sch._run_job(research, NOW) == 3
    entry = _status(sch)["jobs"]["research"]
    assert entry["state"] == "blocked" and "Model blocked 3 symbols" in entry["error"]
    assert research.consecutive_failures == 2          # 被擋不算失敗，也不歸零
    # 之後成功一次就歸零，並留下成功時間。
    monkeypatch.setattr("bot.scheduler.run_with_deadline", lambda *a, **k: 0)
    assert sch._run_job(research, NOW) == 0
    entry = _status(sch)["jobs"]["research"]
    assert research.consecutive_failures == 0 and entry["consecutive_failures"] == 0
    assert entry["state"] == "succeeded" and entry["last_success_at"] and entry["error"] == ""


def test_failed_job_status_carries_last_log_line(tmp_path, monkeypatch):
    def crash(cmd, *, stdout, **kwargs):
        stdout.write("Traceback (most recent call last):\n"
                     "ModuleNotFoundError: No module named 'bot.research_notify'\n")
        return 1

    monkeypatch.setattr("bot.scheduler.run_with_deadline", crash)
    sch = _scheduler(tmp_path)
    assert sch._run_job(_job(sch, "macro"), NOW) == 1
    status = _status(sch)
    assert "No module named 'bot.research_notify'" in status["jobs"]["macro"]["error"]
    assert status["last_error"].startswith("exit_code=1")


def test_code_change_during_run_is_flagged(tmp_path, monkeypatch):
    heads = iter(["a" * 40, "b" * 40, "c" * 40, "c" * 40])
    monkeypatch.setattr("bot.scheduler.git_head", lambda root: next(heads))
    monkeypatch.setattr("bot.scheduler.run_with_deadline", lambda *a, **k: 1)
    sch = _scheduler(tmp_path)
    macro = _job(sch, "macro")
    sch._run_job(macro, NOW)
    entry = _status(sch)["jobs"]["macro"]
    assert entry["code_changed_during_run"] is True and entry["code_head"] == "a" * 40
    assert "aaaaaaa→bbbbbbb" in entry["error"]
    sch._run_job(macro, NOW)                           # 版本沒變就不標示
    entry = _status(sch)["jobs"]["macro"]
    assert entry["code_changed_during_run"] is False and "→" not in entry["error"]


def test_dry_run_leaves_live_scheduler_status_alone(tmp_path, monkeypatch):
    from bot import scheduler as module
    for name in list(os.environ):
        if name.startswith("SCHEDULER_"):
            monkeypatch.delenv(name)
    status_path = tmp_path / "data/scheduler_status.json"
    live = {"state": "running", "pid": 4242, "heartbeat_at": "2026-12-10T10:00:00+08:00",
            "jobs": {"research": {"state": "running", "started_at": "2026-12-10T09:51:33+08:00"}}}
    _write(status_path, live)
    held = module._ProcessLock(tmp_path)
    assert held.acquire()                               # 模擬正式排程器正在執行
    try:
        assert module.main(["--dry-run", "--once", "--root", str(tmp_path)]) == 0
        assert json.loads(status_path.read_text(encoding="utf-8")) == live
    finally:
        held.release()
    # 沒有其他排程器時，dry-run 照舊寫狀態檔。
    assert module.main(["--dry-run", "--once", "--root", str(tmp_path)]) == 0
    after = json.loads(status_path.read_text(encoding="utf-8"))
    assert after["pid"] == os.getpid() and after["jobs"]["research"]["state"] != "running"


def _write(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")


def test_restart_reasons_for_env_and_scheduler_code(tmp_path):
    import hashlib
    _write(tmp_path / "src/bot/scheduler.py", "new code\n")
    _write(tmp_path / "src/bot/config.py", "same\n")
    same = hashlib.sha256((tmp_path / "src/bot/config.py").read_bytes()).hexdigest()
    _write(tmp_path / ".env", "X=1\n")
    env_mtime = (tmp_path / ".env").stat().st_mtime
    status = {"state": "running", "pid": 77,
              "runtime": {"files": {"src/bot/scheduler.py": "old-digest", "src/bot/config.py": same,
                                    "src/bot/elsewhere.py": "ignored"}},
              "config": {"started_epoch": env_mtime + 60}}
    reasons = scheduler_restart_reasons(tmp_path, status)
    assert len(reasons) == 1 and "scheduler.py" in reasons[0] and "config.py" not in reasons[0]

    status["config"]["started_epoch"] = env_mtime - 60
    assert any(".env" in r for r in scheduler_restart_reasons(tmp_path, status))

    # 舊版排程器沒有 config：用看門狗記錄的程序建立時間，pid 要相同。
    del status["config"]
    _write(tmp_path / "data/watchdog_status.json",
           {"services": {"scheduler": {"observation": {"pid": 77, "created_epoch": env_mtime - 60}}}})
    assert any(".env" in r for r in scheduler_restart_reasons(tmp_path, status))
    status["pid"] = 78
    assert not any(".env" in r for r in scheduler_restart_reasons(tmp_path, status))

    assert scheduler_restart_reasons(tmp_path, {**status, "state": "stopped"}) == []
    assert scheduler_restart_reasons(tmp_path, {}) == []


def test_freshness_reports_scheduler_needing_restart(tmp_path):
    from bot import data_freshness as fresh
    tz = dt.timezone(dt.timedelta(hours=8))
    now = dt.datetime(2026, 12, 10, 12, tzinfo=tz)
    _write(tmp_path / "src/bot/scheduler.py", "new code\n")
    _write(tmp_path / "data/scheduler_status.json", {
        "state": "running", "pid": 1, "heartbeat_at": now.isoformat(),
        "runtime": {"files": {"src/bot/scheduler.py": "old-digest"}},
        "jobs": {"collection": {"state": "failed", "finished_at": now.isoformat(),
                                "error": "exit_code=1：boom"}}})
    checks = {c["name"]: c for c in fresh._scheduler(tmp_path, now)}
    assert checks["排程器需要重啟"]["status"] == fresh.WARN
    assert "scheduler.py" in checks["排程器需要重啟"]["detail"]
    assert "boom" in checks["排程工作"]["detail"]


def test_powershell_scripts_with_chinese_text_have_utf8_bom():
    # Windows PowerShell 5.1 把沒有 BOM 的檔案當成系統字碼頁（cp950）讀，中文字串會讓整支腳本剖析失敗。
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    missing = [p.name for p in sorted(scripts.glob("*.ps1"))
               if any(byte > 127 for byte in p.read_bytes()) and not p.read_bytes().startswith(b"\xef\xbb\xbf")]
    assert missing == []


def test_system_preflight_module_is_runnable(tmp_path):
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"), PYTHONIOENCODING="utf-8")
    done = subprocess.run([sys.executable, "-m", "bot.system_preflight", "--help"], cwd=tmp_path, env=env,
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    assert done.returncode == 0 and "stock-system-preflight" in done.stdout


def test_system_preflight_cli_announces_long_audit_on_stderr(monkeypatch, tmp_path, capsys):
    from types import SimpleNamespace
    from bot.system_preflight import SystemPreflightReport
    from bot.system_preflight_cli import main
    monkeypatch.setattr("bot.system_preflight_cli.Settings", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr("bot.system_preflight_cli.run_system_preflight",
                        lambda *a, **k: SystemPreflightReport(fetched_at="t", root=str(tmp_path), status="ready",
                                                              checks=[], summary="ready"))
    assert main(["--root", str(tmp_path), "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["status"] == "ready" and "--skip-audit" in captured.err
    assert main(["--root", str(tmp_path), "--json", "--skip-audit"]) == 0
    assert capsys.readouterr().err == ""


def test_import_sweep_survives_a_module_that_parses_argv_on_import(monkeypatch):
    """Streamlit 腳本在 import 時解析命令列；不能讓它把預檢自己的參數當成錯誤而結束行程。"""
    import sys

    from bot import system_preflight

    monkeypatch.setattr(sys, "argv", ["stock-system-preflight", "--skip-audit", "--imports"])
    checks = system_preflight._import_checks()
    assert checks[0].status == "ok", checks[0].extra
    assert sys.argv == ["stock-system-preflight", "--skip-audit", "--imports"]
