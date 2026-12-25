"""「最新」＝目前拿得到的最新一期：休市日、週末問，不能把唯一的正確答案當成過期。

2026-12-25（五）是休市日；12-24（四）是最近一個交易日。全部只用本機資料，不連網、不呼叫模型。
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest

from bot.ask import AskEngine
from bot.evidence import is_latest_available, make_evidence
from bot.query_plan import plan_query
from bot.trading_calendar import latest_daily_session, next_session, previous_session
from bot.utils import TW_TZ

HOLIDAY = dt.datetime(2026, 12, 25, 8, 30, tzinfo=TW_TZ)


@pytest.fixture
def engine(tmp_path: Path, monkeypatch):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "market_holidays.json").write_text('{"closed": ["2026-12-25"]}', encoding="utf-8")
    eng = AskEngine(root=tmp_path, client=None, use_llm_planner=False, enable_live_sources=False)
    eng.clock = [HOLIDAY]
    for module in ("bot.ask", "bot.evidence", "bot.ask_adapters"):
        monkeypatch.setattr(f"{module}.now_tw", lambda: eng.clock[0])
    con = eng.db.conn
    for day, close in (("2026-12-23", 37271.13), ("2026-12-24", 38200.0)):
        con.execute("INSERT INTO taiex_daily (trade_date, open, high, low, close, retrieved_at) VALUES (?,?,?,?,?,?)",
                    (day, close, close, close, close, f"{day}T18:00:00+08:00"))
        con.execute("INSERT INTO price_history (symbol, date, open, high, low, close, volume, quality_status, retrieved_at)"
                    " VALUES ('0050',?,?,?,?,?,1000,'ok',?)", (day, 80, 81, 79, 80.5, f"{day}T16:00:00+08:00"))
    con.commit()
    try:
        yield eng
    finally:
        eng.close()


def _missing(pack):
    return [r for r in pack.missing_resources if r != "ticker_snapshot"]      # 這幾題沒放日 K，問的也不是價格


def _collect(engine, question):
    return engine._collect_evidence(plan_query(question))


def _no_index(engine, monkeypatch):
    monkeypatch.setattr(engine.db, "search_evidence", lambda *a, **k: pytest.fail("本機資料夠了，不該再搜尋證據索引"))


def test_sessions_skip_weekends_and_holidays(engine) -> None:
    root = engine.root
    assert previous_session(root, dt.date(2026, 12, 28)) == dt.date(2026, 12, 24)
    assert next_session(root, dt.date(2026, 12, 24)) == dt.date(2026, 12, 28)
    assert latest_daily_session(root, HOLIDAY.replace(hour=20)) == dt.date(2026, 12, 24)
    assert latest_daily_session(root, HOLIDAY.replace(day=24, hour=17)) == dt.date(2026, 12, 23)
    assert latest_daily_session(root, HOLIDAY.replace(day=24, hour=18)) == dt.date(2026, 12, 24)


@pytest.mark.parametrize("now", [HOLIDAY, HOLIDAY.replace(day=27, hour=22), HOLIDAY.replace(day=28, hour=8)])
def test_latest_close_is_answerable_after_the_session(engine, monkeypatch, now) -> None:
    engine.clock[0] = now
    _no_index(engine, monkeypatch)
    pack = _collect(engine, "0050 最新收盤價")
    assert pack.missing_resources == []
    assert any(item["as_of"] == "2026-12-24" and "收 80.5" in item["excerpt"] for item in pack.usable_items)


def test_a_missed_session_is_still_stale(engine) -> None:
    engine.clock[0] = HOLIDAY.replace(day=29, hour=20)      # 12-28、12-29 的日 K 都沒收到
    assert _collect(engine, "0050 最新收盤價").missing_resources == ["ticker_snapshot"]


def test_today_during_the_session_does_not_accept_yesterday(engine) -> None:
    engine.clock[0] = HOLIDAY.replace(day=28, hour=10)
    assert _collect(engine, "0050 今天收盤價").missing_resources == ["ticker_snapshot"]


def test_market_question_uses_local_index(engine, monkeypatch) -> None:
    _no_index(engine, monkeypatch)
    plan = plan_query("今天大盤怎麼樣？")
    assert not plan.planner_required and not plan.ticker
    pack = engine._collect_evidence(plan)
    assert pack.missing_resources == []
    text = pack.usable_items[0]["excerpt"]
    assert "2026-12-24" in text and "+928.87 點，+2.49%" in text


def _announcement(engine, ticker="2330", at="2026-12-20T17:00:00+08:00", subject="董事會決議股利"):
    engine.db.conn.execute(
        "INSERT INTO material_news (ticker, announced_at, subject_key, announced_date, company, subject) "
        "VALUES (?,?,?,?,?,?)", (ticker, at, subject, at[:10], "台積電", subject))
    engine.db.conn.commit()


def _collected(engine, at="2026-12-25T07:50:00+08:00"):
    from bot.material_news import _status_path
    path = _status_path(engine.root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"sources": {"material_news_realtime": {"last_ok_at": at}}}), encoding="utf-8")


def test_official_announcements_come_from_the_local_table(engine) -> None:
    _announcement(engine)
    _collected(engine)
    pack = _collect(engine, "2330 最近有哪些重大訊息？")
    assert _missing(pack) == []
    assert any("董事會決議股利" in item["excerpt"] for item in pack.usable_items)


def test_no_announcement_is_an_answer_but_never_collected_is_not(engine) -> None:
    assert "mops" in _collect(engine, "2330 最近有哪些重大訊息？").missing_resources      # 從來沒收過
    _announcement(engine, ticker="2317")
    _collected(engine)
    pack = _collect(engine, "2330 最近有哪些重大訊息？")
    assert _missing(pack) == []
    assert any("沒有 2330 的公告" in item["excerpt"] for item in pack.usable_items)


def test_media_news_is_still_required_when_asked_for(engine) -> None:
    _announcement(engine)
    _collected(engine)
    assert _missing(_collect(engine, "2330 最近的新聞和重大訊息")) == ["news"]


def test_market_wide_announcements(engine) -> None:
    _announcement(engine, at="2026-12-25T07:00:00+08:00")
    _collected(engine)
    pack = _collect(engine, "今天有哪些重大訊息？")
    assert pack.missing_resources == [] and "2330 台積電" in pack.usable_items[0]["excerpt"]


@pytest.mark.parametrize("kind, period, today, fresh", [
    ("monthly_revenue", "2026-11", dt.date(2026, 12, 25), True),
    ("monthly_revenue", "2026-10", dt.date(2026, 12, 25), False),
    ("monthly_revenue", "2026-10", dt.date(2026, 12, 9), True),
    ("monthly_revenue", "2026-11", dt.date(2027, 1, 5), True),
    ("quarterly_report", "2026Q3", dt.date(2026, 12, 25), True),
    ("quarterly_report", "2026Q2", dt.date(2026, 12, 25), False),
    ("quarterly_report", "2026Q3", dt.date(2027, 3, 1), True),
    ("quarterly_report", "2026Q4", dt.date(2027, 4, 2), True),
])
def test_latest_published_period(kind, period, today, fresh) -> None:
    item = make_evidence(kind, source="x", as_of=period, title=f"2330 {period}", excerpt="1")
    assert is_latest_available(item, last_session=None, today=today) is fresh


def test_basis_is_readable_by_the_model_and_added_once() -> None:
    from bot.ask_adapters import _with_basis
    meta = {"derived_values": {"spot_price": 38040.02, "basis": 265.98, "basis_pct": 0.699, "state": "正價差"}}
    text = _with_basis("TX 202701 最後成交價=38306", meta)
    assert "正價差" in text and "+265.98 點（+0.699%）" in text
    assert _with_basis(text, meta) == text
    assert _with_basis("TX", {"derived_values": {"spot_price": 0, "state": "unknown"}}) == "TX"
