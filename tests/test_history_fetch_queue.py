"""history_fetch_queue 單元測試。"""

from __future__ import annotations

import datetime as dt
import json
import logging
from pathlib import Path

import pytest

from bot.history_fetch_queue import (
    QueueState,
    WorkItem,
    _in_cooldown,
    _month_covered,
    _set_cooldown,
    init_state,
    load_state,
    next_work_item,
    save_state,
)
from bot.stock_db import PriceBar, StockDB, default_db_path


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path


@pytest.fixture
def db(root: Path) -> StockDB:
    return StockDB.open(path=default_db_path(root))


class TestHistoryFetchQueue:
    def test_init_and_persist(self, root: Path) -> None:
        state = init_state(
            root=root,
            start_date="2026-01-01",
            end_date="2026-02-28",
            symbols=["2330"],
        )
        assert state.symbols == ["2330"]
        assert len(state.months) == 2
        loaded = load_state(root)
        assert loaded.symbols == ["2330"]

    def test_next_skips_covered_month(self, root: Path, db: StockDB) -> None:
        db.bulk_upsert_price_bars([
            PriceBar(symbol="2330", date="2026-01-05", open=1, high=2, low=1, close=2),
            PriceBar(symbol="2330", date="2026-01-06", open=2, high=3, low=2, close=3),
            PriceBar(symbol="2330", date="2026-01-07", open=3, high=4, low=3, close=4),
            PriceBar(symbol="2330", date="2026-01-08", open=4, high=5, low=4, close=5),
            PriceBar(symbol="2330", date="2026-01-09", open=5, high=6, low=5, close=6),
            PriceBar(symbol="2330", date="2026-01-10", open=6, high=7, low=6, close=7),
            PriceBar(symbol="2330", date="2026-01-13", open=7, high=8, low=7, close=8),
            PriceBar(symbol="2330", date="2026-01-14", open=8, high=9, low=8, close=9),
            PriceBar(symbol="2330", date="2026-01-15", open=9, high=10, low=9, close=10),
            PriceBar(symbol="2330", date="2026-01-16", open=10, high=11, low=10, close=11),
        ])
        state = QueueState(
            symbols=["2330"],
            months=[(2026, 1), (2026, 2)],
        )
        item = next_work_item(state, db)
        assert item == WorkItem(symbol="2330", year=2026, month=2)

    def test_cooldown(self, root: Path) -> None:
        state = QueueState()
        now = dt.datetime(2026, 6, 10, 12, 0, 0)
        _set_cooldown(state, "2330", 30, now=now)
        assert _in_cooldown(state, "2330", now=now)
        later = now + dt.timedelta(minutes=31)
        assert not _in_cooldown(state, "2330", now=later)

    def test_month_covered_threshold(self, root: Path, db: StockDB) -> None:
        assert not _month_covered(db, "9999", 2026, 1, kind="daily")
        db.bulk_upsert_price_bars([
            PriceBar(symbol="9999", date=f"2026-01-{d:02d}", open=1, high=2, low=1, close=2)
            for d in range(1, 11)
        ])
        assert _month_covered(db, "9999", 2026, 1, kind="daily")

    def test_december_is_recognised_as_covered(self, root: Path, db: StockDB) -> None:
        db.bulk_upsert_price_bars([
            PriceBar(symbol="9999", date=f"2025-12-{d:02d}", open=1, high=2, low=1, close=2)
            for d in range(1, 11)
        ])
        assert _month_covered(db, "9999", 2025, 12, kind="daily")

    def test_yfinance_fallback_is_archived_as_cache_only_normalized_source(
        self, root: Path, db: StockDB, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from bot.history_fetch_queue import run_one_daily
        from bot.ask import AskEngine

        rows = [{
            "date": "2026-09-18",
            "open": 100.0,
            "high": 105.0,
            "low": 99.0,
            "close": 103.0,
            "volume": 12.5,
        }]
        monkeypatch.setattr("bot.history_fetch_queue.twse_is_available", lambda *args, **kwargs: False)
        monkeypatch.setattr("bot.history_fetch_queue._resolve_market", lambda *args, **kwargs: "twse")
        monkeypatch.setattr(
            "bot.history_fetch_queue.fetch_monthly_kline_yfinance",
            lambda *args, **kwargs: rows,
        )
        result = run_one_daily(
            WorkItem("2330", 2026, 9),
            root=root,
            db=db,
            logger=logging.getLogger("test-history"),
        )

        assert result.ok is True
        bars = db.get_price_history("2330", limit=1, ascending=False)
        assert bars[0].source == "yfinance"
        assert bars[0].quality_status == "partial"
        assert bars[0].source_record_id.startswith("source-doc:yfinance_stock_day:")
        source = db.get_source_document(bars[0].source_record_id)
        assert source is not None
        payload = json.loads((root / source.content_path).read_text(encoding="utf-8"))
        assert payload["adapter"] == "yfinance"
        assert payload["rows"] == rows
        assert json.loads(source.metadata_json)["provenance_status"] == "cache_only"

        result = AskEngine(root=root, db=db).ask("2330 最近股價？")
        price_items = [
            item for item in result.evidence.items
            if item["kind"] == "ticker_snapshot" and "日 K" in item["title"]
        ]
        assert price_items
        assert price_items[0]["provenance_status"] == "cache_only"


def _bars(symbol, year, month):
    return [PriceBar(symbol=symbol, date=f"{year:04d}-{month:02d}-{d:02d}", open=1, high=2, low=1, close=2)
            for d in range(1, 11)]


def test_recent_months_are_filled_for_every_symbol_before_older_ones(root: Path, db: StockDB) -> None:
    state = QueueState(symbols=["A", "B"], months=[(2026, 2), (2026, 1)])
    order = []
    while (item := next_work_item(state, db)) is not None:
        order.append((item.symbol, item.month))
    assert order == [("A", 2), ("B", 2), ("A", 1), ("B", 1)]


def test_empty_response_marks_finished_months_only_not_the_current_month(
    root: Path, db: StockDB, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bot import daily_collection, history_fetch_queue as queue
    from bot.history_fetch_queue import FetchRunResult, process_batch

    monkeypatch.setattr(queue, "now_tw", lambda: dt.datetime(2026, 2, 2, 15))
    monkeypatch.setattr(daily_collection, "extended_price_symbols", lambda r: ["X"])
    init_state(root=root, start_date="2026-01-01", end_date="2026-02-02", symbols=["X"])
    calls = []

    def fake(item, **kw):
        calls.append((item.year, item.month))
        return FetchRunResult(item=item, ok=False, http_status=200, message="無資料")

    monkeypatch.setattr(queue, "run_one_daily", fake)
    process_batch(root=root, batch_size=2, delay_sec=0, db=db)
    assert calls == [(2026, 2), (2026, 1)]
    # 當月可能只是還沒有交易日，不標空月份；上個月已結束才標。
    assert load_state(root).empty_months == {"X:2026-01": "2026-02-02"}


def test_exhausted_queue_adopts_tracked_universe_once_per_day_and_skips_known_empty_months(
    root: Path, db: StockDB, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bot import daily_collection, history_fetch_queue as queue
    from bot.history_fetch_queue import FetchRunResult, process_batch

    monkeypatch.setattr(queue, "now_tw", lambda: dt.datetime(2026, 2, 20, 15))
    monkeypatch.setattr(daily_collection, "extended_price_symbols", lambda r: ["A", "NEW"])
    db.bulk_upsert_price_bars(_bars("A", 2026, 1) + _bars("A", 2026, 2) + _bars("NEW", 2026, 2))
    init_state(root=root, start_date="2026-01-01", end_date="2026-01-31", symbols=["A"])
    calls = []

    def fake(item, **kw):
        calls.append((item.symbol, item.month))
        return FetchRunResult(item=item, ok=False, http_status=200, message="無資料")

    monkeypatch.setattr(queue, "run_one_daily", fake)
    process_batch(root=root, batch_size=5, delay_sec=0, db=db)
    state = load_state(root)
    assert state.symbols == ["A", "NEW"] and state.end_date == "2026-02-20" and state.universe_date == "2026-02-20"
    assert calls == [("NEW", 1)]                       # 只有 NEW 的一月沒資料；二月與 A 都已齊
    assert state.empty_months == {"NEW:2026-01": "2026-02-20"}
    # 同一天再跑：不重新併入，也不重抓已知沒有資料的月份。
    process_batch(root=root, batch_size=5, delay_sec=0, db=db)
    assert calls == [("NEW", 1)]
    # 隔天名單沒變、月份沒變：不重建佇列。
    monkeypatch.setattr(queue, "now_tw", lambda: dt.datetime(2026, 2, 21, 15))
    process_batch(root=root, batch_size=5, delay_sec=0, db=db)
    assert calls == [("NEW", 1)] and load_state(root).universe_date == "2026-02-21"



def test_status_summary_excludes_known_empty_months_from_pending(
    root: Path, db: StockDB, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bot import history_fetch_queue as queue

    monkeypatch.setattr(queue, "now_tw", lambda: dt.datetime(2026, 2, 20, 15))
    state = QueueState(
        symbols=["A", "B"],
        months=[(2026, 1), (2025, 12)],
        empty_months={
            "A:2025-12": "2026-02-10",   # 仍在 30 天有效期內
            "B:2025-12": "2025-12-01",   # 已過期，應重新計入 pending
        },
    )
    save_state(state, root)
    result = queue._status_summary_open_db(root, db=db)
    assert result["empty_months"] == 1
    assert result["pending_months_est"] == 3
