"""看門狗的服務異常通知（#137）：排程器自己停掉時 health_notify 不會執行，由看門狗補上。

服務從正常變成異常、或異常的狀態改變時通知一次（啟動寬限、等第二次觀察這類過渡狀態不算）；持續異常每 24 小時再提醒；通知過的服務回到正常時
送一則恢復。通知紀錄寫在 data/watchdog_notify.json；沒有任何頻道送出時保留舊紀錄，下一輪再送。
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from bot.health_notify import _deliver
from bot.runtime_state import FileLock, atomic_json, read_json
from bot.scheduler_watchdog import _OK_STATUSES, epoch
from bot.utils import get_logger, now_tw

STATE_REL = "data/watchdog_notify.json"
LOCK_REL = "data/.watchdog_notify.lock"
REMIND_SECONDS = 24 * 3600
SERVICE_LABELS = {"scheduler": "排程器", "model": "模型服務"}
# 過渡狀態：還看不出好壞，不發異常、也不當成恢復，紀錄維持原樣。
# starting 是啟動寬限期、suspect 是等第二次觀察、waiting_for_job 是研究還在期限內。
# 不排除的話一次重啟會連發 suspect、recovering、starting、恢復四則，開機後也會多一則。
# unidentified 是讀不到程序的命令列（手動在一般權限終端機執行時常見），不是確定的異常。
QUIET_STATUSES = {"starting", "suspect", "waiting_for_job", "unidentified"}


def plan(services: Dict[str, dict], previous: Dict[str, dict],
         now: dt.datetime) -> Tuple[str, Dict[str, dict]]:
    """回傳 (要送出的訊息, 送出成功後的新紀錄)；沒有要送的訊息是空字串。不連網、不讀檔。

    紀錄只留「通知過異常、還沒恢復」的服務：{服務: {"status": ..., "notified_at": ...}}。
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
        if (record is not None and record.get("status") == status
                and now.timestamp() - epoch(record.get("notified_at")) < REMIND_SECONDS):
            continue
        reason = " ".join(str(state.get("reason") or "").split())[:160]
        lines.append(f"- {label}：{status}（{reason}；動作 {state.get('action') or 'none'}）")
        records[name] = {"status": status, "notified_at": now.isoformat(timespec="seconds")}
    if not lines:
        return "", records
    return "\n".join([f"看門狗｜{now:%H:%M}", *lines]), records


def run(root: Path, services: Dict[str, dict], *, settings: Any = None, telegram: Any = None,
        discord: Any = None, now: Optional[dt.datetime] = None) -> str:
    """依這一輪的服務狀態視需要送出通知；回傳這一輪的訊息（沒有要送的回空字串）。"""
    root = Path(root)
    now = now or now_tw()
    with FileLock(root / LOCK_REL):
        saved = read_json(root / STATE_REL)
        stored = saved.get("services") if isinstance(saved, dict) else None
        previous = {k: v for k, v in stored.items() if isinstance(v, dict)} if isinstance(stored, dict) else {}
        text, records = plan(services, previous, now)
        if not text:
            return text
        logger = get_logger("watchdog-notify", log_dir=root / "log")
        if settings is None:
            from bot.config import Settings
            settings = Settings(_env_file=str(root / ".env"))  # type: ignore[call-arg]
        if telegram is None:
            from bot.notifier import TelegramNotifier
            telegram = TelegramNotifier(settings.telegram_bot_token, settings.telegram_chat_id, logger=logger)
        if discord is None:
            from bot.discord_notify import DiscordNotifier
            discord = DiscordNotifier(settings.discord_bot_token, settings.discord_user_id,
                                      channel_ids=settings.discord_channel_ids, logger=logger)
        if _deliver(text, [telegram, discord], logger):
            atomic_json(root / STATE_REL, {"services": records})
        else:
            logger.warning("沒有任何頻道送出看門狗通知，下一輪再送")
        return text
