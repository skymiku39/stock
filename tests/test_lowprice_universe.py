import datetime as dt
import json

import pytest

from bot import lowprice_universe as lu
from bot import price_crosscheck as check

TWSE_FIELDS = ["證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額", "開盤價", "最高價", "最低價", "收盤價"]
TPEX_FIELDS = ["代號", "名稱", "收盤 ", "漲跌", "開盤 ", "最高 ", "最低", "成交股數  ", "成交金額(元)"]


def _twse(rows):
    """rows: (代號, 名稱, 成交股數, 成交金額, 收盤價)。"""
    return {"tables": [{"fields": TWSE_FIELDS, "data": [
        [c, n, f"{v:,}", "1", f"{a:,}", close, close, close, close] for c, n, v, a, close in rows]}]}


def _tpex(rows):
    return {"tables": [{"fields": TPEX_FIELDS, "data": [
        [c, n, close, "0", close, close, close, f"{v:,}", f"{a:,}"] for c, n, v, a, close in rows]}]}


DEFAULT_TWSE = [("2002", "中鋼", 2_000_000, 34_000_000, "17.00"),
                ("2845", "遠東銀", 900_000, 10_800_000, "12.00"),
                ("2330", "台積電", 50_000_000, 1, "1,000.00"),
                ("0050", "元大台灣50", 9_000_000, 1, "20.00")]
DEFAULT_TPEX = [("6488", "環球晶", 1_500_000, 30_000_000, "20.00"),
                ("8069", "元太", 3_000_000, 1, "100.00")]


@pytest.fixture(autouse=True)
def _small_min_quotes(monkeypatch):
    monkeypatch.setattr(check, "MIN_QUOTES", 2)


def _fetcher(calls, *, empty=(), partial=(), twse=None, tpex=None, fail=()):
    """empty：回應沒有行情的日期；partial：只有 1 檔（不完整）；fail：丟出連線錯誤。"""
    def fetch(url, **kw):
        calls.append(url)
        is_twse = "twse.com.tw" in url
        if is_twse:
            ymd = url.split("date=")[1][:8]
            day = dt.date(int(ymd[:4]), int(ymd[4:6]), int(ymd[6:8]))
        else:
            y, m, d = url.split("date=")[1].split("&")[0].split("/")
            day = dt.date(int(y), int(m), int(d))
        if day in fail:
            raise ConnectionError("boom")
        if day in empty:
            return {"stat": "很抱歉，沒有符合條件的資料!"} if is_twse else {"tables": []}
        rows = (twse(day) if twse else DEFAULT_TWSE) if is_twse else (tpex(day) if tpex else DEFAULT_TPEX)
        if day in partial:
            rows = rows[:1]
        return _twse(rows) if is_twse else _tpex(rows)
    return fetch


def _seed(root, day, twse_rows=DEFAULT_TWSE, tpex_rows=DEFAULT_TPEX):
    cache = root / check.CACHE_REL
    cache.mkdir(parents=True, exist_ok=True)
    (cache / f"twse-{day.isoformat()}.json").write_text(json.dumps(_twse(twse_rows), ensure_ascii=False), encoding="utf-8")
    (cache / f"tpex-{day.isoformat()}.json").write_text(json.dumps(_tpex(tpex_rows), ensure_ascii=False), encoding="utf-8")


FRI = dt.date(2026, 12, 4)
TODAY = dt.date(2026, 12, 7)


def _backfill(root, calls, sessions, **kw):
    fetcher_kw = {k: kw.pop(k) for k in ("empty", "partial", "fail", "twse", "tpex") if k in kw}
    return lu.backfill(root, FRI, sessions, fetcher=_fetcher(calls, **fetcher_kw), today=kw.pop("today", TODAY),
                       sleep=lambda s: None, **kw)


def test_backfill_skips_weekends_and_respects_existing_cache(tmp_path):
    _seed(tmp_path, FRI)
    calls = []
    result = _backfill(tmp_path, calls, 3)
    # 12-04 已在快取；往回補 12-03、12-02，週末不問。
    assert result["status"] == "done" and result["fetched"] == ["2026-12-03", "2026-12-02"]
    assert result["requests"] == 4 and len(calls) == 4
    calls.clear()
    result = _backfill(tmp_path, calls, 4)
    # 再往回：12-01（週二）；12-04→11-30 之間沒有週末，下一步 11-30 週一
    assert result["fetched"] == ["2026-12-01"] and len(calls) == 2
    calls.clear()
    result = _backfill(tmp_path, calls, 5)
    assert result["fetched"] == ["2026-11-30"]
    calls.clear()
    result = _backfill(tmp_path, calls, 6)
    assert result["fetched"] == ["2026-11-27"]          # 跳過 11-28、11-29 週末
    assert not any("20261128" in u or "2026/11/29" in u for u in calls)


