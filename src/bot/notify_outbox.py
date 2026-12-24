"""Discord 通知的待補送匣與發送紀錄（只存在本機 data/，不連網、不記 token）。

- 發送紀錄 ``data/notify_sent/<日期>.jsonl``：每則通知的全文、送到幾個目的地、哪些沒送到，事後可以核對。
- 待補送匣 ``data/notify_outbox/<id>.json``：沒送到的目的地各留一份。`bot.health_notify` 每 15 分鐘補送一次，
  只補沒送到的目的地；超過 GIVE_UP_HOURS 小時仍送不到就搬到 ``failed/``，由每日工作總表列出。

為什麼要存檔：原本的背景補送只在同一個行程內、最多約 8 分鐘，行程結束就遺失；同步送出的通知只要有一個
目的地成功就不再補其餘的。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import uuid
from pathlib import Path
from typing import Any, Iterable, List, Optional, Tuple

from bot.runtime_state import atomic_json, read_json
from bot.utils import get_logger, now_tw

OUTBOX_REL = "data/notify_outbox"
FAILED_DIR = "failed"
SENT_REL = "data/notify_sent"
GIVE_UP_HOURS = 12
MAX_PER_FLUSH = 20   # 一輪最多補送幾則，斷線很久之後才不會一次卡住整個檢查


def record(root: Path, text: str, targets: int, missed: Iterable[Tuple[str, str]]) -> None:
    """記一則通知的全文與結果。寫檔失敗只記日誌，不影響通知本身。"""
    try:
        now = now_tw()
        path = Path(root) / SENT_REL / f"{now.date().isoformat()}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        missed = [list(target) for target in missed]
        line = json.dumps({"at": now.isoformat(timespec="seconds"), "delivered": targets - len(missed),
                           "missed": missed, "text": text}, ensure_ascii=False)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        get_logger("notify-outbox", log_dir=Path(root) / "log").warning("通知紀錄寫入失敗", exc_info=True)


def sent(root: Path, day: dt.date) -> List[dict]:
    """這一天送出的通知，照時間順序；沒有紀錄回空清單，壞掉的行略過。"""
    try:
        raw = (Path(root) / SENT_REL / f"{day.isoformat()}.jsonl").read_text(encoding="utf-8")
    except OSError:
        return []
    rows = []
    for line in raw.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("text"):
            rows.append(row)
    return rows


def body_lines(text: str) -> List[str]:
    """通知的內容行（去掉空行與補送那一則開頭的說明）；第一行就是標題。"""
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    return lines[1:] if len(lines) > 1 and lines[0].startswith("（補送") else lines


def put(root: Path, targets: Iterable[Tuple[str, str]], text: str, due: dt.datetime, *,
        not_before: Optional[dt.datetime] = None, item_id: str = "") -> str:
    """把沒送到的目的地放進待補送匣，回傳 id；同一個 id 會覆寫，targets 是空的就移除。"""
    item_id = item_id or uuid.uuid4().hex
    path = Path(root) / OUTBOX_REL / f"{item_id}.json"
    try:
        targets = [list(target) for target in targets]
        if targets:
            atomic_json(path, {"due": due.isoformat(), "not_before": (not_before or due).isoformat(),
                               "targets": targets, "text": text})
        else:
            path.unlink(missing_ok=True)
    except OSError:
        get_logger("notify-outbox", log_dir=Path(root) / "log").warning("待補送匣寫入失敗", exc_info=True)
    return item_id


def _items(folder: Path) -> List[Tuple[Path, dict]]:
    found = []
    for path in folder.glob("*.json"):
        item = read_json(path)
        try:
            due = dt.datetime.fromisoformat(item["due"])
            dt.datetime.fromisoformat(item["not_before"])
            if item["text"] and item["targets"]:
                found.append((due, path, item))
        except (KeyError, TypeError, ValueError):
            continue
    return [(path, item) for _, path, item in sorted(found, key=lambda row: (row[0], row[1].name))]


def pending(root: Path) -> List[dict]:
    return [item for _, item in _items(Path(root) / OUTBOX_REL)]


def given_up(root: Path, day: dt.date) -> List[dict]:
    """原訂在這一天、最後放棄補送的通知。"""
    return [item for _, item in _items(Path(root) / OUTBOX_REL / FAILED_DIR)
            if item["due"][:10] == day.isoformat()]


def flush(root: Path, notifier: Any, now: Optional[dt.datetime] = None) -> int:
    """補送匣內的通知，回傳這一輪全部送達的則數。notifier 要有 ``resend(text, targets) -> 仍沒送到的``。"""
    now = now or now_tw()
    folder = Path(root) / OUTBOX_REL
    logger = get_logger("notify-outbox", log_dir=Path(root) / "log")
    done = tried = 0
    for path, item in _items(folder):
        if now < dt.datetime.fromisoformat(item["not_before"]):
            continue
        if tried >= MAX_PER_FLUSH:
            break
        tried += 1
        due = dt.datetime.fromisoformat(item["due"])
        when = f"{due:%H:%M}" if due.date() == now.date() else f"{due:%m-%d %H:%M}"
        targets = [tuple(target) for target in item["targets"]]
        missed = notifier.resend(f"（補送，原訂 {when}）\n{item['text']}", targets)
        title = (item["text"].strip().splitlines() or [""])[0][:60]
        if not missed:
            path.unlink(missing_ok=True)
            done += 1
            logger.info("已補送：%s", title)
            continue
        item["targets"] = [list(target) for target in missed]
        if now - due >= dt.timedelta(hours=GIVE_UP_HOURS):
            (folder / FAILED_DIR).mkdir(parents=True, exist_ok=True)
            atomic_json(path, item)
            os.replace(path, folder / FAILED_DIR / path.name)
            logger.warning("補送 %d 小時仍有 %d 個目的地沒送到，放棄：%s", GIVE_UP_HOURS, len(missed), title)
        else:
            atomic_json(path, item)
    return done
