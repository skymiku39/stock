"""休市日：週末之外的休市日列在 ``config/market_holidays.json``，由使用者維護。

為什麼需要：排程只看星期幾，國定假日照樣啟動串流；盤中沒有任何事件會被當成斷線而反覆重新登入券商。
檔案格式::

    {"closed": ["2027-01-01", "2027-02-05"]}

檔案不存在、讀不到或某一項不是日期時，那一部分當成沒有列（只剩週末判斷）——日曆壞掉不能讓交易日的串流停擺。
颱風這類臨時休市不會在檔案裡；串流自己另有「盤中完全沒有事件就拉長重連間隔」的保護（見 ``bot.quote_stream``）。
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Set

from bot.runtime_state import read_json

HOLIDAYS_REL = "config/market_holidays.json"


def closed_dates(root: Path) -> Set[dt.date]:
    """檔案裡列的休市日（不含週末）。"""
    data = read_json(Path(root) / HOLIDAYS_REL, {})
    values = data.get("closed") if isinstance(data, dict) else None
    days: Set[dt.date] = set()
    for value in values if isinstance(values, list) else []:
        try:
            days.add(dt.date.fromisoformat(str(value).strip()))
        except ValueError:
            continue
    return days


def is_market_closed(root: Path, day: dt.date) -> bool:
    """這一天台股是否休市：週末，或列在 ``config/market_holidays.json``。"""
    return day.weekday() >= 5 or day in closed_dates(root)
