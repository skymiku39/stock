import datetime as dt
from pathlib import Path

from bot import quotes as q

TZ = dt.timezone(dt.timedelta(hours=8))


class Clock:
    def __init__(self, *args):
        self.now = dt.datetime(*args, tzinfo=TZ)
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(round(seconds, 2))
        self.now += dt.timedelta(seconds=seconds)


class Mis:
    def __init__(self, clock, prices=None, fail=False, boom=False):
        self.clock, self.prices, self.fail, self.boom, self.calls = clock, prices or {}, fail, boom, []

    def __call__(self, symbols):
        self.calls.append(list(symbols))
        if self.boom:
            raise OSError("timeout")
        if self.fail:
            return {}
        now = self.clock.now
        return {s: {"symbol": s, "price": self.prices.get(s, 10.0), "price_basis": "last_trade",
                    "quote_date": now.date().isoformat(), "quote_time": now.strftime("%H:%M:%S"),
                    "fetched_at": now.isoformat(timespec="seconds"), "source": "twse_mis",
                    "raw": {"u": "11.00", "w": "9.00"}} for s in symbols if self.prices.get(s, 1) is not None}


def _service(tmp_path, clock, mis, **kw):
    return q.QuoteService(tmp_path, mis=mis, closes=kw.pop("closes", lambda s: {}), now=clock, sleep=clock.sleep, **kw)


def test_session_phases():
    day = lambda h, m: dt.datetime(2026, 12, 10, h, m, tzinfo=TZ)  # noqa: E731 - 週四
    assert [q.session_phase(day(*t)) for t in ((8, 29), (8, 30), (9, 0), (13, 24), (13, 25), (13, 30))] == [
        "closed", "pre_open", "regular", "regular", "closing_auction", "closed"]
    assert q.session_phase(dt.datetime(2026, 12, 12, 10, 0, tzinfo=TZ)) == "closed"      # 週六


def test_cache_is_shared_and_respects_tier(tmp_path: Path):
    clock = Clock(2026, 12, 10, 10, 0, 0)
    mis = Mis(clock)
    first = _service(tmp_path, clock, mis).get(["2002", "1101"], tier="watch")
    assert first["2002"]["quality"] == "live" and first["2002"]["limit_up"] == 11.0 and len(mis.calls) == 1
    clock.now += dt.timedelta(seconds=30)
    other = _service(tmp_path, clock, mis)                       # 另一個行程：共用同一份快取檔
    assert other.get(["2002"], tier="watch")["2002"]["age_seconds"] == 30 and len(mis.calls) == 1
    assert other.stats["cache_hits"] == 1
    other.get(["2002"], tier="live")                             # live 只接受 5 秒內
    assert len(mis.calls) == 2
    clock.now += dt.timedelta(seconds=61)
    other.get(["2002", "1101"], tier="watch")
    assert mis.calls[-1] == ["2002", "1101"]


def test_batches_and_spaces_requests(tmp_path: Path):
    clock = Clock(2026, 12, 10, 10, 0, 0)
    mis = Mis(clock)
    symbols = [str(1000 + i) for i in range(120)]
    got = _service(tmp_path, clock, mis).get(symbols)
    assert [len(c) for c in mis.calls] == [50, 50, 20] and len(got) == 120
    assert clock.slept.count(q.MIN_INTERVAL) == 2                # 第 2、3 批各等滿最短間隔


def test_failure_backs_off_and_falls_back_to_close(tmp_path: Path):
    clock = Clock(2026, 12, 10, 10, 0, 0)
    mis = Mis(clock, boom=True)
    closes = lambda symbols: {s: {"symbol": s, "price": 9.5, "price_basis": "last_trade",  # noqa: E731
                                  "quote_date": "2026-12-09", "quote_time": "13:30:00", "source": "db_close"}
                              for s in symbols}
    service = _service(tmp_path, clock, mis, closes=closes)
    got = service.get(["2002"])["2002"]
    assert (got["price"], got["source"], got["quality"], got["stale"]) == (9.5, "db_close", "close", True)
    clock.now += dt.timedelta(seconds=10)
    service.get(["2002"])                                        # 退避中：不再打 MIS
    assert len(mis.calls) == 1 and service.stats["mis_skipped_backoff"] == 1
    clock.now += dt.timedelta(seconds=25)
    mis.boom = False
    assert service.get(["2002"])["2002"]["source"] == "twse_mis" and len(mis.calls) == 2
    mis.fail = True
    clock.now += dt.timedelta(seconds=70)
    service.get(["2002"])
    state = q.read_json(tmp_path / q.CACHE_REL)
    assert state["mis_failures"] == 1 and state["mis_blocked_until_epoch"] > clock.now.timestamp()


