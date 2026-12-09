"""#70 盤中零股每日行情：解析、拒收、不重複寫入、收盤前不收、均量查詢。不連網。"""
from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from bot import odd_lot as ol
from bot.stock_db import StockDB

TZ = dt.timezone(dt.timedelta(hours=8))
TWSE_FIELDS = ["證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額", "當日第一次成交價", "當日最後一次成交價",
               "當日最高價", "當日最低價", "最後揭示買價", "最後揭示買量", "最後揭示賣價", "最後揭示賣量"]
TPEX_FIELDS = ["代號", "名稱", "最後成交價", "漲跌", "首筆成交價", "最高", "最低", "成交股數", "成交金額(元)",
               " 成交筆數 ", "最後買價", "最後買量(股)", "最後賣價", "最後賣量(股)"]


def twse_payload(day: dt.date, shares: int = 61745) -> dict:
    data = [["2002", "中鋼", f"{shares:,}", "808", "1,082,544", "17.50", "17.55", "17.65", "17.45",
             "17.50", "2,207", "17.55", "6,108"],
            ["00625K", "富邦上証+R", "0", "0", "0", "-", "-", "-", "-", "-", "0", "-", "0"],
            ["　", "合計", f"{shares:,}", "808", "1,082,544", "--", "--", "--", "--", "--", "1", "--", "1"]]
    return {"stat": "OK", "date": day.strftime("%Y%m%d"), "fields": TWSE_FIELDS, "data": data, "total": 3}


def tpex_payload(day: dt.date, shares: int = 117307) -> dict:
    data = [["6488", "環球晶", "529.00", "-12.00", "527.00", "543.00", "517.00", f"{shares:,}", "61,909,031",
             "5,202", "529.00", "1", "531.00", "493"],
            ["006201", "元大富櫃50", "0.00", "0.00", "0.00", "0.00", "0.00", "0", "0", "0", "15.85", "999", "0.00", "0"]]
    stamp = day.strftime("%Y%m%d")
    return {"stat": "ok", "date": stamp, "tables": [{"date": stamp, "fields": TPEX_FIELDS, "data": data,
                                                      "totalCount": 2}]}


TWSE_EMPTY = {"stat": "很抱歉，沒有符合條件的資料!", "total": 0}


def tpex_empty(day: dt.date) -> dict:
    stamp = day.strftime("%Y%m%d")
    return {"stat": "ok", "date": stamp, "tables": [{"date": stamp, "fields": [], "data": [], "totalCount": 0}]}


@pytest.fixture(autouse=True)
def small_files_are_allowed(monkeypatch):
    monkeypatch.setattr(ol, "MIN_ROWS", {"twse": 2, "tpex": 2})


def _day_of(url: str) -> dt.date:
    text = url.split("date=")[1].split("&")[0].replace("/", "")
    return dt.datetime.strptime(text, "%Y%m%d").date()


def _fetcher(calls, holidays=(), bad=()):
    def fetch(url, **kw):
        calls.append(url)
        day = _day_of(url)
        twse = "twse.com.tw" in url
        if (day, "twse" if twse else "tpex") in bad:
            raise OSError("連線失敗")
        if day in holidays:
            return TWSE_EMPTY if twse else tpex_empty(day)
        return twse_payload(day) if twse else tpex_payload(day)
    return fetch


def test_parse_both_markets():
    day = dt.date(2026, 12, 9)
    twse = ol.parse_twse(twse_payload(day), day)
    assert [(r["symbol"], r["shares"], r["trades"], r["amount"], r["close"]) for r in twse] == [
        ("2002", 61745, 808, 1082544, 17.55), ("00625K", 0, 0, 0, None)]      # 合計列不算一檔
    tpex = ol.parse_tpex(tpex_payload(day), day)
    assert (tpex[0]["symbol"], tpex[0]["shares"], tpex[0]["open"], tpex[0]["close"]) == ("6488", 117307, 527.0, 529.0)
    assert tpex[1]["close"] is None and tpex[1]["shares"] == 0             # 沒成交的 0.00 存成 None
    assert ol.parse_twse(TWSE_EMPTY, day) is None and ol.parse_tpex(tpex_empty(day), day) is None


