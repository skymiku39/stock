"""Discord bot 私訊通知：全部用假的 session，不連網。"""
from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from bot import discord_notify as dn


class FakeResp:
    def __init__(self, status=200, data=None):
        self.status_code = status
        self.ok = 200 <= status < 300
        self._data = data if data is not None else {}

    def json(self):
        if isinstance(self._data, Exception):
            raise self._data
        return self._data


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, json=None, headers=None, timeout=None, data=None, files=None):
        self.calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout,
                           "data": data, "files": files})
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def _notifier(responses, **kw):
    session = FakeSession(responses)
    n = dn.DiscordNotifier("TOKEN123", "42", session=session, sleep=kw.pop("sleep", lambda s: None),
                           logger=kw.pop("logger", logging.getLogger("t-discord")))
    return n, session


def test_disabled_without_token_or_user():
    for token, user in (("", "1"), ("t", ""), ("", "")):
        n = dn.DiscordNotifier(token, user, session=FakeSession([]))
        assert not n.enabled
        assert n.send_plain("x") is False
        n.send("x")  # 不拋、不開執行緒


def test_opens_dm_then_sends_and_caches_channel():
    n, s = _notifier([FakeResp(200, {"id": "999"}), FakeResp(200, {"id": "m1"}),
                      FakeResp(200, {"id": "m2"})])
    assert n.send_plain("第一則") is True
    assert n.send_plain("第二則") is True
    urls = [c["url"] for c in s.calls]
    assert urls == [f"{dn.API_BASE}/users/@me/channels", f"{dn.API_BASE}/channels/999/messages",
                    f"{dn.API_BASE}/channels/999/messages"]
    assert s.calls[0]["json"] == {"recipient_id": "42"}
    assert s.calls[1]["json"]["content"] == "第一則"
    assert s.calls[1]["json"]["allowed_mentions"] == {"parse": []}
    assert s.calls[1]["headers"]["Authorization"] == "Bot TOKEN123"
    assert all(c["timeout"] for c in s.calls)


def test_strips_telegram_html_and_truncates():
    assert dn.to_discord_text("<b>買進</b> 2330\n<pre>a &lt; b</pre>") == "買進 2330\na < b"
    long = dn.to_discord_text("字" * 2500)
    assert len(long) == dn.MAX_CONTENT and long.endswith("…")


def test_dm_forbidden_returns_false_and_logs_hint_without_token(caplog):
    n, s = _notifier([FakeResp(403, {"code": 50007, "message": "Cannot send messages"})])
    with caplog.at_level(logging.WARNING, logger="t-discord"):
        assert n.send_plain("x") is False
    assert "50007" in caplog.text and "同一個伺服器" in caplog.text
    assert "TOKEN123" not in caplog.text


def test_message_failure_after_channel(caplog):
    n, s = _notifier([FakeResp(200, {"id": "9"}), FakeResp(401, {"code": 0})])
    with caplog.at_level(logging.WARNING, logger="t-discord"):
        assert n.send_plain("x") is False
    assert "token 無效" in caplog.text and "TOKEN123" not in caplog.text


def test_rate_limit_retries_once_when_short():
    waits = []
    n, s = _notifier([FakeResp(200, {"id": "9"}), FakeResp(429, {"retry_after": 1.5}),
                      FakeResp(200, {"id": "m"})], sleep=waits.append)
    assert n.send_plain("x") is True
    assert waits == [1.5] and len(s.calls) == 3


def test_rate_limit_too_long_gives_up():
    waits = []
    n, s = _notifier([FakeResp(200, {"id": "9"}), FakeResp(429, {"retry_after": 60})],
                     sleep=waits.append)
    assert n.send_plain("x") is False
    assert waits == [] and len(s.calls) == 2


def test_network_exception_never_raises_or_logs_token(caplog):
    n, s = _notifier([RuntimeError("boom Bot TOKEN123")])
    with caplog.at_level(logging.WARNING, logger="t-discord"):
        assert n.send_plain("x") is False
    assert "TOKEN123" not in caplog.text


