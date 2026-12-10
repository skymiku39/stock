"""Tests for market_movers scanner."""
from __future__ import annotations

import datetime as dt
from unittest.mock import MagicMock, patch

from bot.market_movers import (
    _parse_mis_items,
    fetch_market_movers,
    list_scan_tickers,
)


def test_parse_mis_items_pct_chg():
    items = [{
        "c": "2330",
        "n": "台積電",
        "z": "1000",
        "y": "980",
        "v": "12345",
        "ex": "tse",
        "t": "10:00:00",
        "d": "20260610",
    }]
    rows = _parse_mis_items(items)
    assert "2330" in rows
    row = rows["2330"]
    assert row.pct_chg == round(100 * (1000 - 980) / 980, 2)
    assert row.volume == 12345


@patch("bot.market_movers.load_market_map")
def test_list_scan_tickers_excludes_etf(mock_map):
    mock_map.return_value = {
        "2330": "twse",
        "0050": "twse",
        "3443": "tpex",
    }
    tickers = list_scan_tickers(exclude_etf=True)
    assert "2330" in tickers
    assert "3443" in tickers
    assert "0050" not in tickers


@patch("bot.market_movers.time.sleep")
@patch("bot.market_movers._session")
@patch("bot.market_movers.load_market_map")
def test_fetch_market_movers_sorts_gainers(mock_map, mock_session_fn, _sleep):
    mock_map.return_value = {"2330": "twse", "2317": "twse"}
    sess = MagicMock()
    mock_session_fn.return_value = sess
    sess.get.side_effect = [
        MagicMock(),  # index.jsp
        MagicMock(
            json=lambda: {
                "msgArray": [
                    {"c": "2330", "n": "A", "z": "110", "y": "100", "v": "1", "ex": "tse", "d": "2026-09-16".replace("-", "")},
                    {"c": "2317", "n": "B", "z": "95", "y": "100", "v": "1", "ex": "tse", "d": "20260916"},
                ],
            },
        ),
    ]
    with patch("bot.market_movers.now_tw", return_value=dt.datetime(2026, 9, 16, 10, 0)):
        result = fetch_market_movers(limit=1, direction="gainers", batch_size=10)
    assert result.rows[0].ticker == "2330"
    assert result.rows[0].pct_chg == 10.0
    assert result.scanned == 2


def test_zero_book_price_is_not_a_price():
    from bot.market_movers import _resolve_price
    assert _resolve_price({"z": "-", "pz": "-", "b": "47.25_47.20_", "a": "0.0000_"}) == (47.25, "best_bid")
    assert _resolve_price({"z": "0", "pz": "-", "b": "0_", "a": "0_"}) == (None, "")
    assert _resolve_price({"z": "12.5", "b": "0_", "a": "12.55_"}) == (12.5, "last_trade")


def _many_tickers(count: int) -> dict:
    return {str(1101 + i): "twse" for i in range(count)}


@patch("bot.market_movers.time.sleep")
@patch("bot.market_movers.load_market_map")
def test_scan_stops_after_consecutive_failures_and_registers_backoff(mock_map, _sleep, tmp_path):
    from bot.quotes import QuoteService

    mock_map.return_value = _many_tickers(100)
    sess = MagicMock()
    sess.get.side_effect = [MagicMock()] + [OSError("connection reset")] * 20
    result = fetch_market_movers(root=tmp_path, batch_size=10, session=sess)
    assert sess.get.call_count == 1 + 3                               # 首頁一次，三個批次失敗後就不再送
    assert result.batch_count == 10 and result.quoted == 0
    assert "連續 3 個批次失敗，停止掃描（還有 7 個批次沒有查）" in result.errors[-1]
    assert QuoteService(tmp_path).mis_backoff_seconds() > 0           # 其他查價的行程也跟著退避

    again = MagicMock()
    blocked = fetch_market_movers(root=tmp_path, batch_size=10, session=again)
    assert again.get.call_count == 0 and "退避中" in blocked.errors[0]  # 退避期間不立即重試


@patch("bot.market_movers.time.sleep")
@patch("bot.market_movers.load_market_map")
def test_scan_keeps_going_when_failures_are_not_consecutive(mock_map, _sleep):
    mock_map.return_value = _many_tickers(60)
    ok = lambda code: MagicMock(json=lambda: {"msgArray": [  # noqa: E731
        {"c": code, "z": "11", "y": "10", "v": "1", "ex": "tse", "d": "20260916"}]})
    sess = MagicMock()
    sess.get.side_effect = [MagicMock(), OSError("x"), OSError("x"), ok("1101"), OSError("x"), OSError("x"),
                            ok("1102")]
    with patch("bot.market_movers.now_tw", return_value=dt.datetime(2026, 9, 16, 10, 0)):
        result = fetch_market_movers(batch_size=10, session=sess)
    assert sess.get.call_count == 7 and result.quoted == 2 and len(result.errors) == 4


