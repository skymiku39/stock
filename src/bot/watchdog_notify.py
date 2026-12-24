"""看門狗的服務異常通知（#137）：排程器自己停掉時 health_notify 不會執行，由看門狗補上。

服務從正常變成異常、第一次進入 cooldown、或進入 blocked 時通知一次（啟動寬限、等第二次觀察這類過渡狀態不算）；
服務一直起不來時 recovering 與 cooldown 會輪流出現，不重複通知。持續異常每 24 小時再提醒；通知過的服務回到正常時
送一則恢復。通知紀錄寫在 data/watchdog_notify.json；沒有任何頻道送出時保留舊紀錄，下一輪再送。
看門狗被工作排程器限制 1 分鐘，所以任一頻道送到就先寫紀錄；超過 SEND_BUDGET_SECONDS 就不再送其餘頻道，
下一次通知由沒輪到的頻道先送。
排程器正常、但系統異常檢查（health_notify）超過一小時沒有完成時也通知：它自己壞掉時不會有任何其他通知。
"""
from __future__ import annotations

import datetime as dt
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from bot.health_notify import STATE_REL as HEALTH_STATE_REL, _deliver, _queue
from bot.runtime_state import FileLock, atomic_json, read_json
from bot.scheduler_watchdog import _OK_STATUSES, epoch
from bot.utils import get_logger, now_tw

STATE_REL = "data/watchdog_notify.json"
LOCK_REL = "data/.watchdog_notify.lock"
REMIND_SECONDS = 24 * 3600
SEND_BUDGET_SECONDS = 20.0  # 只在送每個頻道之前檢查；頻道自己的請求逾時（10 秒、會重試）這裡改不了
SERVICE_LABELS = {"scheduler": "排程器", "model": "模型服務", "health": "系統異常檢查"}
HEALTH_STALE_SECONDS = 3600
# 過渡狀態：還看不出好壞，不發異常、也不當成恢復，紀錄維持原樣。
# starting 是啟動寬限期、suspect 是等第二次觀察、waiting_for_job 是研究還在期限內。
# 不排除的話一次重啟會連發 suspect、recovering、starting、恢復四則，開機後也會多一則。
# unidentified 是讀不到程序的命令列（手動在一般權限終端機執行時常見），不是確定的異常。
QUIET_STATUSES = {"starting", "suspect", "waiting_for_job", "unidentified"}


def _should_send(status: str, record: Optional[Dict[str, Any]], now: dt.datetime) -> bool:
    """這個異常狀態要不要送；record 是同一段異常期間的紀錄（還沒通知過是 None）。"""
    if record is None or now.timestamp() - epoch(record.get("notified_at")) >= REMIND_SECONDS:
        return True
    if status == record.get("status") or status == "recovering":
        return False
    if status == "cooldown":
        return not record.get("cooldown_notified")
    # blocked：啟動指令本身失敗時會在 blocked 與 cooldown 之間輪流，同一段異常只發第一次。
    return not (status == "blocked" and record.get("blocked_notified"))


def plan(services: Dict[str, dict], previous: Dict[str, dict],
         now: dt.datetime) -> Tuple[str, Dict[str, dict]]:
    """回傳 (要送出的訊息, 送出成功後的新紀錄)；沒有要送的訊息是空字串。不連網、不讀檔。

    紀錄只留「通知過異常、還沒恢復」的服務：{服務: {"status": 最近一次的異常狀態, "notified_at": ...}}，
    這段期間通知過 cooldown 的另有 "cooldown_notified": true。沒有訊息時紀錄也可能改變（狀態變了但不必送）。
    """
    lines = []
    records = dict(previous)
    for name, state in services.items():
        label = SERVICE_LABELS.get(name, name)
        status = str(state.get("status") or "")
        record = previous.get(name)
        if status in QUIET_STATUSES:
            continue
        if status in _OK_STATUSES:
            if record is not None:
                lines.append(f"- {label}：已恢復正常")
                del records[name]
            continue
        send = _should_send(status, record, now)
        updated = {**(record or {}), "status": status}
        if status in ("cooldown", "blocked"):
            updated[f"{status}_notified"] = True
        records[name] = updated
        if not send:
            continue
        reason = " ".join(str(state.get("reason") or "").split())[:160]
        lines.append(f"- {label}：{status}（{reason}；動作 {state.get('action') or 'none'}）")
        updated["notified_at"] = now.isoformat(timespec="seconds")
    if not lines:
        return "", records
    return "\n".join([f"看門狗｜{now:%H:%M}", *lines]), records