def test_send_runs_in_background_thread():
    n, s = _notifier([FakeResp(200, {"id": "9"}), FakeResp(200, {})])
    started = []

    class FakeThread:
        def __init__(self, target, args, daemon):
            started.append(daemon)
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    import bot.discord_notify as mod
    orig = mod.threading.Thread
    mod.threading.Thread = FakeThread
    try:
        n.send("背景")
    finally:
        mod.threading.Thread = orig
    assert started == [True] and s.calls[-1]["json"]["content"] == "背景"


@pytest.mark.parametrize("configured, ok, code", [(False, True, 1), (True, True, 0), (True, False, 1)])
def test_cli(monkeypatch, capsys, configured, ok, code):
    settings = SimpleNamespace(discord_bot_token="SECRETTOKEN" if configured else "",
                               discord_user_id="1" if configured else "",
                               discord_channel_ids="")
    monkeypatch.setattr("bot.config.Settings", lambda: settings)
    monkeypatch.setattr(dn.DiscordNotifier, "send_plain", lambda self, text: ok)
    assert dn.main(["--test", "hi"]) == code
    out = capsys.readouterr().out
    assert "SECRETTOKEN" not in out


def test_success_is_logged_without_token(caplog):
    n, _ = _notifier([FakeResp(200, {"id": "999"}), FakeResp(200, {"id": "m1"})])
    with caplog.at_level(logging.INFO, logger="t-discord"):
        assert n.send_plain("美股隔夜重點（12-01）\n第二行") is True
    assert "Discord 已送出：美股隔夜重點（12-01）" in caplog.text
    assert "第二行" not in caplog.text and "TOKEN123" not in caplog.text


def test_send_embed_without_and_with_image():
    import json as _json

    n, s = _notifier([FakeResp(200, {"id": "999"}), FakeResp(200, {"id": "m1"}),
                      FakeResp(200, {"id": "m2"})])
    embed = {"title": "標題", "fields": []}
    assert n.send_embed(embed) is True
    assert s.calls[1]["json"] == {"embeds": [embed], "allowed_mentions": {"parse": []}}
    assert s.calls[1]["headers"]["Content-Type"] == "application/json"

    assert n.send_embed(embed, image=b"PNGDATA", image_name="o.png", content="<b>嗨</b>") is True
    call = s.calls[2]
    assert call["json"] is None and "Content-Type" not in call["headers"]
    payload = _json.loads(call["data"]["payload_json"])
    assert payload["attachments"] == [{"id": 0, "filename": "o.png"}]
    assert payload["content"] == "嗨" and payload["embeds"] == [embed]
    assert call["files"] == {"files[0]": ("o.png", b"PNGDATA", "image/png")}


def test_send_embed_failure_and_disabled():
    n, _ = _notifier([FakeResp(200, {"id": "999"}), FakeResp(400, {"code": 50035})])
    assert n.send_embed({"title": "x"}) is False
    n, _ = _notifier([RuntimeError("boom TOKEN123")])
    assert n.send_embed({"title": "x"}) is False
    assert dn.DiscordNotifier("", "", session=FakeSession([])).send_embed({"title": "x"}) is False


def test_server_error_retries_once_then_gives_up(caplog):
    waits = []
    n, s = _notifier([FakeResp(200, {"id": "9"}), FakeResp(502), FakeResp(200, {"id": "m"})],
                     sleep=waits.append)
    assert n.send_plain("x") is True
    assert waits == [dn.SERVER_ERROR_WAIT] and len(s.calls) == 3
    n, s = _notifier([FakeResp(200, {"id": "9"}), FakeResp(503), FakeResp(503)])
    with caplog.at_level(logging.WARNING, logger="t-discord"):
        assert n.send_plain("x") is False
    assert len(s.calls) == 3 and "HTTP 503" in caplog.text


def test_dm_channel_without_id_is_logged(caplog):
    n, s = _notifier([FakeResp(200, {})])
    with caplog.at_level(logging.WARNING, logger="t-discord"):
        assert n.send_plain("x") is False
    assert "私訊頻道" in caplog.text and len(s.calls) == 1