def test_non_trading_day_recorded_and_not_asked_again(tmp_path):
    holiday = dt.date(2026, 12, 3)
    calls = []
    result = _backfill(tmp_path, calls, 2, empty={holiday})
    assert result["new_non_trading_days"] == ["2026-12-03"]
    assert result["fetched"] == ["2026-12-04", "2026-12-02"]
    assert lu.load_non_trading_days(tmp_path) == {holiday}
    # TWSE 沒有行情就不再問 TPEx。
    assert sum("20261203" in u or "2026/12/03" in u for u in calls) == 1
    calls.clear()
    result = _backfill(tmp_path, calls, 3, empty={holiday})
    assert result["fetched"] == ["2026-12-01"]
    assert not any("20261203" in u for u in calls)


def test_recent_empty_day_is_not_recorded_as_holiday(tmp_path):
    calls = []
    result = _backfill(tmp_path, calls, 1, empty={FRI}, today=dt.date(2026, 12, 5))
    assert result["incomplete"] == ["2026-12-04"] and result["new_non_trading_days"] == []
    assert not lu._non_trading_path(tmp_path).exists()


def test_incomplete_response_is_not_cached(tmp_path):
    calls = []
    result = _backfill(tmp_path, calls, 1, partial={FRI})
    assert result["incomplete"] == ["2026-12-04"] and result["new_non_trading_days"] == []
    assert not (tmp_path / check.CACHE_REL / "twse-2026-12-04.json").exists()
    assert lu.cached_sessions(tmp_path) == [dt.date(2026, 12, 3)]


def test_max_requests_stops_and_next_run_continues(tmp_path):
    calls = []
    result = _backfill(tmp_path, calls, 4, max_requests=5)
    assert result["status"] == "max_requests" and result["requests"] == 4
    assert result["fetched"] == ["2026-12-04", "2026-12-03"]
    calls.clear()
    result = _backfill(tmp_path, calls, 4, max_requests=5)
    assert result["status"] == "done" and result["fetched"] == ["2026-12-02", "2026-12-01"]
    assert not any("20261204" in u for u in calls)


def test_connection_error_stops_backfill(tmp_path):
    calls = []
    result = _backfill(tmp_path, calls, 3, fail={dt.date(2026, 12, 3)})
    assert result["status"] == "error" and result["fetched"] == ["2026-12-04"]
    assert "ConnectionError" in result["errors"][0]


def test_sleeps_between_requests(tmp_path):
    slept = []
    lu.backfill(tmp_path, FRI, 1, fetcher=_fetcher([]), today=TODAY, sleep=slept.append)
    assert slept == [lu.REQUEST_DELAY]          # 兩次請求之間一次


def _days(n):
    out, day = [], FRI
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day -= dt.timedelta(days=1)
    return sorted(out)


def test_averages_minimum_and_missing_days_count_as_zero(tmp_path):
    days = _days(4)
    for i, day in enumerate(days):
        twse = [("2002", "中鋼", (i + 1) * 1_000_000, (i + 1) * 17_000_000, "17.00"),
                ("2330", "台積電", 1, 1, "1,000.00"), ("0050", "ETF", 1, 1, "20.00")]
        if i != 1:                                   # 第 2 天 2845 沒有行情 → 量 0
            twse.append(("2845", "遠東銀", 2_000_000, 24_000_000, "12.00"))
        _seed(tmp_path, day, twse, DEFAULT_TPEX)
    result = lu.build_universe(tmp_path, FRI, window=4, min_avg_lots=1000)
    rows = {r["symbol"]: r for r in result["rows"]}
    assert set(rows) == {"2002", "2845", "6488"}     # 2330 價格太高、0050 不是普通股
    a = rows["2002"]
    assert a["avg_volume_lots"] == 2500 and a["min_volume_lots"] == 1000
    assert a["avg_turnover_twd"] == 42_500_000 and a["traded_days"] == 4
    assert a["liquidity_pass"] and a["liquidity_fail_reasons"] == []
    b = rows["2845"]
    assert b["avg_volume_lots"] == 1500 and b["min_volume_lots"] == 0 and b["traded_days"] == 3
    assert not b["liquidity_pass"] and b["liquidity_fail_reasons"] == ["not_traded_every_day"]
    assert result["sessions"] == [d.isoformat() for d in days]


def test_no_close_today_is_excluded_and_counted(tmp_path):
    day = FRI
    twse = [("2002", "中鋼", 0, 0, "--"), ("2845", "遠東銀", 2_000_000, 1, "12.00")]
    _seed(tmp_path, day, twse, DEFAULT_TPEX)
    result = lu.build_universe(tmp_path, day, window=1, min_avg_lots=1)
    assert [r["symbol"] for r in result["rows"]] == ["2845", "6488"]
    assert result["counts"]["no_close"] == 1 and result["counts"]["common_stocks"] == 4


