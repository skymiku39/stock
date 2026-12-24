"""美股漲跌幅的基準必須是前一個交易日（2026-12-24 的隔夜重點曾把費半漲 1.75% 送成跌 2.91%）。"""
from __future__ import annotations

import datetime as dt
import json

import pandas as pd
import pytest

from bot import market_macro as mm
from bot.utils import TW_TZ

LOG = mm.get_logger("test-us-quote")
SOX = {"2026-12-21": 10125.62, "2026-12-22": 9662.64, "2026-12-23": 9831.26}


class _YF:
    """``closes``：每次呼叫 history 依序回傳的日線（最後一份重複使用）。"""

    def __init__(self, *closes):
        self.closes, self.calls = list(closes), 0

    def Ticker(self, _symbol):
        return self

    def history(self, **_kwargs):
        rows = self.closes[min(self.calls, len(self.closes) - 1)]
        self.calls += 1
        return pd.DataFrame({"Close": list(rows.values())}, index=pd.to_datetime(list(rows)))


def _without(day):
    return {k: v for k, v in SOX.items() if k != day}


def _save(root, fetched_at, price=9662.64, source_date="2026-12-22"):
    path = mm._cache_path(dt.date.fromisoformat(fetched_at[:10]), root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"fetched_at": fetched_at, "stocks": {},
                                "indices": {"^SOX": {"price": price, "source_date": source_date}}}), encoding="utf-8")


def test_complete_history_is_used_as_is(tmp_path):
    yf = _YF(SOX)
    assert mm._us_quote(yf, "^SOX", LOG, tmp_path)["pct_change"] == pytest.approx(1.745, abs=0.01)
    assert yf.calls == 1


def test_missing_previous_day_is_refetched_with_a_longer_period(tmp_path):
    yf = _YF(_without("2026-12-22"), SOX)
    assert mm._us_quote(yf, "^SOX", LOG, tmp_path)["pct_change"] == pytest.approx(1.745, abs=0.01)


def test_missing_previous_day_falls_back_to_the_saved_close(tmp_path):
    _save(tmp_path, "2026-12-23T08:50:24+08:00")
    quote = mm._us_quote(_YF(_without("2026-12-22")), "^SOX", LOG, tmp_path)
    assert quote["pct_change"] == pytest.approx(1.745, abs=0.01)
    assert quote["prev_close"] == 9662.64


def test_quote_is_dropped_when_no_trustworthy_previous_close_exists(tmp_path):
    _save(tmp_path, "2026-12-23T00:30:00+08:00")  # 12-22 盤中抓的，不是收盤
    assert mm._us_quote(_YF(_without("2026-12-22")), "^SOX", LOG, tmp_path) is None


@pytest.mark.parametrize("day, expected", [
    ("2026-12-28", "2026-12-24"),  # 聖誕節（五）與週末
    ("2026-11-27", "2026-11-25"),  # 感恩節
    ("2026-04-06", "2026-04-02"),  # 耶穌受難日
    ("2026-07-06", "2026-07-02"),  # 國慶日遇週六，前一個週五休市
    ("2026-09-08", "2026-09-04"),  # 勞動節
    ("2027-01-04", "2026-12-31"),  # 元旦（五）
    ("2026-01-20", "2026-01-16"),  # 馬丁路德金恩日
    ("2026-05-26", "2026-05-22"),  # 陣亡將士紀念日
    ("2022-01-03", "2021-12-31"),  # 元旦遇週六不補休
])
def test_previous_us_session_skips_market_holidays(day, expected):
    assert mm.previous_us_session(dt.date.fromisoformat(day)).isoformat() == expected


@pytest.mark.parametrize("spot_date, basis, state", [
    ("2026-12-23", 119.87, "正價差"), ("2026-12-22", 0.0, "unknown"), ("", 0.0, "unknown"),
])
def test_futures_basis_requires_spot_and_futures_from_the_same_day(spot_date, basis, state):
    front = {"Date": "20261223", "ContractMonth(Week)": "202701", "Last": "37391"}
    fb = mm._build_futures_basis(front, 37271.13, spot_date=spot_date)
    assert (fb.basis, fb.state) == (basis, state)
    assert ("不計算價差" in fb.note) == (state == "unknown")


def test_event_news_day_is_taipei_and_never_guessed():
    from bot.global_events_fetcher import _news_published_date

    cutoff = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
    assert _news_published_date("2026-12-23T18:05:21Z", cutoff) == dt.date(2026, 12, 24)
    assert _news_published_date("", cutoff) is None and _news_published_date("昨天", cutoff) is None


def _official_taiex(root, rows):
    from bot.stock_db import StockDB

    db = StockDB.open(root=root)
    try:
        db.conn.executemany("INSERT INTO taiex_daily(trade_date, open, high, low, close) VALUES (?, ?, ?, ?, ?)",
                            [(day, close, close, close, close) for day, close in rows.items()])
        db.conn.commit()
    finally:
        db.close()


@pytest.mark.parametrize("yahoo, date, prev_date", [
    ({"2026-12-21": 100.0, "2026-12-22": 90.0}, "2026-12-23", "2026-12-22"),   # Yahoo 晚一天：用官方
    ({"2026-12-22": 90.0, "2026-12-24": 120.0}, "2026-12-24", "2026-12-23"),   # Yahoo 較新但漏一天：基準用官方
    ({"2026-12-23": 110.0, "2026-12-24": 120.0}, "2026-12-24", "2026-12-23"),
    ({}, "2026-12-23", "2026-12-22"),
])
def test_taiex_prefers_the_official_close(tmp_path, monkeypatch, yahoo, date, prev_date):
    monkeypatch.setattr(mm, "now_tw", lambda: dt.datetime(2026, 12, 24, 8, 50))
    _official_taiex(tmp_path, {"2026-12-22": 90.0, "2026-12-23": 110.0})
    quote = mm._tw_index_quote(_YF(yahoo), LOG, tmp_path)
    assert (quote["source_date"], quote["prev_date"]) == (date, prev_date)
    assert quote["pct_change"] == pytest.approx((quote["price"] / quote["prev_close"] - 1) * 100)


