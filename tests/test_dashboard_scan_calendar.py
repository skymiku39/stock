"""價格帶熱度改條件不重掃、台股行事曆開頁不連網。全部用假物件，不連線。"""
from __future__ import annotations

import datetime as dt
import json

import pytest
from streamlit.testing.v1 import AppTest

from bot.market_movers import MoverRow
from bot.price_band_heat import MarketScanResult
from bot.utils import now_tw
from tests.test_dashboard_workspace import SCRIPT, assert_clean, workspace  # noqa: F401

CALENDAR_PAGE = "台股行事曆"


def _texts(elements):
    return [str(e.value) for e in elements]


# ---------------------------------------------------------------- 價格帶熱度


@pytest.fixture
def scans(monkeypatch, tmp_path):
    """假的全市場掃描：記下每次掃描的參數；每掃一次 asof 就換一個時間。"""
    from bot.dashboard import cache_helpers, pages

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(pages, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(cache_helpers, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(pages, "load_env", lambda: {"SYMBOLS": "2323"})
    calls = []

    def fake_scan(*, root=None, exclude_etf=True, **_kwargs):
        calls.append({"root": root, "exclude_etf": exclude_etf})
        return MarketScanResult(
            asof=f"2026-12-11T10:0{len(calls)}:00+08:00", source_date="2026-12-11", exclude_etf=exclude_etf,
            scanned=4, batch_count=1, duration_sec=91.5,
            rows=[
                MoverRow(ticker="2538", name="基隆", price=10.15, volume=200, pct_chg=0.5, quote_date="2026-12-11"),
                MoverRow(ticker="2323", name="士林電", price=11.2, volume=5000, pct_chg=3.0, quote_date="2026-12-11"),
                MoverRow(ticker="9105", name="致富-DR", price=9.74, volume=40000, pct_chg=5.0,
                         quote_date="2026-12-11"),
                MoverRow(ticker="1101", name="台泥", price=15.0, volume=900, pct_chg=-1.0, quote_date="2026-12-11"),
            ],
        )

    monkeypatch.setattr("bot.price_band_heat.scan_market_quotes", fake_scan)
    cache_helpers.cached_price_band_scan.clear()
    yield calls
    cache_helpers.cached_price_band_scan.clear()


def _price_band_app():
    from bot.dashboard import pages

    pages._render_price_band_heat()


def _band_tickers(at):
    return list(at.dataframe[-1].value["代號"])


def test_price_band_filters_reuse_one_scan_and_only_the_button_rescans(scans, tmp_path):
    at = AppTest.from_function(_price_band_app).run(timeout=30)
    assert_clean(at)
    assert len(scans) == 1 and scans[0] == {"root": tmp_path, "exclude_etf": True}
    assert _band_tickers(at) == ["2323", "2538"]
    assert any("上次掃描時間：2026-12-11 10:01:00" in t for t in _texts(at.caption))

    # 改價格區間、排除 DR、顯示檔數：都只是重新篩選同一份結果
    at.number_input(key="pbh_high").set_value(16.0).run(timeout=30)
    assert_clean(at)
    assert _band_tickers(at) == ["2323", "1101", "2538"]
    at.toggle(key="pbh_exclude_dr").set_value(False).run(timeout=30)
    assert_clean(at)
    assert _band_tickers(at) == ["9105", "2323", "1101", "2538"]
    at.number_input(key="pbh_low").set_value(10.0).run(timeout=30)
    assert_clean(at)
    assert _band_tickers(at) == ["2323", "1101", "2538"]
    at.number_input(key="pbh_top_n").set_value(20).run(timeout=30)
    assert_clean(at)
    assert len(scans) == 1
    assert any("上次掃描時間：2026-12-11 10:01:00" in t for t in _texts(at.caption))
    # 監控清單（SYMBOLS）也是本地套用
    assert list(at.dataframe[0].value["代號"]) == ["2323"]

    at.button(key="pbh_refresh").click().run(timeout=30)
    assert_clean(at)
    assert len(scans) == 2
    assert any("上次掃描時間：2026-12-11 10:02:00" in t for t in _texts(at.caption))
    assert _band_tickers(at) == ["2323", "1101", "2538"]             # 條件保留


# ---------------------------------------------------------------- 台股行事曆


@pytest.fixture
def network(monkeypatch):
    """行事曆頁會用到的連網入口全部換成計數的假物件。"""
    counts = {"conference": 0, "global": 0, "dividend": 0, "ensure": 0}

    def count(key, result=None):
        def run(*_args, **_kwargs):
            counts[key] += 1
            return result
        return run

    class _Resp:
        content = b""
        encoding = "utf-8"

        def raise_for_status(self):
            return None

        def json(self):
            return []

    class _Session:
        def get(self, *_args, **_kwargs):
            counts["dividend"] += 1
            return _Resp()

    monkeypatch.setattr("bot.conference_calendar.update_calendar", count("conference", {}))
    monkeypatch.setattr("bot.conference_calendar.ensure_calendar_fresh", count("ensure", False))
    monkeypatch.setattr("bot.global_event_calendar.update_global_events", count("global", {"count": 0}))
    monkeypatch.setattr("bot.global_event_calendar.ensure_global_events_fresh", count("ensure", False))
    monkeypatch.setattr("bot.market_calendar.requests.Session", _Session)
    return counts


def _open_calendar():
    at = AppTest.from_file(str(SCRIPT))
    at.session_state["page"] = CALENDAR_PAGE
    at.run(timeout=30)
    assert_clean(at)
    assert at.title[0].value == "台股行事曆"
    return at


def test_opening_the_calendar_page_reads_local_cache_only(workspace, network, tmp_path):  # noqa: F811
    today = now_tw().date()
    folder = tmp_path / "data" / "calendar"
    folder.mkdir(parents=True)
    roc = f"{today.year - 1911}{today.month:02d}{today.day:02d}"
    (folder / "ex_dividends_twse.json").write_text(json.dumps({
        "fetched_at": "2026-12-01T08:05:00+08:00",                    # 早就超過 6 小時的有效期
        "entries": [{"Date": roc, "Code": "2330", "Name": "台積電", "Exdividend": "息", "CashDividend": "16"}],
    }, ensure_ascii=False), encoding="utf-8")
    (folder / f"conferences_{today:%Y-%m}.json").write_text(json.dumps({
        "year": today.year, "month": today.month,
        "entries": [{"date": today.isoformat(), "time": "14:00", "ticker": "3661", "company": "測試公司"}],
    }, ensure_ascii=False), encoding="utf-8")
    (folder / "calendar_state.json").write_text(json.dumps({
        "last_full_refresh_at": "2026-12-02T07:30:00+08:00",
    }), encoding="utf-8")

    at = _open_calendar()
    assert network == {"conference": 0, "global": 0, "dividend": 0, "ensure": 0}
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["法說會"] == "1" and metrics["除權息"] == "1"          # 舊快取照樣顯示
    status = at.dataframe[0].value
    updated = dict(zip(status["來源"], status["上次更新"]))
    assert updated["法說會（MOPS）"] == "2026-12-02 07:30:00"
    assert updated["除權息（TWSE 上市）"] == "2026-12-01 08:05:00"
    assert updated["除權息（TPEx 上櫃）"] == "尚未取得" and updated["全球科技事件"] == "尚未取得"
    assert any("資料未取得" in t and "除權息（TPEx 上櫃）" in t for t in _texts(at.warning))

    at.run(timeout=30)                                               # 重新整理也不連網
    assert_clean(at)
    assert network == {"conference": 0, "global": 0, "dividend": 0, "ensure": 0}


def test_calendar_page_marks_missing_conference_months_as_not_fetched(workspace, network, tmp_path):  # noqa: F811
    at = _open_calendar()
    assert network == {"conference": 0, "global": 0, "dividend": 0, "ensure": 0}
    month = f"{now_tw().date():%Y-%m}"
    assert any(f"法說會行事曆 {month} 的資料未取得" in t and "連網更新資料" in t for t in _texts(at.warning))


def test_calendar_update_button_connects_once_per_click(workspace, network, tmp_path):  # noqa: F811
    at = _open_calendar()
    at.button(key="market_cal_refresh").click().run(timeout=30)
    assert_clean(at)
    assert network == {"conference": 1, "global": 1, "dividend": 2, "ensure": 0}     # 上市、上櫃各一次

    at.run(timeout=30)
    assert_clean(at)
    assert network == {"conference": 1, "global": 1, "dividend": 2, "ensure": 0}

    at.button(key="market_cal_refresh").click().run(timeout=30)
    assert_clean(at)
    assert network == {"conference": 2, "global": 2, "dividend": 4, "ensure": 0}
