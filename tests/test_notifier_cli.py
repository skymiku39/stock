"""python -m bot.notifier --test 的測試：不連網、不印 token。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from bot import config, notifier


def _settings(token, chat):
    return lambda: SimpleNamespace(telegram_bot_token=token, telegram_chat_id=chat)


def test_cli_not_configured(monkeypatch, capsys):
    monkeypatch.setattr(config, "Settings", _settings("", ""))
    monkeypatch.setattr(notifier.requests, "post", lambda *a, **k: pytest.fail("不該連網"))
    assert notifier.main(["--test", "hi"]) == 1
    assert "未設定" in capsys.readouterr().out


def test_cli_sent_and_no_token_printed(monkeypatch, capsys):
    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append(json)
        return SimpleNamespace(ok=True, text="")

    monkeypatch.setattr(config, "Settings", _settings("SECRET-TOKEN", "42"))
    monkeypatch.setattr(notifier.requests, "post", fake_post)
    assert notifier.main(["--test", "你好 <&>"]) == 0
    out = capsys.readouterr()
    assert "已送出" in out.out and "SECRET-TOKEN" not in out.out + out.err
    assert calls == [{"chat_id": "42", "text": "你好 <&>"}]


def test_cli_failure(monkeypatch, capsys):
    monkeypatch.setattr(config, "Settings", _settings("T", "1"))
    monkeypatch.setattr(notifier.requests, "post", lambda *a, **k: SimpleNamespace(ok=False, text="bad"))
    assert notifier.main(["--test", "hi"]) == 1
    assert "失敗" in capsys.readouterr().out


def test_send_plain_exception_returns_false(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("https://api.telegram.org/botSECRET/sendMessage")

    monkeypatch.setattr(notifier.requests, "post", boom)
    assert notifier.TelegramNotifier("SECRET", "1").send_plain("x") is False


class _Resp:
    def __init__(self, status=200, text="", data=None):
        self.status_code, self.ok, self.text, self._data = status, 200 <= status < 300, text, data

    def json(self):
        if self._data is None:
            raise ValueError("no json")
        return self._data


def _telegram(monkeypatch, responses):
    calls, waits = [], []

    def fake_post(url, json=None, timeout=None):
        calls.append(json)
        return responses.pop(0)

    monkeypatch.setattr(notifier.requests, "post", fake_post)
    return notifier.TelegramNotifier("SECRET", "1", sleep=waits.append), calls, waits


def test_long_message_is_truncated_to_the_limit(monkeypatch):
    n, calls, _ = _telegram(monkeypatch, [_Resp()])
    assert n.send_plain("長" * 5000) is True
    assert len(calls[0]["text"]) == notifier.MAX_TEXT and calls[0]["text"].endswith("…")


def test_html_parse_failure_falls_back_to_plain_text(monkeypatch):
    bad = _Resp(400, "Bad Request: can't parse entities: Unsupported start tag")
    n, calls, _ = _telegram(monkeypatch, [bad, _Resp()])
    assert n._post({"chat_id": "1", "text": "⚠️ <b>異常</b>\nKeyError: <lambda> &amp; x", "parse_mode": "HTML"})
    assert calls[1] == {"chat_id": "1", "text": "⚠️ 異常\nKeyError: <lambda> & x"}
    # 其他的 400（例如 chat not found）不重送
    n, calls, _ = _telegram(monkeypatch, [_Resp(400, "Bad Request: chat not found")])
    assert n._post({"chat_id": "1", "text": "x", "parse_mode": "HTML"}) is False and len(calls) == 1


def test_rate_limit_and_server_error_retry_once(monkeypatch):
    n, calls, waits = _telegram(monkeypatch, [_Resp(429, "", {"parameters": {"retry_after": 2}}), _Resp()])
    assert n.send_plain("x") is True and waits == [2.0] and len(calls) == 2
    n, calls, waits = _telegram(monkeypatch, [_Resp(429, "", {"parameters": {"retry_after": 600}})])
    assert n.send_plain("x") is False and waits == [] and len(calls) == 1
    n, calls, waits = _telegram(monkeypatch, [_Resp(502, "bad gateway"), _Resp(502, "bad gateway")])
    assert n.send_plain("x") is False and waits == [notifier.SERVER_ERROR_WAIT] and len(calls) == 2


def test_exception_logs_class_name_but_not_token(monkeypatch, caplog):
    import logging

    def boom(*a, **k):
        raise ConnectionError("https://api.telegram.org/botSECRET/sendMessage")

    monkeypatch.setattr(notifier.requests, "post", boom)
    n = notifier.TelegramNotifier("SECRET", "1", logger=logging.getLogger("t-telegram"))
    with caplog.at_level(logging.WARNING, logger="t-telegram"):
        assert n.send_plain("x") is False
    assert "ConnectionError" in caplog.text and "SECRET" not in caplog.text
