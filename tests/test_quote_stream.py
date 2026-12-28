"""永豐串流行情服務（bot.quote_stream）：全部用假的券商物件與假時鐘，不登入、不連線。"""
import datetime as dt
import json
import time
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from bot import quote_stream as qs
from bot.quotes import QuoteService
from bot.runtime_state import FileLock, atomic_json

TW = ZoneInfo("Asia/Taipei")
DAY = dt.date(2026, 12, 16)  # 星期三


def at(h, m, s=0):
    return dt.datetime.combine(DAY, dt.time(h, m, s), tzinfo=TW)


def tick(code, when, close, total=100, **kw):
    base = dict(code=code, datetime=when.replace(tzinfo=None), close=Decimal(str(close)), volume=1,
                amount=Decimal("1000"), total_volume=total, total_amount=Decimal("100000"),
                open=Decimal(str(close)), high=Decimal(str(close)), low=Decimal(str(close)), tick_type=1,
                simtrade=False, intraday_odd=False, suspend=False)
    base.update(kw)
    return SimpleNamespace(**base)


def bidask(code, when, bid, ask, **kw):
    base = dict(code=code, datetime=when.replace(tzinfo=None), bid_price=[Decimal(str(bid))], bid_volume=[5],
                ask_price=[Decimal(str(ask))], ask_volume=[7], simtrade=False, intraday_odd=False, suspend=False)
    base.update(kw)
    return SimpleNamespace(**base)


class FakeApi:
    """只有行情介面；任何下單屬性都不存在，被呼叫就會 AttributeError。"""
    instances = []

    def __init__(self, fail_login=False, missing=()):
        self.fail_login, self.calls, self.cb = fail_login, [], {}
        contracts = _Contracts(missing)
        self.Contracts = SimpleNamespace(Stocks=contracts)
        self.quote = SimpleNamespace(subscribe=lambda c, quote_type, version: self.calls.append((c.code, quote_type)),
                                     on_event=lambda fn: self.cb.__setitem__("event", fn))
        FakeApi.instances.append(self)

    def login(self):
        if self.fail_login:
            raise TimeoutError("secret-token-in-message")

    def on_tick_stk_v1(self):
        return lambda fn: self.cb.__setitem__("tick", fn)

    def on_bidask_stk_v1(self):
        return lambda fn: self.cb.__setitem__("bidask", fn)

    def logout(self):
        self.calls.append(("logout", ""))


class _Contracts:
    def __init__(self, missing):
        self.missing = set(missing)

    def __getitem__(self, code):
        if code in self.missing:
            return None
        return SimpleNamespace(code=code, name="名" + code, reference=Decimal("100"), limit_up=Decimal("110"),
                               limit_down=Decimal("90"), exchange=SimpleNamespace(value="TSE"))


class Clock:
    """sleep 會把時鐘往前推，並在指定的時間點把事件送進目前的假券商。"""

    def __init__(self, start, script=()):
        self.t, self.script = start, sorted(script, key=lambda item: item[0])

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += dt.timedelta(seconds=seconds)
        while self.script and self.script[0][0] <= self.t:
            _, kind, event = self.script.pop(0)
            FakeApi.instances[-1].cb[kind]("TSE", event)


@pytest.fixture(autouse=True)
def _reset():
    FakeApi.instances.clear()
    yield


def test_plan_gives_ticks_first_then_bidask_within_limit():
    plan = qs.plan_subscriptions([str(i) for i in range(130)] + ["0", " "], limit=200)
    assert len(plan["tick"]) == 130 and plan["bidask"] == [str(i) for i in range(70)] and plan["dropped"] == []
    plan = qs.plan_subscriptions([str(i) for i in range(205)], limit=200)
    assert len(plan["tick"]) == 200 and plan["bidask"] == [] and plan["dropped"] == ["200", "201", "202", "203", "204"]
    assert qs.plan_subscriptions(["1", "2"], bidask=False)["bidask"] == []


