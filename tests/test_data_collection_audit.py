"""2026-12-10 資料收集體檢補的測試：寫入鎖讓出、RSS 被拒的紀錄方式、cnyes 重試。"""
from __future__ import annotations

import datetime as dt
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import requests

from bot import data_freshness as fresh
from bot import fundamentals_research_batch as batch
from bot import news_fetcher, rss_archive
from bot import web_search as ws
from bot.source_registry import SourceRegistry
from bot.stock_db import StockDB

TZ = dt.timezone(dt.timedelta(hours=8))


# ---- 整批具體化要讓出寫入鎖 ----------------------------------------------

def test_writer_pacer_pauses_only_after_the_interval():
    clock, sleeps = [0.0], []
    pacer = batch._WriterPacer(every=2.0, pause=0.25, clock=lambda: clock[0], sleep=sleeps.append)
    pacer.tick()
    clock[0] = 1.9
    pacer.tick()
    assert sleeps == []
    clock[0] = 2.0
    pacer.tick()
    assert sleeps == [0.25]
    clock[0] = 3.5          # 讓出之後重新計時
    pacer.tick()
    assert sleeps == [0.25]


def test_batch_yields_to_other_writers_after_every_row(tmp_path: Path, monkeypatch):
    """整批寫入不能一路佔著寫入鎖：每一筆寫完都要經過讓出點（2026-12-10 daily_inputs 被鎖 30 秒）。"""
    rows = [{"Code": code, "Name": code, "Date": "20260918", "PEratio": "20", "PBratio": "5",
             "DividendYield": "1.2", "FinancialYear": "2025"} for code in ("2330", "2317")]
    db = StockDB.open(root=tmp_path)
    try:
        SourceRegistry(tmp_path, db=db).register_document(
            "valuation_twse", json.dumps(rows, ensure_ascii=False).encode("utf-8"), kind="http_response",
            url="https://example.test/valuation_twse", retrieved_at="2026-09-20T08:00:00+08:00",
            quality_status="ok", suffix="json")
    finally:
        db.close()
    ticks = []
    monkeypatch.setattr(batch, "_PACER", SimpleNamespace(tick=lambda: ticks.append(1)))
    result = batch.materialize_all_fundamentals(tmp_path)
    assert result["valuation"]["attempted"] == 2 and len(ticks) == 2


# ---- RSS：被拒是預期內的降級 ----------------------------------------------

class _Resp:
    def __init__(self, status):
        self.status_code = status

    def iter_content(self, chunk_size=1):
        return iter(())

    def close(self):
        pass


class _Session:
    def __init__(self, reply):
        self.reply = reply

    def get(self, url, **kwargs):
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def _records(caplog, name):
    return [r for r in caplog.records if r.name == name]


def test_rejected_feed_logs_one_warning_line_without_traceback(caplog, monkeypatch):
    monkeypatch.setattr(ws.time, "sleep", lambda *_: None)
    log = logging.getLogger("test-rss-reject")
    feed = ws.Feed("g1", "http://r/g1", "uk", "en")
    with caplog.at_level(logging.DEBUG, logger=log.name):
        _, _, rejected = ws._load_feed(feed, session=_Session(_Resp(403)), root=None, log=log)
        _, _, slow = ws._load_feed(feed, session=_Session(requests.ReadTimeout("slow")), root=None, log=log)
    assert rejected == "unavailable: HTTP 403" and slow.startswith("unavailable: ReadTimeout")
    records = _records(caplog, log.name)
    assert [r.levelno for r in records] == [logging.WARNING, logging.WARNING]
    assert all(r.exc_info is None for r in records) and "HTTP 403" in records[0].getMessage()


def test_unexpected_feed_error_keeps_traceback(caplog, monkeypatch):
    monkeypatch.setattr(ws.time, "sleep", lambda *_: None)
    log = logging.getLogger("test-rss-bug")
    feed = ws.Feed("g2", "http://r/g2", "uk", "en")
    with caplog.at_level(logging.DEBUG, logger=log.name):
        ws._load_feed(feed, session=_Session(RuntimeError("bug")), root=None, log=log)
    records = _records(caplog, log.name)
    assert len(records) == 1 and records[0].exc_info is not None


