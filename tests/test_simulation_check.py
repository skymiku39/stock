import datetime as dt
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from shioaji.constant import OrderState

from bot.broker import SjBroker
from bot.config import Settings
from bot.events.bus import InMemoryEventBus
from bot.events.types import NotifyRequested
from bot.models import MarketTick, PositionInfo
from bot.paper_broker import PaperApi
from bot.recorder import TradeRecorder
from bot.simulation_check import _strategy, run_local
from bot.strategy import ORDER_CANCEL_MAX_ATTEMPTS, ORDER_CANCEL_RETRY_SECONDS
from bot.strategy_smile import SmileCurveStrategy
from bot.trade_cost import buy_cash_required
from bot.utils import now_tw


def setup(root, *, auto_fill=True, **overrides):
    params = dict(_env_file=None, api_key="local", secret_key="local", run_mode="trade",
                  simulation=True, strategy_type="smile_curve", symbols=["0050"],
                  symbols_auto_merge=False, max_fund=5000, daily_fund_budget=0,
                  use_odd_lot=True, smile_base_lot=10, odd_lot_max_shares=20,
                  min_price=0, max_price=0, telegram_bot_token="", telegram_chat_id="",
                  llm_gate_enabled=False, llm_sell_gate_enabled=False,
                  llm_intraday_review_enabled=False)
    params.update(overrides)
    settings = Settings(**params)
    broker = SjBroker(settings, simulation_only=True)
    api = PaperApi(settings, broker._dispatch_order_callback, auto_fill=auto_fill)
    broker.api = api
    broker._contracts["0050"] = api.contract("0050")
    return _strategy(settings, broker, root), api


def tick(strategy, price):
    with patch("bot.strategy_smile.now_tw_time", return_value=dt.time(10)):
        strategy.on_tick(MarketTick(now_tw(), "0050", price, 1, 0, 100, "local_paper"))


def update_once(strategy):
    strategy._running = True
    with patch("bot.strategy.time.sleep", side_effect=lambda _: setattr(strategy, "_running", False)):
        strategy._order_status_updater()


def test_all_strategies_finish_real_adapter_paper_cycles(tmp_path):
    result = run_local(tmp_path)
    assert result["result"] == "passed"
    assert len(result["cases"]) == 6
    assert all(case["final_positions"] == case["pending_orders"] == case["fund_used"] == 0
               for case in result["cases"])
    assert not list((tmp_path / "data").glob("trades_*.csv"))


def test_partial_fill_keeps_pending_reservation_and_share_unit(tmp_path):
    strategy, api = setup(tmp_path, auto_fill=False)
    tick(strategy, 100)
    tick(strategy, 98)
    trade = api.trades[0]
    assert strategy.engines["0050"].state.tiers_done == set()
    api.fill(trade, 4)
    assert strategy.positions["0050"].quantity == 4
    assert strategy.positions["0050"].unit == "share"
    assert strategy._has_pending("0050")
    assert strategy.risk.effective_fund_remaining() < 5000 - 980
    tick(strategy, 96)
    assert len(api.trades) == 1
    api.fill(trade, 6)
    assert strategy.positions["0050"].quantity == 10
    assert not strategy._has_pending("0050")
    assert strategy.engines["0050"].state.tiers_done == {0}


def test_partial_fill_full_exit_reconciles_cash_cost_basis_and_recorded_pnl(tmp_path):
    strategy, api = setup(tmp_path, auto_fill=False)
    tick(strategy, 100)
    tick(strategy, 98)
    api.fill(api.trades[0], 4)
    api.fill(api.trades[0], 6)
    assert api.cash == pytest.approx(4018)  # 980 notional + two configured minimum fill fees.
    assert strategy.risk.fund_used == pytest.approx(982)
    assert strategy._position_pnl_pct('0050', 102) == pytest.approx(100 * 35.98 / 982)
    assert strategy._place_stop_sell('0050', 10, 'accuracy_check')
    api.fill(api.trades[-1], 10, price=102)
    # Independent ledger: receive 1020 - 1 commission - 1.02 ETF tax; cost 982.
    assert api.cash == pytest.approx(5035.98)
    assert strategy.risk.state.realized_pnl_twd == pytest.approx(35.98)
    assert strategy.risk.fund_used == 0
    assert not strategy.positions
    assert strategy.recorder._records[-1]['pnl_twd'] == pytest.approx(35.98)