def test_load_symbols_order_holdings_before_watchlist_before_config(tmp_path):
    atomic_json(tmp_path / "data" / "smile_watch" / "holdings.json", {"holdings": [{"symbol": "2002"}, {"x": 1}]}) \
        if (tmp_path / "data" / "smile_watch").mkdir(parents=True) is None else None
    (tmp_path / "config").mkdir()
    atomic_json(tmp_path / "config" / "smile_watch.json", {"targets": [{"symbol": "1514"}, {"symbol": "2002"}]})
    atomic_json(tmp_path / "config" / "quote_stream.json", {"symbols": ["0050", 1101, True], "bidask": False})
    assert qs.load_symbols(tmp_path, ["6488"]) == (["6488", "2002", "1514", "0050", "1101"], False)
    (tmp_path / "config" / "quote_stream.json").write_text("{broken", encoding="utf-8")
    assert qs.load_symbols(tmp_path) == (["2002", "1514"], True)


def test_state_builds_quote_and_flags_trial_and_ignores_odd_lots():
    state = qs.StreamState({"2002": {"name": "中鋼", "reference": "17.5", "limit_up": "19.25", "limit_down": "15.75"}})
    assert state.quote("2002") is None
    received = at(9, 1, 1)
    assert state.apply(qs.event_row("bidask", bidask("2002", at(9, 1, 0), "17.55", "17.6"), received), received)
    mid = state.quote("2002")
    assert mid["price_basis"] == "bid_ask_mid" and mid["price"] == 17.575 and mid["source"] == "sinopac_stream"
    assert state.apply(qs.event_row("tick", tick("2002", at(9, 1, 0), "17.6", total=321), received), received)
    later = at(9, 2, 30)
    state.apply(qs.event_row("bidask", bidask("2002", at(9, 2, 29), "17.6", "17.65"), later), later)
    q = state.quote("2002")
    assert (q["price"], q["price_basis"], q["best_bid"], q["best_ask"]) == (17.6, "last_trade", 17.6, 17.65)
    assert q["quote_time"] == "09:02:29" and q["trade_time"] == "09:01:00" and q["volume"] == 321
    assert q["prev_close"] == 17.5 and q["pct_chg"] == 0.57 and q["limit_up"] == 19.25 and q["mis_trial"] is False
    odd = qs.event_row("tick", tick("2002", at(9, 3), "99", intraday_odd=True), at(9, 3))
    assert state.apply(odd, at(9, 3)) is False and state.quote("2002")["price"] == 17.6
    trial = qs.event_row("tick", tick("2002", at(13, 26), "17.7", simtrade=True), at(13, 26))
    state.apply(trial, at(13, 26))
    assert state.quote("2002")["mis_trial"] is True
    stats = state.stats()
    assert stats["ticks"] == 2 and stats["bidasks"] == 2 and stats["ignored"] == 1
    assert stats["latency_max_seconds"] == 1.0 and stats["longest_gap_seconds"] == 89.0