def test_failing_since_survives_the_day_change_and_clears_on_recovery(tmp_path: Path, monkeypatch):
    """長期被拒的來源要看得出從哪天開始：紀錄跨日接續，恢復正常才清掉。"""
    clock = [dt.datetime(2026, 11, 17, 10, tzinfo=TZ)]
    monkeypatch.setattr(rss_archive, "now_tw", lambda: clock[0])
    feeds = [SimpleNamespace(name=n, url="https://example.test/" + n, region="tw", lang="zh", stance="")
             for n in ("good", "blocked")]
    state = {"blocked": "stale cache (HTTP 403)"}

    def loader(feed, **kw):
        xml = f"<rss><channel><item><title>T</title><link>https://x.test/{feed.name}</link></item></channel></rss>"
        return xml.encode(), "", state.get(feed.name, "ok")

    def run(budget=60):
        return rss_archive.collect_rss_archive(tmp_path, feeds=feeds, budget=budget, loader=loader, session=object())

    assert run()["failing_since"] == {"blocked": "2026-11-17"}
    clock[0] += dt.timedelta(days=1)
    # 換日後還沒輪到任何來源：昨天的紀錄要留著。
    assert run(budget=0)["failing_since"] == {"blocked": "2026-11-17"}
    assert run()["failing_since"] == {"blocked": "2026-11-17"}
    saved = json.loads(rss_archive.archive_path(tmp_path, "2026-11-18").read_text(encoding="utf-8"))
    assert saved["failing_since"] == {"blocked": "2026-11-17"}
    state.clear()
    assert run()["failing_since"] == {}


def test_rss_check_names_failing_feeds_with_reason_and_start_date(tmp_path: Path):
    news = tmp_path / "data/news"
    news.mkdir(parents=True)
    (news / "rss_2026-11-17.json").write_text(json.dumps({
        "feeds_total": 10, "feeds_seen": 10, "feeds_ok": 9, "total_items": 50,
        "collected_at": "2026-11-17T00:30:00+08:00", "feeds_failed": ["guardian_world"],
        "feeds": {"guardian_world": "stale cache (HTTP 403)"},
        "failing_since": {"guardian_world": "2026-11-02"}}), encoding="utf-8")
    check = fresh._news(tmp_path, dt.datetime(2026, 11, 17, 1, tzinfo=TZ))[-1]
    assert check["status"] == "ok"
    assert "不正常：guardian_world（stale cache (HTTP 403)，自 2026-11-02 起）" in check["detail"]
    assert check["extra"]["failed"] == ["guardian_world"]


# ---- cnyes：逾時與 5xx 重試一次 --------------------------------------------

class _NewsResp:
    def __init__(self, status, data=None):
        self.status_code, self._data = status, data or []

    def json(self):
        return {"items": {"data": self._data}}


def test_cnyes_retries_a_timed_out_page_once_and_logs_one_line(monkeypatch, caplog):
    replies = [requests.ReadTimeout("read timed out"),
               _NewsResp(200, [{"newsId": 1, "title": "標題", "publishAt": 1795000000}])]
    calls = []

    def fake_get(url, **kw):
        calls.append(kw["params"]["page"])
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(news_fetcher.requests, "get", fake_get)
    monkeypatch.setattr(news_fetcher.time, "sleep", lambda *_: None)
    log = logging.getLogger("test-cnyes-retry")
    with caplog.at_level(logging.WARNING, logger=log.name):
        items = news_fetcher.fetch_cnyes(limit=1, logger=log)
    assert calls == [1, 1] and [i.news_id for i in items] == ["1"]
    warnings = [r for r in _records(caplog, log.name) if r.levelno >= logging.WARNING]
    assert len(warnings) == 1 and warnings[0].exc_info is None and "ReadTimeout" in warnings[0].getMessage()


def test_cnyes_gives_up_after_two_server_errors_and_never_retries_4xx(monkeypatch):
    calls = []

    def serve(status):
        def fake_get(url, **kw):
            calls.append(status)
            return _NewsResp(status)
        return fake_get

    monkeypatch.setattr(news_fetcher.time, "sleep", lambda *_: None)
    log = logging.getLogger("test-cnyes-5xx")
    monkeypatch.setattr(news_fetcher.requests, "get", serve(500))
    assert news_fetcher.fetch_cnyes(limit=1, logger=log) == [] and calls == [500, 500]
    calls.clear()
    monkeypatch.setattr(news_fetcher.requests, "get", serve(403))
    assert news_fetcher.fetch_cnyes(limit=1, logger=log) == [] and calls == [403]


# ---- 歷史回補：寫不進資料庫不能回報成功 ----------------------------------------

def test_history_fetch_reports_failure_when_the_database_write_fails(tmp_path: Path, monkeypatch):
    """2026-12-09：資料庫被鎖，8099 的 2026/11 抓到 20 根卻沒寫進去，佇列照樣記成功。"""
    from bot import history_fetch_queue as queue

    rows = [{"date": "2026-09-18", "open": 100.0, "high": 105.0, "low": 99.0, "close": 103.0, "volume": 12.5}]
    monkeypatch.setattr(queue, "twse_is_available", lambda *a, **k: False)
    monkeypatch.setattr(queue, "_resolve_market", lambda *a, **k: "twse")
    monkeypatch.setattr(queue, "fetch_monthly_kline_yfinance", lambda *a, **k: rows)
    monkeypatch.setattr(queue, "mirror_file_to_cloud", lambda *a, **k: None)
    monkeypatch.setattr(queue, "_save_df_to_db", lambda *a, **k: 0)      # 寫入失敗時的回傳值
    db = StockDB.open(root=tmp_path)
    try:
        result = queue.run_one_daily(queue.WorkItem("2330", 2026, 9), root=tmp_path, db=db,
                                     logger=logging.getLogger("test-history-write"))
    finally:
        db.close()
    assert result.ok is False and "寫入資料庫失敗" in result.message
    assert result.http_status == 0 and not result.rate_limited      # 不會被標成「空月份」而 30 天不重抓


