"""Telegram 背景補送與交易通知同送 Discord 的測試（#136）：假回應、假 sleep，不連網。"""
from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest
import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError

from bot import notifier
from bot.events.trading_handlers import NotificationHandler
from bot.events.types import (
    BotShutdownRequested,
    BotStarted,
    ClosureCompleted,
    TradeBuyFilled,
    TradeSellFilled,
)

TOKEN = "SECRET-TOKEN"
URL_ERROR = f"https://api.telegram.org/bot{TOKEN}/sendMessage"


def _resp(status=200, text="", data=None):
    return SimpleNamespace(status_code=status, ok=200 <= status < 300, text=text,
                           json=lambda: data or {})


def _telegram(monkeypatch, responses, **kwargs):
    calls, waits = [], []

    def fake_post(url, json=None, timeout=None):
        calls.append(dict(json))
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(notifier.requests, "post", fake_post)
    n = notifier.TelegramNotifier(TOKEN, "1", logger=logging.getLogger("t-resend"),
                                  sleep=waits.append, **kwargs)
    return n, calls, waits


@pytest.mark.parametrize("exc", [
    requests.ConnectTimeout(URL_ERROR),
    requests.ConnectionError(MaxRetryError(None, "/x", NewConnectionError(None, "refused")))])
def test_connection_error_retries_once_inside_one_request(monkeypatch, exc):
    n, calls, waits = _telegram(monkeypatch, [exc, _resp()])
    assert n.send_plain("x") is True
    assert waits == [notifier.CONNECT_ERROR_WAIT] and len(calls) == 2


def test_disconnect_after_request_is_not_retried_immediately(monkeypatch):
    # 對方收完請求才斷線：可能已經送到，不立即重送，交給背景補送
    exc = requests.ConnectionError(ProtocolError("Connection aborted."))
    n, calls, waits = _telegram(monkeypatch, [exc])
    assert n.send_plain("x") is False
    assert waits == [] and len(calls) == 1
    n, calls, waits = _telegram(monkeypatch, [exc, _resp()])
    n._do_send("x")
    assert waits == [notifier.RESEND_WAITS[0]] and len(calls) == 2


@pytest.mark.parametrize("retry_after, expected", [(200, 200.0), (10, 30.0), (9999, 600.0)])
def test_background_resend_respects_longer_retry_after(monkeypatch, retry_after, expected):
    limited = _resp(429, data={"parameters": {"retry_after": retry_after}})
    n, calls, waits = _telegram(monkeypatch, [limited, requests.ReadTimeout(URL_ERROR), _resp()])
    n._do_send("x")
    assert waits == [expected, notifier.RESEND_WAITS[1]]  # 之後沒再被限流就回到原訂間隔


def test_read_timeout_is_not_retried_inside_one_request(monkeypatch):
    n, calls, waits = _telegram(monkeypatch, [requests.ReadTimeout(URL_ERROR)])
    assert n.send_plain("x") is False
    assert waits == [] and len(calls) == 1


@pytest.mark.parametrize("failure, inner_wait", [
    ([_resp(503), _resp(503)], [notifier.SERVER_ERROR_WAIT]),
    ([_resp(429)], []),
    ([requests.ReadTimeout(URL_ERROR)], []),
    ([requests.ConnectTimeout(URL_ERROR)] * 2, [notifier.CONNECT_ERROR_WAIT]),
])
def test_background_send_resends_after_transient_failure(monkeypatch, caplog, failure, inner_wait):
    n, calls, waits = _telegram(monkeypatch, failure + [_resp()])
    with caplog.at_level(logging.INFO, logger="t-resend"):
        n._do_send("<b>買進</b> 2303")
    assert waits == inner_wait + [notifier.RESEND_WAITS[0]]
    assert calls[-1]["text"].startswith("（補送，原訂 ")
    assert calls[-1]["text"].endswith("）\n<b>買進</b> 2303") and calls[-1]["parse_mode"] == "HTML"
    assert "放棄" not in caplog.text and TOKEN not in caplog.text


@pytest.mark.parametrize("failure", [
    _resp(401, "Unauthorized"), _resp(400, "Bad Request: chat not found"), RuntimeError(URL_ERROR)])
def test_background_send_skips_resend_for_permanent_failure(monkeypatch, caplog, failure):
    n, calls, waits = _telegram(monkeypatch, [failure])
    with caplog.at_level(logging.WARNING, logger="t-resend"):
        n._do_send("x")
    assert waits == [] and len(calls) == 1 and TOKEN not in caplog.text


def test_background_send_gives_up_after_all_resends(monkeypatch, caplog):
    n, calls, waits = _telegram(monkeypatch, [requests.ReadTimeout(URL_ERROR)] * 4)
    with caplog.at_level(logging.WARNING, logger="t-resend"):
        n._do_send("標題\n第二行")  # 不拋
    assert waits == list(notifier.RESEND_WAITS) and len(calls) == 4
    assert "補送 3 次後仍沒送到，放棄：標題" in caplog.text and TOKEN not in caplog.text


def test_background_send_never_raises(monkeypatch, caplog):
    def bad_sleep(_):
        raise RuntimeError(URL_ERROR)

    n, _, _ = _telegram(monkeypatch, [_resp(429)])
    n._sleep = bad_sleep
    with caplog.at_level(logging.WARNING, logger="t-resend"):
        n._do_send("x")
    assert "RuntimeError" in caplog.text and TOKEN not in caplog.text