@pytest.mark.parametrize('kind', ['configurable', 'smile_curve'])
def test_cost_basis_survives_restart_after_partial_fills(tmp_path, kind):
    strategy, api = setup(tmp_path, auto_fill=False, strategy_type=kind)
    assert strategy._place_buy('0050', 98, 10, unit='share')
    api.fill(api.trades[0], 4)
    api.fill(api.trades[0], 6)
    restored = _strategy(strategy.settings, strategy.broker, tmp_path)
    restored._run_startup_safety_and_restore()
    assert restored._place_stop_sell('0050', 10, 'accuracy_check')
    api.fill(api.trades[-1], 10, price=102)
    assert restored.risk.state.realized_pnl_twd == pytest.approx(35.98)
    assert restored.risk.fund_used == 0


def test_overnight_partial_fill_costs_survive_daily_counter_reset(tmp_path):
    from bot.risk_guard import RiskGuard
    strategy, api = setup(tmp_path, auto_fill=False)
    tick(strategy, 100)
    tick(strategy, 98)
    api.fill(api.trades[0], 4)
    api.fill(api.trades[0], 6)
    with patch('bot.risk_guard.now_tw', return_value=now_tw() + dt.timedelta(days=1)):
        restored = RiskGuard(strategy.settings, project_root=strategy.risk.project_root)
        assert restored.state.today_orders == 0
        assert restored.fund_used == pytest.approx(982)
        pnl = restored.on_exit_filled('0050', 98, 102, 10, unit='share', position_closed=True, sell_tax_rate=.001)
        assert pnl == pytest.approx(35.98)
        assert restored.fund_used == 0


def test_duplicate_fill_never_creates_extra_inventory(tmp_path):
    strategy, api = setup(tmp_path)
    tick(strategy, 100)
    tick(strategy, 98)
    strategy._on_order_callback(OrderState.StockDeal, api.messages[0])
    assert strategy.positions["0050"].quantity == 10
    assert strategy.recorder.deal_count == 1


def test_cancel_unfilled_buy_can_retry_tier(tmp_path):
    strategy, api = setup(tmp_path, auto_fill=False)
    tick(strategy, 100)
    tick(strategy, 98)
    api.cancel_order(api.trades[0])
    update_once(strategy)
    assert not strategy._has_pending("0050")
    assert strategy.risk.effective_fund_remaining() == 5000
    assert not strategy.engines["0050"].state.tiers_done
    tick(strategy, 98)
    assert len(api.trades) == 2


def test_cancel_partially_filled_buy_releases_only_remaining_reservation(tmp_path):
    strategy, api = setup(tmp_path, auto_fill=False)
    tick(strategy, 100)
    tick(strategy, 98)
    api.fill(api.trades[0], 4)
    api.cancel_order(api.trades[0])
    update_once(strategy)
    assert not strategy._has_pending("0050")
    assert strategy.risk.effective_fund_remaining() == pytest.approx(
        5000 - buy_cash_required(98, 4, "share", settings=strategy.settings))
    assert strategy.positions["0050"].quantity == 4


def _timeout_buy(tmp_path, **overrides):
    """Place one unfilled buy at monotonic t=1000; return (strategy, api, clock)."""
    strategy, api = setup(tmp_path, auto_fill=False, **overrides)
    clock = [1000.0]
    with patch("bot.strategy.time.monotonic", side_effect=lambda: clock[0]):
        tick(strategy, 100)
        tick(strategy, 98)
    assert len(api.trades) == 1
    return strategy, api, clock


def _update_at(strategy, clock, now):
    clock[0] = now
    with patch("bot.strategy.time.monotonic", side_effect=lambda: clock[0]):
        update_once(strategy)


def test_stale_buy_not_cancelled_before_timeout(tmp_path):
    strategy, api, clock = _timeout_buy(tmp_path)
    _update_at(strategy, clock, 1119.0)
    assert api.trades[0].status.status.value != "Cancelled"
    assert strategy._has_pending("0050")


def test_stale_buy_cancelled_releases_reservation_and_allows_retry(tmp_path):
    strategy, api, clock = _timeout_buy(tmp_path)
    _update_at(strategy, clock, 1121.0)
    assert api.trades[0].status.status.value == "Cancelled"
    assert not strategy._has_pending("0050")
    assert strategy.risk.effective_fund_remaining() == 5000
    assert not strategy.engines["0050"].state.tiers_done
    tick(strategy, 98)
    assert len(api.trades) == 2


def test_stale_partially_filled_buy_cancels_only_remainder(tmp_path):
    strategy, api, clock = _timeout_buy(tmp_path)
    api.fill(api.trades[0], 4)
    _update_at(strategy, clock, 1121.0)
    assert api.trades[0].status.status.value == "Cancelled"
    assert not strategy._has_pending("0050")
    assert strategy.positions["0050"].quantity == 4
    assert strategy.risk.effective_fund_remaining() == pytest.approx(
        5000 - buy_cash_required(98, 4, "share", settings=strategy.settings))


