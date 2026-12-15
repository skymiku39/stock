"""SjBroker safety checks for quote-only modes."""

from __future__ import annotations

import pytest

import bot.broker as broker_module
from bot.broker import SjBroker
from bot.config import Settings
from shioaji.constant import Action, OrderType, QuoteType, StockOrderCond, StockPriceType


def _settings(**overrides) -> Settings:
    defaults = dict(
        symbols=["2330"],
        api_key="key",
        secret_key="secret",
        ca_path="C:/certs/Sinopac.pfx",
        ca_password="pw",
        person_id="TEST_PERSON_ID",
        simulation=False,
        _env_file=None,
    )
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[call-arg]


def test_trade_real_mode_can_activate_ca() -> None:
    broker = SjBroker(_settings(run_mode="trade"))
    assert broker._should_activate_ca() is True


def test_watch_mode_never_activates_ca() -> None:
    broker = SjBroker(_settings(run_mode="watch"))
    assert broker._should_activate_ca() is False


def test_simulation_trade_does_not_activate_ca() -> None:
    broker = SjBroker(_settings(run_mode="trade", simulation=True))
    assert broker._should_activate_ca() is False


class _OrderSpyApi:
    """假的 Shioaji：記錄有沒有任何委託或取消真的被送出去。"""

    stock_account = object()

    def __init__(self, simulation):
        self.simulation = simulation
        self.sent = []

    def place_order(self, contract, order):
        self.sent.append(("place", contract, order))
        raise AssertionError("order must not reach the broker API")

    def cancel_order(self, trade):
        self.sent.append(("cancel", trade))
        raise AssertionError("cancel must not reach the broker API")

    def update_status(self, *args, **kwargs):
        self.sent.append(("update_status", args, kwargs))


def _broker_with_spy(settings, *, api_simulation, simulation_only=False):
    broker = SjBroker(settings, simulation_only=simulation_only)
    broker.api = _OrderSpyApi(api_simulation)  # type: ignore[assignment]
    broker._contracts["2330"] = object()  # type: ignore[assignment]
    return broker


@pytest.mark.parametrize("run_mode", ["watch", "report"])
@pytest.mark.parametrize("simulation", [True, False])
def test_non_trade_mode_never_sends_orders(run_mode, simulation) -> None:
    """RUN_MODE 不是 trade：不論 SIMULATION 是什麼，買、賣、零股、市價賣都不會到券商。"""
    extra = dict(market_source="twse_public") if run_mode == "report" else {}
    broker = _broker_with_spy(_settings(run_mode=run_mode, simulation=simulation, **extra),
                              api_simulation=simulation)
    assert broker.place_order("2330", Action.Buy, 1, 100.0) is None
    assert broker.place_odd_lot_order("2330", Action.Buy, 10, 100.0) is None
    assert broker.place_odd_lot_order("2330", Action.Sell, 10, 100.0, max_sell_qty=10) is None
    assert broker.place_market_sell("2330", 1, max_sell_qty=1) is None
    assert broker.api.sent == [] and broker.last_submitted_trade is None