@patch("bot.price_band_heat.time.sleep")
@patch("bot.price_band_heat.load_market_map")
@patch("bot.market_movers.load_market_map")
def test_price_band_scan_stops_after_consecutive_failures(mock_map, band_map, _sleep, tmp_path):
    from bot.price_band_heat import fetch_price_band_heat

    mock_map.return_value = band_map.return_value = _many_tickers(100)
    sess = MagicMock()
    sess.get.side_effect = [MagicMock()] + [OSError("connection reset")] * 20
    result = fetch_price_band_heat(root=tmp_path, batch_size=10, session=sess)
    assert sess.get.call_count == 4 and "停止掃描" in result.errors[-1]
    again = MagicMock()
    blocked = fetch_price_band_heat(root=tmp_path, batch_size=10, session=again)
    assert again.get.call_count == 0 and "退避中" in blocked.errors[0]


class _FakeTime:
    """假時鐘：sleep 只把時間往前撥並記下來，測試不會真的等。"""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _TimedSession:
    """每個請求花 took 秒，並記下送出的時間；fail=True 時批次請求一律失敗。"""

    def __init__(self, clock: _FakeTime, took: float, fail: bool = False) -> None:
        self.clock, self.took, self.fail, self.sent_at = clock, took, fail, []

    def get(self, _url, **_kwargs):
        self.sent_at.append(self.clock.now)
        self.clock.now += self.took
        if self.fail and len(self.sent_at) > 1:
            raise OSError("connection reset")
        return MagicMock(content=b"", json=lambda: {"msgArray": []})


def _gaps(sess: _TimedSession) -> list:
    return [round(b - a, 6) for a, b in zip(sess.sent_at, sess.sent_at[1:])]


def test_scan_interval_is_within_the_reported_mis_limit():
    from bot.market_movers import SCAN_BATCH_INTERVAL_SEC

    assert SCAN_BATCH_INTERVAL_SEC == 1.7
    assert 3 * SCAN_BATCH_INTERVAL_SEC >= 5                            # 任何 5 秒內最多 3 個請求


@patch("bot.market_movers.load_market_map")
def test_market_movers_sends_one_request_every_interval(mock_map):
    mock_map.return_value = _many_tickers(50)
    clock = _FakeTime()
    sess = _TimedSession(clock, took=0.3)
    with patch("bot.market_movers.time", clock):
        result = fetch_market_movers(batch_size=10, session=sess)
    assert result.batch_count == 5 and len(sess.sent_at) == 6          # 首頁 + 5 批
    assert _gaps(sess) == [1.7] * 5                                    # 請求花的 0.3 秒算在間隔裡
    assert [round(s, 6) for s in clock.sleeps] == [1.4] * 5            # 最後一批之後不再等


@patch("bot.market_movers.load_market_map")
def test_market_movers_does_not_wait_after_a_slow_request(mock_map):
    mock_map.return_value = _many_tickers(30)
    clock = _FakeTime()
    sess = _TimedSession(clock, took=2.5)                              # 比間隔還久
    with patch("bot.market_movers.time", clock):
        fetch_market_movers(batch_size=10, session=sess)
    assert clock.sleeps == [] and _gaps(sess) == [2.5] * 3


@patch("bot.market_movers.load_market_map")
def test_market_movers_keeps_the_interval_while_batches_fail(mock_map):
    mock_map.return_value = _many_tickers(100)
    clock = _FakeTime()
    sess = _TimedSession(clock, took=0.0, fail=True)                   # 立刻失敗（例如連線被拒）
    with patch("bot.market_movers.time", clock):
        result = fetch_market_movers(batch_size=10, session=sess)
    assert len(sess.sent_at) == 1 + 3 and "停止掃描" in result.errors[-1]
    assert _gaps(sess) == [1.7] * 3 and len(clock.sleeps) == 3         # 失敗不會變成連發；停止後不再等


@patch("bot.price_band_heat.load_market_map")
@patch("bot.market_movers.load_market_map")
def test_price_band_scan_sends_one_request_every_interval(mock_map, band_map):
    from bot.price_band_heat import fetch_price_band_heat

    mock_map.return_value = band_map.return_value = _many_tickers(50)
    clock = _FakeTime()
    sess = _TimedSession(clock, took=0.3)
    with patch("bot.market_movers.time", clock), patch("bot.price_band_heat.time", clock):
        result = fetch_price_band_heat(batch_size=10, session=sess)
    assert result.batch_count == 5 and len(sess.sent_at) == 6
    assert _gaps(sess) == [1.7] * 5


def test_dashboard_keeps_full_market_scans_for_five_minutes():
    from pathlib import Path

    from bot.dashboard import cache_helpers

    assert cache_helpers.MARKET_SCAN_CACHE_TTL_SEC == 300
    source = Path(cache_helpers.__file__).read_text(encoding="utf-8")
    for name in ("cached_price_band_heat", "cached_market_movers"):
        assert f"@st.cache_data(ttl=MARKET_SCAN_CACHE_TTL_SEC, show_spinner=False)\ndef {name}(" in source