def test_run_archives_in_observed_stream_format_and_publishes_state(tmp_path):
    clock = Clock(at(9, 0), [(at(9, 0, 2), "bidask", bidask("2002", at(9, 0, 1), "17.55", "17.6")),
                             (at(9, 0, 3), "tick", tick("2002", at(9, 0, 2), "17.6")),
                             (at(9, 0, 4), "tick", tick("0050", at(9, 0, 4), "92.5"))])
    seen = []
    real_sleep = clock.sleep

    def sleep(seconds):
        real_sleep(seconds)
        seen.append(json.loads((tmp_path / qs.STATE_REL).read_text(encoding="utf-8")))

    summary = qs.run(tmp_path, symbols=["2002", "0050", "9999"], until=at(9, 0, 6), serve_quotes=True,
                     api_factory=lambda: FakeApi(missing=["9999"]), now=clock.now, sleep=sleep)
    api = FakeApi.instances[0]
    assert [c for c in api.calls if c[0] != "logout"] == [("2002", "tick"), ("0050", "tick"),
                                                           ("2002", "bidask"), ("0050", "bidask")]
    assert api.calls[-1] == ("logout", "") and len(FakeApi.instances) == 1
    assert summary["ticks"] == 2 and summary["bidasks"] == 1 and summary["reconnects"] == 0
    assert summary["failed"] == ["9999:tick:KeyError", "9999:bidask:KeyError"] and summary["orders_sent"] == 0
    assert summary["archive"] == {"written": 3, "errors": 0}
    rows = list(qs.read_day(tmp_path, DAY.isoformat(), "2002"))
    assert [r["kind"] for r in rows] == ["bidask", "tick"]
    assert set(rows[1]) == {"kind", "received_at", "payload"} and rows[1]["payload"]["close"] == "17.6"
    assert rows[1]["payload"]["datetime"] == "2026-12-16 09:00:02.000000" and rows[1]["payload"]["simtrade"] is False
    live = seen[-1]
    assert live["connected"] and live["serve_quotes"] and live["quotes"]["2002"]["price"] == 17.6
    assert live["subscribed"] == {"tick": 2, "bidask": 2} and live["orders_sent"] == 0
    final = json.loads((tmp_path / qs.STATE_REL).read_text(encoding="utf-8"))
    assert final["connected"] is False and final["note"] == "已結束"
    assert json.loads((tmp_path / "data" / "ticks" / DAY.isoformat() / "_summary.json").read_text("utf-8"))["ticks"] == 2
    # 活著時報價層讀得到；結束後（connected=False）讀不到
    atomic_json(tmp_path / qs.STATE_REL, live)
    assert set(qs.read_stream_quotes(tmp_path, ["2002", "1101"], at(9, 0, 8))) == {"2002"}
    assert qs.read_stream_quotes(tmp_path, ["2002"], at(9, 0, 30)) == {}            # 心跳太舊
    atomic_json(tmp_path / qs.STATE_REL, {**live, "serve_quotes": False})
    assert qs.read_stream_quotes(tmp_path, ["2002"], at(9, 0, 8)) == {}             # 設定不供價
    assert qs.status(tmp_path, at(9, 0, 8))["running"] is True


def test_stall_during_session_reconnects_and_resubscribes(tmp_path):
    clock = Clock(at(10, 0), [(at(10, 0, 5), "tick", tick("2002", at(10, 0, 5), "17.6"))])
    summary = qs.run(tmp_path, symbols=["2002"], until=at(10, 2, 0), api_factory=FakeApi, now=clock.now,
                     sleep=clock.sleep, stall_seconds=60, archive=False)
    assert summary["reconnects"] == 1 and len(FakeApi.instances) == 2
    assert ("logout", "") in FakeApi.instances[0].calls and ("2002", "tick") in FakeApi.instances[1].calls


def test_quiet_outside_regular_session_does_not_reconnect(tmp_path):
    clock = Clock(at(8, 30))
    summary = qs.run(tmp_path, symbols=["2002"], until=at(8, 35), api_factory=FakeApi, now=clock.now,
                     sleep=clock.sleep, stall_seconds=60, archive=False)
    assert summary["reconnects"] == 0 and len(FakeApi.instances) == 1


def test_login_failure_backs_off_without_leaking_message(tmp_path, caplog):
    attempts = iter([True, True, False])
    clock = Clock(at(9, 0))
    summary = qs.run(tmp_path, symbols=["2002"], until=at(9, 1, 0), now=clock.now, sleep=clock.sleep, archive=False,
                     api_factory=lambda: FakeApi(fail_login=next(attempts, False)))
    assert len(FakeApi.instances) == 3 and summary["login_failures"] == 0   # 第三次成功後歸零
    assert "secret-token" not in caplog.text
    state = json.loads((tmp_path / qs.STATE_REL).read_text(encoding="utf-8"))
    assert "secret-token" not in json.dumps(state)


