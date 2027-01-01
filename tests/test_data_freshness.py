import datetime as dt
import json
import sqlite3
from types import SimpleNamespace

from bot import data_freshness as fresh

TZ = dt.timezone(dt.timedelta(hours=8))


def test_expected_market_date_and_weekday_lag():
    tuesday_night = dt.datetime(2026, 11, 17, 1, tzinfo=TZ)
    assert fresh.expected_market_date(tuesday_night) == dt.date(2026, 11, 16)
    assert fresh.expected_market_date(dt.datetime(2026, 11, 17, 17, tzinfo=TZ)) == dt.date(2026, 11, 17)
    assert fresh.expected_market_date(dt.datetime(2026, 11, 15, 12, tzinfo=TZ)) == dt.date(2026, 11, 13)   # 週日
    assert fresh.expected_market_date(dt.datetime(2026, 11, 16, 9, tzinfo=TZ)) == dt.date(2026, 11, 13)    # 週一盤前
    assert fresh.weekday_lag("2026-11-16", dt.date(2026, 11, 16)) == 0
    assert fresh.weekday_lag("2026-11-11", dt.date(2026, 11, 16)) == 3      # 跨週末只算工作日
    assert fresh.weekday_lag("not a date", dt.date(2026, 11, 16)) is None


def _project(tmp_path, prices, *, heartbeat, jobs=None):
    data = tmp_path / "data"
    (data / "news").mkdir(parents=True)
    con = sqlite3.connect(data / "stock.db")
    con.execute("CREATE TABLE price_history (symbol TEXT, date TEXT)")
    con.execute("CREATE TABLE valuation_daily (symbol TEXT, as_of TEXT)")
    con.execute("CREATE TABLE monthly_revenue (symbol TEXT, year_month TEXT)")
    con.executemany("INSERT INTO price_history VALUES (?, ?)", prices)
    con.execute("INSERT INTO valuation_daily VALUES ('2330', '2026-11-16')")
    con.execute("INSERT INTO monthly_revenue VALUES ('2330', '2026-10')")
    con.commit()
    con.close()
    (data / "scheduler_status.json").write_text(json.dumps({"heartbeat_at": heartbeat, "jobs": jobs or {}}), encoding="utf-8")
    (data / "news/news_2026-11-17.json").write_text(json.dumps(
        {"items": [{"published_at": "2026-11-16T21:00:00+08:00"}]}), encoding="utf-8")
    (data / "news/rss_2026-11-17.json").write_text(json.dumps(
        {"feeds_total": 10, "feeds_seen": 10, "feeds_ok": 9, "total_items": 50, "collected_at": "2026-11-17T00:30:00+08:00"}), encoding="utf-8")
    for name in ("chips/2026-11-16", "macro"):
        (data / name).mkdir(parents=True)
    (data / "macro/macro_2026-11-16.json").write_text("{}", encoding="utf-8")
    return tmp_path


def _by_name(report):
    return {c["name"]: c for c in report["checks"]}


