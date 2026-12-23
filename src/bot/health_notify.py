"""系統異常主動通知（#135）：排程器定期檢查，把異常與恢復送到 Telegram 與 Discord。

異常來源是 data/scheduler_status.json 裡失敗或逾時的工作，以及資料新鮮度檢查的落後項目。
同一個異常要連續兩次看到才通知（避免重試中的短暫失敗洗版），超過 24 小時仍未解決再提醒一次，
通知過的異常消失時送一則恢復（工作要等到成功或部分完成才算，重試中不算）。狀態寫在 data/health_notify/state.json；沒有任何頻道送出時
不記為已通知，下一輪再送。

用法::

    python -m bot.health_notify --root C:\\skymiku\\stock [--dry-run]

結束碼一律 0：通知本身出問題只記日誌，不讓排程器把它當失敗重試。
"""
from __future__ import annotations

import argparse
import datetime as dt
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from bot.data_freshness import FAIL, RETIRED_JOB_DAYS, WARN, _hours_since, check_data_freshness
from bot.runtime_state import atomic_json, read_json
from bot.utils import get_logger, now_tw

JOB_NAME = "health_notify"
STATE_REL = "data/health_notify/state.json"
JOB_BAD_STATES = {"failed", "timed_out"}
# 通知過的工作異常要等工作到這些狀態才算恢復（與排程器把連續失敗次數歸零的條件相同）。
# running（重試中）、busy、interrupted、blocked 都還不知道結果，沿用原本的紀錄。
JOB_RECOVERED_STATES = {"succeeded", "partial", "waiting"}
CHECK_ERROR_KEY = "check:檢查失敗"  # 某一項新鮮度檢查自己拋例外時的項目
WARN_CHECKS = {"磁碟空間", "模型服務"}  # 這兩項只到警告也要通知
SKIP_CHECKS = {"排程工作"}             # 已由逐工作的檢查處理
REMIND_HOURS = 24
MAX_MESSAGE_CHARS = 1800
_TRUNCATED = "…（其餘見儀表板）"
_FOOTER = "明細：python -m bot.data_freshness 或儀表板。"