def test_second_instance_is_refused(tmp_path):
    lock = FileLock(tmp_path / qs.LOCK_REL)
    assert lock.acquire()
    try:
        with pytest.raises(qs.StreamBusy):
            qs.run(tmp_path, symbols=["2002"], until=at(9, 1), api_factory=FakeApi, now=lambda: at(9, 0))
    finally:
        lock.release()
    assert FakeApi.instances == []


def test_compress_old_days_keeps_today_and_stays_readable(tmp_path):
    for day in ("2026-12-15", DAY.isoformat()):
        folder = tmp_path / "data" / "ticks" / day
        folder.mkdir(parents=True)
        (folder / "2002.jsonl").write_text('{"kind": "tick", "payload": {}}\n{broken\n', encoding="utf-8")
    assert qs.compress_old(tmp_path, DAY) == 1
    old = tmp_path / "data" / "ticks" / "2026-12-15"
    assert (old / "2002.jsonl.gz").exists() and not (old / "2002.jsonl").exists()
    assert (tmp_path / "data" / "ticks" / DAY.isoformat() / "2002.jsonl").exists()
    assert list(qs.read_day(tmp_path, "2026-12-15", "2002")) == [{"kind": "tick", "payload": {}}]
    assert list(qs.read_day(tmp_path, "2026-12-15", "nope")) == []


def _stream_quote(when, price=17.6, **kw):
    return {"symbol": "2002", "price": price, "price_basis": "last_trade", "source": "sinopac_stream",
            "quote_date": when.date().isoformat(), "quote_time": when.strftime("%H:%M:%S"),
            "fetched_at": when.isoformat(timespec="seconds"), "mis_trial": False, **kw}


def test_quote_service_prefers_fresh_stream_and_skips_mis(tmp_path):
    now = at(10, 0, 0)
    asked = []

    def mis(symbols):
        asked.append(list(symbols))
        return {s: {"symbol": s, "price": 50.0, "price_basis": "last_trade", "source": "twse_mis",
                    "quote_date": DAY.isoformat(), "quote_time": "09:59:58",
                    "fetched_at": now.isoformat()} for s in symbols}

    service = QuoteService(tmp_path, mis=mis, now=lambda: now, sleep=lambda s: None,
                           stream=lambda symbols, moment: {"2002": _stream_quote(at(9, 59, 59))})
    got = service.get(["2002", "1101"], tier="live")
    assert got["2002"]["source"] == "sinopac_stream" and got["2002"]["quality"] == "live"
    assert got["2002"]["is_trade_price"] is True and got["1101"]["source"] == "twse_mis"
    assert asked == [["1101"]] and service.stats["stream"] == 1
    cache = json.loads((tmp_path / "data" / "quotes" / "cache.json").read_text(encoding="utf-8"))
    assert "2002" not in cache["quotes"]                    # 串流報價不寫進共用快取
    assert service.get(["2002"], tier="live", stream=False)["2002"]["source"] == "twse_mis"


def test_quote_service_leaves_stale_or_broken_stream_to_mis(tmp_path):
    now = at(10, 0, 0)
    mis = lambda symbols: {s: {"symbol": s, "price": 50.0, "price_basis": "last_trade", "source": "twse_mis",  # noqa: E731
                               "quote_date": DAY.isoformat(), "quote_time": "09:59:58",
                               "fetched_at": now.isoformat()} for s in symbols}
    stale = QuoteService(tmp_path, mis=mis, now=lambda: now, sleep=lambda s: None,
                         stream=lambda symbols, moment: {"2002": _stream_quote(at(9, 40))})
    assert stale.get(["2002"])["2002"]["source"] == "twse_mis" and stale.stats["stream"] == 0

    def broken(symbols, moment):
        raise OSError("boom")

    assert QuoteService(tmp_path / "b", mis=mis, now=lambda: now, sleep=lambda s: None,
                        stream=broken).get(["2002"])["2002"]["source"] == "twse_mis"
    trial = QuoteService(tmp_path / "c", mis=mis, now=lambda: now, sleep=lambda s: None,
                         stream=lambda symbols, moment: {"2002": _stream_quote(at(9, 59, 59), mis_trial=True)})
    got = trial.get(["2002"])["2002"]
    assert got["source"] == "sinopac_stream" and got["quality"] == "indicative" and got["is_trial"] is True