def test_stale_extended_prices_and_blocked_jobs_are_reported(tmp_path, monkeypatch):
    from bot import active_etf, daily_collection
    now = dt.datetime(2026, 11, 17, 1, tzinfo=TZ)
    root = _project(tmp_path, [("2330", "2026-11-16"), ("A", "2026-11-16"), ("B", "2026-11-11")],
                    heartbeat="2026-11-17T00:59:00+08:00",
                    jobs={"research": {"state": "blocked", "last_success_at": "2026-10-16T09:26:16+08:00"},
                          "macro": {"state": "succeeded"},
                          "nextday_draft": {"state": "interrupted", "finished_at": "2026-10-13T04:02:47+08:00"}})
    monkeypatch.setattr(daily_collection, "extended_price_symbols", lambda r: ["A", "B", "C"])
    monkeypatch.setattr(active_etf, "load_active_etfs", lambda r: [SimpleNamespace(symbol=s) for s in ("E1", "E2", "M1")])
    holdings = {"E1": [dt.date(2026, 11, 16)], "E2": [dt.date(2026, 11, 6), dt.date(2026, 11, 5)],
                "M1": [dt.date(2026, 10, 31), dt.date(2026, 9, 30)]}      # M1 每月揭露一次，不算過期
    monkeypatch.setattr(active_etf, "list_holdings_dates", lambda symbol, r: holdings[symbol])
    report = fresh.check_data_freshness(root, settings=SimpleNamespace(symbols=["2330"]), now=now)
    checks = _by_name(report)
    assert report["status"] == "fail" and report["expected_market_date"] == "2026-11-16"
    assert checks["排程器心跳"]["status"] == "ok" and checks["日 K（主要追蹤）"]["status"] == "ok"
    extended = checks["日 K（ETF、ETF 持股、回測名單）"]
    assert extended["status"] == "fail" and extended["extra"]["behind"] == ["B", "C"]
    assert checks["排程工作"]["status"] == "warn" and "research" in checks["排程工作"]["detail"]
    assert "macro" not in checks["排程工作"]["detail"]
    assert "nextday_draft：" not in checks["排程工作"]["detail"] and "視為已停用：nextday_draft" in checks["排程工作"]["detail"]
    assert checks["ETF 持股"]["status"] == "warn" and "E2" in checks["ETF 持股"]["detail"]
    assert "M1" not in checks["ETF 持股"]["detail"] and "2/3" in checks["ETF 持股"]["detail"]
    assert checks["月營收"]["status"] == "ok" and checks["RSS 存檔"]["status"] == "ok"
    assert checks["籌碼（三大法人、融資券）"]["status"] == "ok"
    assert any("落後" in line for line in fresh.format_report(report))


def test_dead_scheduler_and_missing_data_fail(tmp_path, monkeypatch):
    from bot import active_etf, daily_collection
    now = dt.datetime(2026, 11, 20, 18, tzinfo=TZ)
    root = _project(tmp_path, [("2330", "2026-11-16")], heartbeat="2026-11-17T00:59:00+08:00")
    monkeypatch.setattr(daily_collection, "extended_price_symbols", lambda r: [])
    monkeypatch.setattr(active_etf, "load_active_etfs", lambda r: [])
    checks = _by_name(fresh.check_data_freshness(root, settings=SimpleNamespace(symbols=["2330"]), now=now))
    assert checks["排程器心跳"]["status"] == "fail"
    assert checks["日 K（主要追蹤）"]["status"] == "fail" and checks["日 K（主要追蹤）"]["extra"]["lag"] == 4
    assert checks["新聞（鉅亨）"]["status"] == "fail" and checks["RSS 存檔"]["status"] == "fail"
    assert checks["月營收"]["status"] == "ok"      # 20 日已過公布期限，10 月資料已有


def test_collection_status_separates_advisory_from_blocking(tmp_path):
    now = dt.datetime(2026, 11, 17, 12, tzinfo=TZ)
    assert fresh._collection(tmp_path, now)["status"] == fresh.WARN          # 中午還沒有紀錄
    assert fresh._collection(tmp_path, now.replace(hour=3))["status"] == fresh.INFO
    folder = tmp_path / "data/daily_research/2026-11-17"
    folder.mkdir(parents=True)
    status = folder / "status.json"
    advisory = "macro: source_date_status=mixed"
    status.write_text(json.dumps({
        "attempts": 3, "collection_complete": False, "official_complete": True,
        "collection_errors": [], "collection_warnings": [advisory, "chips: 1 個焦點標的沒有可用交易日資料"],
        "collection_advisory_warnings": [advisory]}), encoding="utf-8")
    check = fresh._collection(tmp_path, now)
    assert check["status"] == fresh.WARN
    assert check["extra"]["blocking_warnings"] == ["chips: 1 個焦點標的沒有可用交易日資料"]
    assert "已嘗試 3 次" in check["detail"]
    status.write_text(json.dumps({
        "collection_complete": True, "official_complete": True, "collected_at": "2026-11-17T11:00:00+08:00",
        "collection_warnings": [advisory], "collection_advisory_warnings": [advisory]}), encoding="utf-8")
    check = fresh._collection(tmp_path, now)
    assert check["status"] == fresh.OK and "1 則只需註明限制" in check["detail"]


