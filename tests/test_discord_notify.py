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


# --- 連線錯誤重試與背景補送（#134）---

from datetime import datetime  # noqa: E402

import requests  # noqa: E402
from urllib3.exceptions import (  # noqa: E402
    MaxRetryError,
    NameResolutionError,
    NewConnectionError,
    ProtocolError,
)

DUE = datetime(2026, 12, 23, 9, 5)


def _refused():
    """連線被拒絕時 requests 實際丟出的例外結構。"""
    return requests.ConnectionError(
        MaxRetryError(None, "/x", NewConnectionError(None, "refused Bot TOKEN123")))


@pytest.mark.parametrize("exc", [
    _refused(), requests.ConnectTimeout("t"),
    requests.ConnectionError(MaxRetryError(None, "/x", NameResolutionError("h", None, OSError("dns"))))])
def test_connection_error_retries_once_and_sends_a_single_message(exc):
    waits = []
    n, s = _notifier([FakeResp(200, {"id": "9"}), exc,
                      FakeResp(200, {"id": "m"})], sleep=waits.append)
    assert n.send_plain("x") is True
    assert waits == [dn.CONNECT_ERROR_WAIT]
    assert [c["url"].removeprefix(dn.API_BASE) for c in s.calls] == [
        "/users/@me/channels", "/channels/9/messages", "/channels/9/messages"]


def test_connection_error_twice_gives_up_without_token_in_log(caplog):
    n, s = _notifier([requests.ConnectTimeout("t TOKEN123"), _refused()])
    with caplog.at_level(logging.WARNING, logger="t-discord"):
        assert n.send_plain("x") is False
    assert len(s.calls) == 2 and "ConnectionError" in caplog.text and "TOKEN123" not in caplog.text


@pytest.mark.parametrize("exc", [
    requests.ConnectionError(ProtocolError("Connection aborted.")),
    requests.ConnectionError(MaxRetryError(None, "/x", ProtocolError("reset"))),
    requests.ConnectionError()])
def test_disconnect_after_request_is_not_retried_immediately(exc):
    # 對方收完請求才斷線：可能已經送到，不立即重送，交給背景補送
    waits = []
    n, s = _notifier([FakeResp(200, {"id": "9"}), exc], sleep=waits.append)
    assert n.send_plain("x") is False
    assert waits == [] and len(s.calls) == 2
    n, s = _notifier([FakeResp(200, {"id": "9"}), exc, FakeResp(200, {})], sleep=waits.append)
    n._send_with_resend("x", DUE)
    assert waits == [dn.RESEND_WAITS[0]] and len(s.calls) == 3


def test_read_timeout_is_not_retried_inside_one_request():
    # 讀取逾時時對方可能已經收到，馬上重送會變兩則
    n, s = _notifier([FakeResp(200, {"id": "9"}), requests.ReadTimeout("slow")])
    assert n.send_plain("x") is False
    assert len(s.calls) == 2


def test_error_hint_for_no_mutual_guild(caplog):
    n, _ = _notifier([FakeResp(403, {"code": 50278})])
    with caplog.at_level(logging.WARNING, logger="t-discord"):
        assert n.send_plain("x") is False
    assert "50278" in caplog.text and "邀請連結" in caplog.text


def test_background_send_resends_after_transient_failure(caplog):
    waits = []
    n, s = _notifier([FakeResp(200, {"id": "9"}), FakeResp(503), FakeResp(503),  # 第一次：5xx 兩次
                      FakeResp(200, {"id": "m"})], sleep=waits.append)            # 補送成功
    with caplog.at_level(logging.INFO, logger="t-discord"):
        n._send_with_resend("1514 接近單檔停損\n第二行", DUE)
    assert waits == [dn.SERVER_ERROR_WAIT, dn.RESEND_WAITS[0]]
    content = s.calls[-1]["json"]["content"]
    assert content.startswith("（補送，原訂 09:05）") and content.endswith("1514 接近單檔停損\n第二行")
    assert "放棄" not in caplog.text


def test_background_send_does_not_resend_when_first_try_succeeds():
    waits = []
    n, s = _notifier([FakeResp(200, {"id": "9"}), FakeResp(200, {})], sleep=waits.append)
    n._send_with_resend("x", DUE)
    assert waits == [] and len(s.calls) == 2