def test_scheduler_runs_stream_only_with_config_and_with_its_own_timeout(tmp_path):
    from bot import scheduler
    from tests.test_scheduler import _settings

    def job(**kw):
        sch = scheduler.Scheduler(_settings(**kw), project_root=tmp_path, dry_run=True)
        return next((j for j in sch.jobs if j.name == "quote_stream"), None)

    assert job() is None
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "quote_stream.json").write_text('{"symbols": ["0050"]}', encoding="utf-8")
    assert job(scheduler_quote_stream_enabled=False) is None
    found = job()
    assert found.module == "bot.quote_stream" and found.extra_args == ["--root", str(tmp_path), "--until", "13:35"]
    assert (found.window_start, found.window_end) == (dt.time(8, 30), dt.time(13, 30))
    assert scheduler.QUOTE_STREAM_TIMEOUT_SECONDS > 5 * 3600 + 5 * 60


def test_stream_job_does_not_block_scheduler_restart(tmp_path, monkeypatch):
    from bot.tray import control
    monkeypatch.setattr(control, "running_jobs", lambda root: ["quote_stream", "smile_watch", "research"])
    assert control.blocking_jobs(tmp_path) == ["research"]


def test_module_has_no_order_calls():
    source = (qs.__file__ and open(qs.__file__, encoding="utf-8").read())
    for word in ("place_order", "activate_ca", "cancel_order", "update_order", "simulation=False"):
        assert word not in source


def test_freshness_reports_stream_only_when_configured(tmp_path):
    from bot import data_freshness as fresh
    assert fresh._quote_stream(tmp_path, at(10, 0)) == []
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "quote_stream.json").write_text("{}", encoding="utf-8")
    assert fresh._quote_stream(tmp_path, at(10, 0), SimpleNamespace(scheduler_quote_stream_enabled=False)) == []
    down = fresh._quote_stream(tmp_path, at(10, 0))[0]
    assert down["status"] == fresh.FAIL and "沒有在跑" in down["detail"]     # 盤中漏資料補不回來：要通知
    atomic_json(tmp_path / qs.STATE_REL, {
        "heartbeat": at(10, 0).isoformat(), "connected": True, "subscribed": {"tick": 3, "bidask": 3},
        "reconnects": 0, "archive": {"written": 9, "errors": 0}, "stats": {"ticks": 9, "latency_p95_seconds": 0.4}})
    up = fresh._quote_stream(tmp_path, at(10, 0, 3))[0]
    assert up["status"] == fresh.OK and "tick 3 檔" in up["detail"] and "0.4 秒" in up["detail"]
    # 健康檢查的「現在」取得較早：心跳比它新 6～24 秒是活著，不是異常（2026-12-28 誤報兩次）
    assert fresh._quote_stream(tmp_path, at(9, 59, 36))[0]["status"] == fresh.OK
    assert fresh._quote_stream(tmp_path, at(9, 50))[0]["status"] == fresh.FAIL
    assert fresh._quote_stream(tmp_path, at(10, 5))[0]["status"] == fresh.FAIL
    atomic_json(tmp_path / qs.STATE_REL, {
        "heartbeat": at(10, 0).isoformat(), "connected": True, "subscribed": {"tick": 3, "bidask": 3},
        "archive": {"written": 9, "errors": 2}, "stats": {"ticks": 9}})
    broken = fresh._quote_stream(tmp_path, at(10, 0, 3))[0]
    assert broken["status"] == fresh.FAIL and "存檔寫入失敗 2 次" in broken["detail"]
    atomic_json(tmp_path / qs.STATE_REL, {"heartbeat": at(10, 0).isoformat(), "connected": False,
                                          "note": "盤中連線後沒有收到任何事件（連續第 2 次），可能休市；60 秒後再連線"})
    assert "可能休市" in fresh._quote_stream(tmp_path, at(10, 0, 3))[0]["detail"]
    # 列在休市日曆的平日：盤中不檢查串流（改看最近一天的摘要）
    atomic_json(tmp_path / "config" / "market_holidays.json", {"closed": [DAY.isoformat()]})
    assert fresh._quote_stream(tmp_path, at(10, 0, 3))[0]["status"] == fresh.INFO
    (tmp_path / "config" / "market_holidays.json").unlink()
    assert fresh._quote_stream(tmp_path, at(15, 0))[0]["status"] == fresh.INFO
    atomic_json(tmp_path / "data" / "ticks" / DAY.isoformat() / "_summary.json", {
        "date": DAY.isoformat(), "ticks": 120, "bidasks": 300, "latency_p95_seconds": 0.5, "reconnects": 1,
        "longest_gap_seconds": 12.0, "archive": {"written": 420, "errors": 0}})
    done = fresh._quote_stream(tmp_path, at(15, 0))[0]
    assert done["status"] == fresh.OK and "成交 120 筆" in done["detail"] and done["extra"]["latest"] == DAY.isoformat()
    late = fresh._quote_stream(tmp_path, at(15, 0) + dt.timedelta(days=2))[0]
    assert late["status"] == fresh.WARN and "沒有摘要" in late["detail"]


