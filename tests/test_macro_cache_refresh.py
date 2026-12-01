"""當日 macro 快取若在美股收盤前抓取，收盤後第一次使用要重抓。"""
import datetime as dt

import pytest

from bot import market_macro
from bot.market_macro import MacroSnapshot, _cached_before_us_close, fetch_macro_snapshot
from bot.utils import TW_TZ


def _at(hour: int, minute: int = 0) -> dt.datetime:
    return dt.datetime(2026, 11, 28, hour, minute, tzinfo=TW_TZ)


def _snap(fetched_at: str) -> MacroSnapshot:
    return MacroSnapshot(fetched_at=fetched_at, asof_date="2026-11-28")


@pytest.mark.parametrize("fetched, now, expected", [
    ("2026-11-28T00:25:00+08:00", _at(9), True),    # 盤中抓的，收盤後使用
    ("2026-11-28T00:25:00+08:00", _at(3), False),   # 美股還沒收盤，重抓也還是盤中價
    ("2026-11-28T08:50:00+08:00", _at(9), False),   # 收盤後抓的
    ("2026-11-28T00:25:00", _at(9), True),          # 沒有時區視為台北時間
    ("", _at(9), False),                            # 讀不懂就不重抓
])
def test_cached_before_us_close(fetched, now, expected):
    assert _cached_before_us_close(_snap(fetched), now) is expected


def test_stale_cache_is_refetched_but_cache_only_keeps_it(monkeypatch, tmp_path):
    stale = _snap("2026-11-28T00:25:00+08:00")
    monkeypatch.setattr(market_macro, "now_tw", lambda: _at(9))
    monkeypatch.setattr(market_macro, "_load_cache", lambda date, root: stale)
    monkeypatch.setattr(market_macro, "_import_yf", lambda: None)  # 重抓的路徑：沒有 yfinance 回空資料

    assert fetch_macro_snapshot(root=tmp_path, cache_only=True) is stale
    refetched = fetch_macro_snapshot(root=tmp_path)
    assert refetched is not stale
    assert "yfinance 未安裝，回傳空資料" in refetched.notes