def test_default_settings_never_send_orders(monkeypatch) -> None:
    """.env 缺漏時的預設值（watch、模擬）本身就是擋下的狀態。"""
    for name in ("RUN_MODE", "SIMULATION", "DAY_TRADING_UNFREEZE", "DAY_TRADING_ARCHIVED"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    broker = _broker_with_spy(settings, api_simulation=True)
    assert broker.place_order("2330", Action.Buy, 1, 100.0) is None
    assert broker._should_activate_ca() is False
    assert broker.api.sent == []


@pytest.mark.parametrize("settings_simulation, api_simulation", [(False, True), (True, False), (True, None)])
def test_simulation_only_broker_refuses_anything_not_provably_simulated(settings_simulation, api_simulation) -> None:
    """simulation_only：設定或已連線的 API 任一邊不是模擬（或看不出來）就拒絕下單與取消。"""
    broker = _broker_with_spy(_settings(run_mode="trade", simulation=settings_simulation),
                              api_simulation=api_simulation, simulation_only=True)
    with pytest.raises(RuntimeError, match="production orders"):
        broker.place_order("2330", Action.Buy, 1, 100.0)
    with pytest.raises(RuntimeError, match="production orders"):
        broker.place_market_sell("2330", 1, max_sell_qty=1)
    with pytest.raises(RuntimeError, match="production cancellation"):
        broker.cancel_order(object())  # type: ignore[arg-type]
    assert broker.api.sent == []


def test_simulation_only_broker_refuses_production_login_and_reconnect(monkeypatch) -> None:
    created = []
    monkeypatch.setattr(broker_module.sj, "Shioaji", lambda **kwargs: created.append(kwargs))
    started = []
    monkeypatch.setattr(broker_module.threading, "Thread",
                        lambda *a, **k: started.append((a, k)) or (_ for _ in ()).throw(AssertionError("no thread")))
    broker = SjBroker(_settings(run_mode="trade", simulation=False), simulation_only=True)
    with pytest.raises(RuntimeError, match="production login"):
        broker.login()
    broker._handle_reconnect()
    assert created == [] and started == []
    assert not broker._reconnect_lock.locked()


def test_custom_field_is_sanitized_to_shioaji_limit() -> None:
    assert broker_module._clean_custom_field("smoke-test-123") == "smoket"
    assert broker_module._clean_custom_field("測試!@ab_cd") == "abcd"


def test_quote_type_label_for_newer_shioaji_subscribe_api() -> None:
    assert broker_module._quote_type_label(QuoteType.Tick) == "tick"
    assert broker_module._quote_type_label(QuoteType.BidAsk) == "bidask"


def test_build_stock_order_uses_cash_common_order(monkeypatch) -> None:
    captured = {}

    class FakeApi:
        stock_account = object()

        @staticmethod
        def Order(**kwargs):
            captured.update(kwargs)
            return kwargs

    monkeypatch.setattr(broker_module.sj, "StockOrder", None, raising=False)
    broker = SjBroker(_settings(run_mode="trade", simulation=True))
    broker.api = FakeApi()  # type: ignore[assignment]

    order = broker._build_stock_order(
        price=10.0,
        quantity=1,
        action=Action.Buy,
        price_type=StockPriceType.LMT,
        order_type=OrderType.ROD,
        custom_field="smoke-test",
    )

    assert order == captured
    assert captured["order_lot"].value == "Common"
    assert captured["order_cond"] == StockOrderCond.Cash
    assert captured["custom_field"] == "smoket"


def test_build_stock_order_supports_intraday_odd_lot(monkeypatch) -> None:
    from shioaji.constant import StockOrderLot

    captured = {}

    class FakeApi:
        stock_account = object()

        @staticmethod
        def Order(**kwargs):
            captured.update(kwargs)
            return kwargs

    monkeypatch.setattr(broker_module.sj, "StockOrder", None, raising=False)
    broker = SjBroker(_settings(run_mode="trade", simulation=True))
    broker.api = FakeApi()  # type: ignore[assignment]

    broker._build_stock_order(
        price=600.0,
        quantity=10,
        action=Action.Buy,
        price_type=StockPriceType.LMT,
        order_type=OrderType.ROD,
        custom_field="oddbuy",
        order_lot=StockOrderLot.IntradayOdd,
    )

    assert captured["order_lot"] == StockOrderLot.IntradayOdd
    assert captured["quantity"] == 10


def test_lookup_stock_contract_falls_back_to_market_namespace() -> None:
    contract = object()

    class MarketContracts:
        @staticmethod
        def get(symbol):
            return contract if symbol == "2330" else None

    class Stocks:
        TSE = MarketContracts()
        OTC = MarketContracts()

        @staticmethod
        def get(symbol):
            return None

    class Contracts:
        pass

    Contracts.Stocks = Stocks()

    class FakeApi:
        pass

    FakeApi.Contracts = Contracts()

    assert broker_module._lookup_stock_contract(FakeApi(), "2330") is contract


def test_fetch_ticks_uses_current_single_day_sdk_signature() -> None:
    calls = []

    class FakeApi:
        def ticks(self, contract, *, date, timeout):
            calls.append((contract, date, timeout))
            return {"ts": [1], "close": [10], "volume": [2]}

    broker = SjBroker(_settings())
    contract = object()
    broker.api = FakeApi()  # type: ignore[assignment]
    broker._contracts["2330"] = contract

    result = broker.fetch_ticks("2330", "2026-09-16", "2026-09-16", timeout_ms=1234)

    assert result == {"ts": [1], "close": [10], "volume": [2]}
    assert calls == [(contract, "2026-09-16", 1234)]


def test_fetch_ticks_merges_multiple_days_for_current_sdk() -> None:
    class FakeApi:
        def ticks(self, contract, *, date, timeout):
            return {
                "ts": [int(date[-2:])],
                "close": [10],
                "volume": [2],
                "exchange": "TSE",
            }

    broker = SjBroker(_settings())
    broker.api = FakeApi()  # type: ignore[assignment]
    broker._contracts["2330"] = object()

    result = broker.fetch_ticks("2330", "2026-09-16", "2026-09-17")

    assert result["ts"] == [16, 17]
    assert result["close"] == [10, 10]
    assert result["volume"] == [2, 2]
    assert result["exchange"] == "TSE"


def test_quote_subscriptions_stop_at_the_broker_limit(caplog) -> None:
    """用假的 api 物件，不登入券商。"""
    calls = []

    class FakeQuote:
        @staticmethod
        def subscribe(contract, quote_type=None):
            calls.append((contract, quote_type))

    class FakeApi:
        quote = FakeQuote()

    broker = SjBroker(_settings(run_mode="watch", simulation=True))
    broker.api = FakeApi()  # type: ignore[assignment]
    broker.get_contract = lambda symbol: symbol  # type: ignore[method-assign]
    limit = broker_module.MAX_QUOTE_SUBSCRIPTIONS
    for i in range(limit // 2):
        broker.subscribe_tick(f"{1000 + i}")
        broker.subscribe_bidask(f"{1000 + i}")
    assert len(calls) == limit == len(broker._subscriptions)

    with caplog.at_level("ERROR", logger=broker.logger.name):
        broker.subscribe_tick("9999")
        broker.subscribe_bidask("9999")
    assert len(calls) == limit and "9999" not in broker._subscribed_symbols      # 超過上限的不送出
    assert "已達永豐上限 200 個" in caplog.text and "9999" in caplog.text

    broker.subscribe_tick("1000")                                               # 已訂過的（斷線重訂）不受影響
    assert len(calls) == limit + 1
    broker._subscriptions.discard(("1001", "tick"))                             # 有空位後就能再訂
    broker.subscribe_tick("9999")
    assert ("9999", "tick") in broker._subscriptions