def test_requests_are_per_day_and_picked_up_mid_session(tmp_path):
    assert qs.request_symbols(tmp_path, ["1101", " ", "1101", "2330"], at(9, 0)) == ["1101", "2330"]
    assert qs.request_symbols(tmp_path, ["1101"], at(9, 1)) == []
    assert qs.load_symbols(tmp_path, ["2002"], today=DAY)[0] == ["2002", "1101", "2330"]
    assert qs.load_symbols(tmp_path, ["2002"], today=DAY + dt.timedelta(days=1))[0] == ["2002"]   # 隔天失效

    clock = Clock(at(10, 0), [(at(10, 0, 40), "tick", tick("1101", at(10, 0, 40), "30"))])
    summary = qs.run(tmp_path, symbols=["2002"], until=at(10, 0, 45), api_factory=FakeApi, now=clock.now,
                     sleep=clock.sleep, archive=False, refresh_seconds=30,
                     refresh=lambda: qs.load_symbols(tmp_path, ["2002"], today=DAY)[0])
    api = FakeApi.instances[0]
    assert len(FakeApi.instances) == 1                      # 加訂不重新登入
    assert [c for c in api.calls if c[0] != "logout"] == [
        ("2002", "tick"), ("2002", "bidask"), ("1101", "tick"), ("2330", "tick"), ("1101", "bidask"), ("2330", "bidask")]
    assert summary["symbols"] == ["2002", "1101", "2330"] and summary["added_during_session"] == 2
    assert summary["counts"]["1101"]["tick"] == 1


