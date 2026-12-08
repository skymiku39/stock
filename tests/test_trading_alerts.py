"""#63 注意股、處置股與交易狀態快照：解析、拒收、不重複寫入、查詢。不連網。"""
from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from bot import trading_alerts as ta
from bot.stock_db import StockDB

TWSE_NOTICE = {
    "stat": "OK", "total": 2,
    "fields": ["編號", "證券代號", "證券名稱", "累計次數", "注意交易資訊", "日期", "收盤價", "本益比"],
    "data": [[1, "2002", "中鋼", "1", "最近六個營業日累積收盤價漲幅達33.43%", "115.12.03", "21.0", "-----"],
             [2, "2002", "中鋼", "2", "當日週轉率達10%", "115.12.03", "21.0", "-----"]],
}
TWSE_PUNISH = {
    "stat": "OK", "total": 1,
    "fields": ["編號", "公布日期", "證券代號", "證券名稱", "累計", "處置條件", "處置起迄時間", "處置措施",
               "處置內容", "備註"],
    "data": [[1, "115/11/24", "2610", "華航", 1, "連續三次", "115/11/25～115/12/01", "第一次處置", "內容", ""]],
}
TPEX_ATTENTION = {"stat": "ok", "tables": [{
    "fields": ["編號", "證券代號", "證券名稱", "累計", "注意交易資訊", "公告日期", "收盤價", "本益比", "link"],
    "data": [[1, "6488", "環球晶", 24, "本益比達106.51", "115/12/04", "1670.00", "106.51", "../x"]],
}]}
TPEX_DISPOSAL = {"stat": "ok", "tables": [{
    "fields": ["編號", "公布日期", "證券代號", "證券名稱", "累計", "處置起訖時間", "處置原因", "處置措施",
               "處置內容", "收盤價", "本益比", " "],
    "data": [[1, "115/12/03", "6488", "環球晶(../../mainboard/listed/company-detail.html?code=6488)", 3,
              "115/12/04~115/12/10", "連續3個營業日", "第一次處置", "內容", "152.00", "N/A", ""],
             ["", "", "", "本日無處置資料", "", "", "", "", "", "", "", ""]],
}]}
ALTERED = [{"Code": "1213", "Name": "大飲", "PeriodicCallAuctionTrading": "  "}]
HALT = [{"Number": "1", "Code": "2314", "Name": "台揚", "TradingHaltDate": "1151110", "TradingHaltTime": "080000",
         "TradingResumptionDate": "1151111", "TradingResumptionTime": "080000"}]
CMODE = [{"Date": "1151208", "SecuritiesCompanyCode": "2067", "CompanyName": "嘉鋼", "AlteredTrading": "是",
          "PeriodicTrading": "", "ManagedStock": "", "MatchingFrequency": "", "SuspensionOfTrading": "",
          " FinancialAnnouncements": "是"}]


def _fetcher(calls, **override):
    def fetch(url, **kw):
        calls.append(url)
        for key, payload in override.items():
            if key in url:
                return payload
        if "notice" in url:
            return TWSE_NOTICE
        if "punish" in url:
            return TWSE_PUNISH
        if "attention" in url:
            return TPEX_ATTENTION
        if "disposal" in url:
            return TPEX_DISPOSAL
        if "TWT85U" in url:
            return ALTERED
        if "TWTAWU" in url:
            return HALT
        return CMODE
    return fetch


def test_parse_both_markets():
    twse = ta.parse_attention(TWSE_NOTICE, "twse")
    assert [(r["symbol"], r["notice_date"], r["cumulative"]) for r in twse] == [
        ("2002", "2026-12-03", 1), ("2002", "2026-12-03", 2)]
    (tpex,) = ta.parse_attention(TPEX_ATTENTION, "tpex")
    assert (tpex["notice_date"], tpex["cumulative"]) == ("2026-12-04", 24)
    (punish,) = ta.parse_disposal(TWSE_PUNISH, "twse")
    assert (punish["announced_date"], punish["start_date"], punish["end_date"]) == (
        "2026-11-24", "2026-11-25", "2026-12-01")
    (disposal,) = ta.parse_disposal(TPEX_DISPOSAL, "tpex")          # 空白列略過
    assert disposal["name"] == "環球晶" and disposal["end_date"] == "2026-12-10"


@pytest.mark.parametrize("payload, market, message", [
    ({"stat": "很抱歉，沒有符合條件的資料!"}, "twse", "狀態"),
    (dict(TWSE_NOTICE, total=5), "twse", "總數"),
    (dict(TWSE_NOTICE, fields=["編號", "代號"]), "twse", "欄位"),
    ({"stat": "ok", "tables": []}, "tpex", "狀態"),
])
def test_attention_rejects_bad_payloads(payload, market, message):
    with pytest.raises(ValueError, match=message):
        ta.parse_attention(payload, market)


def test_disposal_rejects_unparseable_period():
    bad = {**TWSE_PUNISH, "data": [[1, "115/11/24", "2610", "華航", 1, "", "看公告", "", "", ""]]}
    with pytest.raises(ValueError, match="起迄"):
        ta.parse_disposal(bad, "twse")


