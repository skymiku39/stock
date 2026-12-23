"""#133 全市場重大訊息：解析、公告時間、去重、失敗隔離、新鮮度。不連網。"""
from __future__ import annotations

import copy
import datetime as dt
import json
from types import SimpleNamespace

import pytest

from bot import daily_collection as collection
from bot import data_freshness as fresh
from bot import material_news as mn
from bot.stock_db import StockDB

TZ = dt.timezone(dt.timedelta(hours=8))
NOW = dt.datetime(2026, 12, 23, 9, 30, tzinfo=TZ)

# 欄位與寫法取自 2026-12-23 的真實回應：上市「主旨 」有尾端空白，早上的時間沒有補零。
TWSE = [
    {"出表日期": "1151223", "發言日期": "1151222", "發言時間": "62014", "公司代號": "2327", "公司名稱": "國巨*",
     "主旨 ": "本公司網路資安事件說明", "符合條款": "第26款", "事實發生日": "1151220", "說明": "1.事實發生日:115/12/20"},
    {"出表日期": "1151223", "發言日期": "1151222", "發言時間": "213330", "公司代號": "9999", "公司名稱": "測試",
     "主旨 ": "公告本公司\n董事會決議", "符合條款": "第11款", "事實發生日": "1151222", "說明": "內容"},
]
TPEX = [
    {"Date": "1151223", "發言日期": "1151222", "發言時間": "53752", "SecuritiesCompanyCode": "7547",
     "CompanyName": "碩網", "主旨": "增資基準日", "符合條款": "第11款", "事實發生日": "1151221", "說明": "內容"},
]


def _fetcher(calls=None, twse=TWSE, tpex=TPEX):
    def fetch(url):
        if calls is not None:
            calls.append(url)
        value = twse if url == mn.URL_MATERIAL_OPENAPI else tpex
        if isinstance(value, Exception):
            raise value
        return copy.deepcopy(value)
    return fetch


@pytest.fixture
def clock(monkeypatch):
    now = [NOW]
    monkeypatch.setattr(mn, "now_tw", lambda: now[0])
    return now


def _stored(root, *args):
    db = StockDB.open(root=root)
    try:
        return mn.announcements(db, *(args or ("2026-12-01",)))
    finally:
        db.close()


def _counts(root):
    db = StockDB.open(root=root)
    try:
        return tuple(db.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                     for t in ("source_documents", "research_documents", "research_chunks", "ingestion_runs"))
    finally:
        db.close()


def test_parse_both_markets_keeps_announcement_time():
    twse = mn.parse(TWSE, "twse")
    assert twse["report_date"] == "2026-12-23" and not twse["rejected"]
    assert [(r["symbol"], r["published_at"]) for r in twse["rows"]] == [
        ("2327", "2026-12-22T06:20:14+08:00"), ("9999", "2026-12-22T21:33:30+08:00")]
    assert twse["rows"][0]["event_date"] == "2026-12-20" and twse["rows"][1]["subject"] == "公告本公司 董事會決議"
    (tpex,) = mn.parse(TPEX, "tpex")["rows"]
    assert (tpex["symbol"], tpex["name"], tpex["published_at"]) == ("7547", "碩網", "2026-12-22T05:37:52+08:00")


def test_parse_rejects_wrong_layout_and_isolates_bad_rows():
    with pytest.raises(ValueError, match="應為 list"):
        mn.parse({"error": "x"}, "twse")
    with pytest.raises(ValueError, match="欄位與預期不符"):
        mn.parse(TPEX, "twse")
    bad = [dict(TWSE[0], 發言時間="996100"), TWSE[1]]
    parsed = mn.parse(bad, "twse")
    assert len(parsed["rows"]) == 1 and parsed["rejected"][0].startswith("2327")
    with pytest.raises(ValueError, match="都無法解析"):
        mn.parse(bad[:1], "twse")