def test_rejects_bad_payloads(monkeypatch):
    day = dt.date(2026, 12, 9)
    good = twse_payload(day)
    with pytest.raises(ValueError, match="日期"):
        ol.parse_twse(good, dt.date(2026, 12, 8))
    with pytest.raises(ValueError, match="欄位"):
        ol.parse_twse(dict(good, fields=["證券代號", "證券名稱"]), day)
    with pytest.raises(ValueError, match="總數"):
        ol.parse_twse(dict(good, total=9), day)
    with pytest.raises(ValueError, match="合計"):                      # 加總和合計列對不上
        ol.parse_twse(dict(good, data=[good["data"][0][:2] + ["5"] + good["data"][0][3:]] + good["data"][1:]), day)
    with pytest.raises(ValueError, match="合計"):                      # 沒有合計列
        ol.parse_twse(dict(good, data=good["data"][:2], total=2), day)
    with pytest.raises(ValueError, match="狀態"):
        ol.parse_twse({"stat": "系統忙線"}, day)
    with pytest.raises(ValueError, match="日期"):
        ol.parse_tpex(tpex_payload(dt.date(2026, 12, 8)), day)
    with pytest.raises(ValueError, match="狀態"):
        ol.parse_tpex({"stat": "ok", "tables": []}, day)
    negative = tpex_payload(day)
    negative["tables"][0]["data"][0][7] = "-5"
    with pytest.raises(ValueError, match="負數"):
        ol.parse_tpex(negative, day)
    monkeypatch.setattr(ol, "MIN_ROWS", {"twse": 500, "tpex": 300})
    with pytest.raises(ValueError, match="不完整"):
        ol.parse_tpex(tpex_payload(day), day)


def test_collect_range_skips_weekends_holidays_and_stored_days(tmp_path: Path):
    calls, slept = [], []
    now = dt.datetime(2026, 12, 10, 1, tzinfo=TZ)
    kwargs = dict(now=now, sleep=slept.append)
    # 12-04 五、12-05 六、12-06 日、12-07 一（當成休市）、12-08 二
    first = ol.collect_range(tmp_path, dt.date(2026, 12, 4), dt.date(2026, 12, 8),
                             fetcher=_fetcher(calls, holidays={dt.date(2026, 12, 7)}), **kwargs)
    assert first["status"] == "ok" and first["requests"] == 6 and first["saved"] == 8
    assert first["no_data"] == ["2026-12-07:twse", "2026-12-07:tpex"]
    assert "date=20261204" in calls[0] and "date=2026/12/04" in calls[1]
    assert slept == [3.0] * 5                                              # 第一次請求前不等
    again = ol.collect_range(tmp_path, dt.date(2026, 12, 4), dt.date(2026, 12, 8),
                             fetcher=_fetcher(calls, holidays={dt.date(2026, 12, 7)}), **kwargs)
    assert again["requests"] == 2 and again["saved"] == 0                  # 只重問沒資料的那天
    db = StockDB.open(root=tmp_path)
    try:
        assert db.conn.execute("SELECT COUNT(*) FROM odd_lot_daily").fetchone()[0] == 8
        row = db.conn.execute("SELECT market, shares, close, quality_status, source_record_id FROM odd_lot_daily "
                              "WHERE symbol='2002' AND trade_date='2026-12-08'").fetchone()
        assert tuple(row)[:4] == ("twse", 61745, 17.55, "ok") and row[4]
        sources = [r[0] for r in db.conn.execute("SELECT source FROM source_documents")]
        assert sorted(set(sources)) == ["tpex_odd_lot", "twse_odd_lot"] and len(sources) == 4
    finally:
        db.close()


def test_today_is_not_collected_before_15(tmp_path: Path):
    calls = []
    day = dt.date(2026, 12, 9)
    early = ol.collect_range(tmp_path, day, day, fetcher=_fetcher(calls),
                             now=dt.datetime(2026, 12, 9, 14, 30, tzinfo=TZ), pause=0)
    assert early["skipped_not_final"] == ["2026-12-09"] and not calls
    late = ol.collect_range(tmp_path, day, dt.date(2026, 12, 11), fetcher=_fetcher(calls),
                            now=dt.datetime(2026, 12, 9, 15, 5, tzinfo=TZ), pause=0)
    assert late["saved"] == 4 and len(calls) == 2                          # 未來的日子不問


def test_one_failed_market_does_not_block_the_rest(tmp_path: Path):
    now = dt.datetime(2026, 12, 10, 1, tzinfo=TZ)
    bad = {(dt.date(2026, 12, 8), "tpex")}
    out = ol.collect_range(tmp_path, dt.date(2026, 12, 8), dt.date(2026, 12, 9),
                           fetcher=_fetcher([], bad=bad), now=now, pause=0)
    assert out["status"] == "partial" and out["saved"] == 6 and out["errors"][0]["market"] == "tpex"
    with pytest.raises(ValueError, match="不完整"):
        ol.collect_daily(tmp_path, fetcher=_fetcher([], bad=bad), now=now, pause=0)
    calls = []
    fixed = ol.collect_daily(tmp_path, fetcher=_fetcher(calls), now=now, pause=0)
    assert fixed["status"] == "ok" and "2026-12-08:tpex" in fixed["days_saved"]
    db = StockDB.open(root=tmp_path)
    try:                                                                   # 缺一個市場的日子不算交易日
        assert ol.session_dates(db, "2026-12-09", 20)[:2] == ["2026-12-09", "2026-12-08"]
    finally:
        db.close()


