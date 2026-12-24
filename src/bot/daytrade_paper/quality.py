"""觸發的股票當天的 tick 有沒有缺漏或晚到（#105）。只標記，不改記帳結果。

券商每筆成交帶當日累計量 ``total_volume``：累計量比「前一筆累計＋這一筆的量」多，中間就有沒收到的成交。
漏掉的若剛好是新低，止穩與停損會算錯，所以從開盤到出場之間只要有缺漏就標記。
晚到用 ``received_at`` 與交易所時間的差；引擎用交易所時間記帳，晚到不影響結果，但真的下單做不到那個價。
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from bot.daytrade_paper import feed

LATE_SECONDS = 3.0


def assess(rows: Iterable[dict]) -> Dict[str, list]:
    """一檔一天的存檔 → 缺漏與晚到的清單，時間都是交易所時間。"""
    gaps: List[dict] = []
    late: List[dict] = []
    total, last = 0.0, None
    for line in rows:
        tick = feed.parse_line(line)
        if tick is None:
            continue
        row = json.loads(line)
        at = tick.at.isoformat()
        try:
            now_total = float(row["payload"]["total_volume"])
        except (KeyError, TypeError, ValueError):
            now_total = None
        if now_total:
            lost = now_total - total - tick.volume
            if lost > 0.5:
                gaps.append({"after": last, "before": at, "lost_volume": lost})
            total = max(total, now_total)
        try:
            received = dt.datetime.fromisoformat(row["received_at"]).replace(tzinfo=None)
            delay = (received - tick.at).total_seconds()
        except (KeyError, TypeError, ValueError):
            delay = 0.0
        if delay > LATE_SECONDS:
            late.append({"at": at, "seconds": round(delay, 1)})
        last = at
    return {"gaps": gaps, "late": late}


def mark(root: Path, date: str, triggers: List[dict]) -> None:
    """在每個觸發與它的交易上加標記（直接改傳入的紀錄）。"""
    for trigger in triggers:
        found = assess(feed.read_lines(root, date, trigger["symbol"]))
        trigger["data_quality"] = {
            "lost_volume": sum(g["lost_volume"] for g in found["gaps"]), "gaps": found["gaps"],
            "late_ticks": len(found["late"]), "max_delay_seconds": max((r["seconds"] for r in found["late"]), default=0.0)}
        for track in trigger["stability"].values():
            for trade in track["trades"]:
                end: Optional[str] = trade["exit_at"]
                # 缺漏從開盤算起（影響當日最低），到出場為止；缺口的起點在出場之前就算
                trade["data_gap"] = any(g["after"] is None or end is None or g["after"] < end for g in found["gaps"])
                trade["data_late"] = any(trigger["triggered_at"] <= r["at"] and (end is None or r["at"] <= end)
                                         for r in found["late"])