def test_collect_stores_times_and_does_not_duplicate(tmp_path, clock):
    calls = []
    first = mn.collect(tmp_path, fetcher=_fetcher(calls))
    assert first["status"] == "ok" and (first["twse"]["saved"], first["tpex"]["saved"]) == (2, 1)
    rows = _stored(tmp_path)
    assert [(r["market"], r["symbol"]) for r in rows] == [("tpex", "7547"), ("twse", "2327"), ("twse", "9999")]
    assert rows[1]["published_at"] == "2026-12-22T06:20:14+08:00"
    assert rows[1]["retrieved_at"] == "2026-12-23T09:30:00+08:00" and "第26款" in rows[1]["text"]
    before = _counts(tmp_path)

    clock[0] += dt.timedelta(minutes=5)                 # 一小時內不再連線
    mn.collect(tmp_path, fetcher=_fetcher(calls))
    assert len(calls) == 2
    clock[0] += dt.timedelta(hours=1)                   # 內容沒變：抓取時間前進，資料庫一列都不寫
    again = mn.collect(tmp_path, fetcher=_fetcher(calls))
    assert len(calls) == 4 and again["twse"]["saved"] == 0
    assert again["twse"]["fetched_at"] == "2026-12-23T10:35:00+08:00" and _counts(tmp_path) == before

    # 來源重出一份、多一則：只新增那一則，舊的保留第一次抓到的時間（之後盤中多次抓取也靠這一點）
    clock[0] += dt.timedelta(hours=1)
    more = [*TWSE, dict(TWSE[0], 發言時間="220000", **{"主旨 ": "補充說明"})]
    assert mn.collect(tmp_path, fetcher=_fetcher(twse=more))["twse"]["saved"] == 1
    rows = _stored(tmp_path, "2026-12-22", "2026-12-23", "2327")
    assert [r["retrieved_at"][11:16] for r in rows] == ["09:30", "11:35"]


def test_one_market_failure_keeps_the_other_and_retries(tmp_path, clock):
    calls = []
    out = mn.collect(tmp_path, fetcher=_fetcher(calls, tpex=OSError("down")))
    assert out["status"] == "failed" and "上櫃" in out["error"] and out["twse"]["saved"] == 2
    assert "fetched_at" not in out["tpex"]
    clock[0] += dt.timedelta(minutes=5)                 # 只重抓失敗的那個
    out = mn.collect(tmp_path, fetcher=_fetcher(calls))
    assert out["status"] == "ok" and calls[2:] == [mn.URL_MATERIAL_TPEX] and "error" not in out["tpex"]
    good = out["tpex"]["fetched_at"]
    clock[0] += dt.timedelta(hours=2)                   # 失敗不會讓「最後成功」前進
    assert mn.collect(tmp_path, fetcher=_fetcher(tpex=OSError("down")))["tpex"]["fetched_at"] == good


def test_interrupted_write_is_completed_next_round(tmp_path, clock, monkeypatch):
    from bot.source_registry import SourceRegistry
    monkeypatch.setattr(mn, "SAVE_BATCH", 1)
    real, seen = SourceRegistry.materialize_research_document, []

    def flaky(self, *args, **kwargs):
        seen.append(1)
        if len(seen) == 2:
            raise RuntimeError("database is locked")
        return real(self, *args, **kwargs)
    monkeypatch.setattr(SourceRegistry, "materialize_research_document", flaky)
    out = mn.collect(tmp_path, fetcher=_fetcher(tpex=[]))
    assert "locked" in out["twse"]["error"] and len(_stored(tmp_path)) == 1
    assert mn.collect(tmp_path, fetcher=_fetcher(tpex=[]))["twse"]["saved"] == 1
    assert len(_stored(tmp_path)) == 2 and _counts(tmp_path)[0] == 1


def test_stored_announcements_pass_the_research_audit(tmp_path, clock):
    from bot.research_audit import audit_research_database
    from bot.stock_db import default_db_path
    mn.collect(tmp_path, fetcher=_fetcher())
    report = audit_research_database(default_db_path(tmp_path), root=tmp_path)
    assert not report["findings"]


