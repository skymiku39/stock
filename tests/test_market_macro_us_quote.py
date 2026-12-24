"""美股漲跌幅的基準必須是前一個交易日（2026-12-24 的隔夜重點曾把費半漲 1.75% 送成跌 2.91%）。"""
from __future__ import annotations

import datetime as dt
import json

import pandas as pd
import pytest

from bot import market_macro as mm

LOG = mm.get_logger("test-us-quote")
SOX = {"2026-12-21": 10125.62, "2026-12-22": 9662.64, "2026-12-23": 9831.26}


class _YF:
    """``closes``：每次呼叫 history 依序回傳的日線（最後一份重複使用）。"""

    def __init__(self, *closes):
        self.closes, self.calls = list(closes), 0

    def Ticker(self, _symbol):
        return self

    def history(self, **_kwargs):
        rows = self.closes[min(self.calls, len(self.closes) - 1)]
        self.calls += 1
        return pd.DataFrame({"Close": list(rows.values())}, index=pd.to_datetime(list(rows)))


def _without(day):
    return {k: v for k, v in SOX.items() if k != day}


def _save(root, fetched_at, price=9662.64, source_date="2026-12-22"):
    path = mm._cache_path(dt.date.fromisoformat(fetched_at[:10]), root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"fetched_at": fetched_at, "stocks": {},
                                "indices": {"^SOX": {"price": price, "source_date": source_date}}}), encoding="utf-8")


def test_complete_history_is_used_as_is(tmp_path):
    yf = _YF(SOX)
    assert mm._us_quote(yf, "^SOX", LOG, tmp_path)["pct_change"] == pytest.approx(1.745, abs=0.01)
    assert yf.calls == 1


def test_missing_previous_day_is_refetched_with_a_longer_period(tmp_path):
    yf = _YF(_without("2026-12-22"), SOX)
    assert mm._us_quote(yf, "^SOX", LOG, tmp_path)["pct_change"] == pytest.approx(1.745, abs=0.01)


def test_missing_previous_day_falls_back_to_the_saved_close(tmp_path):
    _save(tmp_path, "2026-12-23T08:50:24+08:00")
    quote = mm._us_quote(_YF(_without("2026-12-22")), "^SOX", LOG, tmp_path)
    assert quote["pct_change"] == pytest.approx(1.745, abs=0.01)
    assert quote["prev_close"] == 9662.64


def test_quote_is_dropped_when_no_trustworthy_previous_close_exists(tmp_path):
    _save(tmp_path, "2026-12-23T00:30:00+08:00")  # 12-22 盤中抓的，不是收盤
    assert mm._us_quote(_YF(_without("2026-12-22")), "^SOX", LOG, tmp_path) is None


@pytest.mark.parametrize("day, expected", [
    ("2026-12-28", "2026-12-24"),  # 聖誕節（五）與週末
    ("2026-11-27", "2026-11-25"),  # 感恩節
    ("2026-04-06", "2026-04-02"),  # 耶穌受難日
    ("2026-07-06", "2026-07-02"),  # 國慶日遇週六，前一個週五休市
    ("2026-09-08", "2026-09-04"),  # 勞動節
    ("2027-01-04", "2026-12-31"),  # 元旦（五）
    ("2026-01-20", "2026-01-16"),  # 馬丁路德金恩日
    ("2026-05-26", "2026-05-22"),  # 陣亡將士紀念日
    ("2022-01-03", "2021-12-31"),  # 元旦遇週六不補休
])
def test_previous_us_session_skips_market_holidays(day, expected):
    assert mm.previous_us_session(dt.date.fromisoformat(day)).isoformat() == expected