def _finmind_report(root, day, **fields):
    folder = root / "data/reports"
    folder.mkdir(parents=True, exist_ok=True)
    body = {"status": "ok", "source": "FinMind", "summary": {"total": 9, "match": 9, "mismatch": 0, "db_missing": 0}}
    body.update(fields)
    (folder / f"finmind_crosscheck_{day}.json").write_text(json.dumps(body), encoding="utf-8")


def test_finmind_crosscheck_check_states(tmp_path):
    now = dt.datetime(2026, 11, 24, 10, tzinfo=TZ)
    assert fresh._finmind_crosscheck(tmp_path, now)["status"] == "info"
    _finmind_report(tmp_path, "2026-11-24")
    ok = fresh._finmind_crosscheck(tmp_path, now)
    assert ok["status"] == "ok" and "FinMind" in ok["detail"] and "不適用" not in ok["detail"]
    # 金融業沒有營業利益率這類項目不算不一致，要寫清楚（2027-01-01「核對 120 項，一致 82 項」）
    _finmind_report(tmp_path, "2026-11-24", summary={"total": 120, "match": 82, "mismatch": 0, "db_missing": 0,
                                                     "not_applicable": 38})
    ok = fresh._finmind_crosscheck(tmp_path, now)
    assert ok["status"] == "ok" and "不適用或無法比對 38 項（不是不一致）" in ok["detail"]
    _finmind_report(tmp_path, "2026-11-24")
    _finmind_report(tmp_path, "2026-11-24", status="skipped")
    assert fresh._finmind_crosscheck(tmp_path, now)["status"] == "info"
    _finmind_report(tmp_path, "2026-11-24", status="quota_exceeded")
    assert fresh._finmind_crosscheck(tmp_path, now)["status"] == "warn"


def test_finmind_crosscheck_check_flags_mismatch_missing_and_stale(tmp_path):
    now = dt.datetime(2026, 11, 24, 10, tzinfo=TZ)
    _finmind_report(tmp_path, "2026-11-24",
                    summary={"total": 9, "match": 7, "mismatch": 1, "db_missing": 1},
                    items=[{"symbol": "2330", "period": "2026Q3", "field": "eps", "status": "mismatch"}])
    bad = fresh._finmind_crosscheck(tmp_path, now)
    assert bad["status"] == "warn" and "2330 2026Q3 eps" in bad["detail"] and "缺資料" in bad["detail"]
    _finmind_report(tmp_path, "2026-11-19")      # 比 11-24 舊，但取最新的一份（11-24）
    assert fresh._finmind_crosscheck(tmp_path, now)["status"] == "warn"
    old = tmp_path / "old"
    _finmind_report(old, "2026-11-18")
    stale = fresh._finmind_crosscheck(old, now)
    assert stale["status"] == "warn" and "沒更新" in stale["detail"]


def test_finmind_crosscheck_check_does_not_change_overall_without_report(tmp_path, monkeypatch):
    from bot import active_etf, daily_collection
    now = dt.datetime(2026, 11, 17, 1, tzinfo=TZ)
    root = _project(tmp_path, [("2330", "2026-11-16")], heartbeat="2026-11-17T00:59:00+08:00")
    monkeypatch.setattr(daily_collection, "extended_price_symbols", lambda r: [])
    monkeypatch.setattr(active_etf, "load_active_etfs", lambda r: [])
    checks = _by_name(fresh.check_data_freshness(root, settings=SimpleNamespace(symbols=["2330"]), now=now))
    assert checks["FinMind 交叉核對"]["status"] == "info"