def test_background_send_only_resends_to_targets_that_missed():
    waits = []
    session = FakeSession([FakeResp(200, {"id": "d1"}), FakeResp(200, {}),            # 私訊送到
                           _refused(), _refused(),  # 頻道連不上
                           FakeResp(200, {})])                                       # 補送只打頻道
    n = dn.DiscordNotifier("TOKEN123", "42", session=session, sleep=waits.append,
                           logger=logging.getLogger("t-discord"), channel_ids="700")
    n._send_with_resend("x", DUE)
    urls = [c["url"].removeprefix(dn.API_BASE) for c in session.calls]
    assert urls == ["/users/@me/channels", "/channels/d1/messages", "/channels/700/messages",
                    "/channels/700/messages", "/channels/700/messages"]
    assert session.calls[1]["json"]["content"] == "x"
    assert session.calls[-1]["json"]["content"].startswith("（補送")


def test_background_send_skips_resend_for_permanent_failure():
    # 權限不足、token 無效：重送也不會好，不補送
    waits = []
    n, s = _notifier([FakeResp(403, {"code": 50007})], sleep=waits.append)
    n._send_with_resend("x", DUE)
    assert waits == [] and len(s.calls) == 1
    n, s = _notifier([RuntimeError("bug")], sleep=waits.append)
    n._send_with_resend("x", DUE)
    assert waits == [] and len(s.calls) == 1


def test_background_send_gives_up_after_all_resends(caplog):
    waits = []
    n, s = _notifier([FakeResp(200, {"id": "9"})] + [FakeResp(429, {"retry_after": 60})] * 4,
                     sleep=waits.append)
    with caplog.at_level(logging.WARNING, logger="t-discord"):
        n._send_with_resend("標題", DUE)  # 不拋
    assert waits == [60.0, 120.0, 300.0] and len(s.calls) == 5  # 第一次補送照對方要求等 60 秒
    assert "補送 3 次後仍有 1 個目的地沒送到，放棄：標題" in caplog.text


@pytest.mark.parametrize("retry_after, expected", [(200, 200.0), (10, 30.0), (9999, 600.0)])
def test_background_resend_respects_longer_retry_after(retry_after, expected):
    waits = []
    n, s = _notifier([FakeResp(200, {"id": "9"}), FakeResp(429, {"retry_after": retry_after}),
                      requests.ReadTimeout("slow"), FakeResp(200, {})], sleep=waits.append)
    n._send_with_resend("x", DUE)
    assert waits == [expected, dn.RESEND_WAITS[1]]  # 之後沒再被限流就回到原訂間隔


def test_background_resend_waits_for_the_longest_retry_after_among_targets():
    waits = []
    session = FakeSession([FakeResp(429, {"retry_after": 90}), FakeResp(429, {"retry_after": 40}),
                           FakeResp(200, {}), FakeResp(200, {})])
    n = dn.DiscordNotifier("TOKEN123", "", session=session, sleep=waits.append,
                           logger=logging.getLogger("t-discord"), channel_ids="700,701")
    n._send_with_resend("x", DUE)
    assert waits == [90.0] and len(session.calls) == 4


def test_resend_shows_the_time_send_was_called(monkeypatch):
    clock, threads = [DUE], []
    monkeypatch.setattr(dn, "now_tw", lambda: clock[0])
    monkeypatch.setattr(dn.threading, "Thread", lambda target, args, daemon: SimpleNamespace(
        start=lambda: threads.append(lambda: target(*args))))
    n, s = _notifier([FakeResp(200, {"id": "9"}), requests.ReadTimeout("slow"), FakeResp(200, {})])
    n.send("提醒")
    clock[0] = datetime(2026, 12, 23, 9, 7)  # 背景執行緒真正送出時已經過了兩分鐘
    threads[0]()
    assert s.calls[-1]["json"]["content"] == "（補送，原訂 09:05）\n提醒"


def test_background_send_never_raises():
    n, _ = _notifier([])  # 假 session 沒有回應可給：pop 丟 IndexError
    n._send_with_resend("x", DUE)


# --- 私人內容只私訊擁有者、成功日誌列出目的地數量 ---

def test_owner_notifier_only_messages_the_first_user_and_no_channel():
    session = FakeSession([FakeResp(200, {"id": "d1"}), FakeResp(200, {})])
    n = dn.owner_notifier("TOKEN123", "42, 43", logging.getLogger("t-discord"), session=session)
    assert n.user_ids == ["42"] and n.channel_ids == []
    assert n.send_plain("持股") is True
    assert [c["url"].removeprefix(dn.API_BASE) for c in session.calls] == [
        "/users/@me/channels", "/channels/d1/messages"]
    assert session.calls[0]["json"] == {"recipient_id": "42"}


