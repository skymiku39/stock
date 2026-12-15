"""Tests for calendar URL refresh gate and resolve_llm_bundle behavior."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from bot.conference_calendar import (
    calendar_needs_url_refresh,
    ensure_calendar_fresh,
    presentation_url_fill_rate,
)


def _write_month(root: Path, year: int, month: int, entries: list[dict]) -> None:
    p = root / "data" / "calendar" / f"conferences_{year:04d}-{month:02d}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps({"entries": entries}, ensure_ascii=False),
        encoding="utf-8",
    )


def test_calendar_needs_url_refresh_when_old_cache_has_no_urls(tmp_path: Path):
    import datetime as dt
    today = dt.date.today()
    _write_month(tmp_path, today.year, today.month, [
        {
            "date": today.isoformat(),
            "time": "10:00",
            "ticker": "2330",
            "company": "台積電",
            "note": "",
            "presentation_url": "",
        },
    ])
    assert calendar_needs_url_refresh(tmp_path) is True
    filled, total, rate = presentation_url_fill_rate(tmp_path)
    assert filled == 0 and total == 1


def test_ensure_calendar_fresh_forces_refresh_on_low_url_rate(tmp_path: Path):
    import datetime as dt
    today = dt.date.today()
    _write_month(tmp_path, today.year, today.month, [
        {
            "date": today.isoformat(),
            "time": "10:00",
            "ticker": "2330",
            "company": "台積電",
            "note": "",
            "presentation_url": "",
        },
    ])
    state = tmp_path / "data" / "calendar" / "calendar_state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(
        json.dumps({"last_full_refresh_at": "2099-01-01T00:00:00"}),
        encoding="utf-8",
    )
    with patch("bot.conference_calendar.update_calendar") as mock_update:
        mock_update.return_value = {"2099-01": 1}
        refreshed = ensure_calendar_fresh(tmp_path)
    assert refreshed is True
    mock_update.assert_called_once()


def test_resolve_llm_bundle_skips_auto_analyze_when_pipeline_exists(tmp_path: Path):
    from bot.auto_llm import resolve_llm_bundle

    pipeline = {"ticker": "2330", "summary": "from pipeline", "source": "pipeline"}
    cache_dir = tmp_path / "data" / "auto_llm"
    cache_dir.mkdir(parents=True)
    (cache_dir / "2330.json").write_text(
        json.dumps({
            "ticker": "2330",
            "fetched_at": "2099-01-01T00:00:00",
            "source_sections": {"calendar_upcoming": "(無)", "mops_materials": []},
        }),
        encoding="utf-8",
    )
    live_sections = {"calendar_upcoming": "- live", "_source": "live", "mops_materials": []}
    with patch("bot.auto_llm.auto_analyze_ticker") as mock_analyze, patch(
        "bot.auto_llm.build_live_source_sections", return_value=live_sections,
    ):
        bundle = resolve_llm_bundle(
            "2330",
            tmp_path,
            pipeline_analysis=pipeline,
            auto_llm=True,
        )
    mock_analyze.assert_not_called()
    assert bundle["analysis"] == pipeline
    assert bundle["source_sections"]["_source"] == "live"


def test_source_sections_has_content_rejects_empty_shell():
    from bot.auto_llm import _source_sections_has_content

    assert _source_sections_has_content({
        "calendar_upcoming": "(無)",
        "mops_materials": [],
    }) is False
    assert _source_sections_has_content({
        "calendar_upcoming": "- 2026-06-10 2330",
    }) is True


def test_resolve_llm_bundle_uses_live_sections_without_cache(tmp_path: Path):
    from bot.auto_llm import resolve_llm_bundle

    pipeline = {"ticker": "2330", "summary": "from pipeline"}
    live_sections = {
        "calendar_upcoming": "- 2026-06-10 2330",
        "mops_materials": [],
        "_source": "live",
    }
    with patch("bot.auto_llm.auto_analyze_ticker") as mock_analyze, patch(
        "bot.auto_llm.build_live_source_sections", return_value=live_sections,
    ):
        bundle = resolve_llm_bundle(
            "2330",
            tmp_path,
            pipeline_analysis=pipeline,
            auto_llm=True,
        )
    mock_analyze.assert_not_called()
    assert bundle["source_sections"] == live_sections


def test_resolve_llm_bundle_can_disable_live_sources(tmp_path: Path):
    from bot.auto_llm import resolve_llm_bundle

    with patch(
        "bot.auto_llm.build_live_source_sections",
        side_effect=AssertionError("live source must be disabled"),
    ):
        bundle = resolve_llm_bundle(
            "2330",
            tmp_path,
            pipeline_analysis={"ticker": "2330", "summary": "local"},
            allow_live_sources=False,
        )

    assert bundle["source_sections"] is None


def test_patch_material_detail_in_cache(tmp_path: Path):
    from bot.auto_llm import patch_material_detail_in_cache

    cache_dir = tmp_path / "data" / "auto_llm"
    cache_dir.mkdir(parents=True)
    url = "https://mops.twse.com.tw/mops/web/t05st10?seq=1"
    (cache_dir / "2330.json").write_text(
        json.dumps({
            "ticker": "2330",
            "fetched_at": "2099-01-01T00:00:00",
            "source_sections": {
                "mops_materials": [
                    {"date": "2026-06-01", "subject": "test", "detail_url": url},
                ],
            },
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    ok = patch_material_detail_in_cache(
        "2330", tmp_path, detail_url=url, text="full body text",
    )
    assert ok is True
    data = json.loads((cache_dir / "2330.json").read_text(encoding="utf-8"))
    assert data["source_sections"]["mops_materials"][0]["detail"] == "full body text"


# --- 抓取失敗不能存成「這個月沒有法說會」 ---
import datetime as _dt

from bot import conference_calendar as cc

_NOW = _dt.datetime(2026, 12, 11, 9, 0)
# 2026-12-11 實際回應的樣子：沒有法說會的月份只有「查無資料」；有資料的是表格。
_EMPTY = "<html><body><div id='div01'><h4 align='center'><font color='red'>查無資料</font></h4></div></body></html>"
_ROW = ("<table><tr><td>2330</td><td>台積電</td><td>{date}</td><td>14:00</td><td>線上</td>"
        "<td>說明營運概況</td></tr></table>")


class _Resp:
    def __init__(self, text, status=200):
        self.text, self.content, self.status_code, self.encoding = text, text.encode("utf-8"), status, "utf-8"


class _Mops:
    """依請求的民國年月回應；值是 HTML 字串、(HTML, 狀態碼) 或例外。"""

    def __init__(self, pages):
        self.pages, self.asked = pages, []

    def post(self, url, data=None, timeout=None):
        key = f"{data['year']}/{data['month']}"
        self.asked.append(key)
        page = self.pages[key]
        if isinstance(page, Exception):
            raise page
        return _Resp(*page) if isinstance(page, tuple) else _Resp(page)


@pytest.fixture
def calendar_clock(monkeypatch):
    monkeypatch.setattr(cc, "now_tw", lambda: _NOW)

    def use(pages):
        session = _Mops(pages)
        monkeypatch.setattr("bot.mops_scraper._new_session", lambda: session)
        return session
    return use


def _month_path(root, ym):
    return root / "data" / "calendar" / f"conferences_{ym}.json"


_ALL_OK = {"115/11": _ROW.format(date="115/11/20"), "115/12": _ROW.format(date="115/12/15"),
           "116/01": _EMPTY, "116/02": _EMPTY}


def test_offline_without_cache_writes_no_month_file_and_no_refresh_time(tmp_path: Path, calendar_clock):
    calendar_clock({key: ConnectionError("offline") for key in _ALL_OK})
    summary = cc.update_calendar(tmp_path)
    assert summary == {}
    assert not list((tmp_path / "data" / "calendar").glob("conferences_*.json"))
    state = json.loads((tmp_path / "data/calendar/calendar_state.json").read_text(encoding="utf-8"))
    assert "last_full_refresh_at" not in state
    assert state["last_failed_months"] == ["2026-11", "2026-12", "2027-01", "2027-02"]
    assert cc.last_refresh_at(tmp_path) == ""
    # 讀取端：月檔不存在＝資料未取得，不是沒有法說會
    missing = cc.missing_calendar_months(_NOW.date(), _NOW.date() + _dt.timedelta(days=30), tmp_path)
    assert missing == ["2026-12", "2027-01"]
    assert "資料未取得" in cc.missing_months_note(missing) and cc.missing_months_note([]) == ""


def test_confirmed_empty_month_is_saved_as_empty(tmp_path: Path, calendar_clock):
    calendar_clock(_ALL_OK)
    summary = cc.update_calendar(tmp_path)
    assert summary == {"2026-11": 1, "2026-12": 1, "2027-01": 0, "2027-02": 0}
    saved = json.loads(_month_path(tmp_path, "2027-01").read_text(encoding="utf-8"))
    assert saved["entries"] == []                                   # MOPS 明確回查無資料：存空月檔
    state = json.loads((tmp_path / "data/calendar/calendar_state.json").read_text(encoding="utf-8"))
    assert state["last_full_refresh_at"] and state["last_failed_months"] == []
    assert cc.missing_calendar_months(_dt.date(2026, 11, 1), _dt.date(2027, 2, 28), tmp_path) == []


@pytest.mark.parametrize("bad", [
    ConnectionError("offline"),
    (_ROW.format(date="115/12/15"), 503),                           # 非 200
    "<html><body>Unreachable Server</body></html>",                 # 200 但不是行事曆（解析不出來）
    "FOR SECURITY REASONS, THIS PAGE CAN NOT BE ACCESSED",          # 被擋
])
def test_failed_month_keeps_old_cache_and_does_not_advance_refresh_time(tmp_path: Path, calendar_clock, bad):
    calendar_clock(_ALL_OK)
    cc.update_calendar(tmp_path)
    before = _month_path(tmp_path, "2026-12").read_text(encoding="utf-8")
    state_path = tmp_path / "data/calendar/calendar_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["last_full_refresh_at"] = "2026-12-01T00:00:00"
    state_path.write_text(json.dumps(state), encoding="utf-8")

    calendar_clock(dict(_ALL_OK, **{"115/12": bad}))
    summary = cc.update_calendar(tmp_path)
    assert "2026-12" not in summary and summary["2026-11"] == 1
    assert _month_path(tmp_path, "2026-12").read_text(encoding="utf-8") == before
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["last_full_refresh_at"] == "2026-12-01T00:00:00"
    assert state["last_failed_months"] == ["2026-12"]
    assert [e.ticker for e in cc.load_calendar(tmp_path) if e.date.month == 12] == ["2330"]


def test_failed_refresh_is_retried_after_a_pause_not_on_every_call(tmp_path: Path, calendar_clock, monkeypatch):
    session = calendar_clock({key: ConnectionError("offline") for key in _ALL_OK})
    assert cc.ensure_calendar_fresh(tmp_path) is True and len(session.asked) == 4
    assert cc.ensure_calendar_fresh(tmp_path) is False and len(session.asked) == 4       # 剛失敗：先不重試
    later = _NOW + _dt.timedelta(minutes=cc.FAILED_RETRY_MINUTES + 1)
    monkeypatch.setattr(cc, "now_tw", lambda: later)
    assert cc.ensure_calendar_fresh(tmp_path) is True and len(session.asked) == 8


def test_default_fetch_still_returns_empty_list_on_failure(tmp_path: Path):
    from bot.mops_scraper import ConferenceFetchError, fetch_conference_schedule
    session = _Mops({"115/12": ConnectionError("offline")})
    assert fetch_conference_schedule(115, 12, session=session, root=tmp_path) == []
    with pytest.raises(ConferenceFetchError):
        fetch_conference_schedule(115, 12, session=session, root=tmp_path, strict=True)


def test_multi_day_conference_uses_its_start_date(tmp_path: Path):
    # 2027-01 唯一一場（2886 兆豐金）寫成日期區間，原本整列被丟掉、整個月變成 0 筆。
    from bot.mops_scraper import fetch_conference_schedule
    html = ("<table><tr><td>2886</td><td>兆豐金</td><td>116/01/04 至 116/01/05</td><td>09:00</td>"
            "<td>線上</td><td>揭露本公司2026年第3季營運概況</td></tr></table>")
    entries = fetch_conference_schedule(116, 1, session=_Mops({"116/01": html}), root=tmp_path, strict=True)
    assert [(e.ticker, e.date, e.time) for e in entries] == [("2886", _dt.date(2027, 1, 4), "09:00")]