def test_fugle_fallback_before_close(tmp_path: Path):
    clock = Clock(2026, 12, 10, 10, 0, 0)

    class Fugle:
        def intraday_quote(self, symbol):
            return {"lastTrade": {"price": 12.3, "time": int(clock.now.timestamp() * 1_000_000)},
                    "date": "2026-12-10", "referencePrice": 12.0}

    service = _service(tmp_path, clock, Mis(clock, prices={"2002": None}), fugle=Fugle(),
                       closes=lambda s: {x: {"symbol": x, "price": 1.0, "source": "db_close",
                                             "quote_date": "2026-12-09", "quote_time": "13:30:00"} for x in s})
    got = service.get(["2002"])["2002"]
    assert (got["source"], got["price"], got["quality"]) == ("fugle", 12.3, "live") and service.stats["fugle"] == 1
    assert _service(tmp_path / "x", clock, Mis(clock, prices={"2002": None})).get(["2002"])["2002"]["quality"] == "none"


def test_quality_by_phase(tmp_path: Path):
    base = {"symbol": "2002", "price": 10.0, "price_basis": "last_trade", "source": "twse_mis",
            "limit_up": 10.0, "quote_date": "2026-12-10"}
    at = lambda h, m, s=0: dt.datetime(2026, 12, 10, h, m, s, tzinfo=TZ)  # noqa: E731
    trial = q.grade({**base, "quote_time": "08:45:00"}, at(8, 45, 5))
    assert trial["quality"] == "indicative" and trial["is_trial"] and trial["at_limit"] == "up"
    assert q.grade({**base, "quote_time": "13:26:00"}, at(13, 26, 5))["quality"] == "indicative"
    assert q.grade({**base, "quote_time": "10:00:00"}, at(10, 0, 20))["quality"] == "live"
    old = q.grade({**base, "quote_time": "10:00:00"}, at(10, 10))
    assert old["quality"] == "delayed" and old["stale"] and old["age_seconds"] == 600
    assert q.grade({**base, "quote_time": "13:30:00"}, at(15, 0))["quality"] == "close"
    holiday = q.grade({**base, "quote_date": "2026-12-09", "quote_time": "13:30:00"}, at(10, 0))
    assert holiday["quality"] == "close" and holiday["stale"]
    one_sided = q.grade({**base, "price_basis": "best_bid", "quote_time": "10:00:00"}, at(10, 0, 5))
    assert one_sided["quality"] == "none"


def test_closed_session_reuses_final_quote(tmp_path: Path):
    clock = Clock(2026, 12, 10, 14, 0, 0)
    mis = Mis(clock)
    service = _service(tmp_path, clock, mis)
    service.get(["2002"], tier="live")
    clock.now += dt.timedelta(hours=5)
    assert service.get(["2002"], tier="live")["2002"]["quality"] == "close" and len(mis.calls) == 1
    clock.now = dt.datetime(2026, 12, 11, 7, 0, 0, tzinfo=TZ)    # 隔天開盤前：還是同一個收盤價
    service.get(["2002"], tier="watch")
    assert len(mis.calls) == 1
    clock.now = dt.datetime(2026, 12, 11, 9, 0, 30, tzinfo=TZ)   # 開盤後：要重查
    service.get(["2002"], tier="watch")
    assert len(mis.calls) == 2
    early = Clock(2026, 12, 11, 8, 0, 0)                         # 開盤前抓的，不能撐到收盤後
    mis2 = Mis(early)
    svc = _service(tmp_path / "early", early, mis2)
    svc.get(["2002"])
    early.now = dt.datetime(2026, 12, 11, 14, 0, 0, tzinfo=TZ)
    svc.get(["2002"])
    assert len(mis2.calls) == 2
    early.now = dt.datetime(2026, 12, 14, 8, 0, 0, tzinfo=TZ)    # 週五收盤後 → 下週一開盤前：不用重查
    svc.get(["2002"])
    assert len(mis2.calls) == 2


def test_plan_tiers():
    plan = q.plan_tiers(held=["2002"], near_trigger=["1101", "2002"], watchlist=["1101", "2324", "2883"])
    assert plan == {"live": ["2002", "1101"], "watch": ["2324", "2883"]}