def test_stale_sell_cancelled_keeps_position_and_can_resell(tmp_path):
    strategy, api = setup(tmp_path, auto_fill=False)
    tick(strategy, 100)
    tick(strategy, 98)
    api.fill(api.trades[0], 10)
    assert strategy.positions["0050"].quantity == 10
    clock = [1000.0]
    with patch("bot.strategy.time.monotonic", side_effect=lambda: clock[0]):
        assert strategy._place_stop_sell("0050", 10, "accuracy_check")
    assert len(api.trades) == 2
    assert strategy._has_pending("0050")
    _update_at(strategy, clock, 1121.0)
    assert api.trades[1].status.status.value == "Cancelled"
    assert not strategy._has_pending("0050")
    assert strategy.positions["0050"].quantity == 10
    assert strategy._place_stop_sell("0050", 10, "accuracy_check")
    assert len(api.trades) == 3


def test_stale_cancel_requested_only_once(tmp_path):
    strategy, api, clock = _timeout_buy(tmp_path)
    with patch.object(strategy.broker, "cancel_order") as cancel:
        _update_at(strategy, clock, 1121.0)
        _update_at(strategy, clock, 1130.0)
    assert cancel.call_count == 1
    # 成功送出後，過了重試間隔也不重送。
    with patch.object(strategy.broker, "cancel_order") as cancel:
        _update_at(strategy, clock, 1300.0)
    assert cancel.call_count == 0


@pytest.mark.parametrize("failure", [{"return_value": None}, {"side_effect": RuntimeError("broker down")}])
def test_stale_cancel_failure_retries_with_spacing_then_succeeds_once(tmp_path, failure):
    """取消送出失敗（回 None 或丟例外）要重試，但不能每次輪詢都送；成功後不再送。"""
    strategy, api, clock = _timeout_buy(tmp_path)
    with patch.object(strategy.broker, "cancel_order", **failure) as cancel:
        _update_at(strategy, clock, 1121.0)
        assert cancel.call_count == 1
        _update_at(strategy, clock, 1121.0 + ORDER_CANCEL_RETRY_SECONDS - 1)
        assert cancel.call_count == 1
    assert strategy._has_pending("0050")
    with patch.object(strategy.broker, "cancel_order") as cancel:
        _update_at(strategy, clock, 1121.0 + ORDER_CANCEL_RETRY_SECONDS)
        _update_at(strategy, clock, 1121.0 + ORDER_CANCEL_RETRY_SECONDS * 3)
    assert cancel.call_count == 1


def test_stale_cancel_failure_retry_cancels_and_frees_symbol(tmp_path):
    strategy, api, clock = _timeout_buy(tmp_path)
    with patch.object(strategy.broker, "cancel_order", return_value=None):
        _update_at(strategy, clock, 1121.0)
    _update_at(strategy, clock, 1121.0 + ORDER_CANCEL_RETRY_SECONDS)
    assert api.trades[0].status.status.value == "Cancelled"
    assert not strategy._has_pending("0050")


def test_stale_cancel_gives_up_after_max_attempts_and_alerts_once(tmp_path, caplog):
    strategy, api, clock = _timeout_buy(tmp_path)
    alerts = []
    strategy._publisher.subscribe(NotifyRequested, alerts.append)
    with patch.object(strategy.broker, "cancel_order", return_value=None) as cancel, \
            caplog.at_level("ERROR"):
        for step in range(ORDER_CANCEL_MAX_ATTEMPTS + 3):
            _update_at(strategy, clock, 1121.0 + ORDER_CANCEL_RETRY_SECONDS * step)
    assert cancel.call_count == ORDER_CANCEL_MAX_ATTEMPTS
    assert len(alerts) == 1 and "0050" in alerts[0].text
    assert any(r.levelname == "ERROR" and "0050" in r.getMessage() for r in caplog.records)
    # 出場要保持可用：不拉 Kill Switch。
    assert not strategy.risk.is_kill_switch_engaged()


def test_stale_cancel_disabled_when_timeout_zero(tmp_path):
    strategy, api, clock = _timeout_buy(tmp_path, smile_order_timeout_seconds=0)
    _update_at(strategy, clock, 100000.0)
    assert api.trades[0].status.status.value != "Cancelled"
    assert strategy._has_pending("0050")


def test_no_sale_at_rebound_if_fees_still_make_batch_unprofitable(tmp_path):
    strategy, api = setup(tmp_path, smile_base_lot=1)
    tick(strategy, 100)
    tick(strategy, 99)
    tick(strategy, 100)
    assert len(api.trades) == 1
    tick(strategy, 104)
    assert len(api.trades) == 2
    assert not strategy.positions