def test_network_exception_logs_only_the_class_name(caplog):
    n, s = _notifier([ConnectionError("boom Bot TOKEN123")])
    with caplog.at_level(logging.WARNING, logger="t-discord"):
        assert n.send_embed({"title": "t"}) is False
    assert "ConnectionError" in caplog.text and "TOKEN123" not in caplog.text


# --- 多個目的地：私訊對象與伺服器頻道 ---

def _multi(responses, users="42", channels="700", **kw):
    session = FakeSession(responses)
    n = dn.DiscordNotifier("TOKEN123", users, session=session, sleep=lambda s: None,
                           logger=logging.getLogger("t-discord"), channel_ids=channels, **kw)
    return n, session


def test_parse_ids_splits_dedupes_and_keeps_order():
    assert dn.parse_ids(" 1, 2；3\n2 ,") == ["1", "2", "3"]
    assert dn.parse_ids(["5", 6]) == ["5", "6"]
    assert dn.parse_ids("") == [] and dn.parse_ids(None) == []


def test_channel_only_is_enabled_and_posts_straight_to_the_channel():
    n, s = _multi([FakeResp(200, {"id": "m"})], users="")
    assert n.enabled
    assert n.send_plain("公告") is True
    assert [c["url"] for c in s.calls] == [f"{dn.API_BASE}/channels/700/messages"]
    assert s.calls[0]["json"]["allowed_mentions"] == {"parse": []}


def test_sends_to_every_user_and_channel():
    n, s = _multi([FakeResp(200, {"id": "d1"}), FakeResp(200, {}), FakeResp(200, {"id": "d2"}),
                   FakeResp(200, {}), FakeResp(200, {}), FakeResp(200, {})],
                  users="42,43", channels="700, 701")
    assert n.send_plain("x") is True
    assert [c["url"].removeprefix(dn.API_BASE) for c in s.calls] == [
        "/users/@me/channels", "/channels/d1/messages", "/users/@me/channels",
        "/channels/d2/messages", "/channels/700/messages", "/channels/701/messages"]
    assert [s.calls[i]["json"] for i in (0, 2)] == [{"recipient_id": "42"}, {"recipient_id": "43"}]


def test_one_target_failing_does_not_stop_the_others(caplog):
    n, s = _multi([FakeResp(200, {"id": "d1"}), FakeResp(200, {}),
                   FakeResp(403, {"code": 50001, "message": "Missing Access"})])
    with caplog.at_level(logging.INFO, logger="t-discord"):
        assert n.send_plain("標題") is True  # 有人收到就算送出，呼叫端不會整批重送
    assert "50001" in caplog.text and "檢視頻道" in caplog.text
    assert "沒送到的目的地（共 2 個，送到 1 個）：頻道 700" in caplog.text
    assert "Discord 已送出：標題" in caplog.text and "TOKEN123" not in caplog.text


def test_exception_on_one_target_still_reaches_the_next(caplog):
    n, s = _multi([RuntimeError("boom Bot TOKEN123"), FakeResp(200, {})])
    with caplog.at_level(logging.WARNING, logger="t-discord"):
        assert n.send_plain("x") is True
    assert "私訊 42" in caplog.text and "TOKEN123" not in caplog.text


def test_all_targets_failing_returns_false():
    n, s = _multi([FakeResp(403, {"code": 50007}), FakeResp(403, {"code": 50013})])
    assert n.send_plain("x") is False


def test_embed_with_image_is_attached_for_every_target():
    n, s = _multi([FakeResp(200, {"id": "d1"}), FakeResp(200, {}), FakeResp(200, {})])
    assert n.send_embed({"title": "t"}, image=b"png", image_name="a.png") is True
    posts = [c for c in s.calls if c["url"].endswith("/messages")]
    assert [c["url"].removeprefix(dn.API_BASE) for c in posts] == [
        "/channels/d1/messages", "/channels/700/messages"]
    assert all(c["files"]["files[0]"][1] == b"png" for c in posts)
    assert posts[0]["files"] is not posts[1]["files"]