def _one_line(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def collect_problems(root: Path, settings: Any, now: dt.datetime,
                     previous: Optional[Dict[str, dict]] = None) -> Dict[str, str]:
    """目前的異常：{穩定的 key: 一行文字}。

    previous 是上一輪記下的異常：還不能確定已經解決的項目沿用原本的文字留在清單裡，
    避免工作重試到一半、或檢查本身出錯的那一輪被誤報成「已恢復」。
    """
    problems: Dict[str, str] = {}
    status = read_json(Path(root) / "data/scheduler_status.json")
    jobs = status.get("jobs") if isinstance(status, dict) else None
    for name, job in sorted((jobs or {}).items()):
        if name == JOB_NAME or not isinstance(job, dict) or job.get("state") not in JOB_BAD_STATES:
            continue
        # 狀態檔會留著已從設定停用的工作；太久沒有動靜的視為已停用。
        idle = _hours_since(job.get("finished_at") or job.get("started_at") or "", now)
        if idle is not None and idle > RETIRED_JOB_DAYS * 24:
            continue
        error = _one_line(job.get("error"), 160)
        problems[f"job:{name}"] = f"工作 {name}：{job['state']}" + (f"（{error}）" if error else "")
    for check in check_data_freshness(root, settings=settings)["checks"]:
        name, level = check["name"], check["status"]
        if name in SKIP_CHECKS or not (level == FAIL or (level == WARN and name in WARN_CHECKS)):
            continue
        key, text = f"check:{name}", f"{name}：{_one_line(check['detail'], 200)}"
        # 「檢查失敗」可能不只一項，同一個 key 併成一行
        problems[key] = f"{problems[key]}；{text}" if key in problems else text
    for key, record in (previous or {}).items():
        if key in problems or not record.get("notified_at"):
            continue  # 還沒通知過的不用留：消失就當成沒發生過
        if key.startswith("job:"):
            job = (jobs or {}).get(key[len("job:"):])
            if not isinstance(job, dict) or job.get("state") in JOB_RECOVERED_STATES:
                continue  # 成功了，或工作已經從狀態檔消失
            idle = _hours_since(job.get("finished_at") or job.get("started_at") or "", now)
            if idle is not None and idle > RETIRED_JOB_DAYS * 24:
                continue
        elif not (key.startswith("check:") and CHECK_ERROR_KEY in problems):
            continue  # 檢查都正常跑完：沒列出來就是真的恢復了
        problems[key] = str(record.get("text") or key)
    return problems


def plan(previous_problems: Dict[str, dict], current: Dict[str, str],
         now: dt.datetime) -> Tuple[List[str], List[str], List[str], Dict[str, dict]]:
    """回傳 (新異常, 要再提醒的, 已恢復的, 送出成功後的新狀態)；前三項是 key。不連網、不讀檔。"""
    stamp = now.isoformat(timespec="seconds")
    to_announce: List[str] = []
    to_remind: List[str] = []
    new_state: Dict[str, dict] = {}
    for key, text in current.items():
        previous = previous_problems.get(key)
        if previous is None:  # 第一次看到：只記下來
            new_state[key] = {"first_seen": stamp, "text": text, "notified_at": ""}
            continue
        notified = str(previous.get("notified_at") or "")
        if not notified:
            to_announce.append(key)
            notified = stamp
        else:
            age = _hours_since(notified, now)
            if age is None or age >= REMIND_HOURS:
                to_remind.append(key)
                notified = stamp
        new_state[key] = {"first_seen": previous.get("first_seen") or stamp, "text": text,
                          "notified_at": notified}
    recovered = [key for key, previous in previous_problems.items()
                 if key not in current and previous.get("notified_at")]
    return to_announce, to_remind, recovered, new_state


def build_message(to_announce: List[str], to_remind: List[str], recovered: List[str],
                  previous_problems: Dict[str, dict], current: Dict[str, str], now: dt.datetime) -> str:
    """要送出的純文字；沒有要送的回空字串。"""
    if not (to_announce or to_remind or recovered):
        return ""
    title = "系統異常" if to_announce or to_remind else "系統恢復"
    lines = [f"{title}｜{now:%H:%M}"]
    for heading, texts in (("新異常：", [current[k] for k in to_announce]),
                           ("仍未解決（超過 24 小時）：", [current[k] for k in to_remind]),
                           ("已恢復：", [str(previous_problems[k].get("text") or k) for k in recovered])):
        if texts:
            lines.append(heading)
            lines.extend(f"- {text}" for text in texts)
    body = "\n".join(lines)
    if len(body) + len(_FOOTER) + 1 > MAX_MESSAGE_CHARS:
        body = body[:MAX_MESSAGE_CHARS - len(_TRUNCATED) - len(_FOOTER) - 2] + "\n" + _TRUNCATED
    return f"{body}\n{_FOOTER}"


def _deliver(text: str, channels: List[Any], logger: Any) -> bool:
    """送到啟用的頻道；至少一個成功才回 True。"""
    delivered = False
    for channel in channels:
        try:
            if not getattr(channel, "enabled", False):
                continue
            if channel.send_plain(text):
                delivered = True
            else:
                logger.warning("系統異常通知沒送出：%s", type(channel).__name__)
        except Exception:  # noqa: BLE001 - 一個頻道失敗不影響另一個
            logger.exception("系統異常通知送出時出錯：%s", type(channel).__name__)
    return delivered


def run(root: Path, *, settings: Any = None, telegram: Any = None, discord: Any = None,
        now: Optional[dt.datetime] = None, dry_run: bool = False) -> str:
    """檢查一輪並視需要送出；回傳這一輪的訊息（沒有要送的回空字串）。"""
    root = Path(root)
    logger = get_logger("health-notify", log_dir=root / "log")
    now = now or now_tw()
    if settings is None:
        from bot.config import Settings
        settings = Settings(_env_file=str(root / ".env"))
    saved = read_json(root / STATE_REL)
    stored = saved.get("problems") if isinstance(saved, dict) else None
    previous = {k: v for k, v in stored.items() if isinstance(v, dict)} if isinstance(stored, dict) else {}
    current = collect_problems(root, settings, now, previous)
    to_announce, to_remind, recovered, new_state = plan(previous, current, now)
    text = build_message(to_announce, to_remind, recovered, previous, current, now)
    if dry_run:
        return text
    if text:
        if telegram is None:
            from bot.notifier import TelegramNotifier
            telegram = TelegramNotifier(settings.telegram_bot_token, settings.telegram_chat_id)
        if discord is None:
            from bot.discord_notify import DiscordNotifier
            discord = DiscordNotifier(settings.discord_bot_token, settings.discord_user_id,
                                      channel_ids=settings.discord_channel_ids)
        if not _deliver(text, [telegram, discord], logger):
            logger.warning("沒有任何頻道送出系統異常通知，下一輪再送")
            for key in to_announce + to_remind:
                new_state[key]["notified_at"] = previous[key].get("notified_at") or ""
            for key in recovered:
                new_state[key] = previous[key]
    atomic_json(root / STATE_REL, {"problems": new_state})
    return text


def main(argv: Optional[List[str]] = None) -> int:
    root = Path.cwd()
    try:
        from bot.cli_encoding import configure_console
        configure_console()
        parser = argparse.ArgumentParser(description="系統異常主動通知")
        parser.add_argument("--root", type=Path, default=root)
        parser.add_argument("--dry-run", action="store_true", help="只印出會送的訊息，不送、不寫狀態")
        args = parser.parse_args(argv)
        root = args.root.resolve()
        text = run(root, dry_run=args.dry_run)
        if args.dry_run:
            print(text or "沒有要送出的訊息")
    except Exception:  # noqa: BLE001 - 結束碼一律 0
        get_logger("health-notify", log_dir=root / "log").exception("系統異常通知失敗")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