def test_smile_additions_respect_aggregate_position_cap(tmp_path):
    strategy, api = setup(tmp_path, max_lot_per_symbol=1, smile_base_lot=800,
                          odd_lot_max_shares=999, max_fund=500000)
    tick(strategy, 100)
    tick(strategy, 98)
    tick(strategy, 96)
    tick(strategy, 94)
    assert strategy.positions["0050"].quantity == 1000
    assert len(api.trades) == 2


def test_smile_state_and_records_restore_after_restart(tmp_path):
    strategy, api = setup(tmp_path)
    tick(strategy, 100)
    tick(strategy, 98)
    restored = _strategy(strategy.settings, strategy.broker, tmp_path)
    restored._run_startup_safety_and_restore()
    assert restored.positions["0050"].quantity == 10
    assert restored.positions["0050"].unit == "share"
    assert restored.engines["0050"].state.tiers_done == {0}
    tick(restored, 102)
    assert not restored.positions
    assert len(pd.read_csv(restored._state_root / "data" / f"trades_{now_tw().date()}.csv")) == 2


def test_smile_forces_auto_merge_off(tmp_path):
    strategy, _ = setup(tmp_path)
    s2 = SmileCurveStrategy(strategy.broker, strategy.settings.model_copy(
        update={"symbols_auto_merge": True}), tmp_path)
    assert s2.settings.symbols_auto_merge is False


def test_smile_unsupported_symbol_raises_at_construction(tmp_path):
    with pytest.raises(ValueError, match="不支援"):
        setup(tmp_path, symbols=["00878"])


@pytest.mark.parametrize("content", [
    "{broken", '{"0050": {"reference": 100}}',
    "",                                                      # 寫到一半當掉留下的空檔
    '{"0050": {"reference": 100, "tiers_done": [0], "bottom_dates": [], "lots": [{"entry_price": 98',
    "[]", "null", '{"0050": "x"}',                          # 合法 JSON 但不是狀態檔的形狀
    '{"0050": {"reference": 100, "tiers_done": [], "bottom_dates": [], "lots": [{"price": 98}]}}',
])
def test_smile_corrupt_state_fails_closed(tmp_path, content):
    strategy, _ = setup(tmp_path)
    path = strategy._smile_state_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    with pytest.raises(RuntimeError) as err:
        _strategy(strategy.settings, strategy.broker, tmp_path)
    assert str(path.resolve()) in str(err.value) and ".bak" in str(err.value)


@pytest.mark.parametrize("lost", ["deleted", "emptied"])
def test_smile_lost_state_with_open_position_refuses_to_start(tmp_path, lost):
    """狀態檔不見或變成空的、但成交紀錄還有持倉：不能當成沒有部位重新開始買，啟動就要失敗。"""
    strategy, api = setup(tmp_path)
    tick(strategy, 100)
    tick(strategy, 98)
    assert strategy.positions["0050"].quantity == 10
    if lost == "deleted":
        strategy._smile_state_path.rename(strategy._smile_state_path.with_name("smile_state.lost"))
    else:
        strategy._smile_state_path.write_text("{}", encoding="utf-8")
    restored = _strategy(strategy.settings, strategy.broker, tmp_path)
    with pytest.raises(RuntimeError, match="do not reconcile"):
        restored._run_startup_safety_and_restore()
    assert len(api.trades) == 1


def test_smile_unresolved_order_from_previous_run_refuses_to_start(tmp_path):
    """上一次執行留下還沒成交也沒取消的委託：重啟後不知道它會不會成交，不能直接開始交易。"""
    strategy, api = setup(tmp_path, auto_fill=False)
    tick(strategy, 100)
    tick(strategy, 98)
    assert len(api.trades) == 1 and strategy._has_pending("0050")
    restored = _strategy(strategy.settings, strategy.broker, tmp_path)
    with pytest.raises(RuntimeError, match="Unresolved simulation orders"):
        restored._run_startup_safety_and_restore()
    assert len(api.trades) == 1


def test_smile_state_save_keeps_previous_backup(tmp_path):
    strategy, _ = setup(tmp_path)
    strategy._save_smile_state()
    first = strategy._smile_state_path.read_text(encoding="utf-8")
    strategy.engines["0050"].state.reference = 123.0
    strategy._save_smile_state()
    bak = strategy._smile_state_path.with_name("smile_state.json.bak")
    assert bak.read_text(encoding="utf-8") == first
    assert strategy._smile_state_path.read_text(encoding="utf-8") != first


def test_smile_never_applies_day_trade_forced_close(tmp_path):
    strategy, _ = setup(tmp_path)
    tick(strategy, 100)
    tick(strategy, 98)
    strategy._running = True
    with patch("bot.strategy_smile.now_tw_time", return_value=dt.time(13, 30)):
        strategy._position_closure()
    assert strategy.positions["0050"].quantity == 10
    assert not strategy._running