def test_full_list_still_leaves_room_for_mid_session_requests(tmp_path):
    # 名單 181 檔加上持股之後，五檔會把 200 個額度用完，盤中登記的代號一檔都加不進去（2026-12-23 發現）。
    plan = qs.plan_subscriptions([str(i) for i in range(183)], limit=200, reserve=10)
    assert len(plan["tick"]) == 183 and plan["bidask"] == [str(i) for i in range(7)] and plan["dropped"] == []
    plan = qs.plan_subscriptions([str(i) for i in range(195)], limit=200, reserve=10)
    assert len(plan["tick"]) == 195 and plan["bidask"] == []           # tick 不受保留額度限制

    base = [str(1000 + i) for i in range(183)]
    qs.request_symbols(tmp_path, ["9001", "9002"], at(9, 0))
    clock = Clock(at(10, 0), [(at(10, 0, 40), "tick", tick("9001", at(10, 0, 40), "30"))])
    summary = qs.run(tmp_path, symbols=base, until=at(10, 0, 45), api_factory=FakeApi, now=clock.now,
                     sleep=clock.sleep, archive=False, refresh_seconds=30,
                     refresh=lambda: qs.load_symbols(tmp_path, base, today=DAY)[0])
    calls = [c for c in FakeApi.instances[0].calls if c[0] != "logout"]
    assert summary["added_during_session"] == 2 and summary["symbols"][-2:] == ["9001", "9002"]
    assert ("9001", "tick") in calls and ("9002", "tick") in calls
    assert len(calls) <= qs.MAX_SUBSCRIPTIONS
    assert summary["counts"]["9001"]["tick"] == 1


def test_request_missing_only_when_stream_is_serving(tmp_path):
    now = at(10, 0)
    assert qs.request_missing(tmp_path, ["1101"], now) == []            # 沒有串流：不登記
    live = {"connected": True, "serve_quotes": True, "heartbeat": now.isoformat(), "symbols": ["2002"],
            "dropped": ["9999"], "quotes": {}}
    atomic_json(tmp_path / qs.STATE_REL, live)
    assert qs.request_missing(tmp_path, ["2002", "9999", "1101"], now) == ["1101"]
    atomic_json(tmp_path / qs.STATE_REL, {**live, "serve_quotes": False})
    assert qs.request_missing(tmp_path, ["1102"], now) == []

    asked = []
    mis = lambda symbols: {}  # noqa: E731
    service = QuoteService(tmp_path / "q", mis=mis, now=lambda: now, sleep=lambda s: None,
                           stream=lambda symbols, moment: {"2002": _stream_quote(at(9, 59, 59))},
                           request=lambda symbols, moment: asked.append(list(symbols)))
    service.get(["2002", "1101"], tier="watch", fallback=False)
    service.get(["1102"], tier="browse", fallback=False)                # 大量瀏覽不佔額度
    service.get(["1103"], tier="live", fallback=False, odd_lot=True)    # 零股不走串流
    assert asked == [["1101"]]


def test_smile_watch_takes_only_fresh_real_trades_from_stream():
    from bot.smile_watch import stream_first_quotes
    now = at(10, 0)
    good = _stream_quote(at(9, 59, 59))
    quotes = {"A": good, "B": {**good, "mis_trial": True}, "C": {**good, "price_basis": "bid_ask_mid"},
              "D": {**good, "fetched_at": at(9, 50).isoformat()}, "E": {**good, "quote_date": "2026-12-15"},
              "F": {**good, "fetched_at": "x"}}
    assert set(stream_first_quotes(None, list(quotes), now, reader=lambda root, symbols, moment: quotes)) == {"A"}

    def broken(root, symbols, moment):
        raise OSError("boom")

    assert stream_first_quotes(None, ["A"], now, reader=broken) == {}


# ---- 休市、登入逾時（2026-12-24）----

def test_silent_session_backs_off_instead_of_logging_in_every_stall(tmp_path):
    # 盤中完全沒有事件（休市日）：第一次停滯立刻重連，之後間隔拉長；原本 30 分鐘會登入 30 次
    clock = Clock(at(10, 0))
    summary = qs.run(tmp_path, symbols=["2002"], until=at(10, 30), api_factory=FakeApi, now=clock.now,
                     sleep=clock.sleep, stall_seconds=60, archive=False)
    # 10:00 登入 → 10:01 停滯（第 1 次，立刻重連）→ 10:02 停滯（等 60 秒）→ 10:04 停滯（等 300 秒）
    # → 10:10 停滯（等 900 秒）→ 10:25 連線 → 10:26 停滯（等 1800 秒）
    assert len(FakeApi.instances) == 5 and summary["reconnects"] == 5
    assert summary["ticks"] == 0