@pytest.mark.parametrize("user_id", ["", None, " , "])
def test_owner_notifier_without_user_is_disabled(user_id):
    assert not dn.owner_notifier("TOKEN123", user_id, session=FakeSession([])).enabled


def test_success_log_counts_destinations_by_kind(caplog):
    n, _ = _multi([FakeResp(200, {"id": "d1"}), FakeResp(200, {}), FakeResp(200, {})])
    with caplog.at_level(logging.INFO, logger="t-discord"):
        assert n.send_plain("標題\n第二行") is True
    assert "Discord 已送出：標題（送到：私訊 1 個、頻道 1 個）" in caplog.text


def test_success_log_counts_only_delivered_destinations(caplog):
    n, _ = _multi([FakeResp(200, {"id": "d1"}), FakeResp(200, {}), FakeResp(403, {"code": 50001})])
    with caplog.at_level(logging.INFO, logger="t-discord"):
        assert n.send_plain("標題") is True
    assert "Discord 已送出：標題（送到：私訊 1 個、頻道 0 個）" in caplog.text


def test_embed_success_log_counts_delivered_destinations(caplog):
    n, _ = _multi([FakeResp(403, {"code": 50007}), FakeResp(200, {})])
    with caplog.at_level(logging.INFO, logger="t-discord"):
        assert n.send_embed({"title": "卡片"}, image=b"png") is True
    assert "Discord 已送出（卡片＋圖）：卡片（送到：私訊 0 個、頻道 1 個）" in caplog.text


def test_smile_watch_wires_discord_to_the_owner_only(tmp_path, monkeypatch):
    from bot import smile_watch
    from bot.config import Settings

    settings = Settings(_env_file=None, telegram_bot_token="", telegram_chat_id="",
                        discord_bot_token="T", discord_user_id="42,43", discord_channel_ids="700",
                        local_notify_enabled=False)
    monkeypatch.setattr("bot.config.Settings", lambda: settings)
    built = []

    class Stop(Exception):
        pass

    real = dn.owner_notifier

    def spy(*args, **kwargs):
        built.append(real(*args, **kwargs))
        raise Stop  # 建好通知器就停下，不進盯盤迴圈

    monkeypatch.setattr(dn, "owner_notifier", spy)
    with pytest.raises(Stop):
        smile_watch._watch(SimpleNamespace(once=False), [], tmp_path, logging.getLogger("t-discord"))
    assert built[0].user_ids == ["42"] and built[0].channel_ids == []


# --- 通知下面的快捷按鈕 ---

def _online(root, online=True, minutes_ago=0):
    """聊天機器人的連線狀態檔（bot.discord_chat 每分鐘寫一次）。"""
    import datetime as _dt
    import json as _json

    from bot.utils import now_tw
    path = root / "data/discord_chat/status.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    beat = now_tw() - _dt.timedelta(minutes=minutes_ago)
    path.write_text(_json.dumps({"online": online, "beat_at": beat.isoformat(timespec="seconds")}), encoding="utf-8")


def _ids(payload):
    return [[b["custom_id"] for b in row["components"]] for row in payload.get("components", [])]


ALERT = "系統異常｜15:23\n新異常：\n- 日 K 落後"


def test_known_notifications_carry_quick_buttons_while_the_chat_bot_is_online(tmp_path):
    _online(tmp_path)
    sent = {}
    for text in (ALERT, "系統恢復｜15:40\n已恢復：\n- x", "看門狗｜09:00\nx", "每日工作總表｜2026-12-24｜全部正常",
                 "資料抓取｜2026-12-24\nx", "每日研究｜2026-12-24｜暫停中", "（補送，原訂 08:00）\n美股隔夜重點｜12-24（四）",
                 "微笑盯盤 2330：跌破月線", "持股開盤跳空 00878：開低 -2.1%", "測試訊息", "模擬盤買進 2330"):
        n, s = _multi([FakeResp(200, {})], users="", root=tmp_path)
        assert n.send_plain(text) is True
        sent[text.splitlines()[0]] = _ids(s.calls[0]["json"])
        assert s.calls[0]["json"]["content"] .startswith(text)   # 原文一個字都沒變，錯誤下面才補說明
    assert sent == {
        "系統異常｜15:23": [["cmd:狀態:", "cmd:總表:", "cmd:來源:"]],
        "系統恢復｜15:40": [["cmd:狀態:", "cmd:總表:"]],
        "看門狗｜09:00": [["cmd:狀態:", "cmd:總表:"]],
        "每日工作總表｜2026-12-24｜全部正常": [["cmd:流程:", "cmd:通知紀錄:", "cmd:來源:", "cmd:狀態:"]],
        "資料抓取｜2026-12-24": [["cmd:來源:", "cmd:抓取:", "cmd:流程:"]],
        "每日研究｜2026-12-24｜暫停中": [["cmd:研究:", "cmd:個股:", "cmd:問:", "cmd:流程:"]],
        "（補送，原訂 08:00）": [["cmd:報價:", "cmd:個股:", "cmd:問:", "cmd:公告:"]],
        "微笑盯盤 2330：跌破月線": [["cmd:報價:2330", "cmd:個股:2330", "cmd:公告:2330", "cmd:暫停通知:"]],
        "持股開盤跳空 00878：開低 -2.1%": [["cmd:報價:00878", "cmd:個股:00878", "cmd:公告:00878", "cmd:暫停通知:"]],
        "測試訊息": [], "模擬盤買進 2330": []}
    # 每一顆按鈕都是聊天機器人認得的指令，不會點了沒反應
    from bot import discord_chat, discord_panel
    for rows in sent.values():
        for custom_id in (i for row in rows for i in row):
            assert discord_panel.parse_click({"custom_id": custom_id})[1] in discord_chat.BY_NAME