def test_real_smile_rejected_before_strategy_initialization(tmp_path):
    settings = Settings(_env_file=None, run_mode="trade", simulation=False, api_key="local")
    with pytest.raises(ValueError, match="SIMULATION=true"):
        SmileCurveStrategy(None, settings, project_root=tmp_path)


def test_simulation_fence_blocks_changed_settings_or_production_api(tmp_path):
    strategy, api = setup(tmp_path)
    strategy.settings.simulation = False
    with pytest.raises(RuntimeError, match="production orders"):
        strategy.broker.place_odd_lot_order("0050", "Buy", 1, 100)
    with pytest.raises(RuntimeError, match="production login"):
        strategy.broker.login()
    assert not api.trades


def test_simulation_skips_unsupported_balance_but_enforces_budget(tmp_path):
    strategy, api = setup(tmp_path)
    with patch.object(strategy.broker, "get_available_balance", side_effect=AssertionError("No sim balance API")):
        tick(strategy, 100)
        tick(strategy, 98)
    assert strategy.positions["0050"].quantity == 10
    assert strategy.risk.fund_used <= 5000


def test_recorder_preserves_previous_session_and_exports_idempotently(tmp_path):
    first = TradeRecorder(str(tmp_path))
    first.record_deal(dict(code="0050", action="Buy", price=100, quantity=1, ordno="B1"), unit="share")
    target = first.export_csv()
    first.export_csv()
    second = TradeRecorder(str(tmp_path))
    second.record_deal(dict(code="0050", action="Sell", price=104, quantity=1, ordno="S1"), unit="share")
    second.export_csv()
    second.export_csv()
    assert list(pd.read_csv(target)["action"]) == ["Buy", "Sell"]


def test_main_dispatches_smile_and_blocks_real_before_login(tmp_path, monkeypatch):
    from bot import main
    monkeypatch.chdir(tmp_path)
    settings = Settings(_env_file=None, api_key="local", secret_key="local", run_mode="trade", simulation=True,
                        strategy_type="smile_curve", symbols=["0050"], symbols_auto_merge=False)
    with patch.object(main, "Settings", return_value=settings), \
         patch.object(main, "bootstrap_event_bus", return_value=InMemoryEventBus()), \
         patch.object(main, "_acquire_instance_lock"), patch.object(main, "_release_instance_lock"), \
         patch("bot.broker.SjBroker") as broker, \
         patch("bot.strategy_smile.SmileCurveStrategy") as smile, \
         patch("bot.strategy_configurable.ConfigurableStrategy") as configurable, \
         patch("bot.main.signal.signal"):
        main.main(["--root", str(tmp_path)])
        smile.assert_called_once()
        configurable.assert_not_called()
        broker.assert_called_once_with(settings, simulation_only=True)
        settings.simulation = False
        broker.reset_mock()
        with pytest.raises(SystemExit):
            main.main(["--root", str(tmp_path)])
        broker.assert_not_called()


def test_simulate_cli_overrides_production_env_in_memory(tmp_path, monkeypatch):
    from bot import main
    monkeypatch.chdir(tmp_path)
    settings = Settings(_env_file=None, api_key="local", secret_key="local", simulation=False,
                        symbols=["0050"], symbols_auto_merge=False)
    with patch.object(main, "Settings", return_value=settings), \
         patch.object(main, "bootstrap_event_bus", return_value=InMemoryEventBus()), \
         patch.object(main, "_acquire_instance_lock"), patch.object(main, "_release_instance_lock"), \
         patch("bot.broker.SjBroker") as broker, \
         patch("bot.strategy_smile.SmileCurveStrategy"), patch("bot.main.signal.signal"):
        main.main(["--root", str(tmp_path), "--simulate", "--strategy", "smile_curve"])
        effective = broker.call_args.args[0]
        assert effective.simulation is True and effective.run_mode == "trade"
        assert effective.use_odd_lot and effective.smile_base_lot == 100
        assert not settings.simulation and settings.run_mode == "watch"
        assert not effective.day_trading_unfreeze


def test_terminal_status_without_fill_callbacks_keeps_order_blocked(tmp_path):
    strategy, api = setup(tmp_path, auto_fill=False)
    tick(strategy, 100)
    tick(strategy, 98)
    from shioaji.constant import Status
    api.trades[0].status.status = Status.Cancelled
    api.trades[0].status.deal_quantity = 4
    update_once(strategy)
    assert strategy._has_pending("0050")
    assert strategy.engines["0050"].state.tiers_done == set()


