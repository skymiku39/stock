"""加權指數日資料與可現股當沖名單（#140）。不連網。

tests/fixtures/market_reference/ 是 2026-12-23 從交易所抓下來的真實回應；名單只留幾檔、拿掉附註，並把總數改成留下的筆數。
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot import market_reference as mr
from bot.utils import TW_TZ

FIXTURES = Path(__file__).parent / "fixtures" / "market_reference"
TODAY = dt.date(2026, 12, 23)
NOW = dt.datetime(2026, 12, 23, 18, 5, tzinfo=TW_TZ)
NO_DATA = {"stat": "很抱歉，沒有符合條件的資料!", "total": 0}


def _load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _small_lists(monkeypatch):
    monkeypatch.setattr(mr, "MIN_ROWS", {"twse": 3, "tpex": 3})


def _twse(day: dt.date) -> dict:
    payload = _load("twse_list_2026-12-23.json")
    payload["date"] = day.strftime("%Y%m%d")
    return payload


def _tpex(day: dt.date) -> dict:
    payload = _load("tpex_list_2026-12-23.json")
    payload["date"] = day.strftime("%Y%m%d")
    return payload


class FakeExchange:
    """照網址回樣本；overrides 的鍵是 taiex:YYYYMM、twse:YYYYMMDD、tpex:YYYYMMDD，值是回應或例外。"""

    def __init__(self, **overrides):
        self.overrides = {k.replace("_", ":"): v for k, v in overrides.items()}
        self.calls = []

    def __call__(self, url):
        digits = url.split("date=")[1].split("&")[0].replace("/", "")
        day = dt.date(int(digits[:4]), int(digits[4:6]), int(digits[6:]))
        kind = "taiex" if "TAIEX" in url else "twse" if "twse.com.tw" in url else "tpex"
        key = f"taiex:{digits[:6]}" if kind == "taiex" else f"{kind}:{digits}"
        self.calls.append(key)
        if key in self.overrides:
            value = self.overrides[key]
            if isinstance(value, Exception):
                raise value
            return copy.deepcopy(value)
        if kind == "taiex":
            return _load("taiex_2026-12.json") if digits[:6] == "202612" else NO_DATA
        return _twse(day) if kind == "twse" else _tpex(day)


def _collect(root, exchange=None, **kwargs):
    kwargs.setdefault("now", NOW)
    return mr.collect(root, fetcher=exchange or FakeExchange(), sleep=lambda seconds: None, **kwargs)


def _backfill(root, exchange=None, start="2026-12-21", end="2026-12-23", **kwargs):
    return _collect(root, exchange, mode="backfill", start=dt.date.fromisoformat(start),
                    end=dt.date.fromisoformat(end), **kwargs)


def _query(root, sql, args=()):
    con = sqlite3.connect(root / "data" / "stock.db")
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def _counts(root):
    return [_query(root, f"SELECT COUNT(*) FROM {t}")[0][0]
            for t in ("taiex_daily", "day_trade_list", "source_documents", "ingestion_runs")]


# ---- 解析 --------------------------------------------------------------------

def test_parse_taiex_month():
    rows = mr.parse_taiex(_load("taiex_2026-12.json"), dt.date(2026, 12, 1))
    assert len(rows) == 17
    assert rows[0] == {"trade_date": "2026-12-01", "open": 41118.57, "high": 42291.20, "low": 41118.57,
                       "close": 41540.04}
    assert (rows[-1]["trade_date"], rows[-1]["close"]) == ("2026-12-23", 37271.13)


def test_parse_taiex_rejects_wrong_month_status_and_columns():
    payload = _load("taiex_2026-12.json")
    with pytest.raises(ValueError, match="不在 2026-11"):
        mr.parse_taiex(payload, dt.date(2026, 11, 1))
    for name in ("taiex_future.json", "taiex_too_early.json"):     # 「查詢日期大於今日」「小於88年1月5日」
        with pytest.raises(ValueError, match="回應狀態"):
            mr.parse_taiex(_load(name), dt.date(2026, 12, 1))
    with pytest.raises(ValueError, match="欄位與預期不符"):
        mr.parse_taiex(dict(payload, fields=["日期", "a", "b", "c", "d"]), dt.date(2026, 12, 1))
    assert mr.parse_taiex(NO_DATA, dt.date(2026, 12, 1)) == []


@pytest.mark.parametrize("name, day", [("twse_list_2026-12-23.json", TODAY),               # 統計還沒出、欄名夾換行
                                       ("twse_list_2026-12-01.json", dt.date(2026, 12, 1))])  # 有統計、名單多三欄
def test_parse_twse_list_both_layouts(name, day):
    rows = {r["symbol"]: r for r in mr.parse_twse_list(_load(name), day, TODAY)}
    assert set(rows) == {"0050", "2330", "2474", "9958"}
    assert (rows["2330"]["eligible"], rows["2330"]["sell_first_suspended"]) == (1, 0)


def test_parse_lists_read_the_suspension_marks():
    twse = {r["symbol"]: r for r in mr.parse_twse_list(_load("twse_list_2026-12-23.json"), TODAY, TODAY)}
    assert (twse["2474"]["eligible"], twse["2474"]["sell_first_suspended"], twse["2474"]["note"]) == (1, 1, "Y")
    tpex = {r["symbol"]: r for r in mr.parse_tpex_list(_load("tpex_list_2026-12-23.json"), TODAY, TODAY)}
    assert (tpex["6488"]["eligible"], tpex["6488"]["sell_first_suspended"], tpex["6488"]["note"]) == (1, 1, "＊")
    assert (tpex["8932"]["eligible"], tpex["8932"]["note"]) == (0, "當日臨時變更交易")


def test_twse_answering_with_an_older_list_is_never_stored_as_the_requested_day():
    payload = _load("twse_list_2026-12-23.json")
    tomorrow = dt.date(2026, 12, 24)
    assert mr.parse_twse_list(payload, tomorrow, tomorrow) is None          # 今天的還沒公布
    with pytest.raises(ValueError, match="不是 2026-12-22"):
        mr.parse_twse_list(payload, dt.date(2026, 12, 22), TODAY)


def test_holiday_lists_are_no_data_and_short_lists_are_errors(monkeypatch):
    sunday = dt.date(2026, 12, 20)
    assert mr.parse_twse_list(_load("twse_list_holiday.json"), sunday, TODAY) is None
    assert mr.parse_tpex_list(_load("tpex_list_holiday.json"), sunday, TODAY) is None
    with pytest.raises(ValueError, match="回應狀態"):
        mr.parse_tpex_list({"stat": "參數輸入錯誤"}, TODAY, TODAY)
    monkeypatch.setattr(mr, "MIN_ROWS", {"twse": 500, "tpex": 300})
    with pytest.raises(ValueError, match="視為不完整"):
        mr.parse_twse_list(_load("twse_list_2026-12-23.json"), TODAY, TODAY)


# ---- 收集 --------------------------------------------------------------------

def test_backfill_stores_rows_with_provenance_and_repeats_add_nothing(tmp_path):
    first = _backfill(tmp_path)
    assert first["status"] == "ok" and first["requests"] == 7
    assert first["taiex"]["new"] == 17 and first["daytrade"]["new"] == 3 * 9
    before = _counts(tmp_path)
    assert before == [17, 27, 7, 7]
    source, url, stamp, record = _query(
        tmp_path, "SELECT source, source_url, retrieved_at, source_record_id FROM taiex_daily LIMIT 1")[0]
    assert source == mr.SOURCE_TAIEX and "MI_5MINS_HIST" in url and stamp.startswith("2026-12-23T18:05")
    assert _query(tmp_path, "SELECT 1 FROM source_documents WHERE document_id=?", (record,))

    exchange = FakeExchange()
    again = _backfill(tmp_path, exchange)
    assert exchange.calls == ["taiex:202612"]            # 名單收齊了就不再連線；指數重抓但沒有新資料
    assert (again["taiex"]["new"], again["taiex"]["updated"], again["daytrade"]["new"]) == (0, 0, 0)
    assert _counts(tmp_path) == before


def test_daily_catches_up_missing_days_then_stops_requesting(tmp_path):
    exchange = FakeExchange()
    result = _collect(tmp_path, exchange)
    assert result["status"] == "ok"
    assert exchange.calls[:2] == ["taiex:202611", "taiex:202612"]      # 上個月沒收完整就一起收
    assert {c.split(":")[1] for c in exchange.calls[2:]} == {
        "20261216", "20261217", "20261218", "20261221", "20261222", "20261223"}
    exchange = FakeExchange()
    _collect(tmp_path, exchange)
    assert [c for c in exchange.calls if c != "taiex:202611"] == []


def test_finished_months_are_remembered(tmp_path):
    _backfill(tmp_path, now=dt.datetime(2027, 1, 4, 18, 5, tzinfo=TW_TZ))
    assert mr.load_status(tmp_path)["taiex_months_done"] == ["2026-12"]
    exchange = FakeExchange()
    _collect(tmp_path, exchange, datasets=("taiex",), now=dt.datetime(2027, 1, 5, 18, 5, tzinfo=TW_TZ))
    assert exchange.calls == ["taiex:202701"]


def test_past_holidays_known_from_the_index_are_not_requested(tmp_path):
    payload = _load("taiex_2026-12.json")
    payload["data"] = [r for r in payload["data"] if r[0] != "115/12/22"]
    payload["total"] -= 1
    exchange = FakeExchange(taiex_202612=payload)
    assert _backfill(tmp_path, exchange)["status"] == "ok"
    assert not [c for c in exchange.calls if c.endswith("20261222")]


def test_holiday_today_is_ok_without_rows(tmp_path):
    payload = _load("taiex_2026-12.json")
    payload["data"].pop()
    payload["total"] -= 1
    empty = _load("tpex_list_holiday.json")
    result = _backfill(tmp_path, start="2026-12-23", exchange=FakeExchange(
        taiex_202612=payload, twse_20261223=_twse(dt.date(2026, 12, 22)), tpex_20261223=dict(empty, date="20261223")))
    assert result["status"] == "ok" and result["no_data"] == ["2026-12-23:twse", "2026-12-23:tpex"]
    assert _query(tmp_path, "SELECT COUNT(*) FROM day_trade_list")[0][0] == 0


def test_empty_list_on_a_trading_day_and_missing_index_are_reported(tmp_path):
    empty = dict(_load("tpex_list_holiday.json"), date="20261222")
    result = _backfill(tmp_path / "a", FakeExchange(tpex_20261222=empty))
    assert result["status"] == "partial" and [e["what"] for e in result["errors"]] == ["2026-12-22:tpex"]

    payload = _load("taiex_2026-12.json")
    payload["data"].pop()
    payload["total"] -= 1
    result = _collect(tmp_path / "b", FakeExchange(taiex_202612=payload))
    assert result["status"] == "partial" and [e["what"] for e in result["errors"]] == ["taiex:2026-12-23"]


def test_one_failed_request_does_not_block_the_rest(tmp_path):
    result = _backfill(tmp_path, FakeExchange(taiex_202612=ConnectionError("boom"),
                                              twse_20261222=ValueError("HTTP 503")))
    assert result["status"] == "partial"
    assert [e["what"] for e in result["errors"]] == ["taiex:2026-12", "2026-12-22:twse"]
    assert len(result["daytrade"]["days"]) == 5
    assert _backfill(tmp_path)["status"] == "ok"             # 下一輪只補缺的
    assert _counts(tmp_path)[:2] == [17, 27]


def test_before_the_close_skips_todays_index_and_refreshes_the_list_later(tmp_path):
    morning = dt.datetime(2026, 12, 23, 8, 0, tzinfo=TW_TZ)
    _backfill(tmp_path, start="2026-12-23", now=morning)
    assert _query(tmp_path, "SELECT MAX(trade_date) FROM taiex_daily")[0][0] == "2026-12-22"
    assert mr.day_trade_status(TODAY, "9958", root=tmp_path).exact
    later = _twse(TODAY)
    later["tables"][1]["data"].pop()                          # 盤前在名單上、之後被移出
    later["tables"][1]["total"] -= 1
    result = _backfill(tmp_path, FakeExchange(twse_20261223=later), start="2026-12-23")
    assert result["taiex"]["new"] == 1 and result["daytrade"]["new"] == 0
    assert mr.day_trade_status(TODAY, "9958", root=tmp_path).reason == "not_listed"


# ---- 查詢 --------------------------------------------------------------------

def test_taiex_prev_close_uses_only_earlier_days(tmp_path):
    _backfill(tmp_path)
    check = mr.taiex_prev_close(TODAY, root=tmp_path)
    assert (check.trade_date, check.close, check.prev_trade_date) == ("2026-12-22", 38667.49, "2026-12-21")
    assert check.change_pct == pytest.approx((38667.49 / 39520.69 - 1) * 100, abs=1e-4) and check.gap_weekdays == 0
    monday = mr.taiex_prev_close("2026-12-21", root=tmp_path)
    assert (monday.trade_date, monday.gap_weekdays) == ("2026-12-18", 0)
    assert mr.taiex_prev_close(dt.datetime(2026, 12, 24, 9, 5), root=tmp_path).change_pct < -3


def test_taiex_prev_close_marks_gaps_and_missing_data(tmp_path):
    assert mr.taiex_prev_close(TODAY, root=tmp_path) is None               # 沒有資料庫
    _backfill(tmp_path)
    assert mr.taiex_prev_close("2026-12-01", root=tmp_path) is None
    assert mr.taiex_prev_close("2026-12-02", root=tmp_path).change_pct is None
    assert mr.taiex_prev_close("2026-12-28", root=tmp_path).gap_weekdays == 2
    assert mr.taiex_prev_close("2027-02-01", root=tmp_path) is None        # 太舊，不當成前一交易日


def test_day_trade_status_distinguishes_no_from_unknown(tmp_path):
    assert mr.day_trade_status(TODAY, "2330", root=tmp_path).reason == "no_data"
    _backfill(tmp_path)
    got = mr.day_trade_statuses(TODAY, ["2330", "2474", "6488", "8932", "9999"], root=tmp_path)
    assert (got["2330"].eligible, got["2330"].sell_first_suspended, got["2330"].market) == (True, False, "twse")
    assert (got["2474"].eligible, got["2474"].sell_first_suspended) == (True, True)
    assert (got["6488"].market, got["6488"].sell_first_suspended) == ("tpex", True)
    assert (got["8932"].eligible, got["8932"].reason) == (False, "altered_trading")
    assert (got["9999"].eligible, got["9999"].reason) == (False, "not_listed")
    assert all(s.exact and s.list_date == "2026-12-23" for s in got.values())


def test_day_trade_status_falls_back_to_the_latest_list_and_says_so(tmp_path):
    _backfill(tmp_path)
    tomorrow = mr.day_trade_status("2026-12-24", "2330", root=tmp_path)
    assert (tomorrow.eligible, tomorrow.exact, tomorrow.list_date) == (True, False, "2026-12-23")
    assert mr.day_trade_status("2026-12-24", "2330", root=tmp_path, max_age_days=0).eligible is None
    assert mr.day_trade_status("2027-01-20", "2330", root=tmp_path).eligible is None
    assert mr.day_trade_status("2026-12-18", "2330", root=tmp_path).eligible is None      # 不拿之後的名單


def test_missing_one_market_is_unknown_not_ineligible(tmp_path):
    _backfill(tmp_path, FakeExchange(tpex_20261223=ConnectionError("x")), start="2026-12-23")
    assert mr.day_trade_status(TODAY, "2330", root=tmp_path).eligible is True
    assert mr.day_trade_status(TODAY, "6488", root=tmp_path).eligible is None


# ---- CLI、排程、新鮮度 ---------------------------------------------------------

def test_cli_accepts_months_and_enforces_the_pause(tmp_path, monkeypatch, capsys):
    seen = {}
    monkeypatch.setattr(mr, "collect", lambda root, **kw: seen.update(kw) or {"status": "partial"})
    assert mr.main(["--root", str(tmp_path), "--mode", "backfill", "--only", "taiex", "--pause", "0",
                    "--start", "2026-11", "--end", "2026-12"]) == 1
    assert (seen["start"], seen["end"]) == (dt.date(2026, 11, 1), dt.date(2026, 12, 31))
    assert seen["pause"] == 3.0 and seen["datasets"] == ("taiex",)
    capsys.readouterr()
    assert mr.main(["--root", str(tmp_path), "--query", "2330", "--date", "2026-12-23"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["day_trade"]["reason"] == "no_data" and out["taiex_prev_close"] is None


def test_scheduler_job_runs_once_after_the_close(tmp_path):
    from bot.config import Settings
    from bot.scheduler import Scheduler

    def job(**kw):
        jobs = Scheduler(Settings(symbols=["2330"], _env_file=None, **kw), project_root=tmp_path, dry_run=True).jobs
        return next((j for j in jobs if j.name == "market_reference"), None)

    found = job()
    assert found.module == "bot.market_reference" and found.run_once_per_day
    assert (found.window_start, found.window_end) == (dt.time(18, 0), dt.time(23, 0))
    assert found.extra_args == ["--root", str(tmp_path), "--mode", "daily"]
    assert job(scheduler_market_reference_enabled=False) is None


def test_freshness_reports_each_dataset(tmp_path):
    from bot.data_freshness import _market_reference

    assert _market_reference(tmp_path, NOW, SimpleNamespace(scheduler_market_reference_enabled=False)) == []
    _backfill(tmp_path)
    assert [c["status"] for c in _market_reference(tmp_path, NOW)] == ["ok"] * 3
    assert [c["status"] for c in _market_reference(tmp_path, NOW + dt.timedelta(days=7))] == ["fail"] * 3
