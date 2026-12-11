"""富果盯盤備援：假 client，不連網。"""
import datetime as dt

from bot.free_sources.base import SourceError
from bot.free_sources.fugle import describe_quote, limit_lock
from bot.free_sources.quota import TAIPEI, QuotaExceeded
from bot.smile_watch import build_fugle_client, resolve_price
from types import SimpleNamespace

TODAY = dt.date(2026, 11, 24)
PRIMARY_OK = {"price": 76.0, "quote_date": "2026-11-24", "price_basis": "last_trade"}
PRIMARY_BAD = {"price": 75.0, "quote_date": "2026-11-23", "price_basis": "last_trade"}


def fq(**over):
    t = int(dt.datetime(2026, 11, 24, 11, 1, 16, tzinfo=TAIPEI).timestamp() * 1_000_000)
    q = {"lastTrade": {"price": 76.4, "time": t}}
    q.update(over)
    return q


class FakeFugle:
    def __init__(self, quote=None, exc=None):
        self.quote, self.exc, self.calls = quote, exc, []

    def intraday_quote(self, symbol, oddlot=False):
        self.calls.append(symbol)
        if self.exc:
            raise self.exc
        return self.quote


def test_primary_quote_never_calls_fugle():
    f = FakeFugle(fq())
    assert resolve_price("1514", PRIMARY_OK, TODAY, False, f) == (76.0, "primary", "")
    assert f.calls == []


def test_fallback_used_only_when_primary_missing():
    for primary in (None, PRIMARY_BAD):
        f = FakeFugle(fq())
        price, source, note = resolve_price("1514", primary, TODAY, False, f)
        assert (price, source) == (76.4, "fugle") and f.calls == ["1514"]
        assert "11:01:16" in note


def test_no_key_builds_no_client():
    for key in ("", "   ", None):
        assert build_fugle_client(SimpleNamespace(fugle_api_key=key)) is None
    assert build_fugle_client(SimpleNamespace(fugle_api_key="k")) is not None


def test_no_client_behaves_as_before():
    assert resolve_price("1514", None, TODAY, False, None) is None
    assert resolve_price("1514", PRIMARY_BAD, TODAY, False, None) is None
    assert resolve_price("1514", PRIMARY_OK, TODAY, False, None)[0] == 76.0
    assert resolve_price("1514", PRIMARY_BAD, TODAY, True, None)[0] == 75.0  # --once 沿用舊行為


def test_untrusted_fugle_quotes_are_rejected():
    for bad in (fq(isTrial=True), fq(tradingHalt={"isHalted": True}), fq(lastTrade=None)):
        assert resolve_price("1514", None, TODAY, False, FakeFugle(bad)) is None
    assert resolve_price("1514", None, dt.date(2026, 11, 25), False, FakeFugle(fq())) is None


def test_limit_lock_is_reported_not_dropped():
    up = describe_quote(fq(isLimitUpPrice=True, isLimitUpBid=True), TODAY)
    assert up["lock"] == "limit_up" and up["price"] == 76.4
    assert up["note"] == "鎖漲停、最後成交價 76.4、時間 11:01:16"
    down = describe_quote(fq(isLimitDownPrice=True, isLimitDownAsk=True), TODAY)
    assert down["note"].startswith("鎖跌停、最後成交價 76.4")
    assert limit_lock(fq(isLimitUpPrice=True)) is None  # 只有價在漲停、買價沒鎖
    assert describe_quote(fq(), TODAY)["lock"] is None
    got = resolve_price("1514", None, TODAY, False,
                        FakeFugle(fq(isLimitUpPrice=True, isLimitUpBid=True)))
    assert got[1] == "fugle" and got[2].startswith("鎖漲停")


def test_fugle_errors_do_not_break_the_loop():
    for exc in (SourceError("fugle", 401, "bad"), SourceError("fugle", None, "x", "network"),
                QuotaExceeded("fugle", "day", 3000)):
        assert resolve_price("1514", None, TODAY, False, FakeFugle(exc=exc)) is None