@pytest.mark.parametrize("auto_fill", [True, False])
def test_shioaji_acceptance_requires_both_fills_and_cancels_timeout(tmp_path, monkeypatch, auto_fill):
    import bot.simulation_check as check
    (tmp_path / ".env").write_text("API_KEY=local\nSECRET_KEY=local\nSIMULATION=false\n", encoding="utf-8")
    created = []

    def factory(settings, **kwargs):
        assert settings.simulation is True and kwargs["simulation_only"] is True
        broker = SjBroker(settings, **kwargs)
        api = PaperApi(settings, broker._dispatch_order_callback, auto_fill=auto_fill)
        broker.api = api
        broker._contracts["0050"] = api.contract("0050")
        broker.login = lambda: True
        created.append(api)
        return broker

    monkeypatch.setattr(check, "SjBroker", factory)
    if not auto_fill:
        monkeypatch.setattr(check.time, "monotonic", MagicMock(side_effect=[0, 0, 2]))
    result = check.run_shioaji(tmp_path / "output", tmp_path, 1)
    assert result["final_test_position_shares"] == 0
    assert result["production_orders"] == 0
    if auto_fill:
        assert result["result"] == "passed"
        assert result["fill_records"] == 2
    else:
        assert result["result"] == "blocked"
        assert len(created[0].trades) == 1
        assert result["cleanup"][0]["status"] == "Cancelled"


def test_startup_failure_logs_out_and_releases_instance_lock(tmp_path, monkeypatch):
    from bot import main
    monkeypatch.chdir(tmp_path)
    settings = Settings(_env_file=None, api_key="local", secret_key="local", run_mode="trade",
                        simulation=True, strategy_type="smile_curve", symbols=["0050"],
                        symbols_auto_merge=False)
    with patch.object(main, "Settings", return_value=settings), \
         patch.object(main, "bootstrap_event_bus", return_value=InMemoryEventBus()), \
         patch.object(main, "_acquire_instance_lock"), patch.object(main, "_release_instance_lock") as release, \
         patch("bot.broker.SjBroker") as broker, \
         patch("bot.strategy_smile.SmileCurveStrategy", side_effect=ValueError("bad settings")):
        with pytest.raises(ValueError, match="bad settings"):
            main.main(["--root", str(tmp_path)])
        broker.return_value.logout.assert_called_once()
        release.assert_called_once()


def _two_lot_position(tmp_path, **overrides):
    """Fixed reference 100; lot A bought at 99 (10 shares), lot B at 94 (20 shares)."""
    strategy, api = setup(tmp_path, smile_reference_prices={"0050": 100.0}, **overrides)
    tick(strategy, 100)
    tick(strategy, 99)
    tick(strategy, 94)
    assert len(api.trades) == 2
    assert strategy.positions["0050"].quantity == 30
    return strategy, api


def test_whole_position_sold_in_one_order_when_overall_profit_despite_losing_lot(tmp_path):
    # Min fee 5 per trade: lot A (gain 10) loses after fees, lot B (gain 120) carries the position.
    strategy, api = _two_lot_position(tmp_path, broker_min_fee=5)
    e = strategy.engines["0050"]
    assert not e._is_profitable_sell(e.open_lots[0], 100)
    assert e._position_profitable(100)
    tick(strategy, 100)
    assert len(api.trades) == 3
    assert api.trades[2].order.quantity == 30
    assert not strategy.positions


def test_no_sell_order_when_whole_position_not_profitable(tmp_path):
    # A large minimum fee makes the 130 gross profit lose money overall.
    strategy, api = _two_lot_position(tmp_path, broker_min_fee=100)
    e = strategy.engines["0050"]
    assert not e._position_profitable(100)
    tick(strategy, 100)
    assert len(api.trades) == 2
    assert strategy.positions["0050"].quantity == 30


def test_live_kill_switch_file_blocks_simulation_buy(tmp_path):
    strategy, api = setup(tmp_path)
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / ".kill_switch").write_text("manual", encoding="utf-8")
    tick(strategy, 100)
    tick(strategy, 98)
    assert strategy.risk.is_kill_switch_engaged()
    assert api.trades == []


def test_smile_tick_refuses_to_act_when_connected_api_is_not_simulation(tmp_path):
    """連線中的 API 不是模擬（或設定被改成非模擬）：微笑策略每個 tick 都先檢查，不產生任何委託。"""
    strategy, api = setup(tmp_path)
    tick(strategy, 100)
    with patch.object(type(api), "simulation", new=False):
        with pytest.raises(RuntimeError, match="must be connected to simulation"):
            tick(strategy, 98)
    strategy.settings.simulation = False
    with pytest.raises(RuntimeError, match="must be connected to simulation"):
        tick(strategy, 98)
    assert api.trades == []


def _tick_on(strategy, price, days=0):
    with patch("bot.strategy_smile.now_tw_time", return_value=dt.time(10)):
        strategy.on_tick(MarketTick(now_tw() + dt.timedelta(days=days), "0050", price, 1, 0, 100, "local_paper"))