def test_taiex_without_official_rows_keeps_yahoo(tmp_path):
    assert mm._tw_index_quote(_YF({"2026-12-22": 90.0, "2026-12-23": 99.0}), LOG, tmp_path)["price"] == 99.0


@pytest.mark.parametrize("spot_date, state", [("2026-12-22", "unknown"), ("2026-12-23", "逆價差")])
def test_cached_basis_from_different_days_is_cleared_on_load(tmp_path, spot_date, state):
    day = dt.date(2026, 12, 24)
    path = mm._cache_path(day, tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    index = {"symbol": "^TWII", "name": "加權", "group": "tw_index", "price": 38667.0, "prev_close": 1.0,
             "pct_change": 0.0, "volume": 0.0, "fetched_at": "", "source_date": spot_date}
    path.write_text(json.dumps({"fetched_at": "2026-12-24T08:50:00+08:00", "source_document_id": "x",
                                "indices": {"^TWII": index},
                                "futures_basis": {"futures_price": 37391.0, "spot_price": 38667.0, "basis": -1276.0,
                                                  "basis_pct": -3.3, "state": "逆價差", "asof_date": "20261223"}}),
                    encoding="utf-8")
    basis = mm._load_cache(day, tmp_path).futures_basis
    assert basis.state == state and (basis.basis == 0.0) == (state == "unknown")


def test_unknown_basis_is_not_sent_as_zero():
    from bot.prompt_inputs import macro_view

    basis = {"futures_price": 37391.0, "spot_price": 0.0, "basis": 0.0, "basis_pct": 0.0, "state": "unknown",
             "asof_date": "20261223", "contract_month": "202701"}
    assert set(macro_view({"futures_basis": basis})["futures_basis"]) == {"contract_month", "futures_price", "asof_date"}


def _adr_snapshot(monkeypatch, tmp_path, official, fx=None):
    quote = {"price": 200.0, "prev_close": 199.0, "pct_change": 0.5, "volume": 1.0,
             "source_date": "2026-12-23", "prev_date": "2026-12-22"}
    now = dt.datetime(2026, 12, 24, 8, 50, tzinfo=TW_TZ)
    monkeypatch.setattr(mm, "now_tw", lambda: now)
    monkeypatch.setattr(mm, "_import_yf", lambda: _YF(fx or {}))
    monkeypatch.setattr(mm, "_us_quote", lambda *a: dict(quote))
    monkeypatch.setattr(mm, "_tw_index_quote", lambda *a: dict(quote))
    monkeypatch.setattr(mm, "_fetch_fx_usdtwd_with_meta", lambda *a: (33.0, "2026-12-24"))
    monkeypatch.setattr(mm, "fetch_tx_futures_basis", lambda *a, **k: None)
    # Yahoo 的台股日線晚一天
    monkeypatch.setattr(mm, "_safe_quote", lambda *a, **k: {**quote, "price": 1000.0, "source_date": "2026-12-22"})
    asked = []

    def load(root, day, **_kwargs):
        asked.append(day.isoformat())
        if official is None:
            raise ValueError("twse 全市場行情只有 0 檔，可能尚未公布")
        return official

    monkeypatch.setattr("bot.price_crosscheck.load_market_quotes", load)
    return mm.fetch_macro_snapshot(root=tmp_path, use_cache=False), asked


def test_adr_premium_uses_the_official_close_of_the_same_day(monkeypatch, tmp_path):
    snap, asked = _adr_snapshot(monkeypatch, tmp_path,
                                {t: {"close": 1250.0} for t in ("2330", "2303", "3711")},
                                fx={"2026-12-23": 32.0, "2026-12-24": 33.0})
    assert asked == ["2026-12-23"]                              # 三檔 ADR 共用一次
    tsm = next(p for p in snap.adr_premiums if p.adr_symbol == "TSM")
    assert (tsm.tw_price_twd, tsm.tw_source_date, tsm.tw_source) == (1250.0, "2026-12-23", "twse:MI_INDEX")
    assert (tsm.fx_usdtwd, tsm.fx_source_date) == (32.0, "2026-12-23")   # 不用已經是隔天的最新匯率
    assert tsm.premium_pct == pytest.approx(2.4)                # 200 × 32 ÷ 5 = 1280
    assert snap.usdtwd == 33.0
    assert not [n for n in snap.notes if n.startswith("ADR")]


def test_adr_premium_is_still_withheld_when_the_day_has_no_official_close(monkeypatch, tmp_path):
    snap, asked = _adr_snapshot(monkeypatch, tmp_path, None)
    assert asked == ["2026-12-23"] and snap.adr_premiums == []
    assert any("不計算溢價" in n for n in snap.notes)


def test_adr_premium_falls_back_to_the_latest_fx_and_says_so(monkeypatch, tmp_path):
    snap, _ = _adr_snapshot(monkeypatch, tmp_path, {t: {"close": 1250.0} for t in ("2330", "2303", "3711")},
                            fx={"2026-12-24": 33.0})
    tsm = next(p for p in snap.adr_premiums if p.adr_symbol == "TSM")
    assert (tsm.fx_usdtwd, tsm.fx_source_date, tsm.temporal_status) == (33.0, "2026-12-24", "mixed")
    assert any("TSM:fx=2026-12-24" in n for n in snap.notes)