def test_snapshots():
    rows = ta.parse_snapshots(ALTERED, HALT, CMODE, "2026-12-08")
    got = sorted((r["market"], r["symbol"], r["status"]) for r in rows)
    assert got == [("tpex", "2067", "altered_trading"), ("tpex", "2067", "financial_announcement"),
                   ("twse", "1213", "twse_periodic_call"), ("twse", "2314", "twse_halt")]
    assert '"resume_date": "2026-11-11"' in next(r for r in rows if r["status"] == "twse_halt")["detail"]
    with pytest.raises(ValueError, match="TWT85U"):
        ta.parse_snapshots([{"Code": "1"}], [], [], "2026-12-08")


def test_collect_range_registers_and_does_not_duplicate(tmp_path: Path):
    calls = []
    first = ta.collect_range(tmp_path, dt.date(2026, 6, 1), dt.date(2026, 12, 4), fetcher=_fetcher(calls))
    second = ta.collect_range(tmp_path, dt.date(2026, 6, 1), dt.date(2026, 12, 4), fetcher=_fetcher(calls))
    assert len(calls) == 8
    assert "startDate=20260601&endDate=20261204" in calls[0] and "startDate=2026/06/01&endDate=2026/12/04" in calls[2]
    assert {k: v["saved"] for k, v in first.items() if isinstance(v, dict)} == {
        "twse_attention": 2, "twse_disposal": 1, "tpex_attention": 1, "tpex_disposal": 1}
    assert all(v["saved"] == 0 for v in second.values() if isinstance(v, dict))
    db = StockDB.open(root=tmp_path)
    try:
        sources = [r[0] for r in db.conn.execute("SELECT source FROM source_documents ORDER BY source")]
        assert sources.count("twse_attention") == 1       # 內容相同的原始回應只登錄一次
        assert db.conn.execute("SELECT COUNT(*) FROM trading_attention").fetchone()[0] == 3
    finally:
        db.close()


def test_collect_range_writes_nothing_when_one_list_is_bad(tmp_path: Path):
    with pytest.raises(ValueError):
        ta.collect_range(tmp_path, dt.date(2026, 6, 1), dt.date(2026, 12, 4),
                         fetcher=_fetcher([], disposal={"stat": "ok", "tables": [{"fields": ["x"], "data": []}]}))
    db = StockDB.open(root=tmp_path)
    try:
        assert db.conn.execute("SELECT COUNT(*) FROM source_documents").fetchone()[0] == 0
        assert db.conn.execute("SELECT COUNT(*) FROM trading_attention").fetchone()[0] == 0
    finally:
        db.close()


def test_snapshots_once_per_day(tmp_path: Path):
    calls = []
    day = dt.date(2026, 12, 8)
    assert ta.collect_snapshots(tmp_path, fetcher=_fetcher(calls), today=day)["saved"] == 4
    assert ta.collect_snapshots(tmp_path, fetcher=_fetcher(calls), today=day)["saved"] == 0


def test_queries_and_report(tmp_path: Path):
    ta.collect_range(tmp_path, dt.date(2026, 6, 1), dt.date(2026, 12, 4), fetcher=_fetcher([]))
    db = StockDB.open(root=tmp_path)
    try:
        assert ta.disposals_on(db, "6488", "2026-12-04")[0]["end_date"] == "2026-12-10"
        assert ta.disposals_on(db, "6488", "2026-12-10") and not ta.disposals_on(db, "6488", "2026-12-11")
        assert ta.attention_days(db, "2002", "2026-12-04", 2) == 1     # 同一天兩個條件算一天
        assert ta.attention_days(db, "2002", "2026-12-04", 1) == 0
        out = ta.report(db, ["2002", "2610", "6488", "2330", "00878"], "2026-11-01", "2026-12-04")
        assert out["symbols"] == 4 and out["with_attention"] == 2 and out["with_disposal"] == 2
        assert out["attention_days"]["0"] == 2 and out["disposals"]["1"] == 2
    finally:
        db.close()


def test_freshness_and_validate_checks(tmp_path: Path):
    from bot import data_freshness as fresh
    from bot.validate_sources import check_trading_alerts
    tz = dt.timezone(dt.timedelta(hours=8))
    (tmp_path / "data").mkdir()
    StockDB.open(root=tmp_path).close()
    assert fresh._trading_alerts(tmp_path, dt.datetime(2026, 12, 8, 18, tzinfo=tz))["status"] == "warn"
    assert check_trading_alerts(tmp_path).error == "還沒有資料"
    ta.collect_range(tmp_path, dt.date(2026, 6, 1), dt.date(2026, 12, 4), fetcher=_fetcher([]))
    assert fresh._trading_alerts(tmp_path, dt.datetime(2026, 12, 8, 18, tzinfo=tz))["status"] == "ok"
    assert fresh._trading_alerts(tmp_path, dt.datetime(2026, 12, 18, 18, tzinfo=tz))["status"] == "fail"
    result = check_trading_alerts(tmp_path)
    assert result.ok and result.details == {"attention": 3, "disposal": 2, "inverted_periods": 0}