def test_unrealized_loss_guard_blocks_buy_engages_kill_switch_but_allows_average_cost_sell(tmp_path):
    strategy, api = _two_lot_position(tmp_path)
    strategy.settings.smile_max_unrealized_loss_pct = 2.0  # limit 100 TWD of 5000
    assert not strategy.risk.is_kill_switch_engaged()
    tick(strategy, 90)  # unrealized about -170 TWD, tier 2 would otherwise buy
    assert len(api.trades) == 2
    assert strategy.risk.is_kill_switch_engaged()
    assert "smile_unrealized_loss" in strategy.risk.kill_switch_path.read_text(encoding="utf-8")
    tick(strategy, 101)  # average-cost sell still allowed
    assert len(api.trades) == 3
    assert api.trades[2].order.quantity == 30
    assert not strategy.positions


def test_unrealized_loss_guard_disabled_with_zero(tmp_path):
    strategy, api = _two_lot_position(tmp_path)
    strategy.settings.smile_max_unrealized_loss_pct = 0.0
    tick(strategy, 90)
    assert len(api.trades) == 3
    assert not strategy.risk.is_kill_switch_engaged()


def test_bottom_dca_day_cap_stops_third_day(tmp_path):
    strategy, api = setup(tmp_path, smile_reference_prices={"0050": 100.0}, max_fund=100000,
                          smile_max_unrealized_loss_pct=0, smile_max_bottom_dca_days=2)
    _tick_on(strategy, 100)
    for _ in range(5):  # four tiers, then bottom DCA of day 0
        _tick_on(strategy, 90)
    assert len(api.trades) == 5
    _tick_on(strategy, 90, days=1)
    assert len(api.trades) == 6
    _tick_on(strategy, 90, days=2)
    assert len(api.trades) == 6
    assert len(strategy.engines["0050"].state.bottom_dca_done_dates) == 2


def test_reference_trails_new_high_while_flat_then_buys_dip(tmp_path):
    strategy, api = setup(tmp_path)
    tick(strategy, 100)
    tick(strategy, 110)
    e = strategy.engines["0050"]
    assert e.state.reference == 110 and api.trades == []
    saved = json.loads(strategy._smile_state_path.read_text(encoding="utf-8"))
    assert saved["0050"]["reference"] == 110
    tick(strategy, 108.5)
    assert len(api.trades) == 1
    tick(strategy, 109)  # holding: reference must not move
    assert e.state.reference == 110


def test_symbol_stop_loss_sells_whole_position_and_disables_symbol(tmp_path):
    strategy, api = _two_lot_position(tmp_path, smile_symbol_stop_loss_pct=10,
                                      smile_max_unrealized_loss_pct=0)
    tick(strategy, 90)  # about -6%: third tier buys, no stop
    assert len(api.trades) == 3 and strategy.positions["0050"].quantity == 50
    tick(strategy, 80)  # about -14% of cost
    assert len(api.trades) == 4
    assert str(api.trades[3].order.action).endswith("Sell")
    assert api.trades[3].order.quantity == 50
    assert not strategy.positions
    e = strategy.engines["0050"]
    assert e.state.disabled and not e.open_lots
    assert strategy.risk.state.realized_pnl_twd < 0
    assert not strategy.risk.is_kill_switch_engaged()
    tick(strategy, 70)
    tick(strategy, 120)
    assert len(api.trades) == 4
    saved = json.loads(strategy._smile_state_path.read_text(encoding="utf-8"))
    assert saved["0050"]["disabled"] is True
    restored = _strategy(strategy.settings, strategy.broker, tmp_path)
    assert restored.engines["0050"].state.disabled


def test_symbol_stop_loss_disabled_with_zero(tmp_path):
    strategy, api = _two_lot_position(tmp_path, smile_symbol_stop_loss_pct=0,
                                      smile_max_unrealized_loss_pct=0)
    tick(strategy, 90)
    tick(strategy, 60)
    assert all(str(t.order.action).endswith("Buy") for t in api.trades)
    assert not strategy.engines["0050"].state.disabled


def _age_lots(strategy, days=400):
    old = (now_tw().date() - dt.timedelta(days=days)).isoformat()
    for lot in strategy.engines["0050"].state.lots:
        lot.entry_date = old


