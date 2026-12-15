"""Tests for price_band_heat."""
from __future__ import annotations

import datetime as dt
from unittest.mock import MagicMock, patch

from bot.market_movers import MoverRow
from bot.price_band_heat import (
    MarketScanResult,
    _is_dr_like,
    fetch_price_band_heat,
    rank_price_band,
)


def test_is_dr_like():
    assert _is_dr_like(MoverRow(ticker="9105", name="致富-DR"))
    assert not _is_dr_like(MoverRow(ticker="2538", name="基隆"))


@patch("bot.price_band_heat._scan_all_quotes")
def test_fetch_price_band_heat_ranks_by_volume(mock_scan):
    mock_scan.return_value = (
        {
            "2538": MoverRow(ticker="2538", name="基隆", price=10.15, volume=200, pct_chg=0.5, quote_date="2026-09-16"),
            "2323": MoverRow(ticker="2323", name="士林電", price=11.2, volume=5000, pct_chg=3.0, quote_date="2026-09-16"),
            "2330": MoverRow(ticker="2330", name="台積電", price=1000.0, volume=99999, pct_chg=1.0, quote_date="2026-09-16"),
            "9105": MoverRow(ticker="9105", name="致富-DR", price=9.74, volume=40000, pct_chg=5.0, quote_date="2026-09-16"),
        },
        4,
        1,
        [],
    )
    with patch("bot.price_band_heat.now_tw", return_value=dt.datetime(2026, 9, 16, 10, 0)):
        result = fetch_price_band_heat(
            price_low=9.0,
            price_high=12.5,
            limit=10,
            exclude_dr=True,
            session=MagicMock(),
        )
    assert result.band_count == 2
    assert result.rows[0].ticker == "2323"
    assert result.rows[0].band_rank == 1
    assert result.rows[1].ticker == "2538"
    assert result.rows[1].band_rank == 2


def _scan() -> MarketScanResult:
    return MarketScanResult(
        asof="2026-09-16T10:00:00", source_date="2026-09-16", scanned=4, batch_count=1, duration_sec=88.0,
        errors=["批次 3/45 失敗: x"],
        rows=[
            MoverRow(ticker="2538", name="基隆", price=10.15, volume=200, pct_chg=0.5, quote_date="2026-09-16"),
            MoverRow(ticker="2323", name="士林電", price=11.2, volume=5000, pct_chg=3.0, quote_date="2026-09-16"),
            MoverRow(ticker="2330", name="台積電", price=1000.0, volume=99999, pct_chg=1.0, quote_date="2026-09-16"),
            MoverRow(ticker="9105", name="致富-DR", price=9.74, volume=40000, pct_chg=5.0, quote_date="2026-09-16"),
            MoverRow(ticker="1101", name="沒報價", price=None, volume=0, quote_date="2026-09-16"),
        ],
    )


def test_rank_price_band_filters_one_scan_locally_without_rescanning():
    scan = MarketScanResult.from_dict(_scan().to_dict())          # 儀表板快取的是 dict，要能原樣還原
    assert scan == _scan()
    with patch("bot.price_band_heat._scan_all_quotes", side_effect=AssertionError("不該重新掃描")):
        default = rank_price_band(scan, price_low=9.0, price_high=12.5, limit=10, exclude_dr=True)
        with_dr = rank_price_band(scan, price_low=9.0, price_high=12.5, limit=10, exclude_dr=False)
        narrow = rank_price_band(scan, price_low=11.0, price_high=9.9, limit=10)        # 上下限顛倒也可以
        top1 = rank_price_band(scan, price_low=9.0, price_high=12.5, limit=1, exclude_dr=False,
                               watch_symbols=["2323"])
        wide = rank_price_band(scan, price_low=5.0, price_high=2000.0, limit=10)
    assert [r.ticker for r in default.rows] == ["2323", "2538"]
    assert [r.ticker for r in with_dr.rows] == ["9105", "2323", "2538"] and with_dr.band_count == 3
    assert [r.ticker for r in narrow.rows] == ["2538"] and (narrow.price_low, narrow.price_high) == (9.9, 11.0)
    assert [r.ticker for r in top1.rows] == ["9105"] and top1.band_count == 3 and not top1.rows[0].in_watchlist
    assert [r.ticker for r in wide.rows] == ["2330", "2323", "2538"]
    # 全市場量排名不受價格區間影響；掃描本身的資訊原樣帶出來
    assert {r.ticker: r.market_volume_rank for r in default.rows} == {"2323": 3, "2538": 4}
    assert (default.asof, default.scanned, default.quoted, default.duration_sec) == ("2026-09-16T10:00:00", 4, 4, 88.0)
    assert default.errors == ["批次 3/45 失敗: x"] and scan.errors == ["批次 3/45 失敗: x"]