EVENTS = [
    BotStarted(symbols=("2303",), run_mode="watch", simulation=True),
    TradeBuyFilled(symbol="2303", price=50.0, quantity=1, unit="lot",
                   order_msg={}, trade_reason="enter"),
    TradeSellFilled(symbol="2303", price=51.0, quantity=1, unit="lot",
                    order_msg={}, trade_reason="tp", entry_price=50.0),
    ClosureCompleted(trade_summary="摘要"),
    BotShutdownRequested(run_mode="watch"),
]


def _publish_all(n):
    handler = NotificationHandler(n)
    for event in EVENTS:
        handler(event)
    n.notify_error("壞了")


@pytest.mark.parametrize("token, chat", [(TOKEN, "1"), ("", "")])
def test_trading_events_are_also_sent_to_extra_senders(monkeypatch, token, chat):
    telegram, discord = [], []
    n = notifier.TelegramNotifier(token, chat, extra_senders=[discord.append])
    monkeypatch.setattr(n, "_do_send", telegram.append)
    monkeypatch.setattr(notifier.threading, "Thread",
                        lambda target, args, daemon: SimpleNamespace(start=lambda: target(*args)))
    _publish_all(n)
    assert len(discord) == len(EVENTS) + 1
    assert telegram == (discord if token else [])


def test_trading_events_without_discord_only_go_to_telegram(monkeypatch):
    telegram = []
    n = notifier.TelegramNotifier(TOKEN, "1")
    monkeypatch.setattr(n, "_do_send", telegram.append)
    monkeypatch.setattr(notifier.threading, "Thread",
                        lambda target, args, daemon: SimpleNamespace(start=lambda: target(*args)))
    _publish_all(n)
    assert len(telegram) == len(EVENTS) + 1


def test_failing_extra_sender_does_not_affect_others(monkeypatch, caplog):
    def boom(_):
        raise RuntimeError(URL_ERROR)

    telegram, other = [], []
    n = notifier.TelegramNotifier(TOKEN, "1", logger=logging.getLogger("t-resend"),
                                  extra_senders=[boom, other.append])
    monkeypatch.setattr(n, "_do_send", telegram.append)
    monkeypatch.setattr(notifier.threading, "Thread",
                        lambda target, args, daemon: SimpleNamespace(start=lambda: target(*args)))
    with caplog.at_level(logging.WARNING, logger="t-resend"):
        n.send("x")
    assert telegram == ["x"] and other == ["x"] and TOKEN not in caplog.text


@pytest.mark.parametrize("discord_token, expected", [("D-TOKEN", 1), ("", 0)])
def test_strategy_wires_discord_only_when_configured(tmp_path, discord_token, expected):
    from bot.config import Settings
    from bot.events import create_event_bus
    from bot.strategy_configurable import ConfigurableStrategy

    settings = Settings(_env_file=None, run_mode="watch", simulation=True,
                        telegram_bot_token="", telegram_chat_id="",
                        discord_bot_token=discord_token, discord_user_id="42",
                        discord_channel_ids="", report_output_dir=str(tmp_path))
    strategy = ConfigurableStrategy(broker=None, settings=settings, project_root=tmp_path,
                                    publisher=create_event_bus(enable_logging=False),
                                    wire_handlers=False)
    assert len(strategy.notifier._extra_senders) == expected


def test_strategy_sends_trading_events_to_the_owner_only(tmp_path):
    from bot.config import Settings
    from bot.events import create_event_bus
    from bot.strategy_configurable import ConfigurableStrategy

    settings = Settings(_env_file=None, run_mode="watch", simulation=True,
                        telegram_bot_token="", telegram_chat_id="",
                        discord_bot_token="D-TOKEN", discord_user_id="42,43",
                        discord_channel_ids="700", report_output_dir=str(tmp_path))
    strategy = ConfigurableStrategy(broker=None, settings=settings, project_root=tmp_path,
                                    publisher=create_event_bus(enable_logging=False),
                                    wire_handlers=False)
    discord = strategy.notifier._extra_senders[0].__self__
    assert discord.user_ids == ["42"] and discord.channel_ids == []


@pytest.mark.parametrize("simulation, expected", [(True, ["900"]), (False, [])])
def test_strategy_adds_the_trade_channel_only_in_simulation(tmp_path, simulation, expected):
    from bot.config import Settings
    from bot.events import create_event_bus
    from bot.strategy_configurable import ConfigurableStrategy

    settings = Settings(_env_file=None, run_mode="watch", simulation=simulation,
                        telegram_bot_token="", telegram_chat_id="",
                        discord_bot_token="D-TOKEN", discord_user_id="42,43",
                        discord_channel_ids="700", discord_trade_channel_ids="900",
                        report_output_dir=str(tmp_path))
    strategy = ConfigurableStrategy(broker=None, settings=settings, project_root=tmp_path,
                                    publisher=create_event_bus(enable_logging=False),
                                    wire_handlers=False)
    discord = strategy.notifier._extra_senders[0].__self__
    assert discord.user_ids == ["42"] and discord.channel_ids == expected