def test_odd_lot_uses_its_own_source_and_cache(tmp_path: Path):
    clock = Clock(2026, 12, 10, 10, 0, 0)
    regular, odd = Mis(clock, prices={"2002": 17.5}), Mis(clock, prices={"2002": 17.6, "9999": None})
    service = q.QuoteService(tmp_path, mis=regular, mis_odd=odd, now=clock, sleep=clock.sleep,
                             closes=lambda s: {x: {"symbol": x, "price": 1.0, "source": "db_close",
                                                   "quote_date": "2026-12-09", "quote_time": "13:30:00"} for x in s})
    assert service.get(["2002"])["2002"]["price"] == 17.5
    got = service.get(["2002", "9999"], odd_lot=True)
    assert (got["2002"]["price"], got["2002"]["board"]) == (17.6, "odd_lot")
    assert got["9999"]["quality"] == "none"                      # 零股不用收盤價當後備
    assert service.get(["2002"])["2002"]["price"] == 17.5 and len(regular.calls) == 1
    clock.now += dt.timedelta(seconds=2)
    service.get(["2002"], odd_lot=True)
    assert len(odd.calls) == 1                                   # 零股也有自己的快取


def test_cross_check_flags_price_gap(tmp_path: Path):
    clock = Clock(2026, 12, 10, 10, 0, 0)

    class Fugle:
        price = 17.55

        def intraday_quote(self, symbol):
            return {"lastTrade": {"price": self.price, "time": int(clock.now.timestamp() * 1_000_000)},
                    "date": "2026-12-10", "referencePrice": 17.5}

    fugle = Fugle()
    service = _service(tmp_path, clock, Mis(clock, prices={"2002": 17.5}), fugle=fugle)
    quotes = service.get(["2002"])
    assert service.cross_check(quotes) == [{"symbol": "2002", "status": "ok", "mis": 17.5, "fugle": 17.55,
                                            "ticks": 1.0, "time_gap_seconds": 0}]
    fugle.price = 18.0
    assert service.cross_check(quotes)[0]["status"] == "mismatch"
    clock.now += dt.timedelta(minutes=5)
    assert service.cross_check(quotes)[0]["status"] == "time_gap"
    assert (q.tick_size(9.99), q.tick_size(17.5), q.tick_size(90), q.tick_size(530), q.tick_size(1200)) == (
        0.01, 0.05, 0.1, 1.0, 5.0)


def _mid(**over):
    return {"symbol": "2002", "price": 17.525, "price_basis": "bid_ask_mid", "best_bid": 17.5, "best_ask": 17.55,
            "source": "twse_mis", "quote_date": "2026-12-10", "quote_time": "09:02:00", **over}


def test_mid_price_is_not_reported_as_a_trade():
    at = lambda h, m, s=0: dt.datetime(2026, 12, 10, h, m, s, tzinfo=TZ)  # noqa: E731
    tight = q.grade(_mid(), at(9, 2, 5))                          # 12-10 09:02 實測：只有委買委賣
    assert (tight["quality"], tight["is_trade_price"], tight["spread_ticks"]) == ("live", False, 1.0)
    wide = q.grade(_mid(price=18.0, best_bid=17.5, best_ask=18.5), at(9, 2, 5))
    assert (wide["quality"], wide["is_trade_price"], wide["spread_ticks"]) == ("indicative", False, 20.0)
    assert q.grade(_mid(best_bid=None), at(9, 2, 5))["quality"] == "indicative"       # 算不出價差就不當現價
    assert q.grade(_mid(quote_time="13:30:00"), at(15, 0))["quality"] == "indicative"  # 整天沒成交：不是收盤價
    trade = q.grade({**_mid(), "price_basis": "last_trade"}, at(9, 2, 5))
    assert (trade["quality"], trade["is_trade_price"]) == ("live", True)


def test_trial_flag_from_source_wins_over_clock():
    quote = {"symbol": "2002", "price": 17.6, "price_basis": "previous_trade", "source": "twse_mis",
             "quote_date": "2026-12-10", "quote_time": "08:59:58", "mis_trial": True}
    got = q.grade(quote, dt.datetime(2026, 12, 10, 9, 0, 5, tzinfo=TZ))       # 09:00 剛過還拿到開盤前的快照
    assert (got["quality"], got["is_trial"], got["is_trade_price"]) == ("indicative", True, False)
    late = q.grade({**quote, "quote_time": "13:30:00"}, dt.datetime(2026, 12, 10, 13, 30, 2, tzinfo=TZ))
    assert late["quality"] == "indicative"                        # 收盤那一刻還是試算快照：不是收盤價


