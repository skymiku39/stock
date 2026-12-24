"""背景排程器與新掛牌 ETF no_data_yet 偵測的回歸測試。"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from bot.config import Settings


def _settings(**overrides) -> Settings:
    defaults = dict(symbols=["2330"], _env_file=None)
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# Scheduler 任務建構
# ---------------------------------------------------------------------------


def test_scheduler_builds_both_jobs_by_default(tmp_path) -> None:
    from bot.scheduler import Scheduler

    sch = Scheduler(_settings(), project_root=tmp_path, dry_run=True)
    names = {j.name for j in sch.jobs}
    assert names == {"macro", "fundamentals", "research", "company", "history_fetch",
                     "overnight_brief", "overnight_brief_update",
                     "finmind_crosscheck", "fmp_fundamentals",
                     "smile_mood_log", "smile_mood_log_update",
                     "material_news", "material_news_full", "health_notify", "market_reference"}


def test_scheduler_skips_disabled_jobs() -> None:
    from bot.scheduler import Scheduler

    sch = Scheduler(
        _settings(
            scheduler_macro_interval_min=0,
            scheduler_fundamentals_interval_min=0,
            scheduler_research_interval_min=0,
            scheduler_company_interval_min=0,
            scheduler_history_fetch_interval_min=0,
            scheduler_smile_watch_enabled=False,
            scheduler_quote_stream_enabled=False,
            scheduler_overnight_brief_enabled=False,
            scheduler_finmind_crosscheck_enabled=False,
            scheduler_fmp_enabled=False,
            scheduler_smile_mood_log_enabled=False,
            scheduler_material_news_interval_min=0,
            scheduler_health_notify_enabled=False,
            scheduler_market_reference_enabled=False,
        ),
        dry_run=True,
    )
    assert sch.jobs == []


def test_scheduler_smile_watch_job_needs_config_file(tmp_path) -> None:
    import datetime as dt

    from bot.scheduler import Scheduler

    def job(**kw):
        sch = Scheduler(_settings(**kw), project_root=tmp_path, dry_run=True)
        return next((j for j in sch.jobs if j.name == "smile_watch"), None)

    assert job() is None  # 沒有名單檔就不排
    config = tmp_path / "config" / "smile_watch.json"
    config.parent.mkdir()
    config.write_text('{"targets": [{"symbol": "1514", "reference": 105}]}', encoding="utf-8")
    assert job(scheduler_smile_watch_enabled=False) is None
    found = job()
    assert found.module == "bot.smile_watch" and not found.run_once_per_day
    assert found.extra_args == ["--config", str(config), "--max-minutes", "50"]
    assert (found.window_start, found.window_end) == (dt.time(9, 0), dt.time(13, 30))


def test_scheduler_daytrade_paper_job_is_off_by_default_and_needs_config_file(tmp_path, monkeypatch) -> None:
    import datetime as dt

    from bot.scheduler import QUOTE_STREAM_TIMEOUT_SECONDS, Scheduler

    def job(**kw):
        sch = Scheduler(_settings(**kw), project_root=tmp_path, dry_run=True)
        return next((j for j in sch.jobs if j.name == "daytrade_paper"), None)

    config = tmp_path / "config" / "daytrade_paper.json"
    config.parent.mkdir()
    assert job(scheduler_daytrade_paper_enabled=True) is None  # 沒有設定檔就不排
    config.write_text('{"model_summary": false}', encoding="utf-8")
    assert job() is None  # 預設關閉：有設定檔也不排
    found = job(scheduler_daytrade_paper_enabled=True)
    assert found.module == "bot.daytrade_paper" and not found.run_once_per_day and not found.market_hours_only
    assert found.extra_args == ["live", "--root", str(tmp_path)]
    assert (found.window_start, found.window_end) == (dt.time(8, 50), dt.time(13, 45))
    sch = Scheduler(_settings(scheduler_daytrade_paper_enabled=True), project_root=tmp_path, dry_run=True)
    weekday = dt.datetime(2026, 12, 24, 9, 0)
    assert sch._job_eligible(found, weekday, once=False)
    assert not sch._job_eligible(found, weekday.replace(hour=8, minute=40), once=False)
    assert not sch._job_eligible(found, weekday.replace(hour=13, minute=50), once=False)
    assert not sch._job_eligible(found, dt.datetime(2026, 12, 26, 9, 0), once=False)  # 週六

    # 逾時比照串流：行程從 08:50 跑到 13:40 結算完才結束
    timeouts = []
    monkeypatch.setattr("bot.scheduler.run_with_deadline",
                        lambda *args, **kwargs: timeouts.append(kwargs["timeout"]) or 0)
    sch = Scheduler(_settings(scheduler_daytrade_paper_enabled=True), project_root=tmp_path)
    assert sch._run_job(next(j for j in sch.jobs if j.name == "daytrade_paper")) == 0
    assert timeouts == [QUOTE_STREAM_TIMEOUT_SECONDS]


def test_paused_watch_is_not_eligible_but_other_jobs_are(tmp_path) -> None:
    from bot import watch_control
    from bot.scheduler import Scheduler

    config = tmp_path / "config" / "smile_watch.json"
    config.parent.mkdir()
    config.write_text('{"targets": [{"symbol": "1514", "reference": 105}]}', encoding="utf-8")
    sch = Scheduler(_settings(scheduler_market_hours_only=False), project_root=tmp_path, dry_run=True)
    watch = next(j for j in sch.jobs if j.name == "smile_watch")
    other = next(j for j in sch.jobs if j.name == "macro")
    now = dt.datetime(2026, 10, 16, 10, 0)
    assert sch._job_eligible(watch, now, once=False)
    watch_control.set_watch_paused(tmp_path, True)
    assert not sch._job_eligible(watch, now, once=False)
    assert sch._job_eligible(other, now, once=False)
    watch_control.set_watch_paused(tmp_path, False)
    assert sch._job_eligible(watch, now, once=False)


def test_scheduler_research_extra_args_parsed() -> None:
    from bot.scheduler import Scheduler

    sch = Scheduler(_settings(scheduler_research_args="--no-brief --days 3"), dry_run=True)
    research = next(j for j in sch.jobs if j.name == "research")
    assert research.extra_args == ["--no-brief", "--days", "3", "--auto-research-limit", "12"]


def test_scheduler_fundamentals_extra_args_parsed() -> None:
    from bot.scheduler import Scheduler

    sch = Scheduler(_settings(scheduler_fundamentals_args="--limit 1 --delay-seconds 0"), dry_run=True)
    fundamentals = next(j for j in sch.jobs if j.name == "fundamentals")
    assert fundamentals.extra_args == ["--limit", "1", "--delay-seconds", "0"]


def test_scheduler_history_fetch_extra_args_parsed() -> None:
    from bot.scheduler import Scheduler

    sch = Scheduler(
        _settings(scheduler_history_fetch_args="--once --batch-size 1 --delay 3"),
        dry_run=True,
    )
    history = next(j for j in sch.jobs if j.name == "history_fetch")
    assert history.extra_args == ["--once", "--batch-size", "1", "--delay", "3"]


def test_scheduler_status_retries_windows_replace_lock(monkeypatch, tmp_path) -> None:
    from bot.scheduler import Scheduler

    sch = Scheduler(_settings(), project_root=tmp_path, dry_run=True)
    original_replace = Path.replace
    failures = 0

    def flaky_replace(self: Path, target: Path):
        nonlocal failures
        if self.name.endswith(".tmp") and failures < 2:
            failures += 1
            raise PermissionError("simulated Windows file lock")
        return original_replace(self, target)

    monkeypatch.setattr(Path, "replace", flaky_replace)
    sch._write_status("running", run_once=True)

    assert failures == 2
    status = json.loads(
        (tmp_path / "data" / "scheduler_status.json").read_text(encoding="utf-8")
    )
    assert status["state"] == "running"
    assert status["run_once"] is True


def test_scheduler_adds_daytrade_llm_jobs_when_enabled() -> None:
    from bot.scheduler import Scheduler

    sch = Scheduler(
        _settings(
            scheduler_intraday_enabled=True,
            scheduler_nextday_draft_enabled=True,
            scheduler_nextday_update_enabled=True,
        ),
        dry_run=True,
    )
    names = {j.name for j in sch.jobs}
    assert {"intraday", "nextday_draft", "nextday_update"}.issubset(names)
    assert next(j for j in sch.jobs if j.name == "intraday").run_once_per_day is True


def test_scheduler_nextday_update_targets_today() -> None:
    from bot.scheduler import Scheduler

    sch = Scheduler(_settings(scheduler_nextday_update_enabled=True), dry_run=True)
    job = next(j for j in sch.jobs if j.name == "nextday_update")
    now = dt.datetime(2026, 6, 4, 2, 30)

    assert sch._job_extra_args(job, now)[-2:] == ["--target-date", "2026-06-04"]


def test_scheduler_once_respects_daily_job_window(monkeypatch, tmp_path) -> None:
    from bot.scheduler import Scheduler

    sch = Scheduler(
        _settings(
            scheduler_macro_interval_min=0,
            scheduler_fundamentals_interval_min=0,
            scheduler_research_interval_min=0,
            scheduler_company_interval_min=0,
            scheduler_history_fetch_interval_min=0,
            scheduler_fmp_enabled=False,
            scheduler_material_news_interval_min=0,
            scheduler_health_notify_enabled=False,  # 間隔型工作不看時段，--once 一定會跑
            scheduler_market_reference_enabled=False,
            scheduler_intraday_enabled=True,
            scheduler_intraday_time=dt.time(9, 0),
            scheduler_intraday_end_time=dt.time(10, 0),
        ),
        project_root=tmp_path,
        dry_run=True,
    )
    calls = []
    monkeypatch.setattr("bot.scheduler.now_tw", lambda: dt.datetime(2026, 9, 16, 20, 0))
    monkeypatch.setattr(sch, "_run_job", lambda job, now=None: calls.append(job.name))

    assert sch.run(once=True) == 0
    assert calls == []


def test_data_window_only_weekday_in_hours() -> None:
    from bot.scheduler import _is_data_window

    # 平日 (週一) 盤中
    monday_mid = dt.datetime(2026, 6, 1, 10, 0)
    assert _is_data_window(monday_mid) is True
    # 平日盤後 (晚上)
    monday_night = dt.datetime(2026, 6, 1, 20, 0)
    assert _is_data_window(monday_night) is False
    # 週六盤中時段 -> 仍 False
    saturday_mid = dt.datetime(2026, 6, 6, 10, 0)
    assert _is_data_window(saturday_mid) is False


def test_resolve_cmd_uses_console_script_or_module() -> None:
    from bot.scheduler import _resolve_cmd

    cmd = _resolve_cmd("stock-macro-update", "bot.macro_update", [])
    # 不論用 uv run 或 python -m，console-script 或 module 名稱都應出現其一
    assert "stock-macro-update" in cmd or "bot.macro_update" in cmd


# ---------------------------------------------------------------------------
# 新掛牌 ETF no_data_yet 偵測
# ---------------------------------------------------------------------------


def test_no_data_marker_detects_moneydj_empty_page() -> None:
    from bot.etf_holdings_fetcher import _looks_like_no_data

    assert _looks_like_no_data("主動安聯美國科技 持股狀況\n查無資料\n附註") is True
    assert _looks_like_no_data("No data available for this fund") is True


def test_no_data_marker_false_for_real_holdings() -> None:
    from bot.etf_holdings_fetcher import _looks_like_no_data

    text = "台積電 2330 25.3%\n聯發科 2454 8.1%\n鴻海 2317 5.0%"
    assert _looks_like_no_data(text) is False


def test_fundamentals_refresh_queue_success(tmp_path) -> None:
    from unittest.mock import patch

    from bot.fundamentals_fetcher import DividendRecord, FundamentalSnapshot
    from bot.fundamentals_refresh import (
        enqueue_refresh,
        load_refresh_queue,
        run_refresh_queue,
    )

    snap = FundamentalSnapshot(
        ticker="2330",
        dividends=[DividendRecord(ticker="2330", year=2025, cash_dividend=1.0)],
    )
    enqueue_refresh("2330", root=tmp_path)
    with patch("bot.fundamentals_refresh.build_fundamental_snapshot", return_value=snap):
        stats = run_refresh_queue(root=tmp_path, limit=1, delay_seconds=0)

    assert stats["succeeded"] == 1
    assert "2330" not in load_refresh_queue(root=tmp_path)
    assert (tmp_path / "data" / "fundamentals" / "2330" / "snapshot.json").exists()


def test_periodic_failure_retry_survives_restart_and_is_bounded(tmp_path, monkeypatch):
    from bot.scheduler import Scheduler
    clock = [dt.datetime(2026, 10, 16, 10, 0).timestamp()]
    monkeypatch.setattr("bot.scheduler.time.time", lambda: clock[0])
    monkeypatch.setattr("bot.scheduler.now_tw", lambda: dt.datetime.fromtimestamp(clock[0]))
    results = iter([2, 124, 3, 0])
    timeouts = []
    def execute(*args, **kwargs):
        timeouts.append(kwargs["timeout"])
        return next(results)
    monkeypatch.setattr("bot.scheduler.run_with_deadline", execute)
    settings = _settings(scheduler_market_hours_only=False)
    sch = Scheduler(settings, project_root=tmp_path)
    job = next(j for j in sch.jobs if j.name == "research")
    assert sch._run_job(job) == 2
    sch = Scheduler(settings, project_root=tmp_path)
    job = next(j for j in sch.jobs if j.name == "research")
    assert job.consecutive_failures == 1
    now = dt.datetime.fromtimestamp(clock[0])
    assert not sch._job_eligible(job, now, once=False)
    assert not sch._job_eligible(job, now, once=True)
    for expected in [124, 3]:
        clock[0] += 300
        assert sch._job_eligible(job, now, once=False)
        assert sch._run_job(job) == expected
    clock[0] += 300
    assert not sch._job_eligible(job, now, once=False)
    clock[0] += 240 * 60
    assert sch._job_eligible(job, now, once=False)
    assert sch._run_job(job) == 0
    assert job.consecutive_failures == 0
    assert timeouts == [14400] * 4      # research 專用逾時；其他工作仍是 scheduler_job_timeout_seconds
    assert settings.scheduler_job_timeout_seconds == 3600
    status = json.loads(sch.status_path.read_text(encoding="utf-8"))
    assert status["jobs"]["research"]["state"] == "succeeded"


def test_retry_still_respects_market_window(tmp_path, monkeypatch):
    from bot.scheduler import Scheduler
    sch = Scheduler(_settings(), project_root=tmp_path)
    job = next(j for j in sch.jobs if j.name == "research")
    job.consecutive_failures = 1
    job.last_run_epoch = 1
    monkeypatch.setattr("bot.scheduler.time.time", lambda: 10000)
    assert not sch._job_eligible(job, dt.datetime(2026, 10, 17, 10), once=False)


def test_busy_exit_waits_a_minute_without_counting_as_failure(tmp_path, monkeypatch):
    from bot.scheduler import Scheduler
    clock = [dt.datetime(2026, 10, 16, 10, 0).timestamp()]
    monkeypatch.setattr("bot.scheduler.time.time", lambda: clock[0])
    monkeypatch.setattr("bot.scheduler.now_tw", lambda: dt.datetime.fromtimestamp(clock[0]))
    monkeypatch.setattr("bot.scheduler.run_with_deadline", lambda *a, **k: 4)
    sch = Scheduler(_settings(scheduler_market_hours_only=False), project_root=tmp_path)
    job = next(j for j in sch.jobs if j.name == "research")
    assert sch._run_job(job) == 4
    assert job.consecutive_failures == 0
    assert job.next_retry_epoch == clock[0] + 60
    now = dt.datetime.fromtimestamp(clock[0])
    assert not sch._job_eligible(job, now, once=False)
    status = json.loads(sch.status_path.read_text(encoding="utf-8"))
    assert status["jobs"]["research"]["state"] == "busy"
    sch = Scheduler(_settings(scheduler_market_hours_only=False), project_root=tmp_path)
    assert next(j for j in sch.jobs if j.name == "research").next_retry_epoch == clock[0] + 60


def _write_research_status(root, day, payload):
    path = root / "data/daily_research" / day.isoformat() / "status.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_blocked_exit_waits_until_reported_next_retry_epoch(tmp_path, monkeypatch):
    from bot.scheduler import Scheduler
    start = dt.datetime(2026, 10, 16, 10, 0)
    clock = [start.timestamp()]
    retry_at = clock[0] + 1800
    monkeypatch.setattr("bot.scheduler.time.time", lambda: clock[0])
    monkeypatch.setattr("bot.scheduler.now_tw", lambda: dt.datetime.fromtimestamp(clock[0]))
    monkeypatch.setattr("bot.scheduler.run_with_deadline", lambda *a, **k: 3)
    _write_research_status(tmp_path, start.date(), {"outcome": "blocked", "next_retry_epoch": retry_at})
    sch = Scheduler(_settings(scheduler_market_hours_only=False), project_root=tmp_path)
    job = next(j for j in sch.jobs if j.name == "research")
    job.consecutive_failures = 1
    assert sch._run_job(job) == 3
    # blocked is not a retryable failure: neither counted nor reset.
    assert job.consecutive_failures == 1
    assert job.next_retry_epoch == retry_at
    now = dt.datetime.fromtimestamp(clock[0])
    clock[0] = retry_at - 1
    assert not sch._job_eligible(job, now, once=False)
    assert not sch._job_eligible(job, now, once=True)
    status = json.loads(sch.status_path.read_text(encoding="utf-8"))
    assert status["jobs"]["research"]["state"] == "blocked"
    assert status["jobs"]["research"]["retryable"] is False
    assert status["jobs"]["research"]["next_retry_epoch"] == retry_at
    reloaded = Scheduler(_settings(scheduler_market_hours_only=False), project_root=tmp_path)
    assert next(j for j in reloaded.jobs if j.name == "research").next_retry_epoch == retry_at


def test_partial_exit_without_retry_epoch_uses_normal_interval(tmp_path, monkeypatch):
    from bot.scheduler import Scheduler
    start = dt.datetime(2026, 10, 16, 10, 0)
    clock = [start.timestamp()]
    monkeypatch.setattr("bot.scheduler.time.time", lambda: clock[0])
    monkeypatch.setattr("bot.scheduler.now_tw", lambda: dt.datetime.fromtimestamp(clock[0]))
    monkeypatch.setattr("bot.scheduler.run_with_deadline", lambda *a, **k: 3)
    _write_research_status(tmp_path, start.date(), {"outcome": "partial"})
    sch = Scheduler(_settings(scheduler_market_hours_only=False), project_root=tmp_path)
    job = next(j for j in sch.jobs if j.name == "research")
    job.consecutive_failures = 2
    assert sch._run_job(job) == 3
    assert job.consecutive_failures == 0
    assert job.next_retry_epoch == clock[0] + job.interval_min * 60
    now = dt.datetime.fromtimestamp(clock[0])
    clock[0] += job.interval_min * 60 - 1
    assert not sch._job_eligible(job, now, once=False)
    clock[0] += 1
    assert sch._job_eligible(job, now, once=False)
    status = json.loads(sch.status_path.read_text(encoding="utf-8"))
    assert status["jobs"]["research"]["state"] == "partial"


def test_scheduler_finmind_crosscheck_job(tmp_path) -> None:
    from bot.scheduler import Scheduler

    def job(**kw):
        sch = Scheduler(_settings(**kw), project_root=tmp_path, dry_run=True)
        return next((j for j in sch.jobs if j.name == "finmind_crosscheck"), None)

    found = job()
    assert found.module == "bot.free_sources.finmind_crosscheck" and found.run_once_per_day
    assert found.extra_args == ["--root", str(tmp_path)] and not found.market_hours_only
    assert (found.window_start, found.window_end) == (dt.time(21, 0), dt.time(23, 30))
    assert job(scheduler_finmind_crosscheck_enabled=False) is None
    custom = job(scheduler_finmind_crosscheck_time="20:30", scheduler_finmind_crosscheck_end_time="22:00")
    assert (custom.window_start, custom.window_end) == (dt.time(20, 30), dt.time(22, 0))
    # 平日時段內才排；週末不排
    sch = Scheduler(_settings(), project_root=tmp_path, dry_run=True)
    tz = dt.timezone(dt.timedelta(hours=8))
    assert sch._job_in_window(found, dt.datetime(2026, 11, 24, 21, 30, tzinfo=tz))
    assert not sch._job_in_window(found, dt.datetime(2026, 11, 24, 20, 0, tzinfo=tz))
    assert not sch._job_in_window(found, dt.datetime(2026, 11, 28, 21, 30, tzinfo=tz))


def test_failure_retry_is_never_slower_than_the_job_interval(tmp_path):
    # 每分鐘一輪的工作（串流）當掉後原本要等滿 scheduler_failure_retry_seconds（300 秒）
    from bot.scheduler import Job, Scheduler
    sch = Scheduler(_settings(scheduler_market_hours_only=False), project_root=tmp_path)
    assert sch.settings.scheduler_failure_retry_seconds == 300
    make = lambda minutes: Job(name="x", console_script="", module="bot.x", interval_min=minutes, market_hours_only=False)
    assert sch._failure_retry_delay(make(1)) == 60
    assert sch._failure_retry_delay(make(240)) == 300
    assert sch._failure_retry_delay(make(0)) == 300      # 沒有間隔的工作（每天一次）照設定
