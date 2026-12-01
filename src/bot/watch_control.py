"""盯盤與盯盤通知的暫停開關（data/control/watch_control.json）。

系統匣（前台）寫、排程器與微笑盯盤（背景）讀，所以只用標準函式庫與 bot.runtime_state。
讀取失敗一律當成「沒有暫停」：控制檔壞掉不能讓盯盤或通知停掉。
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Optional

from bot.runtime_state import atomic_json, read_json

DEFAULTS = {"watch_paused": False, "notify_paused_until": ""}


def control_path(root) -> Path:
    return Path(root) / "data" / "control" / "watch_control.json"


def load(root) -> dict:
    data = dict(DEFAULTS)
    try:
        saved = read_json(control_path(root))
    except Exception:  # noqa: BLE001 - 讀不到就用預設，不能讓背景工作因此出錯
        return data
    if isinstance(saved, dict):
        for key, default in DEFAULTS.items():
            if isinstance(saved.get(key), type(default)):
                data[key] = saved[key]
    return data


def save(root, data: dict) -> None:
    known = {key: data.get(key, default) for key, default in DEFAULTS.items()}
    atomic_json(control_path(root), known)  # 先寫暫存檔再換名，背景不會讀到寫一半的檔案


def watch_paused(root) -> bool:
    return bool(load(root)["watch_paused"])


def notify_paused_until(root, now: dt.datetime) -> Optional[dt.datetime]:
    """通知暫停還沒到期就回傳到期時間；沒設或已到期回傳 None。"""
    text = load(root)["notify_paused_until"]
    if not text:
        return None
    try:
        until = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if until.tzinfo is None and now.tzinfo is not None:
        until = until.replace(tzinfo=now.tzinfo)  # 沒有時區的字串視為和 now 同一個時區
    elif until.tzinfo is not None and now.tzinfo is None:
        now = now.replace(tzinfo=until.tzinfo)
    return until if until > now else None


def set_watch_paused(root, flag: bool) -> None:
    data = load(root)
    data["watch_paused"] = bool(flag)
    save(root, data)


def set_notify_pause(root, until: Optional[dt.datetime]) -> None:
    """until=None＝恢復通知。"""
    data = load(root)
    data["notify_paused_until"] = "" if until is None else until.isoformat(timespec="seconds")
    save(root, data)