def test_cache_is_not_reused_across_session_boundaries(tmp_path: Path):
    clock = Clock(2026, 12, 10, 8, 59, 50)
    mis = Mis(clock)
    service = _service(tmp_path, clock, mis)
    assert service.get(["2002"], tier="watch")["2002"]["quality"] == "indicative"
    clock.now = dt.datetime(2026, 12, 10, 9, 0, 10, tzinfo=TZ)   # 才過 20 秒，但已經開盤：試撮價不能沿用
    assert service.get(["2002"], tier="watch")["2002"]["quality"] == "live" and len(mis.calls) == 2
    clock.now = dt.datetime(2026, 12, 10, 13, 24, 50, tzinfo=TZ)
    service.get(["2002"], tier="browse")
    clock.now = dt.datetime(2026, 12, 10, 13, 26, 0, tzinfo=TZ)  # 進入收盤前試撮
    service.get(["2002"], tier="browse")
    clock.now = dt.datetime(2026, 12, 10, 13, 30, 30, tzinfo=TZ)  # 收盤：13:26 的試撮價不能當收盤價
    assert service.get(["2002"], tier="browse")["2002"]["quality"] == "close" and len(mis.calls) == 5


def test_corrupt_cache_and_clock_changes_are_safe(tmp_path: Path):
    clock = Clock(2026, 12, 10, 10, 0, 0)
    mis = Mis(clock)
    path = tmp_path / q.CACHE_REL
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")                 # 檔案壞掉：當成沒有快取
    assert _service(tmp_path, clock, mis).get(["2002"])["2002"]["quality"] == "live"
    ahead = (clock.now + dt.timedelta(hours=3)).isoformat()
    good = {"symbol": "2002", "price": 10.0, "price_basis": "last_trade", "source": "twse_mis",
            "quote_date": "2026-12-10", "quote_time": "10:00:00"}
    q.atomic_json(path, {
        "quotes": {"2002": {**good, "fetched_at": ahead},          # 時鐘回撥：快取時間在未來
                   "1101": {**good, "fetched_at": "昨天"},          # 時間格式錯
                   "2324": {**good, "price": "10", "fetched_at": clock.now.isoformat()},   # 價格不是數字
                   "2883": [1, 2]},
        "mis_failures": "many", "mis_last_request_epoch": "soon",
        "mis_blocked_until_epoch": clock.now.timestamp() + 86400})  # 退避到明天：只可能是時鐘回撥
    service = _service(tmp_path, clock, mis)
    got = service.get(["2002", "1101", "2324", "2883"])
    assert mis.calls[-1] == ["2002", "1101", "2324", "2883"] and service.stats["cache_hits"] == 0
    assert all(v["quality"] == "live" for v in got.values()) and clock.slept == []
    path.write_text("[1, 2, 3]", encoding="utf-8")                 # 是 JSON 但不是物件
    assert _service(tmp_path, clock, mis).get(["2002"], tier="live")["2002"]["price"] == 10.0
    assert isinstance(q.read_json(path)["quotes"], dict)           # 壞掉的檔案被新的內容換掉


def test_throttle_slot_is_claimed_across_processes(tmp_path: Path):
    clock = Clock(2026, 12, 10, 10, 0, 0)
    a, b, c = (_service(tmp_path, clock, Mis(clock)) for _ in range(3))
    a.get(["2002"], tier="live")
    b.get(["1101"], tier="live")
    c.get(["2324"], tier="live")
    assert clock.slept == [q.MIN_INTERVAL, q.MIN_INTERVAL]        # 三個行程排成一列，各隔滿最短間隔


def test_two_processes_that_read_the_same_state_do_not_send_together(tmp_path: Path):
    clock = Clock(2026, 12, 10, 10, 0, 0)
    a, b = _service(tmp_path, clock, Mis(clock)), _service(tmp_path, clock, Mis(clock))
    assert a._claim_slot() and b._claim_slot()                    # 兩邊都還沒送出請求就各自排隊
    assert clock.slept == [q.MIN_INTERVAL]                        # 第二個看得到第一個登記的時間


def test_throttle_still_waits_when_lock_is_held(tmp_path: Path):
    clock = Clock(2026, 12, 10, 10, 0, 0)
    _service(tmp_path, clock, Mis(clock)).get(["2002"], tier="live")
    holder = q.FileLock((tmp_path / q.CACHE_REL).with_suffix(".lock"))
    assert holder.acquire()
    try:
        mis = Mis(clock)
        service = _service(tmp_path, clock, mis)
        got = service.get(["1101"], tier="live")["1101"]
    finally:
        holder.release()
    assert got["price"] == 10.0 and len(mis.calls) == 1           # 拿不到鎖：照樣回傳結果
    assert service.stats["lock_misses"] >= 1
    assert sum(clock.slept) >= q.MIN_INTERVAL - 1e-6               # 等鎖的時間加上補足的間隔，仍然隔滿才送出