def health_service(root: Path, services: Dict[str, dict], now: dt.datetime, settings: Any = None) -> Optional[dict]:
    """系統異常檢查還有沒有在跑；排程器不正常、剛啟動，或這個檢查沒有啟用時回 None（不判斷）。"""
    if (services.get("scheduler") or {}).get("status") != "healthy":
        return None
    checked = epoch(read_json(root / HEALTH_STATE_REL).get("checked_at"))
    if not checked:
        return None
    if now.timestamp() - checked <= HEALTH_STALE_SECONDS:
        return {"status": "healthy"}
    config = read_json(root / "data/scheduler_status.json").get("config") or {}
    if now.timestamp() - epoch(config.get("started_at")) <= HEALTH_STALE_SECONDS:
        return None
    if settings is None:  # 只有看起來停掉時才讀設定
        from bot.config import Settings
        settings = Settings(_env_file=str(root / ".env"))  # type: ignore[call-arg]
    interval = getattr(settings, "scheduler_health_notify_interval_min", 15)
    if not getattr(settings, "scheduler_health_notify_enabled", True) or interval <= 0:
        return None
    if now.timestamp() - checked <= 3 * interval * 60:
        return {"status": "healthy"}
    return {"status": "stopped", "reason": f"最後完成 {dt.datetime.fromtimestamp(checked, now.tzinfo):%m-%d %H:%M}，"
                                           "期間的異常不會有通知", "action": "none"}


def run(root: Path, services: Dict[str, dict], *, settings: Any = None, telegram: Any = None,
        discord: Any = None, now: Optional[dt.datetime] = None,
        clock: Callable[[], float] = time.monotonic) -> str:
    """依這一輪的服務狀態視需要送出通知；回傳這一輪的訊息（沒有要送的回空字串）。"""
    root = Path(root)
    now = now or now_tw()
    started = clock()
    health = health_service(root, services, now, settings)
    if health:
        services = {**services, "health": health}
    with FileLock(root / LOCK_REL):
        saved = read_json(root / STATE_REL)
        stored = saved.get("services") if isinstance(saved, dict) else None
        previous = {k: v for k, v in stored.items() if isinstance(v, dict)} if isinstance(stored, dict) else {}
        text, records = plan(services, previous, now)
        send_first = saved.get("send_first") if isinstance(saved, dict) else None  # 上次沒輪到的頻道

        def save(value: Dict[str, dict], first: Optional[str]) -> None:
            atomic_json(root / STATE_REL, {"services": value, **({"send_first": first} if first else {})})

        if not text:
            if records != previous:
                save(records, send_first)
            return text
        logger = get_logger("watchdog-notify", log_dir=root / "log")
        if settings is None:
            from bot.config import Settings
            settings = Settings(_env_file=str(root / ".env"))  # type: ignore[call-arg]
        if telegram is None:
            from bot.notifier import TelegramNotifier
            telegram = TelegramNotifier(settings.telegram_bot_token, settings.telegram_chat_id, logger=logger)
        if discord is None:
            from bot.discord_notify import category_notifier
            discord = category_notifier(settings, "system", logger, root=root)
        channels = [(name, channel) for name, channel in (("telegram", telegram), ("discord", discord))
                    if getattr(channel, "enabled", False)]
        channels.sort(key=lambda item: item[0] != send_first)
        delivered, skipped, failed = False, None, []
        for index, (name, channel) in enumerate(channels):
            if index and clock() - started >= SEND_BUDGET_SECONDS:
                skipped = name
                logger.warning("看門狗通知已超過 %.0f 秒，這一輪不再送 %s", SEND_BUDGET_SECONDS, name)
                break
            sent = _deliver(text, [channel], logger)
            if not sent:
                failed.append(channel)
            if sent and not delivered:
                delivered = True
                save(records, None)  # 先寫再送下一個：行程中途被結束時，下一輪不會重送已送到的
        if skipped:
            save(records if delivered else previous, skipped)
        if delivered:
            _queue(failed, text)  # 不會再試的頻道：排程器的系統異常檢查會補送
        else:
            logger.warning("沒有任何頻道送出看門狗通知，下一輪再送")
        return text
