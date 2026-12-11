"""當沖封存閘門測試。"""

from __future__ import annotations

import pytest

from bot.archive_status import day_trading_trade_blocked, trade_block_message
from bot.config import Settings


def _settings(**overrides) -> Settings:
    defaults = dict(symbols=["2330"], simulation=False, _env_file=None)
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[call-arg]


class TestDayTradingArchive:
    def test_trade_blocked_when_archived(self) -> None:
        s = _settings(
            run_mode="trade",
            day_trading_archived=True,
            day_trading_unfreeze=False,
        )
        assert day_trading_trade_blocked(s) is True

    def test_trade_allowed_when_unfrozen(self) -> None:
        s = _settings(
            run_mode="trade",
            day_trading_archived=True,
            day_trading_unfreeze=True,
        )
        assert day_trading_trade_blocked(s) is False

    def test_watch_not_blocked(self) -> None:
        s = _settings(run_mode="watch")
        assert day_trading_trade_blocked(s) is False

    def test_simulation_preserves_production_archive(self) -> None:
        s = _settings(run_mode="trade", simulation=True)
        assert day_trading_trade_blocked(s) is False
        assert day_trading_trade_blocked(s.model_copy(update={"simulation": False})) is True

    def test_block_message_mentions_unfreeze(self) -> None:
        msg = trade_block_message(_settings(run_mode="trade"))
        assert "DAY_TRADING_UNFREEZE" in msg

    def test_preflight_archive_fail(self) -> None:
        from bot.preflight import _check_env

        results = _check_env(
            _settings(
                run_mode="trade",
                api_key="k",
                secret_key="s",
                symbols=["2330"],
            ),
        )
        archive = [c for c in results if c.name == "當沖模組封存"]
        assert archive and archive[0].status == "fail"


@pytest.mark.parametrize("strategy_type", ["configurable", "etf_follow", "smile_curve"])
def test_main_exits_before_broker_login_for_real_trade(tmp_path, monkeypatch, strategy_type) -> None:
    """RUN_MODE=trade 且 SIMULATION=false（未解除封存）：任何策略都在建立券商連線之前結束。"""
    from unittest.mock import patch

    from bot import main

    monkeypatch.chdir(tmp_path)
    settings = _settings(run_mode="trade", api_key="k", secret_key="s", strategy_type=strategy_type,
                         symbols_auto_merge=False)
    with patch.object(main, "Settings", return_value=settings), \
         patch.object(main, "bootstrap_event_bus") as bus, \
         patch.object(main, "_acquire_instance_lock") as lock, \
         patch("bot.broker.SjBroker") as broker:
        with pytest.raises(SystemExit) as exit_info:
            main.main(["--root", str(tmp_path)])
    assert exit_info.value.code == 1
    broker.assert_not_called()
    bus.assert_not_called()
    lock.assert_not_called()