def test_finmind_crosscheck_check_warns_outstanding(tmp_path):
    now = dt.datetime(2026, 11, 24, 22, tzinfo=TZ)
    _finmind_report(tmp_path, "2026-11-24",
                    outstanding=[{"symbol": "1514", "checked": "2026-11-23", "mismatch": 0, "db_missing": 6}])
    check = fresh._finmind_crosscheck(tmp_path, now)
    assert check["status"] == "warn" and "1514" in check["detail"] and check["extra"]["outstanding"] == 1


def _etf_check(monkeypatch, holdings, now):
    from bot import active_etf
    monkeypatch.setattr(active_etf, "load_tracked_etfs", lambda r: [SimpleNamespace(symbol=s) for s in holdings])
    monkeypatch.setattr(active_etf, "list_holdings_dates", lambda symbol, r: holdings[symbol])
    return fresh._etf_holdings(None, now)


def test_etf_holdings_compares_daily_etfs_with_peers(monkeypatch):
    now = dt.datetime(2026, 11, 25, 21, tzinfo=TZ)                        # 週三 21 點，預期日 11-25
    day = lambda d: dt.date(2026, 11, d)
    holdings = {"E1": [day(25), day(24)], "E2": [day(25), day(24)],
                "LATE": [day(23), day(20)],                              # 投信固定晚兩個交易日揭露
                "M1": [dt.date(2026, 10, 31), dt.date(2026, 9, 30)]}     # 每月揭露
    check = _etf_check(monkeypatch, holdings, now)
    assert check["status"] == "ok" and "4/4" in check["detail"] and "2026-11-25" in check["detail"]
    holdings["LATE"] = [day(20), day(19)]                                 # 落後參考日 3 個工作日
    check = _etf_check(monkeypatch, holdings, now)
    assert check["status"] == "warn" and "LATE（2026-11-20）" in check["detail"] and "M1" not in check["detail"]


def test_etf_holdings_warns_when_every_daily_etf_stops(monkeypatch):
    now = dt.datetime(2026, 11, 25, 21, tzinfo=TZ)
    old = [dt.date(2026, 11, 20), dt.date(2026, 11, 19)]                  # 落後預期日 3 個工作日
    check = _etf_check(monkeypatch, {"E1": old, "E2": old, "M1": [dt.date(2026, 10, 31), dt.date(2026, 9, 30)]}, now)
    assert check["status"] == "fail" and "E1" in check["detail"] and "E2" in check["detail"]
    assert "可能全部停更" in check["detail"] and "2026-11-20" in check["detail"] and "M1" not in check["detail"]


def test_etf_holdings_monthly_rule_unchanged(monkeypatch):
    now = dt.datetime(2026, 11, 25, 21, tzinfo=TZ)
    daily = [dt.date(2026, 11, 25), dt.date(2026, 11, 24)]
    ok = _etf_check(monkeypatch, {"E1": daily, "M1": [dt.date(2026, 10, 31), dt.date(2026, 9, 30)]}, now)
    assert ok["status"] == "ok"
    stale = _etf_check(monkeypatch, {"E1": daily, "M1": [dt.date(2026, 10, 1), dt.date(2026, 9, 1)]}, now)
    assert stale["status"] == "warn" and "M1（2026-10-01）" in stale["detail"]


def test_shareholding_check_states(tmp_path):
    from bot.stock_db import StockDB
    now = dt.datetime(2026, 12, 8, 18, tzinfo=TZ)
    (tmp_path / "data").mkdir()
    assert fresh._shareholding(tmp_path, now)["status"] == "info"
    db = StockDB.open(root=tmp_path)
    try:
        assert fresh._shareholding(tmp_path, now)["status"] == "warn"      # 表在但沒有資料
        db.conn.execute("INSERT INTO shareholding_distribution (symbol, data_date, level, holders, shares, pct) "
                        "VALUES ('2002', '2026-12-04', 17, 1, 1, 100)")
        db.conn.commit()
    finally:
        db.close()
    assert fresh._shareholding(tmp_path, now)["status"] == "ok"
    assert fresh._shareholding(tmp_path, dt.datetime(2026, 12, 15, tzinfo=TZ))["status"] == "warn"
    assert fresh._shareholding(tmp_path, dt.datetime(2026, 12, 25, tzinfo=TZ))["status"] == "fail"


