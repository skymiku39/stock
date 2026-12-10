"""盤中追蹤表的報價品質標示，以及法說行事曆同一天兩場的按鈕 key。"""
from __future__ import annotations

import json

import pytest
from streamlit.testing.v1 import AppTest

from bot.dashboard.pages import _quote_quality_label
from bot.utils import now_tw
from tests.test_dashboard_workspace import SCRIPT, assert_clean, workspace  # noqa: F401


@pytest.mark.parametrize(
    "row, expected",
    [
        ({"quote_quality": "live", "quote_age_seconds": 3, "quote_is_trial": False,
          "quote_price_basis": "last_trade"}, ""),
        ({"quote_quality": "indicative", "quote_age_seconds": 2, "quote_is_trial": True}, "試撮"),
        ({"quote_quality": "indicative", "quote_is_trial": False}, "試撮"),
        ({"quote_quality": "delayed", "quote_age_seconds": 754}, "過期 12 分"),
        ({"quote_quality": "delayed", "quote_age_seconds": None}, "過期"),
        ({"quote_quality": "close", "quote_age_seconds": 80000}, "收盤價"),
        ({"quote_quality": "none"}, "無報價"),
        ({"quote_quality": "live", "quote_price_basis": "bid_ask_mid"}, "中間價"),
        ({"quote_quality": "indicative", "quote_is_trial": True,
          "quote_price_basis": "bid_ask_mid"}, "試撮・中間價"),
        # 舊快取的列沒有這三個欄位：不標示、不丟例外
        ({"quote_price": 100.0, "quote_price_basis": "last_trade"}, ""),
        ({}, ""),
    ],
)
def test_quote_quality_label(row, expected):
    assert _quote_quality_label(row) == expected


def _tracking_table_app():
    import datetime as dt
    from unittest import mock

    from bot.dashboard import pages

    day = dt.date(2026, 12, 10)
    base = {"quote_date": day.isoformat(), "quote_time": "08:45:00", "quote_source": "twse_mis",
            "quote_price_basis": "last_trade", "quote_price": 100.0}
    rows = [
        {**base, "ticker": "1101", "quote_quality": "indicative", "quote_age_seconds": 2, "quote_is_trial": True},
        {**base, "ticker": "1102", "quote_quality": "delayed", "quote_age_seconds": 600, "quote_is_trial": False},
        {**base, "ticker": "1103", "quote_quality": "live", "quote_age_seconds": 1, "quote_is_trial": False},
        {**base, "ticker": "1104"},  # 舊格式：沒有品質欄位
    ]
    with mock.patch("bot.dashboard.cache_helpers.cached_intraday_tracking",
                    return_value={"rows": rows, "asof": "2026-12-10T08:45:10"}):
        pages._render_intraday_live_tracking_table(
            {"asof": day.isoformat()}, day, report_date=day.isoformat(), tickers_key="1101,1102,1103,1104",
            max_tickers=12, refresh_technicals=False, refresh_chips=False)


def test_tracking_table_shows_quote_status_next_to_price_basis():
    at = AppTest.from_function(_tracking_table_app).run(timeout=30)
    assert_clean(at)
    frame = at.dataframe[0].value
    columns = list(frame.columns)
    assert columns.index("報價狀態") == columns.index("價格基準") + 1
    assert list(frame["報價狀態"]) == ["試撮", "過期 10 分", "", ""]
    assert any("2 檔是試撮價或過期報價" in c.value for c in at.caption)


def test_two_conferences_of_one_company_on_the_same_day_do_not_break_the_page(workspace, tmp_path):  # noqa: F811
    """同一家公司同一天上午、下午各一場（正式資料 2026-12 有四組），下載按鈕的 key 不能重複。"""
    today = now_tw().date()
    entries = [
        {"date": today.isoformat(), "time": time, "ticker": "3661", "company": "測試公司", "note": "台北",
         "presentation_url": "mops-calendar://366120261210M001.pdf"}
        for time in ("09:30", "14:00")
    ]
    path = tmp_path / "data" / "calendar" / f"conferences_{today:%Y-%m}.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"year": today.year, "month": today.month, "entries": entries},
                               ensure_ascii=False), encoding="utf-8")
    at = AppTest.from_file(str(SCRIPT))
    at.session_state["page"] = "LLM 法說分析"
    at.run(timeout=30)
    assert_clean(at)
    keys = [b.key for b in at.button if str(b.key or "").startswith("cal_dl_")]
    assert len(keys) == 2 and len(set(keys)) == 2