def test_an_event_resets_the_silent_backoff(tmp_path):
    clock = Clock(at(10, 0), [(at(10, 1, 30), "tick", tick("2002", at(10, 1, 30), "17.6"))])
    qs.run(tmp_path, symbols=["2002"], until=at(10, 6), api_factory=FakeApi, now=clock.now,
           sleep=clock.sleep, stall_seconds=60, archive=False)
    # 10:01:01 停滯（第 1 次沒事件）→立刻重連；10:01:30 收到事件；10:02:31 停滯：這次連線有收過事件，歸零、立刻重連
    # 10:03:32 停滯（第 1 次）→立刻重連；10:04:33 停滯（第 2 次）→等 60 秒，10:05:33 連線。共 5 次登入。
    # 沒有歸零的話：10:02:02 就是第 2 次（等 60 秒）、10:04:03 第 3 次（等 300 秒），只會有 3 次。
    assert len(FakeApi.instances) == 5


def test_login_that_never_returns_is_abandoned_and_its_late_events_are_dropped(tmp_path):
    import threading
    release, hung = threading.Event(), []

    class Hanging(FakeApi):
        def login(self):
            if not hung:
                hung.append(self)
                release.wait(10)

    clock = Clock(at(9, 0))
    try:
        summary = qs.run(tmp_path, symbols=["2002"], until=at(9, 1), api_factory=Hanging, now=clock.now,
                         sleep=clock.sleep, archive=False, login_timeout=0.2)
    finally:
        release.set()
    assert len(FakeApi.instances) == 2          # 第一個卡住被放棄，退避 10 秒後第二個成功
    assert summary["login_failures"] == 0 and summary["ticks"] == 0
    first = hung[0]
    for _ in range(100):                         # 登入終於返回後：訂閱照跑完，然後自己登出
        if first.calls[-2:] == [("2002", "bidask"), ("logout", "")]:
            break
        time.sleep(0.05)
    assert first.calls[-2:] == [("2002", "bidask"), ("logout", "")]
    state = qs.StreamState()
    session = qs.StreamSession(tmp_path, {"tick": [], "bidask": []}, lambda kind, event: state.apply(
        qs.event_row(kind, event, at(9, 0, 30)), at(9, 0, 30)), FakeApi)
    session.open()
    session.muted = True
    FakeApi.instances[-1].cb["tick"]("TSE", tick("2002", at(9, 0, 30), "17.6"))    # 靜音後的事件不進統計
    assert state.stats()["ticks"] == 0


def test_main_skips_listed_holidays_but_not_ordinary_weekdays(tmp_path, monkeypatch, capsys):
    from bot import trading_calendar as cal
    assert cal.is_market_closed(tmp_path, dt.date(2026, 12, 26)) is True        # 週六
    assert cal.is_market_closed(tmp_path, DAY) is False
    atomic_json(tmp_path / cal.HOLIDAYS_REL, {"closed": [DAY.isoformat(), "not-a-date", None, 7]})
    assert cal.closed_dates(tmp_path) == {DAY} and cal.is_market_closed(tmp_path, DAY) is True
    (tmp_path / cal.HOLIDAYS_REL).write_text("{broken", encoding="utf-8")
    assert cal.closed_dates(tmp_path) == set()                                  # 壞檔：只剩週末判斷
    atomic_json(tmp_path / cal.HOLIDAYS_REL, {"closed": [DAY.isoformat()]})
    monkeypatch.setattr(qs, "now_tw", lambda: at(9, 0))
    monkeypatch.setattr(qs, "run", lambda *a, **k: pytest.fail("休市日不該登入"))
    assert qs.main(["2002", "--root", str(tmp_path)]) == 0
    assert "今天休市" in capsys.readouterr().out