def test_trial_quote_is_not_a_price_and_falls_back_to_fugle():
    # 09:00 剛過還拿到開盤前的試算快照（MIS ts=1）：試算價不能觸發提醒，改問富果的當日成交價
    trial = {"price": 60.0, "quote_date": "2026-11-24", "price_basis": "previous_trade", "mis_trial": True}
    f = FakeFugle(fq())
    assert resolve_price("1514", trial, TODAY, False, f)[:2] == (76.4, "fugle") and f.calls == ["1514"]
    assert resolve_price("1514", trial, TODAY, False, None) is None             # 沒有富果就略過這一輪
    assert resolve_price("1514", {**trial, "mis_trial": False}, TODAY, False, None) == (60.0, "primary", "")
    # 富果自己也標成試撮時一樣不用
    assert resolve_price("1514", trial, TODAY, False, FakeFugle(fq(isTrial=True))) is None


def mid(bid, ask):
    return {"price": round((bid + ask) / 2, 4), "quote_date": "2026-11-24", "price_basis": "bid_ask_mid",
            "best_bid": bid, "best_ask": ask}


class Log:
    def __init__(self):
        self.infos, self.warnings = [], []

    def info(self, msg, *args):
        self.infos.append(msg % args)

    def warning(self, msg, *args):
        self.warnings.append(msg % args)


def test_wide_spread_mid_price_is_not_used_and_fugle_trade_price_takes_over():
    from bot.smile_watch import MAX_MID_SPREAD_TICKS, wide_mid_spread

    assert MAX_MID_SPREAD_TICKS == 2
    wide = mid(70.0, 80.0)                                   # 冷門股：中間價 75，離哪一邊都差 50 檔
    assert wide_mid_spread(wide) == 100.0
    f = FakeFugle(fq())
    assert resolve_price("1514", wide, TODAY, False, f)[:2] == (76.4, "fugle") and f.calls == ["1514"]


def test_tight_spread_mid_price_is_still_used_without_calling_fugle():
    for quote in (mid(76.0, 76.1), mid(76.0, 76.2)):         # 1 檔、剛好 2 檔（50～100 元一檔 0.1）
        f = FakeFugle(fq())
        assert wide_mid_spread_of(quote) is None
        assert resolve_price("1514", quote, TODAY, False, f) == (quote["price"], "primary", "")
        assert f.calls == []
    assert wide_mid_spread_of(mid(76.0, 76.3)) == 3.0         # 超過 2 檔才擋
    # 成交價不看價差
    trade = {**mid(70.0, 80.0), "price": 76.0, "price_basis": "last_trade"}
    assert resolve_price("1514", trade, TODAY, False, FakeFugle(fq())) == (76.0, "primary", "")


def wide_mid_spread_of(quote):
    from bot.smile_watch import wide_mid_spread
    return wide_mid_spread(quote)


def test_wide_spread_mid_price_skips_the_round_with_a_note_when_fugle_cannot_help():
    wide = mid(70.0, 80.0)
    cases = [
        (None, "富果沒有設定"),
        (FakeFugle(exc=SourceError("fugle", None, "x", "network")), "富果查詢失敗"),
        (FakeFugle(exc=QuotaExceeded("fugle", "day", 3000)), "富果查詢失敗"),
        (FakeFugle(exc=ValueError("unexpected payload")), "富果查詢失敗"),   # 沒預期到的錯也不能丟出去
        (FakeFugle(fq(lastTrade=None)), "富果沒有當日成交價"),
        (FakeFugle(fq(isTrial=True)), "富果沒有當日成交價"),
    ]
    for fugle, why in cases:
        log = Log()
        assert resolve_price("1514", wide, TODAY, False, fugle, log) is None
        assert len(log.infos) == 1 and "買賣價差 100 檔" in log.infos[0] and why in log.infos[0]
    # 不是價差的問題（沒有報價、試算價）就不記這一筆
    for quote in (None, PRIMARY_BAD, {**wide, "mis_trial": True}):
        log = Log()
        assert resolve_price("1514", quote, TODAY, False, None, log) is None and log.infos == []


def test_once_mode_keeps_using_whatever_price_it_got():
    f = FakeFugle(fq())
    assert resolve_price("1514", mid(70.0, 80.0), TODAY, True, f) == (75.0, "primary", "")
    assert f.calls == []
