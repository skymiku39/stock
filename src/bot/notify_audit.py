"""通知完整性：找出「該發卻沒發」的通知與「該跑卻沒跑」的工作，並在每天晚上送一則工作總表到 Discord。

由 `bot.health_notify` 每 15 分鐘呼叫（不另開排程工作，所以不必重啟排程器）：

- `find_problems`：今天沒有執行的排程工作、過了期限仍沒送到 Discord 的通知，以及聊天機器人的工作在跑、
  卻太久沒連上 Discord（按鈕與指令沒有回應）。結果併入系統異常通知，所以同樣是連續兩次看到才發、
  同一件事不重複、補上之後送一則恢復。
- `repair_overnight`：美股隔夜重點兩個時段都沒送到 Discord 時，用已存的內容補送。
- `send_daily_report`：每天 `NOTIFY_DAILY_REPORT_TIME`（預設 21:30）送一則總表，列出每個工作成功、失敗、
  沒執行或暫停，以及當天各通知有沒有送到；當晚沒送成（關機、斷線）隔天補送。

工作有沒有跑，看 ``log/scheduler_<工作>_<日期>_<時間>.log`` 與檔尾的結束碼；狀態檔只有最近一次，看不出整天。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from bot import problem_notes
from bot.runtime_state import FileLock, atomic_json, read_json
from bot.trading_calendar import closed_dates
from bot.utils import get_logger, now_tw

KEY_PREFIX = "notify:"                       # 併入系統異常通知時的 key：notify:<日期>:<項目>
STATE_REL = "data/health_notify/daily_report.json"
DAY_ENDS_HOUR = 2                            # 凌晨這個時間之前仍在檢查前一天（最晚的時段到 23:30）
RUN_GRACE_MIN = 10                           # 每日一次的工作：時段結束後再等幾分鐘才算沒跑
IDLE_MIN = 120                               # 間隔型工作至少這麼久沒動靜才算沒跑
OVERNIGHT_DUE = dt.time(9, 10)               # 08:50 那次會補送早上失敗的，之後才檢查
COLLECTION_DUE = dt.time(10, 0)
RESEARCH_DUE = dt.time(12, 0)
PAPER_DUE = dt.time(14, 0)                   # 當沖模擬盤 13:40 結算，結果通知最晚這時候要送到
CHAT_SILENT_MIN = 15                         # 聊天機器人這麼久沒有心跳回音就算沒連上
MARKET_JOBS_FROM = dt.time(10, 0)            # 只在盤中執行的工作，過了這個時間還沒動靜才算沒跑
MAX_CHARS = 1900                             # Discord 單則上限 2000
LABELS = {
    "macro": "總經資料", "fundamentals": "基本面", "research": "每日研究", "daily_inputs": "當日輸入",
    "collection": "資料收集", "intraday": "盤中報告", "nextday_draft": "隔日觀察草稿",
    "nextday_update": "隔日觀察更新", "overnight_brief": "美股隔夜重點", "overnight_brief_update": "隔夜重點更新",
    "finmind_crosscheck": "FinMind 核對", "massive_news": "美股新聞", "massive_news_update": "美股新聞更新",
    "marketaux_sentiment": "隔夜情緒", "company": "公司資料", "cloud_sync": "雲端同步", "history_fetch": "歷史股價",
    "fmp_fundamentals": "美股財報", "watch_snapshot": "盤中追蹤表", "smile_watch": "微笑盯盤",
    "quote_stream": "即時行情", "discord_chat": "聊天機器人", "daytrade_paper": "當沖模擬盤",
    "smile_mood_log": "情緒紀錄", "smile_mood_log_update": "情緒紀錄（午盤）", "material_news": "重大訊息（盤中）",
    "material_news_full": "重大訊息（完整）", "health_notify": "系統檢查", "log_cleanup": "日誌清理",
    "market_reference": "加權指數與當沖名單",
}
_LOG_NAME = re.compile(r"^scheduler_(.+)_(\d{8})_(\d{6})\.log$")
_EXIT = re.compile(r"^# exit_code: (-?\d+)", re.MULTILINE)
UNFINISHED_CODES = {3, 4}                    # 3＝還沒全部完成、4＝拿不到鎖略過；都不是失敗


def label(name: str) -> str:
    return LABELS.get(name, name)


def audit_day(now: dt.datetime) -> dt.date:
    return (now - dt.timedelta(hours=DAY_ENDS_HOUR)).date()


def job_runs(root: Path, day: dt.date, names: Optional[Iterable[str]] = None) -> Dict[str, List[Tuple[str, Optional[int]]]]:
    """當天每個工作的 [(開始時間 HH:MM, 結束碼；沒有就是 None)]，照時間排序。"""
    wanted = set(names) if names is not None else None
    stamp = day.strftime("%Y%m%d")
    found: Dict[str, List[Tuple[str, Optional[int]]]] = {}
    try:
        files = sorted(e.name for e in os.scandir(Path(root) / "log") if stamp in e.name)
    except OSError:
        return {}
    for filename in files:
        match = _LOG_NAME.match(filename)
        if not match or match[2] != stamp or (wanted is not None and match[1] not in wanted):
            continue
        code = None
        try:
            with open(Path(root) / "log" / filename, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                handle.seek(max(0, handle.tell() - 2000))
                codes = _EXIT.findall(handle.read().decode("utf-8", "ignore"))
            code = int(codes[-1]) if codes else None
        except OSError:
            pass
        found.setdefault(match[1], []).append((f"{match[3][:2]}:{match[3][2:4]}", code))
    return found


def enabled_jobs(root: Path, settings: Any) -> List[Any]:
    """照目前設定會排的工作（只組清單，不啟動任何東西）；設定不完整時回空清單。"""
    try:
        from bot.scheduler import Scheduler
        return Scheduler._build_jobs(SimpleNamespace(settings=settings, project_root=Path(root)))
    except Exception:  # noqa: BLE001 - 測試用的精簡設定、或設定缺欄位
        return []


def _paused(root: Path, name: str) -> str:
    """使用者暫停這個工作的說明；沒有暫停回空字串。"""
    if name == "research":
        from bot.daily_research import research_pause
        return research_pause(root)
    if name == "smile_watch":
        from bot import watch_control
        return "已從系統匣暫停盯盤" if watch_control.watch_paused(root) else ""
    return ""


def _time(value: Any) -> Optional[dt.datetime]:
    try:
        parsed = dt.datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def _weekday_only(job: Any) -> bool:
    return bool(job.run_once_per_day or job.window_start is not None or job.market_hours_only)


def _up_to_date(root: Path, status: dict) -> bool:
    """正在跑的排程器是不是用目前的程式與設定啟動的（是的話，每個該有的工作都已經載入）。"""
    from bot.runtime_state import scheduler_restart_reasons
    runtime = status.get("runtime") if isinstance(status.get("runtime"), dict) else {}
    return bool(runtime.get("loaded")) and not scheduler_restart_reasons(root, status)


def _known(status: dict, name: str, runs: Dict[str, list], up_to_date: bool) -> bool:
    """正在跑的排程器有沒有這個工作。新增的工作要重啟排程器才會載入，在那之前沒跑是預期中的。"""
    return up_to_date or name in (status.get("jobs") or {}) or name in runs


def _loaded_too_late(job: Any, runs: list, state: dict, started: Optional[dt.datetime], day: dt.date, tz: Any) -> bool:
    """從來沒跑過的新工作，排程器今天載入它時，開始時間已經過了：下一個時段才會跑，不算漏跑。"""
    return bool(job.window_start is not None and not runs and not state and started
                and dt.datetime.combine(day, job.window_start, tz) < started
                and started.astimezone(tz).date() == day)


def missing_jobs(root: Path, settings: Any, now: dt.datetime) -> Dict[str, str]:
    """該跑卻沒跑的工作 {工作: 說明}。失敗的不列（系統異常通知已經會發），暫停與休假日不算。"""
    day = audit_day(now)
    status = read_json(Path(root) / "data/scheduler_status.json", {}) or {}
    states = status.get("jobs") if isinstance(status, dict) else None
    if not isinstance(states, dict):
        return {}
    jobs = [j for j in enabled_jobs(root, settings) if j.name != "health_notify" and not j.report_kind]
    runs = job_runs(root, day, [j.name for j in jobs if j.window_start is not None])
    started = _time((status.get("config") or {}).get("started_at"))
    tz, current = now.tzinfo, _up_to_date(root, status)
    missing: Dict[str, str] = {}
    for job in jobs:
        state = states.get(job.name) if isinstance(states.get(job.name), dict) else {}
        if (not _known(status, job.name, runs, current) or state.get("state") in {"running", "failed", "timed_out"}
                or _paused(root, job.name)):
            continue
        if job.window_start is not None:
            if day.weekday() >= 5:
                continue
            opened = dt.datetime.combine(day, job.window_start, tz)
            closed = dt.datetime.combine(day, job.window_end or dt.time(23, 59), tz)
            window = f"{opened:%H:%M}～{closed:%H:%M}"
            todays = runs.get(job.name, [])
            if _loaded_too_late(job, todays, state, started, day, tz):
                continue
            if job.run_once_per_day:
                if now < closed + dt.timedelta(minutes=RUN_GRACE_MIN) or any(code == 0 for _, code in todays):
                    continue
                missing[job.name] = (f"{day:%m-%d} 執行了 {len(todays)} 次都沒有完成（時段 {window}）" if todays
                                     else f"{day:%m-%d} 沒有執行（時段 {window}）")
            elif not todays and now >= min(closed, opened + dt.timedelta(minutes=job.interval_min + 30)):
                missing[job.name] = f"{day:%m-%d} 沒有執行（應從 {opened:%H:%M} 開始）"
        elif not job.market_hours_only:
            last = max(filter(None, (_time(state.get("started_at")), _time(state.get("finished_at")), started)),
                       default=None)
            if last is None:
                continue
            limit = dt.timedelta(minutes=max(IDLE_MIN, 3 * job.interval_min))
            retry = float(state.get("next_retry_epoch") or 0)
            if now - last > limit and now.timestamp() > retry + 3600:
                missing[job.name] = f"從 {last:%m-%d %H:%M} 起沒有再執行（平常每 {job.interval_min} 分鐘一次）"
    return missing


def _day_file(root: Path, day: dt.date, name: str) -> dict:
    value = read_json(Path(root) / "data/daily_research" / day.isoformat() / name, {})
    return value if isinstance(value, dict) else {}


def _discord_on(settings: Any, category: str, *, owner: bool) -> bool:
    from bot.discord_notify import category_notifier
    try:
        return category_notifier(settings, category, owner=owner).enabled
    except AttributeError:      # 測試用的精簡設定
        return False


def _overnight_expected(settings: Any, day: dt.date) -> bool:
    return bool(day.weekday() < 5 and getattr(settings, "scheduler_overnight_brief_enabled", False)
                and getattr(settings, "discord_bot_token", "")
                and (getattr(settings, "discord_channel_ids", "") or getattr(settings, "discord_user_id", "")))


def notices(root: Path, settings: Any, day: dt.date) -> List[dict]:
    """當天應該送到 Discord 的固定通知：{key, name, due, sent（送達說明，空字串＝還沒）}。"""
    out = []
    if _overnight_expected(settings, day):
        brief = read_json(Path(root) / "data/overnight_brief" / f"{day.isoformat()}.json", {}) or {}
        ok = (brief.get("notify_results") or {}).get("discord") == "ok"
        out.append({"key": "overnight", "name": "美股隔夜重點", "due": OVERNIGHT_DUE,
                    "sent": str(brief.get("notified_at") or "已送")[11:16] or "已送" if ok else ""})
    if getattr(settings, "scheduler_daily_all_enabled", False):
        if _discord_on(settings, "collection", owner=False):
            sent = _day_file(root, day, "collection_notify.json")
            out.append({"key": "collection", "name": "資料抓取結果", "due": COLLECTION_DUE,
                        "sent": str(sent.get("complete") or sent.get("incomplete") or "")[11:16]})
        research = _day_file(root, day, "notify.json")
        paused = _day_file(root, day, "paused_notify.json").get("paused")
        text = ""
        if (research.get("results") or {}).get("discord") == "ok":
            text = str(research.get("retried_at") or research.get("sent_at") or "")[11:16]
        elif paused:
            text = str(paused)[11:16] + "（暫停中）"
        stopped = bool(_paused(root, "research"))
        if _discord_on(settings, "analysis", owner=not stopped):
            out.append({"key": "research", "name": "每日研究結果", "due": RESEARCH_DUE, "sent": text})
    paper = Path(root) / "data/daytrade_paper" / day.isoformat()
    if (getattr(settings, "scheduler_daytrade_paper_enabled", False) and (paper / "records.json").exists()
            and _discord_on(settings, "intraday", owner=True)):
        # 有結算才會有結果通知：休市日與串流沒有存檔的日子不結算，也就不列
        sent = read_json(paper / "notify.json", {}) or {}
        out.append({"key": "daytrade_paper", "name": "當沖模擬盤每日結果", "due": PAPER_DUE,
                    "sent": str(sent.get("result") or "")[11:16]})
    return out


def missing_notices(root: Path, settings: Any, now: dt.datetime, missing: Dict[str, str]) -> Dict[str, str]:
    """過了期限仍沒送到 Discord 的固定通知。對應的工作根本沒跑、正在跑或剛開機時不列（前者已由工作那一項說明）。"""
    day = audit_day(now)
    status = read_json(Path(root) / "data/scheduler_status.json", {}) or {}
    states = status.get("jobs") or {}
    started = _time((status.get("config") or {}).get("started_at"))
    source = {"overnight": ("overnight_brief", "overnight_brief_update"), "collection": ("collection", "research"),
              "research": ("research",), "daytrade_paper": ("daytrade_paper",)}
    out = {}
    for notice in notices(root, settings, day):
        jobs = source[notice["key"]]
        if notice["sent"] or now < dt.datetime.combine(day, notice["due"], now.tzinfo):
            continue
        if all(name in missing for name in jobs) or any(
                (states.get(name) or {}).get("state") in {"running", "waiting"} for name in jobs):
            continue
        if started is None or now - started < dt.timedelta(hours=2):
            continue
        out[notice["key"]] = f"{notice['name']}：{day:%m-%d} {notice['due']:%H:%M} 前應送到 Discord，還沒有送達"
    return out


def chat_problem(root: Path, now: dt.datetime) -> str:
    """聊天機器人的工作在跑、卻太久沒連上 Discord 時的說明；正常、沒在跑或無從判斷回空字串。

    行程活著不代表連得上：斷網、Discord 拒絕連線後一直重試時，排程器看到的仍是「執行中」，
    但面板和通知上的按鈕點了都沒有回應。機器人每分鐘把心跳回音寫進狀態檔，這裡看它多久沒更新。
    """
    from bot import discord_panel
    status = read_json(Path(root) / "data/scheduler_status.json", {}) or {}
    job = (status.get("jobs") or {}).get("discord_chat") if isinstance(status, dict) else None
    if not isinstance(job, dict) or job.get("state") != "running":
        return ""               # 沒在跑：失敗或沒執行已經由別的項目通知
    started = _time(job.get("started_at"))
    quiet = dt.timedelta(minutes=CHAT_SILENT_MIN)
    if started is None or now - started < quiet:
        return ""               # 剛啟動，還在連線
    chat = read_json(Path(root) / discord_panel.STATUS_REL, {})
    beat = _time(chat.get("beat_at")) if isinstance(chat, dict) else None
    if beat is None or now - beat < quiet:
        return ""               # 沒有狀態檔＝還是不寫心跳的舊版，無從判斷
    return (f"聊天機器人從 {beat.astimezone(now.tzinfo):%m-%d %H:%M} 起沒有連上 Discord，按鈕與指令暫時沒有回應"
            "（它會自己重連；一直沒好請看 log/discord_chat_*.log）")


def find_problems(root: Path, settings: Any, now: dt.datetime) -> Dict[str, str]:
    """{key: 一行文字}，key 帶日期：跨日就換一組，不會把昨天的事當成「已恢復」。"""
    day = audit_day(now).isoformat()
    missing = missing_jobs(root, settings, now)
    out = {f"{KEY_PREFIX}{day}:job:{name}": f"該執行卻沒有：{label(name)}（{name}）{text}"
           for name, text in missing.items()}
    out.update({f"{KEY_PREFIX}{day}:notice:{key}": f"該發卻沒發的通知：{text}"
                for key, text in missing_notices(root, settings, now, missing).items()})
    chat = chat_problem(root, now)
    if chat:
        out[f"{KEY_PREFIX}{day}:chat"] = chat
    return out


def expired(keys: Iterable[str], now: dt.datetime) -> Set[str]:
    """前一天的項目：不再判斷，也不算恢復。"""
    current = f"{KEY_PREFIX}{audit_day(now).isoformat()}:"
    return {key for key in keys if key.startswith(KEY_PREFIX) and not key.startswith(current)}


def repair_overnight(root: Path, settings: Any, now: dt.datetime, notifier: Any = None) -> bool:
    """隔夜重點兩個時段都沒送到 Discord：用已存的內容補送一則純文字。沒有需要補的回 False。"""
    day = audit_day(now)
    if day != now.date() or now.time() < OVERNIGHT_DUE or not _overnight_expected(settings, day):
        return False
    states = (read_json(Path(root) / "data/scheduler_status.json", {}) or {}).get("jobs") or {}
    if any((states.get(name) or {}).get("state") == "running" for name in ("overnight_brief", "overnight_brief_update")):
        return False
    folder = Path(root) / "data/overnight_brief"
    path = folder / f"{day.isoformat()}.json"
    brief = read_json(path, {}) or {}
    if not brief.get("runs") or (brief.get("notify_results") or {}).get("discord") == "ok":
        return False
    from bot import overnight_brief_rich as rich
    if notifier is None:
        from bot.discord_notify import DiscordNotifier
        notifier = DiscordNotifier(settings.discord_bot_token, settings.discord_user_id,
                                   channel_ids=settings.discord_channel_ids, root=Path(root))
    if not notifier.send_plain("（補送，原訂 08:00）\n" + rich.detail_text(brief, followup=False)):
        return False
    brief.setdefault("notify_results", {})["discord"] = "ok"
    brief["notified_at"] = brief.get("notified_at") or now.isoformat(timespec="seconds")
    atomic_json(path, brief)
    if (read_json(folder / "latest.json", {}) or {}).get("date") == day.isoformat():
        atomic_json(folder / "latest.json", brief)
    return True


# ---- 每日工作總表 ----

def _classify(job: Any, runs: List[Tuple[str, Optional[int]]], state: dict, day: dt.date, now: dt.datetime,
              known: bool, paused: str) -> Tuple[str, str]:
    """回傳 (分組, 說明)。分組：ok／flaky／failed／missing／paused／waiting／new／off。"""
    ok = sum(1 for _, code in runs if code == 0)
    # 沒有結束碼：逾時被結束、排程器中途重啟，或還在跑（最後一筆）
    bad = sum(1 for i, (_, code) in enumerate(runs)
              if (code is None and i < len(runs) - 1) or (code is not None and code != 0 and code not in UNFINISHED_CODES))
    current = str(state.get("state") or "")
    if paused:
        return "paused", " ".join(paused.split())[:80]
    if current == "running" and day == now.date():
        return ("flaky" if bad else "ok"), "執行中" + (f"，中斷或失敗 {bad} 次" if bad else "")
    if not runs:
        if _weekday_only(job) and day.weekday() >= 5:
            return "off", ""
        if not known:
            return "new", ""
        closed = dt.datetime.combine(day, job.window_end or dt.time(23, 59), now.tzinfo)
        if job.window_start is not None and now < closed:
            return "waiting", f"時段到 {closed:%H:%M}"
        if job.window_start is None and job.interval_min >= 1440:
            return "waiting", f"上次成功 {str(state.get('last_success_at') or '無紀錄')[5:16].replace('T', ' ')}"
        last = _time(state.get("last_success_at"))
        if (job.window_start is None and not job.market_hours_only and last
                and now - last <= dt.timedelta(minutes=max(IDLE_MIN, 3 * job.interval_min))):
            return "waiting", f"上次成功 {last.astimezone(now.tzinfo):%m-%d %H:%M}"   # 剛跨日，還沒輪到
        if job.market_hours_only and now < dt.datetime.combine(day, MARKET_JOBS_FROM, now.tzinfo):
            return "waiting", "盤中時段才執行"
        return "missing", ""
    last_code = runs[-1][1]
    if last_code == 0:
        return ("flaky" if bad else "ok"), f"{ok} 次" + (f"，中斷或失敗 {bad} 次，最後 {runs[-1][0]} 成功" if bad else "")
    if last_code in UNFINISHED_CODES:
        return ("ok" if ok and not bad else "waiting"), f"{ok} 次" if ok else f"跑了 {len(runs)} 次，還沒全部完成"
    reason = " ".join(str(state.get("error") or "").split())[:100]
    return "failed", f"最後 {runs[-1][0]} 沒有成功" + (f"：{reason}" if reason else "")


ALERTS = ("系統異常｜", "系統恢復｜", "看門狗｜")
_LISTED = ("美股隔夜重點｜", "資料抓取｜", "每日工作總表｜")   # 固定通知另有一行；總表不列自己


def _sent_today(root: Path, day: dt.date) -> Tuple[List[str], List[str], int]:
    """當天發過、但不是固定通知的：(異常與恢復，一則一行；其他的標題與時間；異常幾則)。

    只看總表產生時的狀態會漏掉已經恢復的事：下午發過異常、傍晚好了，晚上的總表仍要看得到。
    """
    from bot import notify_outbox
    alerts, others, count = [], [], 0
    for row in notify_outbox.sent(root, day):
        lines = notify_outbox.body_lines(row["text"])
        title, when = lines[0], str(row.get("at") or "")[11:16]
        if title.startswith(ALERTS):
            count += not title.startswith("系統恢復｜")
            details = [line.lstrip("- ") for line in lines[1:] if line.startswith("-")]
            more = f"（共 {len(details)} 項）" if len(details) > 1 else ""
            alerts.append(f"{when} {title.partition('｜')[0]}" + (f"：{details[0][:90]}{more}" if details else ""))
        elif not title.startswith(_LISTED) and not (title.startswith("每日研究｜") and "暫停中" not in title):
            others.append(f"{title[:40]} {when}")
    return alerts, others, count


def report_text(root: Path, settings: Any, day: dt.date, now: dt.datetime) -> str:
    from bot import notify_outbox, research_notify
    status = read_json(Path(root) / "data/scheduler_status.json", {}) or {}
    states = status.get("jobs") or {}
    runs = job_runs(root, day)
    groups: Dict[str, List[str]] = {}
    current = _up_to_date(root, status)
    started = _time((status.get("config") or {}).get("started_at"))
    for job in enabled_jobs(root, settings):
        state = states.get(job.name) if isinstance(states.get(job.name), dict) else {}
        todays = runs.get(job.name, [])
        known = (_known(status, job.name, runs, current)
                 and not _loaded_too_late(job, todays, state, started, day, now.tzinfo))
        group, note = _classify(job, todays, state, day, now, known, _paused(root, job.name))
        groups.setdefault(group, []).append(label(job.name) + (f"（{note}）" if note else ""))
    late = "（補送）" if day != now.date() else ""
    trouble = len(groups.get("failed", [])) + len(groups.get("missing", []))
    sent = notices(root, settings, day)
    for n in sent:   # 總表也能隨時點來看：還沒到期限的不算沒送達
        early = now < dt.datetime.combine(day, n["due"], now.tzinfo)
        n["note"] = n["sent"] or (f"還沒送（{n['due']:%H:%M} 前）" if early else "沒有送達")
    unsent = [n for n in sent if n["note"] == "沒有送達"]
    failed_sources = research_notify.source_problems(_day_file(root, day, "status.json"),
                                                     _day_file(root, day, "daily-inputs.json"))
    head = "、".join(filter(None, (f"{trouble} 個工作有問題" if trouble else "",
                                  f"{len(unsent)} 則通知沒送達" if unsent else "",
                                  f"{len(failed_sources)} 項資料抓不到" if failed_sources else "")))
    alerts, others, alert_count = _sent_today(root, day)
    head = head or (f"目前正常，今天發過 {alert_count} 則異常" if alert_count else "全部正常")
    lines = [f"每日工作總表｜{day.isoformat()}｜{head}{late}"]
    if day.weekday() < 5 and day in closed_dates(root):
        lines.append("今天台股休市。")
    for key, title in (("failed", "失敗，還沒恢復"), ("missing", "沒有執行")):
        if groups.get(key):
            lines.append(f"{title}：")
            lines.extend(f"- {text}" for text in groups[key])
    if sent:
        lines.append("今天的通知：" + "、".join(f"{n['name']} {n['note']}" for n in sent))
    if alerts:
        lines.append("今天發過的異常與恢復：")
        lines += [f"- {text}" for text in alerts[-8:]]
        if len(alerts) > 8:
            lines.append(f"- 更早還有 {len(alerts) - 8} 則")
    fixed = problem_notes.new_fixes(root, day, (read_json(Path(root) / STATE_REL, {}) or {}).get("fixes_told"))
    if fixed:
        lines += ["最近處理好的錯誤："] + problem_notes.fix_lines(fixed[:5])
    if others:
        lines.append("今天的其他通知：" + "、".join(others[-6:]) + (f"，更早還有 {len(others) - 6} 則" if len(others) > 6 else ""))
    pending, dropped = notify_outbox.pending(root), notify_outbox.given_up(root, day)
    if pending or dropped:
        lines.append(f"沒送到的目的地：等待補送 {len(pending)} 則、已放棄 {len(dropped)} 則"
                     + "".join(f"\n- 已放棄：{item['text'].strip().splitlines()[0][:60]}" for item in dropped[:5]))
    if failed_sources:
        lines += ["抓不到的資料來源："] + [f"- {text}" for text in failed_sources[:6]]
        if len(failed_sources) > 6:
            lines.append(f"- 另有 {len(failed_sources) - 6} 項")
    else:
        lines.append("資料來源：沒有抓取失敗的來源")
    for key, title in (("paused", "暫停中"), ("flaky", "中途失敗過、已恢復"), ("waiting", "還沒完成或時段未到"),
                       ("new", "新工作，下次時段或重啟排程器後才會開始"), ("ok", "正常"), ("off", "週末不執行")):
        if groups.get(key):
            lines.append(f"{title} {len(groups[key])} 個：" + "、".join(groups[key]))
    text = "\n".join(lines)
    return text if len(text) <= MAX_CHARS else text[:MAX_CHARS - 1] + "…"


def _report_day(root: Path, settings: Any, now: dt.datetime) -> Optional[dt.date]:
    """現在該送哪一天的總表；沒有要送的回 None。"""
    done = str((read_json(Path(root) / STATE_REL, {}) or {}).get("date") or "")
    today = now.date()
    due = getattr(settings, "notify_daily_report_time", None)
    if due is None:
        return None
    if now.time() >= due:
        return today if done != today.isoformat() else None
    yesterday = today - dt.timedelta(days=1)
    return yesterday if done and done < yesterday.isoformat() else None  # done 是空的＝剛啟用，不補昨天


def send_daily_report(root: Path, settings: Any, now: dt.datetime, notifier: Any = None) -> str:
    """需要時送出總表，回傳送出的文字。送到系統狀態頻道；沒設定頻道才私訊擁有者。失敗下一輪再送。"""
    root = Path(root)
    if _report_day(root, settings, now) is None:
        return ""
    if notifier is None:
        from bot.discord_notify import category_notifier
        notifier = category_notifier(settings, "system", owner=False, root=root)
        if not notifier.enabled:
            notifier = category_notifier(settings, "system", root=root)
    if not notifier.enabled:
        return ""
    with FileLock(root / "data/health_notify/.daily_report.lock"):
        day = _report_day(root, settings, now)
        if day is None:
            return ""
        text = report_text(root, settings, day, now)
        told = list((read_json(root / STATE_REL, {}) or {}).get("fixes_told") or [])
        told += [row["id"] for row in problem_notes.new_fixes(root, day, told)[:5]
                 if str(row.get("fix")) in text]     # 總表太長被截掉的，下一次再講
        if not notifier.send_plain(text):
            get_logger("health-notify", log_dir=root / "log").warning("每日工作總表沒送出，下一輪再送")
            return ""
        atomic_json(root / STATE_REL, {
            "date": day.isoformat(), "sent_at": now.isoformat(timespec="seconds"), "fixes_told": told})
    return text


def maintain(root: Path, settings: Any, now: Optional[dt.datetime] = None) -> None:
    """每輪系統檢查順便做的事：補送匣、隔夜重點補送、每日總表。各項互不影響，錯誤只記日誌。"""
    now = now or now_tw()
    root = Path(root)

    def flush():
        from bot import notify_outbox
        from bot.discord_notify import DiscordNotifier
        if settings.discord_bot_token and notify_outbox.pending(root):
            notify_outbox.flush(root, DiscordNotifier(settings.discord_bot_token, root=root), now)

    for name, step in (("補送", flush), ("隔夜重點補送", lambda: repair_overnight(root, settings, now)),
                       ("每日工作總表", lambda: send_daily_report(root, settings, now))):
        try:
            step()
        except Exception:  # noqa: BLE001 - 一項出錯不能影響其他通知
            get_logger("health-notify", log_dir=root / "log").exception("%s失敗", name)


def main(argv: Optional[List[str]] = None) -> int:
    """印出某一天的總表與目前的漏發項目；不送出、不寫檔。"""
    import argparse

    from bot.cli_encoding import configure_console
    from bot.config import Settings
    configure_console()
    parser = argparse.ArgumentParser(description="每日工作總表預覽（不送出）")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--date", type=dt.date.fromisoformat, default=None)
    args = parser.parse_args(argv)
    root, now = args.root.resolve(), now_tw()
    settings = Settings(_env_file=str(root / ".env"))
    print(report_text(root, settings, args.date or now.date(), now))
    print("\n目前漏掉的：" + json.dumps(find_problems(root, settings, now), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