def test_daily_inputs_isolates_material_news_failure(tmp_path, monkeypatch):
    from bot import watchlist
    monkeypatch.setattr(watchlist, "load", lambda root: SimpleNamespace(items=[]))
    monkeypatch.setattr(collection, "collect_rss_archive", lambda root, tracked=(): {"status": "ok"})
    monkeypatch.setattr(collection, "crosscheck_prices", lambda root, date, expected=(): {"status": "ok"})
    monkeypatch.setattr(collection, "extended_price_symbols", lambda root: [])
    for name in ("news", "price", "ex_rights", *collection.ONCE_A_DAY):
        monkeypatch.setattr(collection, f"collect_{name}", lambda *a: {"status": "ok"})
    monkeypatch.setattr(mn, "collect", lambda root, force=False: (_ for _ in ()).throw(OSError("disk")))
    result = collection.collect_daily_inputs(tmp_path, SimpleNamespace(symbols=["2330"]))
    assert result["material_news"]["status"] == "failed" and result["complete"]
    assert result["revenue_refresh"]["status"] == "ok"            # 後面的步驟照常執行

    monkeypatch.setattr(mn, "collect", lambda root, force=False: {"status": "ok", "twse": {
        "fetched_at": "x", "rows": 163, "latest_published_at": "2026-12-22T21:33:30+08:00"}})
    result = collection.collect_daily_inputs(tmp_path, SimpleNamespace(symbols=[]))
    text = collection.write_daily_summary(
        tmp_path, {"date": result["date"], "daily_inputs": result}).read_text(encoding="utf-8")
    assert "上市 163 則（公告到 2026-12-22T21:33:30+08:00）" in text


def _check(root, now, **markets):
    path = root / mn.STATUS_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(markets), encoding="utf-8")
    return fresh._material_news(root, now)


def test_freshness_grades_by_last_successful_fetch(tmp_path):
    assert fresh._material_news(tmp_path, NOW)["status"] == "warn"            # 還沒有收集紀錄
    good = {"fetched_at": "2026-12-23T09:00:00+08:00", "latest_published_at": "2026-12-22T21:33:30+08:00"}
    assert _check(tmp_path, NOW, twse=good, tpex=good)["status"] == "ok"
    day_old = dict(good, fetched_at="2026-12-22T09:00:00+08:00", error="OSError: down")
    late = _check(tmp_path, NOW, twse=good, tpex=day_old)
    assert late["status"] == "warn" and "上櫃" in late["detail"] and "OSError: down" in late["detail"]
    # 09:00 → 三個工作日後的 09:30 超過 72 小時
    assert _check(tmp_path, NOW, twse=good, tpex=dict(good, fetched_at="2026-12-18T09:00:00+08:00"))["status"] == "fail"
    assert _check(tmp_path, NOW, twse=good)["status"] == "warn"               # 上櫃從來沒成功
    assert _check(tmp_path, NOW, twse=good, tpex=dict(good, rejected=["1: x"]))["status"] == "warn"


def test_freshness_ignores_weekend_hours_and_flags_a_frozen_source(tmp_path):
    monday = dt.datetime(2026, 12, 21, 9, 0, tzinfo=TZ)
    friday = {"fetched_at": "2026-12-18T10:00:00+08:00", "latest_published_at": "2026-12-17T20:00:00+08:00"}
    assert _check(tmp_path, monday, twse=friday, tpex=friday)["status"] == "ok"      # 23 個工作日小時
    later = monday + dt.timedelta(hours=2)
    assert _check(tmp_path, later, twse=friday, tpex=friday)["status"] == "warn"
    frozen = {"fetched_at": "2026-12-23T09:00:00+08:00", "latest_published_at": "2026-12-17T20:00:00+08:00"}
    check = _check(tmp_path, NOW, twse=frozen, tpex=frozen)
    assert check["status"] == "warn" and "沒有新的公告" in check["detail"]


def test_validate_checks_the_database_is_accumulating(tmp_path, clock, monkeypatch):
    from bot import utils
    from bot.validate_sources import check_material_news
    monkeypatch.setattr(utils, "now_tw", lambda: clock[0])
    assert check_material_news(tmp_path).error == "還沒有資料"
    mn.collect(tmp_path, fetcher=_fetcher(tpex=OSError("down")))
    one = check_material_news(tmp_path)
    assert not one.ok and "上櫃" in one.error and "上市最近" not in one.error
    mn.collect(tmp_path, fetcher=_fetcher())
    both = check_material_news(tmp_path)
    assert both.ok and both.rows == 3
    clock[0] += dt.timedelta(days=7)
    assert not check_material_news(tmp_path).ok