def test_hold_expiry_sells_whole_position_and_starts_cooldown_after_a_loss(tmp_path):
    strategy, api = _two_lot_position(tmp_path, smile_max_hold_days=30,
                                      smile_reentry_cooldown_days=20,
                                      smile_symbol_stop_loss_pct=0,
                                      smile_max_unrealized_loss_pct=0)
    tick(strategy, 97)  # 還沒到期：不賣（兩階都買過，也不再買）
    assert len(api.trades) == 2
    _age_lots(strategy)
    tick(strategy, 95)  # 到期：整個部位賣出，成本約 95.67，認賠
    assert len(api.trades) == 3
    assert str(api.trades[2].order.action).endswith("Sell")
    assert api.trades[2].order.quantity == 30
    assert not strategy.positions
    e = strategy.engines["0050"]
    today = now_tw().date()
    assert not e.open_lots and not e.state.disabled and not e.state.tiers_done
    assert e.state.cooldown_until == (today + dt.timedelta(days=20)).isoformat()
    tick(strategy, 90)  # 冷卻中不買
    assert len(api.trades) == 3
    saved = json.loads(strategy._smile_state_path.read_text(encoding="utf-8"))
    assert saved["0050"]["cooldown_until"] == e.state.cooldown_until
    restored = _strategy(strategy.settings, strategy.broker, tmp_path)
    assert restored.engines["0050"].state.cooldown_until == e.state.cooldown_until
    e.state.cooldown_until = today.isoformat()  # 冷卻期滿
    tick(strategy, 90)
    assert len(api.trades) == 4 and str(api.trades[3].order.action).endswith("Buy")


def test_profitable_hold_expiry_has_no_cooldown(tmp_path):
    strategy, api = _two_lot_position(tmp_path, smile_max_hold_days=30,
                                      smile_reentry_cooldown_days=20,
                                      smile_symbol_stop_loss_pct=0)
    _age_lots(strategy)
    tick(strategy, 99)  # 低於標準價 100 但整個部位有淨利：到期賣出
    assert len(api.trades) == 3 and not strategy.positions
    assert strategy.engines["0050"].state.cooldown_until == ""


def test_take_profit_sells_below_reference(tmp_path):
    strategy, api = _two_lot_position(tmp_path, smile_take_profit_pct=2)
    tick(strategy, 96)  # 淨利不到 2%
    assert len(api.trades) == 2
    tick(strategy, 99)  # 成本約 95.67，淨利約 3%
    assert len(api.trades) == 3
    assert str(api.trades[2].order.action).endswith("Sell")
    assert api.trades[2].order.quantity == 30
    e = strategy.engines["0050"]
    assert not strategy.positions and not e.state.disabled and not e.state.tiers_done


def test_bottom_dca_switch_stops_daily_adds(tmp_path):
    strategy, api = setup(tmp_path, smile_reference_prices={"0050": 100.0}, max_fund=100000,
                          smile_max_unrealized_loss_pct=0, smile_symbol_stop_loss_pct=0,
                          smile_buy_tiers="1:1,2:1", smile_bottom_dca_enabled=False)
    tick(strategy, 100)
    for price in (99, 97, 96, 95):
        tick(strategy, price)
    assert len(api.trades) == 2


def test_equity_sizing_grows_after_profit_and_survives_restart(tmp_path):
    strategy, api = setup(tmp_path, smile_reference_prices={"0050": 100.0}, max_fund=100000,
                          odd_lot_max_shares=999, smile_buy_tiers="1:1,50:1",
                          smile_initial_fund=5000, smile_unit_equity_pct=50,
                          smile_symbol_stop_loss_pct=0, smile_max_unrealized_loss_pct=0)
    tick(strategy, 100)
    tick(strategy, 99)  # 5000 × 50% ÷ 99 → 25 股
    assert api.trades[0].order.quantity == 25
    tick(strategy, 106)  # 回到標準價之上且有淨利：全賣
    assert not strategy.positions
    realized = strategy._smile_account.realized_pnl_twd
    assert 150 < realized <= 175
    saved = json.loads(strategy._smile_state_path.read_text(encoding="utf-8"))
    assert saved["_account"]["realized_pnl_twd"] == pytest.approx(realized)
    restored = _strategy(strategy.settings, strategy.broker, tmp_path)
    restored._run_startup_safety_and_restore()
    assert restored._smile_account.realized_pnl_twd == pytest.approx(realized)
    assert set(restored.engines) == {"0050"}  # 帳戶資料不會被當成代號
    tick(restored, 99)  # 權益約 5170 → 26 股
    assert api.trades[-1].order.quantity == 26
    assert str(api.trades[-1].order.action).endswith("Buy")


def test_equity_cap_limits_buying_below_max_fund(tmp_path):
    strategy, api = setup(tmp_path, smile_reference_prices={"0050": 100.0}, max_fund=100000,
                          odd_lot_max_shares=999, smile_buy_tiers="1:1,50:1",
                          smile_initial_fund=2000, smile_unit_equity_pct=500,
                          smile_symbol_stop_loss_pct=0, smile_max_unrealized_loss_pct=0)
    tick(strategy, 100)
    tick(strategy, 99)  # 想買 101 股（約 1 萬元），但權益只有 2000
    assert api.trades[0].order.quantity == 20
