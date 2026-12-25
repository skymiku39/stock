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


# 日資料（日 K、籌碼、期貨日報、加權指數）大約 15:00～18:00 收進來；更早問「最新」，最新的就是前一個交易日。
DAILY_DATA_READY = dt.time(18, 0)


def previous_session(root: Path, day: dt.date) -> dt.date:
    """``day`` 之前最近的一個交易日。"""
    closed = closed_dates(root)
    cur = day - dt.timedelta(days=1)
    while cur.weekday() >= 5 or cur in closed:
        cur -= dt.timedelta(days=1)
    return cur


def next_session(root: Path, day: dt.date) -> dt.date:
    """``day`` 之後最近的一個交易日。"""
    closed = closed_dates(root)
    cur = day + dt.timedelta(days=1)
    while cur.weekday() >= 5 or cur in closed:
        cur += dt.timedelta(days=1)
    return cur


def latest_daily_session(root: Path, now: dt.datetime) -> dt.date:
    """現在應該已經有日資料的最近一個交易日（週末、休市日、收盤資料還沒進來時往前找）。"""
    today = now.date()
    if now.time() >= DAILY_DATA_READY and not is_market_closed(root, today):
        return today
    return previous_session(root, today)


def is_market_closed(root: Path, day: dt.date) -> bool:
    """這一天台股是否休市：週末，或列在 ``config/market_holidays.json``。"""
    return day.weekday() >= 5 or day in closed_dates(root)
