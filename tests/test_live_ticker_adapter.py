from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from bot.query_plan import plan_query
from bot.resource_adapters import LiveTickerAdapter
from bot.source_registry import SourceRegistry


def test_live_ticker_adapter_preserves_exact_raw_provenance(tmp_path: Path) -> None:
    plan = plan_query("2330 最新盤中資料", ticker="2330")
    with SourceRegistry(tmp_path) as registry:
        source_document = registry.capture_document(
            "twse_mis",
            b'{"symbol":"2330","price":1000}',
            source_ref="twse-mis:2330:2026-09-18T13:30:00",
            suffix="json",
        )
    fake_source = patch("bot.market_source.TwsePublicMarketSource").start()
    try:
        fake_source.return_value.get_quotes.return_value = {
            "2330": {
                "symbol": "2330",
                "name": "台積電",
                "price": 1000.0,
                "prev_close": 990.0,
                "pct_chg": 1.01,
                "volume": 12345,
                "price_basis": "last_trade",
                "quote_date": "2026-09-18",
                "quote_time": "13:30:00",
                "fetched_at": "2026-09-20T03:30:00+08:00",
                "exchange": "tse",
                "source_document_id": source_document.document_id,
            },
        }
        result = LiveTickerAdapter(root=tmp_path, timeout=2).collect(plan)
    finally:
        fake_source.stop()

    assert result.status == "ok"
    assert result.live is True
    assert len(result.evidence) == 1
    item = result.evidence[0]
    assert item["source_document_id"] == source_document.document_id
    assert item["provenance_status"] == "exact"
    assert item["metadata"]["delayed_quote"] is True
    assert "1000" in item["excerpt"]


def test_live_ticker_adapter_does_not_turn_empty_quote_into_fact(tmp_path: Path) -> None:
    plan = plan_query("2330 最新盤中資料", ticker="2330")
    with patch("bot.market_source.TwsePublicMarketSource") as source_cls:
        source_cls.return_value.get_quotes.return_value = {}
        result = LiveTickerAdapter(root=tmp_path).collect(plan)

    assert result.status == "partial"
    assert result.evidence == []
    assert "不等於查無此事" in result.warnings[0]


def test_live_ticker_adapter_reuses_shared_cache_and_keeps_provenance(tmp_path: Path) -> None:
    from bot.utils import now_tw

    plan = plan_query("2330 最新盤中資料", ticker="2330")
    now = now_tw()
    with SourceRegistry(tmp_path) as registry:
        source_document = registry.capture_document(
            "twse_mis", b'{"symbol":"2330","price":1000}', source_ref="twse-mis:2330:cache", suffix="json")
    with patch("bot.market_source.TwsePublicMarketSource") as source_cls:
        source_cls.return_value.get_quotes.return_value = {
            "2330": {
                "symbol": "2330", "name": "台積電", "price": 1000.0, "prev_close": 990.0, "pct_chg": 1.01,
                "volume": 12345, "price_basis": "last_trade", "exchange": "tse", "source": "twse_mis",
                "quote_date": now.date().isoformat(), "quote_time": now.strftime("%H:%M:%S"),
                "fetched_at": now.isoformat(timespec="seconds"),
                "source_document_id": source_document.document_id,
            },
        }
        first = LiveTickerAdapter(root=tmp_path, timeout=2).collect(plan)
        second = LiveTickerAdapter(root=tmp_path, timeout=2).collect(plan)
        assert source_cls.return_value.get_quotes.call_count == 1      # 第二次用報價層的快取，不再連線

    for result in (first, second):
        assert result.status == "ok"
        item = result.evidence[0]
        assert item["source_document_id"] == source_document.document_id   # 快取的報價仍指向原本那份回應
        assert item["provenance_status"] == "exact"
        assert item["metadata"]["quote_quality"] in {"live", "indicative", "delayed", "close"}


def test_live_ticker_adapter_says_so_when_mis_is_backing_off(tmp_path: Path) -> None:
    plan = plan_query("2330 最新盤中資料", ticker="2330")
    with patch("bot.market_source.TwsePublicMarketSource") as source_cls:
        source_cls.return_value.get_quotes.return_value = {}
        LiveTickerAdapter(root=tmp_path).collect(plan)                 # 空回應：報價層登記退避
        result = LiveTickerAdapter(root=tmp_path).collect(plan)
        assert source_cls.return_value.get_quotes.call_count == 1      # 退避期間不再打 MIS

    assert result.status == "partial" and result.evidence == []
    assert "退避中" in result.warnings[0] and "不等於查無此事" in result.warnings[0]
