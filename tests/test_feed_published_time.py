"""RSS 發布時間的校正；字串與正確時間都取自 2026-12-24 與文章網頁的逐篇對照。"""
import datetime as dt

import pytest

from bot.utils import TW_TZ
from bot.web_search import feed_published

NOW = dt.datetime(2026, 12, 24, 14, 30, tzinfo=TW_TZ)


@pytest.mark.parametrize("feed, raw, expected", [
    ("ctee_stock", "2026-12-24T12:26:55", "2026-12-24T12:26:55+08:00"),
    ("yahoo_tw_finance", "Thu, 24 Dec 2026 05:49:00 +0800", "2026-12-24T13:49:00+08:00"),
    ("yahoo_tw_finance", "Thu, 24 Dec 2026 13:49:00 +0800", "2026-12-24T13:49:00+08:00"),   # 來源哪天修好
    ("yahoo_tw_stock", "Thu, 24 Dec 2026 05:49:00 GMT", "Thu, 24 Dec 2026 05:49:00 GMT"),   # 本來就對，不動
    ("taipeitimes", "Fri, 25 Dec 2026 08:00:00 +0800", ""),
    ("ctee_stock", "", ""), ("ctee_stock", "昨天", "昨天"),
])
def test_known_feed_clock_errors_are_corrected(feed, raw, expected):
    assert feed_published(feed, raw, NOW) == expected


def test_company_name_inside_a_common_phrase_is_not_a_match(tmp_path):
    from bot.rss_archive import build_tagger
    from bot.stock_db import StockDB, StockInfo

    db = StockDB.open(root=tmp_path)
    try:
        db.upsert_stock_info(StockInfo("1210", "大成長城", short_name="大成"))
    finally:
        db.close()
    tag = build_tagger(tmp_path, ["1210"])
    assert tag("zh", "兆赫盤中下挫 明年擁兩大成長動能") == [] and tag("zh", "大成獲利創高") == ["1210"]


def test_only_checked_events_have_official_dates(monkeypatch):
    from bot import global_events_fetcher as events

    monkeypatch.setattr(events, "now_tw", lambda: NOW)
    rows = {s.canonical_key: s for s in events._default_global_tech_seeds()}
    ces = rows["ces-2027"]
    assert (ces.date, ces.end_date, ces.source_quality) == ("2027-01-06", "2027-01-09", "official")
    other = rows["wwdc-2027-keynote"]
    assert other.source_quality == "estimated" and not other.verified_at and "估計" in other.note
