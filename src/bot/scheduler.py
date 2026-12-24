"""stock-scheduler -- 常駐背景排程器。

讓「股票資訊持續自動更新 + 盤中監測」不必開著儀表板也能跑：

  * macro      : 輕量行情 / 總經刷新 (呼叫 stock-macro-update，不打 LLM)
  * research   : 完整研究管線 (呼叫 stock-auto-research，含 ETF/籌碼/基本面/LLM 簡報)
  * company    : 公司基本資料補齊 (stock-company-update)
  * cloud_sync     : Google Sheets 同步 (stock-cloud-sync，含 LLM 分析表)
  * history_fetch  : 慢速補齊歷史日 K (stock-history-fetch，避免 TWSE 403)
  * monitor        : 盤中自動托管 stock-bot 監測子行程 (開盤啟動、收盤停止)

各任務的間隔、是否只在交易時段執行，皆由 .env 的 SCHEDULER_* 設定控制。

用法:
    uv run stock-scheduler            # 常駐執行 (Ctrl+C 結束)
    uv run stock-scheduler --once     # 把目前到期的任務各跑一次就結束 (適合排程器/工作排程器)
    uv run stock-scheduler --dry-run  # 只印出排程計畫，不實際執行
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from bot.config import (
    WATCH_SNAPSHOT_MIN_INTERVAL_MIN,
    Settings,
    effective_watch_snapshot_interval_min,
)
from bot.events import SchedulerJobCompleted, SchedulerStarted
from bot.events.protocols import EventPublisher
from bot.events.wiring import publish_if_bus
from bot.job_process import create_child_process_job, run_with_deadline
from bot.process_lock import ProcessLock
from bot.runtime_state import read_json, code_identity, git_head, loaded_bot_modules
from bot.utils import get_logger, now_tw

# 台股交易時段 (含盤前/盤後緩衝)，用於 market_hours_only 判斷。
_DATA_WINDOW_START = dt.time(8, 30)
_DATA_WINDOW_END = dt.time(14, 30)
# 盤中監測子行程的開/收盤時間。
_MONITOR_OPEN = dt.time(9, 0)
_MONITOR_CLOSE = dt.time(13, 35)


def _is_weekday(d: dt.date) -> bool:
    return d.weekday() < 5  # 0=Mon ... 4=Fri


def _in_window(t: dt.time, start: dt.time, end: dt.time) -> bool:
    return start <= t <= end


def _base_command() -> List[str]:
    """優先用 uv run，否則 fallback 到當前 Python -m。"""
    return [sys.executable, "-m"]


def _resolve_cmd(console_script: str, module: str, extra: List[str]) -> List[str]:
    base = _base_command()
    if base[-1] == "run":  # uv run <console-script>
        return base + [console_script] + extra
    return base + [module] + extra  # python -m <module>


class _ProcessLock(ProcessLock):
    """Hold a non-blocking OS file lock for this scheduler process lifetime."""

    def __init__(self, project_root: Path):
        super().__init__(project_root / "data" / ".scheduler.lock")


@dataclass
class Job:
    name: str
    console_script: str
    module: str
    interval_min: int
    market_hours_only: bool
    extra_args: List[str] = field(default_factory=list)
    run_once_per_day: bool = False
    window_start: Optional[dt.time] = None
    window_end: Optional[dt.time] = None
    report_kind: str = ""
    report_mode: str = ""
    target_date_mode: str = ""
    last_run_epoch: float = 0.0
    last_run_key: str = ""
    consecutive_failures: int = 0
    next_retry_epoch: float = 0.0
    # 每日研究在等 Message Batch 的結果：照 next_retry_epoch 回來查，不必再等一整個間隔
    waiting_batch: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def is_running(self) -> bool:
        locked = self._lock.acquire(blocking=False)
        if locked:
            self._lock.release()
            return False
        return True


_DAILY_FAILURE_RETRY_SECONDS = 5 * 60
DISCORD_CHAT_TIMEOUT_SECONDS = 13 * 3600  # 聊天機器人每 12 小時自己正常結束一次；留餘裕
QUOTE_STREAM_TIMEOUT_SECONDS = 6 * 3600  # 串流從 08:30 跑到 13:35，約 5 小時；留餘裕
# 重大訊息收集自己最多跑 120 秒（bot.material_news 的 --deadline-seconds）；卡住時不能佔著工作一小時
MATERIAL_NEWS_TIMEOUT_SECONDS = 300


class Scheduler:
    def __init__(
        self,
        settings: Settings,
        *,
        project_root: Optional[Path] = None,
        dry_run: bool = False,
        publisher: Optional[EventPublisher] = None,
    ):
        self.settings = settings
        self.project_root = project_root or Path.cwd()
        self.dry_run = dry_run
        self._publisher = publisher
        self.logger = get_logger("scheduler", log_dir=self.project_root / "log")
        self.log_dir = self.project_root / "log"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.status_path = self.project_root / "data" / "scheduler_status.json"
        self._stop = threading.Event()
        self._status_lock = threading.RLock()
        # 設定只在啟動時讀一次；.env 之後有沒有被改過要看得出來（見 _live_settings）。
        self._started_epoch = time.time()
        self._env_mtime_at_start = self._env_mtime()
        self._env_mtime_seen = self._env_mtime_at_start
        self._reloaded_settings: Optional[Settings] = None
        self.jobs: List[Job] = self._build_jobs()
        self._restore_job_state()
        self._monitor_runner = None  # 延遲建立，避免無謂 import
        # run() 開始時建立；排程器結束（含被強制結束）時 OS 關閉 handle，工作子行程一併結束。
        self._child_job = None

    def _env_mtime(self) -> float:
        try:
            return (self.project_root / ".env").stat().st_mtime
        except OSError:
            return 0.0

    def _env_changed_since_start(self) -> bool:
        return self._env_mtime() != self._env_mtime_at_start

    def _live_settings(self):
        """.env 在啟動後改過時回傳重新讀取的設定，否則回傳啟動時的設定。

        只給「每次都該看現況」的判斷用（模型恢復探測）。工作清單、間隔、時間窗仍要重啟才生效；
        狀態檔的 config.env_changed_since_start 與資料新鮮度檢查會標示出來。
        """
        if getattr(self, "_env_mtime_seen", None) is None:
            return self.settings
        mtime = self._env_mtime()
        if mtime != self._env_mtime_seen:
            self._env_mtime_seen = mtime
            try:
                self._reloaded_settings = type(self.settings)(  # type: ignore[call-arg]
                    _env_file=str(self.project_root / ".env"))
                self.logger.warning(
                    ".env 在排程器啟動後有修改：模型恢復探測改用新設定；"
                    "工作清單、間隔、時間窗、逾時與重試設定要重啟排程器才生效")
            except Exception:
                self.logger.warning(".env 修改後重新讀取失敗，沿用原本的設定", exc_info=True)
        return self._reloaded_settings or self.settings

    def _restore_job_state(self) -> None:
        try:
            jobs = json.loads(self.status_path.read_text(encoding="utf-8")).get("jobs", {})
        except (OSError, ValueError):
            return
        for job in self.jobs:
            prior = jobs.get(job.name, {})
            if prior.get("state") not in {"succeeded", "failed", "timed_out", "partial", "blocked", "busy", "waiting"}:
                continue
            try:
                job.last_run_epoch = dt.datetime.fromisoformat(prior["finished_at"]).timestamp()
                job.consecutive_failures = int(prior.get("consecutive_failures", 0))
                job.next_retry_epoch = float(prior.get('next_retry_epoch', 0))
                job.waiting_batch = prior.get("state") == "waiting"
            except (KeyError, ValueError, TypeError):
                continue

    def _write_status(self, state: str, **kwargs) -> None:
        # Heartbeat and concurrent job completions must not lose each other's updates.
        if getattr(self, "_status_readonly", False):
            return
        with self._status_lock:
            self._write_status_unlocked(state, **kwargs)

    def _write_status_unlocked(
        self,
        state: str,
        *,
        run_once: Optional[bool] = None,
        last_job: Optional[str] = None,
        last_success: Optional[bool] = None,
        last_error: Optional[str] = None,
        job_state: Optional[str] = None,
        job_exit_code: Optional[int] = None,
        job_log_path: Optional[str] = None,
        job_details: Optional[dict] = None,
    ) -> None:
        """Publish a durable heartbeat for the dashboard and diagnostics."""
        try:
            self.status_path.parent.mkdir(parents=True, exist_ok=True)
            previous: dict = {}
            if self.status_path.exists():
                try:
                    previous = json.loads(self.status_path.read_text(encoding="utf-8"))
                except Exception:
                    previous = {}
            heartbeat = now_tw().isoformat(timespec="seconds")
            payload = {
                **previous,
                "state": state,
                "pid": os.getpid(),
                "heartbeat_at": heartbeat,
                "run_once": run_once if run_once is not None else previous.get("run_once", False),
                "runtime": getattr(self, 'runtime_identity', previous.get('runtime', {})),
            }
            if getattr(self, 'runtime_identity', None) is not None:
                # 這個程序實際載入的 bot.* 模組（含之後才延遲載入的）與載入時的指紋：
                # 新鮮度檢查用它判斷程式變更要不要重啟排程器，沒載入的模組變了不必重啟。
                self._loaded_modules = loaded_bot_modules(
                    self.project_root, getattr(self, '_loaded_modules', None))
                payload["runtime"] = {**payload["runtime"], "loaded": self._loaded_modules}
            if getattr(self, "_started_epoch", None) is not None:
                payload["config"] = {
                    "started_epoch": self._started_epoch,
                    "started_at": dt.datetime.fromtimestamp(
                        self._started_epoch, now_tw().tzinfo).isoformat(timespec="seconds"),
                    "env_changed_since_start": self._env_changed_since_start(),
                }
            if last_job is not None:
                payload["last_job"] = last_job
                payload["last_job_at"] = heartbeat
            if last_success is not None:
                payload["last_success"] = last_success
            if last_error is not None:
                payload["last_error"] = last_error
            jobs = dict(previous.get("jobs") or {})
            if state == "starting":
                for name, prior in jobs.items():
                    if prior.get("state") == "running":
                        jobs[name] = {**prior, "state": "interrupted", "finished_at": heartbeat,
                                      "error": "scheduler restarted before completion was recorded"}
            if last_job is not None and job_state is not None:
                entry = dict(jobs.get(last_job) or {})
                was_running = entry.get('state') == 'running'
                entry.update(state=job_state, error=last_error or "", exit_code=job_exit_code)
                if job_log_path is not None:
                    entry["log_path"] = job_log_path
                if job_state == "running":
                    if not was_running:
                        entry.update(started_at=heartbeat, finished_at="", process_id=None, process_created_at=None)
                else:
                    entry["finished_at"] = heartbeat
                    entry['last_completed_at'] = heartbeat
                if job_details:
                    entry.update(job_details)
                if job_state == "succeeded":
                    entry["last_success_at"] = heartbeat
                job = next((j for j in self.jobs if j.name == last_job), None)
                if job is not None:
                    entry["consecutive_failures"] = job.consecutive_failures
                jobs[last_job] = entry
            payload["jobs"] = jobs
            # Use a process/thread-specific temporary file.  A fixed
            # ``scheduler_status.tmp`` lets two scheduler instances race on
            # Windows, where one process can replace/delete the other's open
            # temp file and produce WinError 32.  The target can also be read
            # by Streamlit at the same time, so retry the atomic replace
            # briefly before reporting a genuine write failure.
            tmp = self.status_path.with_name(
                f"{self.status_path.name}.{os.getpid()}."
                f"{threading.get_ident()}.tmp"
            )
            serialized = json.dumps(payload, ensure_ascii=False, indent=2)
            try:
                for attempt in range(4):
                    try:
                        tmp.write_text(serialized, encoding="utf-8")
                        tmp.replace(self.status_path)
                        return
                    except PermissionError:
                        if attempt >= 3:
                            raise
                        time.sleep(0.05 * (attempt + 1))
            finally:
                try:
                    tmp.unlink(missing_ok=True)
                except Exception:
                    pass
        except Exception:
            self.logger.debug("scheduler status 寫入失敗", exc_info=True)

    def _build_jobs(self) -> List[Job]:
        s = self.settings
        jobs: List[Job] = []
        if s.scheduler_macro_interval_min > 0:
            jobs.append(Job(
                name="macro",
                console_script="stock-macro-update",
                module="bot.macro_update",
                interval_min=s.scheduler_macro_interval_min,
                market_hours_only=s.scheduler_market_hours_only,
            ))
        if s.scheduler_fundamentals_interval_min > 0:
            extra = [a for a in str(s.scheduler_fundamentals_args).split() if a]
            jobs.append(Job(
                name="fundamentals",
                console_script="stock-fundamentals-refresh",
                module="bot.fundamentals_refresh",
                interval_min=s.scheduler_fundamentals_interval_min,
                market_hours_only=s.scheduler_market_hours_only,
                extra_args=extra,
            ))
        if s.scheduler_daily_all_enabled:
            jobs.append(Job(name="research", console_script="stock-daily-research",
                            module="bot.daily_research",
                            interval_min=s.scheduler_daily_all_interval_min,
                            market_hours_only=False, extra_args=['--root', str(self.project_root)]))
            jobs.append(Job(name='daily_inputs', console_script='stock-daily-collect',
                            module='bot.daily_collection', interval_min=5, market_hours_only=False,
                            extra_args=['--root', str(self.project_root)]))
            # 研究被模型額度擋住時不會啟動；ETF 持股、籌碼與官方財務另外照常收集。
            jobs.append(Job(name='collection', console_script='stock-daily-research',
                            module='bot.daily_research', interval_min=60, market_hours_only=False,
                            extra_args=['--root', str(self.project_root), '--collect-only']))
        elif s.scheduler_research_interval_min > 0:
            extra = [a for a in str(s.scheduler_research_args).split() if a]
            if not any(
                arg == "--auto-research-limit"
                or arg.startswith("--auto-research-limit=")
                for arg in extra
            ):
                extra.extend([
                    "--auto-research-limit",
                    str(s.scheduler_research_max_tickers),
                ])
            jobs.append(Job(
                name="research",
                console_script="stock-auto-research",
                module="bot.auto_research",
                interval_min=s.scheduler_research_interval_min,
                market_hours_only=s.scheduler_market_hours_only,
                extra_args=extra,
            ))
        if getattr(s, "scheduler_intraday_enabled", False):
            jobs.append(Job(
                name="intraday",
                console_script="stock-intraday",
                module="bot.intraday_cli",
                interval_min=1440,
                market_hours_only=False,
                extra_args=["--refresh-news"],
                run_once_per_day=True,
                window_start=s.scheduler_intraday_time,
                window_end=s.scheduler_intraday_end_time,
                report_kind="intraday",
            ))
        if getattr(s, "scheduler_nextday_draft_enabled", False):
            jobs.append(Job(
                name="nextday_draft",
                console_script="stock-nextday",
                module="bot.next_day_watch_cli",
                interval_min=1440,
                market_hours_only=False,
                extra_args=["--mode", "draft", "--refresh-news"],
                run_once_per_day=True,
                window_start=s.scheduler_nextday_draft_time,
                window_end=s.scheduler_nextday_draft_end_time,
                report_kind="next_day_watch",
                report_mode="draft",
                target_date_mode="next_trading_day",
            ))
        if getattr(s, "scheduler_nextday_update_enabled", False):
            jobs.append(Job(
                name="nextday_update",
                console_script="stock-nextday",
                module="bot.next_day_watch_cli",
                interval_min=1440,
                market_hours_only=False,
                extra_args=["--mode", "update", "--refresh-macro"],
                run_once_per_day=True,
                window_start=s.scheduler_nextday_update_time,
                window_end=s.scheduler_nextday_update_end_time,
                report_kind="next_day_watch",
                report_mode="update",
                target_date_mode="today",
            ))
        if getattr(s, "scheduler_overnight_brief_enabled", False):
            for name, slot, start, end in (
                ("overnight_brief", "morning",
                 s.scheduler_overnight_brief_time, s.scheduler_overnight_brief_end_time),
                ("overnight_brief_update", "preopen",
                 s.scheduler_overnight_brief_update_time, s.scheduler_overnight_brief_update_end_time),
            ):
                jobs.append(Job(
                    name=name,
                    console_script="",
                    module="bot.overnight_brief",
                    interval_min=1440,
                    market_hours_only=False,
                    extra_args=["--root", str(self.project_root), "--slot", slot],
                    run_once_per_day=True,
                    window_start=start,
                    window_end=end,
                ))
        if getattr(s, "scheduler_finmind_crosscheck_enabled", False):
            # FinMind 交叉核對：沒有 FINMIND_TOKEN 時程式回 skipped（結束碼 0），不會重試。
            jobs.append(Job(
                name="finmind_crosscheck",
                console_script="",
                module="bot.free_sources.finmind_crosscheck",
                interval_min=1440,
                market_hours_only=False,
                extra_args=["--root", str(self.project_root)],
                run_once_per_day=True,
                window_start=s.scheduler_finmind_crosscheck_time,
                window_end=s.scheduler_finmind_crosscheck_end_time,
            ))
        if (getattr(s, "scheduler_massive_enabled", False)
                and str(getattr(s, "massive_api_key", "") or "").strip()):
            # 美股新聞，08:00 與 08:50 隔夜重點之前各跑一次；額度或限流時不重試（--scheduled 回 0）。
            for name, start, end in (
                ("massive_news", s.scheduler_massive_time, s.scheduler_massive_end_time),
                ("massive_news_update",
                 s.scheduler_massive_update_time, s.scheduler_massive_update_end_time),
            ):
                jobs.append(Job(
                    name=name,
                    console_script="",
                    module="bot.free_sources.collect_massive",
                    interval_min=1440,
                    market_hours_only=False,
                    extra_args=["--root", str(self.project_root), "--scheduled"],
                    run_once_per_day=True,
                    window_start=start,
                    window_end=end,
                ))
        if (getattr(s, "scheduler_marketaux_enabled", False)
                and str(getattr(s, "marketaux_api_token", "") or "").strip()):
            # 個股隔夜情緒，排在 08:00 隔夜重點之前；額度或限流時不重試（--scheduled 回 0）。
            jobs.append(Job(
                name="marketaux_sentiment",
                console_script="",
                module="bot.free_sources.collect_marketaux",
                interval_min=1440,
                market_hours_only=False,
                extra_args=["--root", str(self.project_root), "--scheduled"],
                run_once_per_day=True,
                window_start=s.scheduler_marketaux_time,
                window_end=s.scheduler_marketaux_end_time,
            ))
        if getattr(s, "scheduler_company_interval_min", 0) > 0:
            jobs.append(Job(
                name="company",
                console_script="stock-company-update",
                module="bot.company_update",
                interval_min=s.scheduler_company_interval_min,
                market_hours_only=False,  # 公司基本資料為靜態，任何時段皆可補
            ))
        if getattr(s, "scheduler_cloud_sync_interval_min", 0) > 0:
            jobs.append(Job(
                name="cloud_sync",
                console_script="stock-cloud-sync",
                module="bot.cloud_sync_cli",
                interval_min=s.scheduler_cloud_sync_interval_min,
                market_hours_only=False,
            ))
        if getattr(s, "scheduler_history_fetch_interval_min", 0) > 0:
            extra = [a for a in str(s.scheduler_history_fetch_args).split() if a]
            jobs.append(Job(
                name="history_fetch",
                console_script="stock-history-fetch",
                module="bot.history_fetch_cli",
                interval_min=s.scheduler_history_fetch_interval_min,
                market_hours_only=False,
                extra_args=extra,
                window_start=getattr(s, "scheduler_history_fetch_time", None),
                window_end=getattr(s, "scheduler_history_fetch_end_time", None),
            ))
        if getattr(s, "scheduler_fmp_enabled", False):
            # FMP 美股財報：一週一輪靠 collect_fmp 的 fetched_this_week；沒金鑰時零請求結束。
            jobs.append(Job(
                name="fmp_fundamentals",
                console_script="",
                module="bot.free_sources.collect_fmp",
                interval_min=s.scheduler_fmp_interval_min,
                market_hours_only=False,
                extra_args=["--root", str(self.project_root)],
            ))
        snapshot_configured = getattr(s, "scheduler_watch_snapshot_interval_min", 0)
        snapshot_interval = effective_watch_snapshot_interval_min(snapshot_configured)
        if snapshot_interval > 0:
            if snapshot_interval != snapshot_configured:
                # 工作清單只在啟動時組一次，所以這行警告每次啟動只會出現一次。
                # 資料新鮮度檢查借用這個函式組清單時沒有 logger，不重複警告。
                logger = getattr(self, "logger", None)
                if logger is not None:
                    logger.warning(
                        "SCHEDULER_WATCH_SNAPSHOT_INTERVAL_MIN=%s 小於下限，改用 %d 分鐘"
                        "（一次全市場掃描要 75～90 秒，間隔太短會變成不間斷地掃）",
                        snapshot_configured, WATCH_SNAPSHOT_MIN_INTERVAL_MIN)
            jobs.append(Job(
                name="watch_snapshot",
                console_script="stock-watch-snapshot",
                module="bot.watch_snapshot",
                interval_min=snapshot_interval,
                market_hours_only=True,
            ))
        smile_watch_config = Path(self.project_root) / "config" / "smile_watch.json"
        if getattr(s, "scheduler_smile_watch_enabled", True) and smile_watch_config.exists():
            # 實際持股的微笑盯盤（只提醒、不下單）。每輪最多 50 分鐘就正常結束、下一分鐘再啟動，
            # 才不會碰到 scheduler_job_timeout_seconds；名單是空的時程式會直接結束。
            jobs.append(Job(
                name="smile_watch",
                console_script="",
                module="bot.smile_watch",
                interval_min=1,
                market_hours_only=False,
                extra_args=["--config", str(smile_watch_config), "--max-minutes", "50"],
                window_start=dt.time(9, 0),
                window_end=dt.time(13, 30),
            ))
        quote_stream_config = Path(self.project_root) / "config" / "quote_stream.json"
        if getattr(s, "scheduler_quote_stream_enabled", True) and quote_stream_config.exists():
            # 永豐串流行情（只訂閱行情、不下單）：整個交易時段只跑一個行程，中途重啟會漏 tick，
            # 所以不像盯盤那樣每 50 分鐘輪一次，改用自己的逾時（QUOTE_STREAM_TIMEOUT_SECONDS）。
            # 已經有一個在跑時新啟動的會立刻以 0 結束。
            jobs.append(Job(
                name="quote_stream",
                console_script="",
                module="bot.quote_stream",
                interval_min=1,
                market_hours_only=False,
                extra_args=["--root", str(self.project_root), "--until", "13:35"],
                window_start=dt.time(8, 30),
                window_end=dt.time(13, 30),
            ))
        if (getattr(s, "scheduler_discord_chat_enabled", True)
                and str(getattr(s, "discord_bot_token", "") or "").strip()):
            # Discord 聊天室互動（只讀資料、不下單）：全天常駐，含假日。結束後一分鐘內重派；
            # 程式或 .env 有變更時它會自己正常結束，所以更新它不必重啟排程器。
            jobs.append(Job(
                name="discord_chat",
                console_script="",
                module="bot.discord_chat",
                interval_min=1,
                market_hours_only=False,
                extra_args=["--root", str(self.project_root)],
            ))
        daytrade_paper_config = Path(self.project_root) / "config" / "daytrade_paper.json"
        if getattr(s, "scheduler_daytrade_paper_enabled", False) and daytrade_paper_config.exists():
            # 當沖模擬盤（#105，只在內部記帳、不送委託、不登入券商）：追著串流寫的 tick 存檔讀，
            # 從 08:50 跑到 13:40 結算完才結束，逾時比照串流。已經有一個在跑、或當天已經結算過時，
            # 新啟動的立刻以 0 結束；中途死掉的下一分鐘重派，從存檔重建、不重複記帳。
            # 視窗開到 13:45 是讓 13:40 前死掉的行程還有機會被重派來結算。
            jobs.append(Job(
                name="daytrade_paper",
                console_script="",
                module="bot.daytrade_paper",
                interval_min=1,
                market_hours_only=False,
                extra_args=["live", "--root", str(self.project_root)],
                window_start=dt.time(8, 50),
                window_end=dt.time(13, 45),
            ))
        if getattr(s, "scheduler_smile_mood_log_enabled", True):
            # 微笑情緒分數每日紀錄（只記錄、不下單）：09:30 與 13:00 各一個時段視窗。
            for name, start, end in (
                ("smile_mood_log", s.scheduler_smile_mood_log_time,
                 s.scheduler_smile_mood_log_end_time),
                ("smile_mood_log_update", s.scheduler_smile_mood_log_update_time,
                 s.scheduler_smile_mood_log_update_end_time),
            ):
                jobs.append(Job(
                    name=name,
                    console_script="",
                    module="bot.smile_mood_log",
                    interval_min=1440,
                    market_hours_only=False,
                    extra_args=["--root", str(self.project_root)],
                    run_once_per_day=True,
                    window_start=start,
                    window_end=end,
                ))
        material_interval = getattr(s, "scheduler_material_news_interval_min", 0)
        if material_interval > 0:
            # 全市場重大訊息（#133，只收資料）。盤中每幾分鐘抓一次即時頁；
            # 完整收集（含隔天才出的 OpenAPI 與補洞）每天整天都跑，假日與深夜的公告才收得到。
            jobs.append(Job(
                name="material_news",
                console_script="",
                module="bot.material_news",
                interval_min=material_interval,
                market_hours_only=False,
                extra_args=["--root", str(self.project_root), "--mode", "intraday"],
                window_start=dt.time(8, 30),
                window_end=dt.time(13, 35),
            ))
            full_interval = getattr(s, "scheduler_material_news_full_interval_min", 0)
            if full_interval > 0:
                jobs.append(Job(
                    name="material_news_full",
                    console_script="",
                    module="bot.material_news",
                    interval_min=full_interval,
                    market_hours_only=False,
                    extra_args=["--root", str(self.project_root), "--mode", "full"],
                ))
        health_interval = getattr(s, "scheduler_health_notify_interval_min", 15)
        if getattr(s, "scheduler_health_notify_enabled", True) and health_interval > 0:
            # 系統異常主動通知（工作失敗、資料落後、磁碟空間）；任何時段都要檢查。
            jobs.append(Job(
                name="health_notify",
                console_script="",
                module="bot.health_notify",
                interval_min=max(5, health_interval),
                market_hours_only=False,
                extra_args=["--root", str(self.project_root)],
            ))
        if getattr(s, "log_retention_days", 0) > 0:
            # 每天清一次超過保留天數的舊日誌；<=0（預設）不建立工作。
            jobs.append(Job(
                name="log_cleanup",
                console_script="",
                module="bot.log_cleanup",
                interval_min=1440,
                market_hours_only=False,
                extra_args=["--root", str(self.project_root)],
            ))
        if getattr(s, "scheduler_market_reference_enabled", False):
            # 加權指數日資料與可現股當沖名單（#140，只收資料）：收盤後一次。
            jobs.append(Job(
                name="market_reference",
                console_script="",
                module="bot.market_reference",
                interval_min=1440,
                market_hours_only=False,
                extra_args=["--root", str(self.project_root), "--mode", "daily"],
                run_once_per_day=True,
                window_start=s.scheduler_market_reference_time,
                window_end=s.scheduler_market_reference_end_time,
            ))
        return jobs

    # ------------------------------------------------------------------
    # 任務執行
    # ------------------------------------------------------------------

    def _job_target_date(self, job: Job, now: dt.datetime) -> Optional[dt.date]:
        if job.target_date_mode == "today":
            return now.date()
        if job.target_date_mode == "next_trading_day":
            from bot.next_day_watch_pipeline import next_trading_day
            return next_trading_day(now.date())
        return None

    def _job_extra_args(self, job: Job, now: dt.datetime) -> List[str]:
        extra = list(job.extra_args)
        target_date = self._job_target_date(job, now)
        if target_date is not None:
            extra.extend(["--target-date", target_date.isoformat()])
        return extra

    def _daily_run_key(self, job: Job, now: dt.datetime) -> str:
        target_date = self._job_target_date(job, now)
        date_part = target_date.isoformat() if target_date else now.date().isoformat()
        mode_part = f":{job.report_mode}" if job.report_mode else ""
        return f"{job.name}:{date_part}{mode_part}"

    def _failure_retry_delay(self, job: Job) -> float:
        """失敗後多久重試：設定的秒數，但不比這個工作平常的間隔長。"""
        seconds = self.settings.scheduler_failure_retry_seconds
        return min(seconds, job.interval_min * 60) if job.interval_min > 0 else seconds

    def _job_in_window(self, job: Job, now: dt.datetime) -> bool:
        if not _is_weekday(now.date()):
            return False
        if job.window_start is None:
            return True
        window_end = job.window_end or dt.time(23, 59)
        return _in_window(now.time(), job.window_start, window_end)

    def _job_eligible(self, job: Job, now: dt.datetime, *, once: bool) -> bool:
        """Apply the same due/window/idempotence rules to daemon and --once runs."""
        if job.is_running():
            return False
        if job.name == "smile_watch":
            from bot import watch_control
            if watch_control.watch_paused(self.project_root):  # 系統匣暫停盯盤
                return False
        if job.name == "research":
            from bot.model_recovery import refresh_blocked_model
            # 用現在的 .env：拿啟動時的舊提供者去探測，會把新提供者的「被擋」紀錄蓋掉。
            try:
                recovered_at = refresh_blocked_model(self.project_root, self._live_settings())
            except Exception as exc:  # 探測壞掉不能讓研究與排在後面的工作都停擺
                recovered_at = 0.0
                message = f"{type(exc).__name__}: {exc}"
                if message != getattr(self, "_model_probe_error", ""):
                    self._model_probe_error = message
                    self.logger.warning("模型恢復探測失敗，照原本的重試時間繼續：%s", message)
            if recovered_at > job.last_run_epoch:
                job.last_run_epoch = 0
                job.next_retry_epoch = 0
        if job.run_once_per_day:
            if not self._job_in_window(job, now):
                return False
            run_key = self._daily_run_key(job, now)
            if job.last_run_key == run_key:
                return False
            if (
                job.last_run_epoch > 0
                and time.time() - job.last_run_epoch < _DAILY_FAILURE_RETRY_SECONDS
            ):
                return False
            if self._report_exists_for_job(job, now):
                self.logger.info("skip %s; report already exists for %s", job.name, run_key)
                job.last_run_key = run_key
                job.last_run_epoch = time.time()
                return False
        else:
            if time.time() < getattr(job, 'next_retry_epoch', 0):
                return False
            retrying = 0 < job.consecutive_failures <= self.settings.scheduler_failure_max_retries
            # 失敗後的重試不該比平常的間隔還慢：每分鐘一輪的工作（串流）當掉後原本要等滿 300 秒。
            delay = self._failure_retry_delay(job) if retrying else job.interval_min * 60
            if ((not once or retrying) and not job.waiting_batch
                    and (time.time() - job.last_run_epoch) < delay):
                return False
            if job.window_start is not None and not self._job_in_window(job, now):
                return False
        if job.market_hours_only and not _is_data_window(now):
            return False
        return True

    def _report_exists_for_job(self, job: Job, now: dt.datetime) -> bool:
        try:
            if job.report_kind == "intraday":
                from bot.intraday_pipeline import load_intraday_by_date
                data = load_intraday_by_date(self.project_root, now.date())
                return bool(data and (data.get("brief_md") or data.get("rankings")))
            if job.report_kind == "next_day_watch":
                from bot.next_day_watch_pipeline import load_next_day_by_date
                target_date = self._job_target_date(job, now)
                if target_date is None:
                    return False
                data = load_next_day_by_date(
                    self.project_root,
                    target_date,
                    mode=job.report_mode or None,
                    prefer_update=job.report_mode == "update",
                )
                return bool(data and (data.get("brief_md") or data.get("rankings")))
        except Exception:
            self.logger.debug("daily report existence check failed: %s", job.name, exc_info=True)
        return False

    def _run_job(self, job: Job, now: Optional[dt.datetime] = None) -> int:
        scheduled_at = now or now_tw()
        cmd = _resolve_cmd(job.console_script, job.module, self._job_extra_args(job, scheduled_at))
        ts = time.strftime("%Y%m%d_%H%M%S")
        log_path = self.log_dir / f"scheduler_{job.name}_{ts}.log"
        self._write_status("running", last_job=job.name, job_state="running", job_log_path=str(log_path))
        self.logger.info("▶ 執行任務 %s: %s → %s", job.name, " ".join(cmd), log_path.name)
        rc = 0
        if self.dry_run:
            self.logger.info("  (dry-run，略過實際執行)")
            job.last_run_epoch = time.time()
            if job.run_once_per_day:
                job.last_run_key = self._daily_run_key(job, scheduled_at)
            publish_if_bus(
                self._publisher,
                SchedulerJobCompleted(
                    job_name=job.name,
                    success=True,
                    exit_code=0,
                    dry_run=True,
                    log_path=str(log_path),
                ),
            )
            self._write_status("running", last_job=job.name, last_error="", job_state="dry_run", job_exit_code=0)
            return 0

        timeout = (self.settings.scheduler_research_timeout_seconds if job.name == "research"
                   else QUOTE_STREAM_TIMEOUT_SECONDS if job.name in ("quote_stream", "daytrade_paper")
                   else DISCORD_CHAT_TIMEOUT_SECONDS if job.name == "discord_chat"
                   else MATERIAL_NEWS_TIMEOUT_SECONDS if job.name.startswith("material_news")
                   else self.settings.scheduler_job_timeout_seconds)
        env = _child_env(self.project_root)
        error = ""
        job_state = "failed"
        retryable = True
        next_retry = 0
        # 子工作跑的是工作目錄上的程式；途中被切換分支會載入到不同版本的模組。
        head_at_start = git_head(self.project_root)
        code_note = ""
        def started(proc):
            from bot.job_process import process_created_at
            self._write_status('running', last_job=job.name, job_state='running', job_details={
                'process_id': proc.pid, 'process_created_at': process_created_at(proc.pid),
                'deadline_at': (now_tw() + dt.timedelta(seconds=timeout)).isoformat(),
                'command': cmd})
        try:
            with open(log_path, "w", encoding="utf-8", buffering=1) as fp:
                fp.write(f"# job={job.name} cmd={' '.join(cmd)} start={ts}\n# ---\n")
                fp.flush()
                rc = run_with_deadline(
                    cmd, cwd=str(self.project_root), env=env,
                    stdout=fp, timeout=timeout,
                    on_start=started, child_job=getattr(self, "_child_job", None),
                )
                fp.write(f"\n# ---\n# exit_code: {rc}\n")
                job_state = "succeeded" if rc == 0 else "failed"
                if job.name in {'research', 'daily_inputs', 'collection'} and rc == 4:
                    job_state, retryable = 'busy', False
                    next_retry = time.time() + 60
                    error = f"busy（exit_code=4）：{self._busy_reason(job)}"
                elif job.name == 'collection' and rc == 3:
                    job_state, retryable = 'partial', False
                    error = "partial（exit_code=3）：當天的收集還沒全部完成，下一輪再補"
                elif job.name == 'research' and rc == 3:
                    state = read_json(self.project_root / 'data/daily_research' / now_tw().date().isoformat() / 'status.json')
                    outcome = state.get('outcome')
                    # waiting：Message Batch 還沒結束（daily_research 的 outcome=waiting_batch），照 next_retry_epoch 回來查
                    job_state = ('blocked' if outcome == 'blocked' else 'waiting' if outcome == 'waiting_batch'
                                 else 'partial')
                    retryable = False
                    next_retry = float(state.get('next_retry_epoch') or 0)
                    detail = str(state.get('error') or '').strip()[:300]
                    error = f"{job_state}（exit_code=3）" + (f"：{detail}" if detail else "")
                if error:
                    fp.write(f"# {error}\n")
            if rc != 0 and not error:
                tail = _log_tail(log_path)
                error = f"exit_code={rc}" + (f"：{tail}" if tail else "")
            head_at_end = git_head(self.project_root)
            if head_at_start and head_at_end and head_at_start != head_at_end:
                code_note = (f"執行途中工作目錄的程式版本改變（{head_at_start[:7]}→{head_at_end[:7]}），"
                             "這一輪可能載入到混用的模組")
                self.logger.warning("任務 %s：%s", job.name, code_note)
                if rc != 0:
                    error = f"{error}；{code_note}"
            level = self.logger.info if rc == 0 else self.logger.warning
            level("■ 任務 %s 結束 (exit=%s)%s", job.name, rc, f"：{error}" if error else "")
        except subprocess.TimeoutExpired:
            rc = 124
            job_state = "timed_out"
            error = f"timeout after {timeout}s"
            self.logger.warning("任務 %s 逾時：%s", job.name, error)
        except Exception as exc:
            self.logger.exception("任務 %s 執行失敗", job.name)
            rc = -1
            error = f"{type(exc).__name__}: {exc}"
        finally:
            if retryable and rc != 0:
                job.consecutive_failures += 1
            elif job_state in {'succeeded', 'partial', 'waiting'}:
                job.consecutive_failures = 0
            job.waiting_batch = job_state == 'waiting'
            job.last_run_epoch = time.time()
            delay = (self._failure_retry_delay(job)
                     if retryable and 0 < job.consecutive_failures <= self.settings.scheduler_failure_max_retries
                     else job.interval_min * 60)
            job.next_retry_epoch = next_retry or job.last_run_epoch + delay
            if job.run_once_per_day and rc == 0:
                job.last_run_key = self._daily_run_key(job, scheduled_at)
            publish_if_bus(
                self._publisher,
                SchedulerJobCompleted(
                    job_name=job.name,
                    success=rc == 0,
                    exit_code=rc,
                    dry_run=False,
                    log_path=str(log_path),
                    outcome=job_state,
                    retryable=retryable and rc != 0,
                ),
            )
            self._write_status(
                "running",
                last_job=job.name,
                last_success=rc == 0,
                last_error="" if rc == 0 else error or f"exit_code={rc}",
                job_state=job_state,
                job_exit_code=rc,
                job_details={'retryable': retryable and rc != 0, 'next_retry_epoch': job.next_retry_epoch,
                             'code_head': head_at_start, 'code_changed_during_run': bool(code_note),
                             'next_retry_at': dt.datetime.fromtimestamp(job.next_retry_epoch, now_tw().tzinfo).isoformat()},
            )
        return rc

    def _busy_reason(self, job: Job) -> str:
        """結束碼 4 的原因：子工作拿不到哪個鎖、排程器這邊看到誰正在跑。"""
        if job.name == "daily_inputs":
            lock = "data/.daily-inputs.lock（每日輸入收集）"
        else:
            lock = "data/daily_research/data/.scheduler.lock（每日研究與 --collect-only 共用）"
        holders = [j.name for j in self.jobs
                   if j is not job and j.name in {"research", "collection", "daily_inputs"} and j.is_running()]
        who = (f"排程器正在執行 {'、'.join(holders)}" if holders
               else "排程器沒有相關工作在跑，可能是手動或系統匣啟動的收集")
        return f"拿不到鎖 {lock}；{who}；這次略過，60 秒後再試"

    def _dispatch(self, job: Job, now: dt.datetime) -> None:
        if not self._job_eligible(job, now, once=False):
            return

        threading.Thread(
            target=self._run_job_with_lock,
            args=(job, now),
            name=f"job-{job.name}",
            daemon=True,
        ).start()

    def _run_job_with_lock(self, job: Job, now: dt.datetime) -> None:
        if not job._lock.acquire(blocking=False):
            self.logger.debug("略過重複派送中的任務 %s", job.name)
            return
        try:
            self._run_job(job, now)
        finally:
            job._lock.release()

    # ------------------------------------------------------------------
    # 盤中監測子行程托管
    # ------------------------------------------------------------------

    def _resolve_monitor_mode(self) -> str:
        """盤中子行程模式；封存時禁止 trade。"""
        mode = self.settings.scheduler_monitor_mode
        archived = getattr(self.settings, "day_trading_archived", True)
        unfreeze = getattr(self.settings, "day_trading_unfreeze", False)
        if mode == "trade" and archived and not unfreeze:
            self.logger.warning(
                "當沖已封存：SCHEDULER_MONITOR_MODE=trade 已強制改為 watch（只看不買）",
            )
            return "watch"
        return mode

    def _supervise_monitor(self, now: dt.datetime) -> None:
        if not self.settings.scheduler_supervise_monitor:
            return
        if self._monitor_runner is None:
            from bot.process_runner import get_runner
            self._monitor_runner = get_runner(self.project_root)

        runner = self._monitor_runner
        monitor_mode = self._resolve_monitor_mode()
        should_run = _is_weekday(now.date()) and _in_window(
            now.time(), _MONITOR_OPEN, _MONITOR_CLOSE
        )
        running = runner.is_running()
        if should_run and not running:
            if self.dry_run:
                self.logger.info("  (dry-run) 應啟動監測子行程 (%s)", monitor_mode)
                return
            rec = runner.start(run_mode=monitor_mode)
            self.logger.info("盤中啟動監測子行程 PID=%s mode=%s", rec.pid, rec.run_mode)
        elif running and not should_run:
            if self.dry_run:
                self.logger.info("  (dry-run) 應停止監測子行程 (非交易時段)")
                return
            ok = runner.stop()
            self.logger.info("收盤停止監測子行程 (ok=%s)", ok)

    # ------------------------------------------------------------------
    # 主迴圈
    # ------------------------------------------------------------------

    def run(self, *, once: bool = False) -> int:
        self.runtime_identity = code_identity(self.project_root)
        self.logger.info("=== Scheduler 啟動 (once=%s, dry_run=%s) ===", once, self.dry_run)
        if not self.dry_run and getattr(self, "_child_job", None) is None:
            # 工作子行程放進 KILL_ON_JOB_CLOSE 的 job object（只限 Windows）；建立失敗只記警告。
            self._child_job = create_child_process_job(self.logger)
        self._write_status("starting", run_once=once)
        publish_if_bus(
            self._publisher,
            SchedulerStarted(
                job_names=tuple(j.name for j in self.jobs),
                dry_run=self.dry_run,
                run_once=once,
            ),
        )
        self.logger.info(
            "任務: %s | tick=%ds | market_hours_only=%s | supervise_monitor=%s",
            [f"{j.name}({j.interval_min}m)" for j in self.jobs],
            self.settings.scheduler_tick_seconds,
            self.settings.scheduler_market_hours_only,
            self.settings.scheduler_supervise_monitor,
        )
        if not self.jobs and not self.settings.scheduler_supervise_monitor:
            self.logger.warning("沒有啟用任何任務 (檢查 SCHEDULER_* 設定)")
            self._write_status("stopped", run_once=once)
            return 0

        if once:
            now = now_tw()
            exit_code = 0
            for job in self.jobs:
                if not self._job_eligible(job, now, once=True):
                    self.logger.info("略過 %s (尚未到窗口、非交易日、未到期或已有報告)", job.name)
                    continue
                rc = self._run_job(job, now)
                if rc != 0 and exit_code == 0:
                    exit_code = rc
            self._supervise_monitor(now)
            self._write_status("stopped", run_once=True)
            self.logger.info("=== Scheduler --once 完成 ===")
            return exit_code

        # 啟動即跑一輪 (不受 market_hours_only 限制，方便即時看到資料)
        if self.settings.scheduler_run_on_start and not self.dry_run:
            now = now_tw()
            for job in self.jobs:
                if job.run_once_per_day:
                    continue
                if job.last_run_epoch and not self._job_eligible(job, now, once=False):
                    continue
                if job.window_start is not None and not self._job_in_window(job, now):
                    continue
                threading.Thread(
                    target=self._run_job_with_lock,
                    args=(job, now),
                    name=f"startup-{job.name}", daemon=True,
                ).start()

        tick = max(5, self.settings.scheduler_tick_seconds)
        last_status_at = 0.0
        while not self._stop.is_set():
            now = now_tw()
            for job in self.jobs:
                try:
                    self._dispatch(job, now)
                except Exception as exc:  # 單一工作的判斷出錯，不能擋住排在後面的工作
                    self.logger.exception("派送任務 %s 時發生例外，繼續其他任務", job.name)
                    self._write_status("degraded", last_error=(
                        f"scheduler tick 失敗（{job.name}）：{type(exc).__name__}: {exc}"))
            try:
                self._supervise_monitor(now)
            except Exception as exc:
                self.logger.exception("排程主迴圈發生例外，繼續執行")
                self._write_status("degraded", last_error=f"scheduler tick 失敗：{type(exc).__name__}: {exc}")
            if time.time() - last_status_at >= 15:
                self._write_status("running")
                last_status_at = time.time()
            self._stop.wait(tick)

        self._write_status("stopped")
        self.logger.info("=== Scheduler 結束 ===")
        return 0

    def stop(self) -> None:
        self._stop.set()


def _is_data_window(now: dt.datetime) -> bool:
    return _is_weekday(now.date()) and _in_window(
        now.time(), _DATA_WINDOW_START, _DATA_WINDOW_END
    )


def _log_tail(log_path: Path, limit: int = 300) -> str:
    """工作日誌最後一行有內容的輸出（通常是例外訊息），寫進狀態檔當失敗原因。"""
    try:
        with open(log_path, "rb") as fp:
            fp.seek(0, os.SEEK_END)
            fp.seek(max(0, fp.tell() - 8192))
            lines = fp.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        line = line.strip()
        if line and not line.startswith("#"):
            return line[:limit]
    return ""


def _child_env(project_root: Optional[Path] = None) -> dict:
    import os
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if project_root is not None:
        src_path = str(project_root / "src")
        existing_pythonpath = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            src_path if not existing_pythonpath else src_path + os.pathsep + existing_pythonpath
        )
    return env


def main(argv: Optional[List[str]] = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass

    parser = argparse.ArgumentParser(prog="stock-scheduler", description="常駐背景排程器")
    parser.add_argument("--once", action="store_true", help="到期任務各跑一次即結束")
    parser.add_argument("--dry-run", action="store_true", help="只印排程計畫，不實際執行")
    parser.add_argument(
        "--root", type=Path, default=None,
        help="專案資料／設定根目錄（未指定時使用目前工作目錄）",
    )
    args = parser.parse_args(argv)

    from bot.app_bootstrap import get_or_create_bus

    project_root = args.root.resolve() if args.root else Path.cwd()
    settings = Settings(_env_file=str(project_root / ".env"))  # type: ignore[call-arg]
    if not settings.scheduler_enabled and not args.once and not args.dry_run:
        get_logger("scheduler", log_dir=project_root / "log").warning(
            "SCHEDULER_ENABLED=false；如需常駐請設為 true，或用 --once / --dry-run。"
        )
        return 0

    process_lock = _ProcessLock(project_root)
    if not args.dry_run and not process_lock.acquire():
        get_logger("scheduler", log_dir=project_root / "log").info(
            "已有另一個 scheduler 程序持有單例鎖，略過重複啟動。"
        )
        return 75
    # dry-run 不佔單例鎖；但同一個 root 已有排程器在跑時不能改它的狀態檔：
    # 那會把執行中的工作標成 interrupted、把 pid 換成自己的，看門狗會誤判排程器沒有心跳。
    live_scheduler = False
    if args.dry_run:
        live_scheduler = not process_lock.acquire()
        process_lock.release()

    try:
        publisher = get_or_create_bus(project_root=project_root)
        scheduler = Scheduler(
            settings,
            project_root=project_root,
            dry_run=args.dry_run,
            publisher=publisher,
        )
        if live_scheduler:
            scheduler._status_readonly = True
            scheduler.logger.info("已有排程器在執行；這次 dry-run 不寫 data/scheduler_status.json")

        def _shutdown(signum: int, frame: object) -> None:
            scheduler.logger.info("收到信號 %d，準備關閉 ...", signum)
            scheduler.stop()

        try:
            signal.signal(signal.SIGINT, _shutdown)
            signal.signal(signal.SIGTERM, _shutdown)
        except Exception:
            pass

        return scheduler.run(once=args.once)
    finally:
        process_lock.release()


if __name__ == "__main__":
    sys.exit(main())