# ---- stock-validate：預設（暫存目錄）不能把「沒有資料」算成失敗 ------------------

def test_stored_data_checks_on_a_temporary_root_are_warnings_not_failures(tmp_path: Path, monkeypatch):
    from bot import validate_sources as vs

    names = ["check_company_info", "check_daily_kline", "check_monthly_revenue", "check_valuation",
             "check_dividends", "check_quarterly", "check_mops_conference", "check_global_events",
             "check_mops_material", "check_chips", "check_distribution", "check_news", "check_web_search",
             "check_rss_feeds", "check_world_watch", "check_macro", "check_futures_basis"]
    for name in names:       # 連網的檢查全部換掉，只留四個讀資料庫的
        monkeypatch.setattr(vs, name, lambda *a, _n=name, **k: vs.CheckResult(name=_n, ok=True))
    monkeypatch.setattr(vs, "check_etf_urls", lambda root: [])
    monkeypatch.setattr(vs, "check_shioaji", lambda *a, **k: [])
    monkeypatch.setattr(vs, "check_cloud", lambda *a, **k: vs.CheckResult(name="cloud", ok=True))

    def run(temporary):
        root = tmp_path / ("temp" if temporary else "real")
        root.mkdir()
        results = vs._run_all_checks(root=root, config_root=root, attempt_shioaji=False, mis_seconds=0,
                                     cloud_live=False, temporary_data=temporary)
        return {r.name: r for r in results if r.layer == "persist"}

    temp = run(True)
    assert len(temp) == 4
    assert all(not r.ok and not r.error and "未指定 --root" in r.note for r in temp.values())
    # 明確指定 --root 時，空的資料庫照樣是失敗。
    assert all(r.error == "還沒有資料" and not r.note for r in run(False).values())


# ---- 日 K 交叉核對：壞掉的快取要重抓 ------------------------------------------

def test_corrupt_market_quote_cache_is_refetched_and_rewritten(tmp_path: Path, monkeypatch):
    from bot import price_crosscheck as check

    monkeypatch.setattr(check, "MIN_QUOTES", 1)
    day = dt.date(2026, 11, 16)
    twse = {"tables": [{"fields": ["證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額", "開盤價", "最高價",
                                   "最低價", "收盤價"],
                        "data": [["2330", "台積電", "1,000", "1", "1", "10.00", "11.00", "9.00", "10.00"]]}]}
    tpex = {"tables": [{"fields": ["代號", "名稱", "收盤", "漲跌", "開盤", "最高", "最低", "成交股數"],
                        "data": [["6488", "環球晶", "5.00", "0", "5.00", "5.00", "5.00", "1,000"]]}]}
    cache = tmp_path / check.CACHE_REL
    cache.mkdir(parents=True)
    broken = cache / f"twse-{day.isoformat()}.json"
    broken.write_text('{"tables": [', encoding="utf-8")      # 寫到一半中斷
    calls = []

    def fetch(url, **kw):
        calls.append(url)
        return twse if "twse.com.tw" in url else tpex

    quotes = check.load_market_quotes(tmp_path, day, fetcher=fetch, now=dt.datetime(2026, 11, 17, 9, tzinfo=TZ))
    assert set(quotes) == {"2330", "6488"} and len(calls) == 2
    assert json.loads(broken.read_text(encoding="utf-8")) == twse


# ---- 免費來源：金鑰要從 --root 的 .env 讀 ------------------------------------

def test_collectors_read_the_key_from_the_given_root_not_the_working_directory(tmp_path: Path, monkeypatch):
    """從別的目錄執行（例如工作樹）時，不能因為讀不到金鑰就回報「沒有金鑰、略過」。"""
    from bot.free_sources.collect_massive import collect_massive

    root, elsewhere = tmp_path / "project", tmp_path / "elsewhere"
    root.mkdir()
    elsewhere.mkdir()
    (root / ".env").write_text("MASSIVE_API_KEY=test-key-not-real\n", encoding="utf-8")
    monkeypatch.delenv("MASSIVE_API_KEY", raising=False)
    monkeypatch.chdir(elsewhere)
    assert collect_massive(root, dry_run=True)["status"] == "dry_run"
    assert collect_massive(elsewhere, dry_run=True)["status"] == "skipped"