def test_averages_and_report(tmp_path: Path):
    now = dt.datetime(2026, 12, 10, 1, tzinfo=TZ)

    def fetch(url, **kw):
        day = _day_of(url)
        shares = 100 if day.day == 8 else 300
        return twse_payload(day, shares) if "twse.com.tw" in url else tpex_payload(day, shares)
    ol.collect_range(tmp_path, dt.date(2026, 12, 8), dt.date(2026, 12, 9), fetcher=fetch, now=now, pause=0)
    db = StockDB.open(root=tmp_path)
    try:
        out = ol.averages(db, ["2002", "6488", "00625K", "9999"], "2026-12-09", 2)
        assert out["complete"] and (out["first_date"], out["last_date"]) == ("2026-12-08", "2026-12-09")
        assert out["rows"]["2002"] == {"avg_shares": 200.0, "avg_amount": 1082544.0, "avg_trades": 808.0,
                                       "traded_days": 2, "listed_days": 2}
        assert out["rows"]["00625K"]["traded_days"] == 0 and "9999" not in out["rows"]
        assert ol.averages(db, ["2002"], "2026-12-08", 2)["complete"] is False       # 只有一天
        short = ol.averages(db, ["2002"], "2026-12-08", 2)
        assert short["dates"] == 1 and short["rows"]["2002"]["avg_shares"] == 100.0
        rep = ol.report(db, ["2002", "6488", "9999"], "2026-12-09", 2)
        assert rep["missing"] == ["9999"] and rep["avg_shares_buckets"]["100-1,000"] == 2
        assert ol.averages(db, ["2002"], "2026-12-01", 2)["rows"] == {}
    finally:
        db.close()


def test_cli_report_defaults_to_latest_stored_day(tmp_path: Path, capsys):
    import json
    now = dt.datetime(2026, 12, 10, 1, tzinfo=TZ)
    ol.collect_range(tmp_path, dt.date(2026, 12, 8), dt.date(2026, 12, 9), fetcher=_fetcher([]), now=now, pause=0)
    names = tmp_path / "names.txt"
    names.write_text("2002\n6488\n", encoding="utf-8")
    out = tmp_path / "report.json"
    assert ol.main(["--root", str(tmp_path), "--no-fetch", "--report", str(names), "--sessions", "2",
                    "--output", str(out)]) == 0
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["last_date"] == "2026-12-09" and saved["complete"] and set(saved["rows"]) == {"2002", "6488"}
    assert '"symbols": 2' in capsys.readouterr().out


def test_freshness_and_validate_checks(tmp_path: Path, monkeypatch):
    from bot import data_freshness as fresh
    from bot.validate_sources import check_odd_lot
    (tmp_path / "data").mkdir()
    StockDB.open(root=tmp_path).close()
    assert fresh._odd_lot(tmp_path, dt.datetime(2026, 12, 10, 18, tzinfo=TZ))["status"] == "warn"
    assert check_odd_lot(tmp_path).error == "還沒有資料"
    now = dt.datetime(2026, 12, 10, 1, tzinfo=TZ)
    ol.collect_range(tmp_path, dt.date(2026, 12, 9), dt.date(2026, 12, 9), fetcher=_fetcher([]), now=now, pause=0)
    assert fresh._odd_lot(tmp_path, dt.datetime(2026, 12, 10, 18, tzinfo=TZ))["status"] == "ok"
    assert fresh._odd_lot(tmp_path, dt.datetime(2026, 12, 21, 18, tzinfo=TZ))["status"] == "fail"
    result = check_odd_lot(tmp_path)
    assert result.ok and result.details == {"markets": {"tpex": 2, "twse": 2}, "bad_rows": 0}
    monkeypatch.setattr(ol, "MIN_ROWS", {"twse": 500, "tpex": 300})
    assert "檔數不足" in check_odd_lot(tmp_path).error


def test_daily_collection_step(tmp_path: Path, monkeypatch):
    from bot import daily_collection as collection
    seen = []
    monkeypatch.setattr(ol, "collect_daily", lambda root: seen.append(root) or {"status": "ok"})
    assert "odd_lot" in collection.ONCE_A_DAY
    assert collection.collect_odd_lot(tmp_path) == {"status": "ok"} and seen == [tmp_path]