def test_backoff_from_another_process_is_seen_before_sending(tmp_path: Path):
    clock = Clock(2026, 12, 10, 10, 0, 0)
    mis = Mis(clock)
    service = _service(tmp_path, clock, mis)
    symbols = [str(1000 + i) for i in range(60)]

    def fetch(chunk):                                             # 第一批查完時，別的行程登記了 MIS 失敗
        got = mis(chunk)
        _service(tmp_path, clock, Mis(clock)).report_mis_failure()
        return got

    service._mis = fetch
    got = service.get(symbols, fallback=False)
    assert len(mis.calls) == 1 and service.stats["mis_skipped_backoff"] == 1
    assert got["1000"]["price"] == 10.0 and got["1059"]["quality"] == "none"


def test_unknown_symbol_does_not_put_everyone_in_backoff(tmp_path: Path, monkeypatch):
    clock = Clock(2026, 12, 10, 10, 0, 0)

    class Source:
        ok = True

        def __init__(self, symbols, **kwargs):
            self.symbols, self.last_fetch_ok = symbols, None

        def get_quotes(self):
            self.last_fetch_ok = Source.ok
            return {}

    monkeypatch.setattr("bot.market_source.TwsePublicMarketSource", Source)
    service = q.QuoteService(tmp_path, closes=lambda s: {}, now=clock, sleep=clock.sleep)
    got = service.get(["9999"])["9999"]                           # 回應正常，只是沒有這一檔
    assert got["quality"] == "none" and got["note"] == "MIS 沒有這檔的報價"
    assert service.mis_backoff_seconds() == 0 and q.read_json(tmp_path / q.CACHE_REL).get("mis_failures", 0) == 0
    Source.ok = False                                             # 連線或格式失敗：這才退避
    service.get(["9999"])
    assert service.mis_backoff_seconds() == q.BACKOFF[0]


def test_one_sided_book_falls_back_to_fugle_with_real_trade_time(tmp_path: Path):
    clock = Clock(2026, 12, 10, 11, 0, 0)
    traded = dt.datetime(2026, 12, 10, 9, 5, 0, tzinfo=TZ)

    class Fugle:
        def intraday_quote(self, symbol):
            return {"lastTrade": {"price": 80.3, "time": int(traded.timestamp() * 1_000_000)},
                    "previousClose": 73.0, "isLimitUpPrice": True, "isLimitUpBid": True}

    def locked(symbols):                                          # 鎖漲停：只有委買，沒有成交也沒有委賣
        return {s: {"symbol": s, "price": 80.3, "price_basis": "best_bid", "best_bid": 80.3, "best_ask": None,
                    "quote_date": "2026-12-10", "quote_time": "11:00:00", "source": "twse_mis",
                    "fetched_at": clock.now.isoformat(), "source_document_id": "source-doc:abc"} for s in symbols}

    got = _service(tmp_path, clock, locked, fugle=Fugle()).get(["1514"])["1514"]
    assert (got["source"], got["price"], got["pct_chg"], got["prev_close"]) == ("fugle", 80.3, 10.0, 73.0)
    assert got["quote_time"] == "09:05:00" and got["age_seconds"] == 6900      # 成交是兩小時前，不能標成剛剛
    assert got["quality"] == "delayed" and "鎖漲停" in got["note"]
    kept = _service(tmp_path / "nofugle", clock, locked).get(["1514"])["1514"]
    assert kept["quality"] == "none" and kept["source_document_id"] == "source-doc:abc"   # 來源追溯欄位要留著


def test_cross_check_skips_quotes_it_cannot_compare(tmp_path: Path):
    clock = Clock(2026, 12, 10, 10, 0, 0)

    class Fugle:
        calls = 0

        def intraday_quote(self, symbol):
            Fugle.calls += 1
            return {}

    service = _service(tmp_path, clock, Mis(clock), fugle=Fugle())
    base = {"source": "twse_mis", "price_basis": "last_trade", "quality": "live", "price": 10.0,
            "quote_date": "2026-12-10", "quote_time": "10:00:00"}
    quotes = {"a": {**base, "price_basis": "bid_ask_mid"}, "b": {**base, "quality": "indicative"},
              "c": {**base, "price": None}, "d": {**base, "source": "fugle"}, "e": None, "f": {**base, "price": 0}}
    assert service.cross_check(quotes) == [] and Fugle.calls == 0
    assert service.cross_check({"g": base}) == [{"symbol": "g", "status": "no_second_source"}]