def test_threshold_boundaries(tmp_path):
    days = _days(2)
    for day in days:
        twse = [("1101", "A", 1_000_000, 1, "29.99"),     # 剛好 1,000 張：通過
                ("1102", "B", 999_999, 1, "10.00"),       # 差一股：不通過
                ("1103", "C", 5_000_000, 1, "30.00")]     # 收盤剛好 30：不列入
        _seed(tmp_path, day, twse, [])
    result = lu.build_universe(tmp_path, FRI, window=2, max_price=30, min_avg_lots=1000)
    rows = {r["symbol"]: r for r in result["rows"]}
    assert set(rows) == {"1101", "1102"}
    assert rows["1101"]["liquidity_pass"]
    assert rows["1102"]["liquidity_fail_reasons"] == ["avg_volume"]
    # 快取交易日少於 window：全部標 insufficient_sessions
    short = lu.build_universe(tmp_path, FRI, window=3, max_price=30, min_avg_lots=1000)
    assert all("insufficient_sessions" in r["liquidity_fail_reasons"] for r in short["rows"])
    assert short["counts"]["liquidity_pass"] == 0
    assert all("not_traded_every_day" not in r["liquidity_fail_reasons"] for r in short["rows"])


def test_missing_as_of_day_raises(tmp_path):
    _seed(tmp_path, dt.date(2026, 12, 3))
    with pytest.raises(ValueError):
        lu.build_universe(tmp_path, FRI)


def test_output_files_and_format(tmp_path, capsys):
    for day in _days(2):
        _seed(tmp_path, day)
    code = lu.main(["--root", str(tmp_path), "--date", "2026-12-04", "--window", "2", "--no-fetch"])
    assert code == 0
    dated = json.loads((tmp_path / lu.OUTPUT_REL / "2026-12-04.json").read_text(encoding="utf-8"))
    latest = json.loads((tmp_path / lu.OUTPUT_REL / "latest.json").read_text(encoding="utf-8"))
    assert dated == latest
    assert set(dated) >= {"as_of", "generated_at", "params", "sessions", "session_count", "counts", "rows"}
    assert dated["params"] == {"max_price": 30.0, "min_avg_lots": 1000.0, "window": 2}
    assert dated["counts"]["listed"] == 3 and dated["counts"]["liquidity_pass"] == 2
    assert dated["counts"]["fail_reasons"] == {"avg_volume": 1, "not_traded_every_day": 0, "insufficient_sessions": 0}
    row = next(r for r in dated["rows"] if r["symbol"] == "2002")
    assert row == {"symbol": "2002", "name": "中鋼", "market": "twse", "close": 17.0, "avg_volume_lots": 2000.0,
                   "min_volume_lots": 2000.0, "avg_turnover_twd": 34_000_000, "traded_days": 2,
                   "liquidity_pass": True, "liquidity_fail_reasons": []}
    assert "backfill" not in dated
    assert "收盤低於 30 元 3 檔" in capsys.readouterr().out


def test_same_day_before_final_time_is_incomplete_not_cached(tmp_path, monkeypatch):
    # #73：收盤當天 15:00 前抓到的日報不存，該日算 incomplete，往前一天照常補
    monkeypatch.setattr(check, "now_tw", lambda: dt.datetime(2026, 12, 4, 14, 30))
    calls = []
    result = _backfill(tmp_path, calls, 1)
    assert result["incomplete"] == ["2026-12-04"]
    assert not (tmp_path / check.CACHE_REL / "twse-2026-12-04.json").exists()
    assert lu.cached_sessions(tmp_path) == [dt.date(2026, 12, 3)]


def test_backfill_history_fills_range_and_resumes(tmp_path):
    start, end = dt.date(2026, 11, 23), FRI            # 兩週：11-23～12-04，12-01 休市
    holiday = dt.date(2026, 12, 1)
    _seed(tmp_path, dt.date(2026, 12, 3))
    calls = []
    first = lu.backfill_history(tmp_path, start, end, max_requests=8,
                                fetcher=_fetcher(calls, empty={holiday}), today=TODAY, sleep=lambda s: None)
    # 請求上限先到：12-04、12-02 各 2 次，12-01 休市 1 次，11-30 2 次 = 7；11-27 需要 2 次會超過 8。
    assert first["status"] == "max_requests"
    assert first["fetched"] == ["2026-12-04", "2026-12-02", "2026-11-30"]
    assert first["new_non_trading_days"] == ["2026-12-01"]
    calls.clear()
    second = lu.backfill_history(tmp_path, start, end, max_requests=100,
                                 fetcher=_fetcher(calls, empty={holiday}), today=TODAY, sleep=lambda s: None)
    # 接續：已快取與休市日不再連線，補完 11-27～11-23，走到起始日即完成。
    assert second["status"] == "done"
    assert second["fetched"] == ["2026-11-27", "2026-11-26", "2026-11-25", "2026-11-24", "2026-11-23"]
    assert len(calls) == 10 and second["sessions_in_range"] == 9
    # 不產生名單檔。
    assert not (tmp_path / lu.OUTPUT_REL).exists() or not any((tmp_path / lu.OUTPUT_REL).glob("*20*.json"))


def test_backfill_history_rejects_reversed_range(tmp_path):
    with pytest.raises(ValueError):
        lu.backfill_history(tmp_path, FRI, dt.date(2026, 11, 1), max_requests=1)