@pytest.mark.parametrize("prepare", [lambda root: None, lambda root: _online(root, online=False),
                                     lambda root: _online(root, minutes_ago=11)])
def test_no_buttons_when_nobody_would_answer_the_click(tmp_path, prepare):
    prepare(tmp_path)                       # 沒有狀態檔、正常結束了、太久沒有心跳
    n, s = _multi([FakeResp(200, {})], users="", root=tmp_path)
    assert n.send_plain(ALERT) is True and "components" not in s.calls[0]["json"]


def test_no_buttons_without_a_root_folder(tmp_path):
    n, s = _multi([FakeResp(200, {})], users="")
    assert n.send_plain(ALERT) is True and "components" not in s.calls[0]["json"]


def test_a_rejected_button_row_is_dropped_and_the_notification_still_arrives(tmp_path, caplog):
    _online(tmp_path)
    n, s = _multi([FakeResp(400, {"code": 50035}), FakeResp(200, {})], users="", root=tmp_path)
    with caplog.at_level(logging.WARNING, logger="t-discord"):
        assert n.send_plain(ALERT) is True
    assert [bool(c["json"].get("components")) for c in s.calls] == [True, False]
    assert s.calls[1]["json"]["content"].startswith(ALERT) and "改送沒有按鈕的版本" in caplog.text
    # 別種失敗（沒有權限）拿掉按鈕也沒用：不多送一次
    n, s = _multi([FakeResp(403, {"code": 50001})], users="", root=tmp_path)
    assert n.send_plain(ALERT) is False and len(s.calls) == 1
    # 沒有按鈕的通知被拒絕：照原本的規則，不重送
    n, s = _multi([FakeResp(400, {"code": 50035})], users="", root=tmp_path)
    assert n.send_plain("測試訊息") is False and len(s.calls) == 1


def test_cards_get_buttons_from_their_title_and_survive_a_rejection_with_the_image(tmp_path):
    import json as _json
    _online(tmp_path)
    n, s = _multi([FakeResp(200, {}), FakeResp(400, {"code": 50035}), FakeResp(200, {})], users="", root=tmp_path)
    embed = {"title": "美股隔夜重點｜12-24（四）", "description": "x"}
    assert n.send_embed(embed) is True
    assert _ids(s.calls[0]["json"]) == [["cmd:報價:", "cmd:個股:", "cmd:問:", "cmd:公告:"]]
    assert n.send_embed(embed, image=b"png", image_name="o.png") is True
    first, second = (_json.loads(c["data"]["payload_json"]) for c in s.calls[1:])
    assert first["components"] and "components" not in second and second["embeds"] == [embed]
    assert s.calls[1]["files"] == s.calls[2]["files"] and s.calls[1]["files"] is not s.calls[2]["files"]
    n, s = _multi([FakeResp(200, {})], users="", root=tmp_path)
    assert n.send_embed({"title": "別的卡片"}) is True and "components" not in s.calls[0]["json"]


def test_a_broken_status_file_never_blocks_a_notification(tmp_path):
    path = tmp_path / "data/discord_chat/status.json"
    path.parent.mkdir(parents=True)
    path.write_text("{壞掉", encoding="utf-8")
    n, s = _multi([FakeResp(200, {})], users="", root=tmp_path)
    assert n.send_plain(ALERT) is True and "components" not in s.calls[0]["json"]