def _job_check(tmp_path, jobs, now, *, settings=None, config=None):
    (tmp_path / "data").mkdir(exist_ok=True)
    status = {"heartbeat_at": now.isoformat(), "jobs": jobs, "run_once": True}
    if config:
        status["config"] = config
    (tmp_path / "data/scheduler_status.json").write_text(json.dumps(status), encoding="utf-8")
    return {c["name"]: c for c in fresh._scheduler(tmp_path, now, settings)}["排程工作"]


def _real_settings():
    from bot.config import Settings
    return Settings(symbols=["2330"], scheduler_daily_all_enabled=True, _env_file=None)


def test_job_definitions_come_from_the_scheduler(tmp_path):
    defs = fresh._job_definitions(tmp_path, _real_settings())
    assert defs["research"] == (30, False) and defs["daily_inputs"] == (5, False)   # 每天都跑
    assert defs["overnight_brief"] == (1440, True)                                    # 只在平日的時段跑
    assert defs["macro"][1] is True                                                   # 只在盤中跑
    assert "intraday" not in defs                                                     # 預設停用
    assert fresh._job_definitions(tmp_path, SimpleNamespace(symbols=["2330"])) is None
    assert fresh.stale_success_hours(30, False) == 3 * 24
    assert fresh.stale_success_hours(1440, True) == 10 * 24
    assert fresh.stale_success_hours(7 * 1440, False) == 21 * 24                      # 間隔長的用間隔的倍數


def test_running_job_without_recent_success_is_warned(tmp_path):
    now = dt.datetime(2026, 12, 11, 10, tzinfo=TZ)          # 週五
    jobs = {"research": {"state": "running", "started_at": "2026-12-11T09:50:00+08:00", "finished_at": "",
                         "last_success_at": "2026-10-16T09:26:16+08:00"},
            "daily_inputs": {"state": "succeeded", "finished_at": "2026-12-11T09:55:00+08:00",
                             "last_success_at": "2026-12-11T09:55:00+08:00"}}
    check = _job_check(tmp_path, jobs, now, settings=_real_settings())
    assert check["status"] == "warn"
    assert "research：已 56 天沒有成功（最後成功 2026-10-16T09:26:16+08:00" in check["detail"]
    assert "daily_inputs" not in check["detail"]
    # 設定讀不到工作定義時也要抓得到（用最寬的門檻）
    loose = _job_check(tmp_path, jobs, now, settings=SimpleNamespace(symbols=[]))
    assert loose["status"] == "warn" and "research：已 56 天沒有成功" in loose["detail"]


def test_weekday_jobs_are_not_warned_after_weekend_or_long_holiday(tmp_path):
    settings = _real_settings()
    friday = "2026-12-04T08:01:00+08:00"
    jobs = {"overnight_brief": {"state": "succeeded", "finished_at": friday, "last_success_at": friday},
            "research": {"state": "succeeded", "finished_at": "2026-12-06T23:00:00+08:00",
                         "last_success_at": "2026-12-06T23:00:00+08:00"}}
    monday = dt.datetime(2026, 12, 7, 7, 30, tzinfo=TZ)
    assert _job_check(tmp_path, jobs, monday, settings=settings)["status"] == "ok"
    after_holiday = dt.datetime(2026, 12, 13, 12, tzinfo=TZ)                 # 9 天沒跑（長假）
    check = _job_check(tmp_path, {"overnight_brief": jobs["overnight_brief"]}, after_holiday, settings=settings)
    assert check["status"] == "ok"
    too_long = dt.datetime(2026, 12, 15, 12, tzinfo=TZ)                      # 超過 10 天
    check = _job_check(tmp_path, {"overnight_brief": jobs["overnight_brief"]}, too_long, settings=settings)
    assert check["status"] == "warn" and "overnight_brief：已 11 天沒有成功" in check["detail"]


