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