def test_never_succeeded_job_is_warned_once_enabled_long_enough(tmp_path):
    settings = _real_settings()
    now = dt.datetime(2026, 12, 11, 10, tzinfo=TZ)
    jobs = {"research": {"state": "running", "started_at": "2026-12-11T09:50:00+08:00", "finished_at": ""}}
    fresh_start = {"started_at": "2026-12-10T09:00:00+08:00"}
    assert _job_check(tmp_path, jobs, now, settings=settings, config=fresh_start)["status"] == "ok"
    old_start = {"started_at": "2026-12-05T09:00:00+08:00"}
    check = _job_check(tmp_path, jobs, now, settings=settings, config=old_start)
    assert check["status"] == "warn" and "research：啟用後沒有成功過" in check["detail"]
    assert "collection：啟用後沒有成功過" in check["detail"]     # 狀態檔裡完全沒有紀錄的啟用工作也算
    assert "overnight_brief" not in check["detail"]              # 平日工作門檻 10 天，還沒到
    # 舊版排程器的狀態檔沒有啟動時間：無從判斷，不警告
    assert _job_check(tmp_path, jobs, now, settings=settings)["status"] == "ok"


def test_stale_check_leaves_failed_and_retired_jobs_to_existing_handling(tmp_path):
    now = dt.datetime(2026, 12, 11, 10, tzinfo=TZ)
    jobs = {"research": {"state": "blocked", "finished_at": "2026-12-11T09:00:00+08:00",
                         "last_success_at": "2026-10-16T09:26:16+08:00"},
            "overnight_brief": {"state": "interrupted", "finished_at": "2026-10-13T04:02:47+08:00"},
            "macro": {"state": "succeeded"}}
    check = _job_check(tmp_path, jobs, now, settings=_real_settings())
    assert check["detail"].count("research：") == 1 and "research：blocked" in check["detail"]
    assert "overnight_brief：" not in check["detail"] and "視為已停用：overnight_brief" in check["detail"]
    assert "macro" not in check["detail"]


def test_model_check_shows_the_billing_reason(tmp_path):
    now = dt.datetime(2026, 12, 11, 9, 0, tzinfo=TZ)
    (tmp_path / "data").mkdir()
    (tmp_path / "data/llm_availability.json").write_text(json.dumps({
        "status": "blocked", "error_kind": "billing", "next_retry_at": now.timestamp() + 3600,
        "reason": "餘額或帳單問題，需要人工處理：billing: HTTP 400: Your credit balance is too low"}),
        encoding="utf-8")
    check = fresh._model(tmp_path, now)
    assert check["status"] == "warn"
    assert "被擋：餘額或帳單問題，需要人工處理" in check["detail"] and "2026-12-11T10:00" in check["detail"]


def test_disk_space_check_grades_by_free_space(tmp_path, monkeypatch):
    def free(gb):
        monkeypatch.setattr(fresh, "disk_free_bytes", lambda root: int(gb * 1e9))
        return fresh._disk(tmp_path)
    ok = free(25.8)
    assert ok["status"] == "ok" and "25.8 GB" in ok["detail"] and ok["extra"]["free_gb"] == 25.8
    low = free(19.9)
    assert low["status"] == "warn" and "低於 20 GB" in low["detail"] and "data/ticks" in low["detail"]
    assert free(4.0)["status"] == "fail"
    monkeypatch.setattr(fresh, "disk_free_bytes", lambda root: 10 ** 9)
    report = fresh.check_data_freshness(tmp_path, settings=SimpleNamespace(symbols=["2330"]))
    assert report["status"] == "fail" and report["checks"][-1]["name"] == "磁碟空間"


def test_extended_prices_are_not_late_before_the_close_deadline(tmp_path, monkeypatch):
    """2026-12-24 15:23：主要標的已有當天日 K，擴充名單還在分批更新，不是異常；過了期限才是。"""
    from bot import daily_collection
    root = _project(tmp_path, [("2330", "2026-11-17"), ("A", "2026-11-17"), ("B", "2026-11-16"), ("C", "2026-11-16"),
                               ("GONE", "2020-12-23")], heartbeat="2026-11-17T15:20:00+08:00")
    monkeypatch.setattr(daily_collection, "extended_price_symbols", lambda r: ["A", "B", "C", "GONE"])
    settings = SimpleNamespace(symbols=["2330"])

    def check(hour, minute):
        report = fresh.check_data_freshness(root, settings=settings, now=dt.datetime(2026, 11, 17, hour, minute, tzinfo=TZ))
        return _by_name(report)["日 K（ETF、ETF 持股、回測名單）"]

    during = check(15, 23)
    assert during["status"] == "ok" and during["extra"]["behind"] == []
    assert "3/3 檔" in during["detail"] and "不計入：GONE" in during["detail"]
    late = check(18, 0)
    assert late["status"] == "fail" and late["extra"]["behind"] == ["B", "C"]
    assert late["extra"]["retired"] == ["GONE"]

    def collected(finished_at, fetched=("A",)):
        path = root / "data/daily_research/2026-11-17/daily-inputs.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"finished_at": finished_at, "extended": {
            "target_date": "2026-11-17", "fetched": list(fetched), "pending": ["B", "C"]}}), encoding="utf-8")

    collected("2026-11-17T16:00:00+08:00")      # 12-23 到 16:1x 才補齊：過了期限但還在進行，不算異常
    running = check(16, 5)
    assert running["status"] == "ok" and "剩 2 檔" in running["detail"]
    assert check(16, 45)["status"] == "fail"    # 收集停住
    collected("2026-11-17T16:00:00+08:00", fetched=())
    assert check(16, 5)["status"] == "fail"     # 最近一輪一檔都沒抓到


def test_market_holidays_are_not_expected_sessions(tmp_path):
    """12-25（週五）休市：12-28 期限前的標準是 12-24，休市日也不算落後的天數。"""
    closed = {dt.date(2026, 12, 25)}
    assert fresh.expected_market_date(dt.datetime(2026, 12, 28, 15, 32, tzinfo=TZ), closed=closed) == dt.date(2026, 12, 24)
    assert fresh.expected_market_date(dt.datetime(2026, 12, 25, 20, tzinfo=TZ), closed=closed) == dt.date(2026, 12, 24)
    assert fresh.expected_market_date(dt.datetime(2026, 12, 28, 16, 5, tzinfo=TZ), closed=closed) == dt.date(2026, 12, 28)
    assert fresh.weekday_lag("2026-12-24", dt.date(2026, 12, 28), closed) == 1

    (tmp_path / "config").mkdir()
    (tmp_path / "config/market_holidays.json").write_text(json.dumps({"closed": ["2026-12-25"]}), encoding="utf-8")
    prices = [("2330", "2026-12-28"), ("0050", "2026-12-28")] + [(f"9{i:03d}", "2026-12-24") for i in range(8)]
    _project(tmp_path, prices, heartbeat="2026-12-28T15:31:00+08:00")
    checks = fresh._prices(tmp_path, dt.datetime(2026, 12, 28, 15, 32, tzinfo=TZ), ["2330"],
                           ["0050"] + [f"9{i:03d}" for i in range(8)])
    extended = next(c for c in checks if c["name"].startswith("日 K（ETF"))
    assert extended["status"] == fresh.OK and "9/9 檔已到 2026-12-24" in extended["detail"]
