"""Gemini 網頁閘道用戶端：離線測試（不連網）。"""
from __future__ import annotations

import base64
import json
import logging

import pytest

from bot.config import Settings
from bot.gemini_gateway import (ATTACHMENT_INSTRUCTION, GeminiGatewayClient,
                                client_from_settings)

TOKEN = "tok-secret-123"


class FakeResponse:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class FakeSession:
    def __init__(self, *, post=None, health=None, me=None, boom=False):
        self.post_response = post or FakeResponse(body={"reply": "好", "model": "pro",
                                                        "request_id": "r1"})
        self.health_response = health or FakeResponse(body={"ready": True, "logged_in": True})
        self.me_response = me or FakeResponse(body={"enabled": True, "daily_limit": 200,
                                                    "used_today": 3})
        self.boom = boom
        self.posts = []
        self.gets = []

    def post(self, url, json=None, headers=None, timeout=None):
        if self.boom:
            raise ConnectionError("refused")
        self.posts.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        return self.post_response

    def get(self, url, headers=None, timeout=None):
        if self.boom:
            raise ConnectionError("refused")
        self.gets.append({"url": url, "headers": headers})
        return self.me_response if url.endswith("/v1/me") else self.health_response


def _client(session, **kw):
    return GeminiGatewayClient(url="http://nas.test:8816/", token=TOKEN, session=session, **kw)


def test_generate_sends_message_with_sender_tags():
    session = FakeSession()
    client = _client(session)
    client.set_context(task="daily_brief", ref="2330")
    text, meta = client.generate("你好")
    sent = session.posts[0]
    assert sent["url"] == "http://nas.test:8816/v1/chat"
    assert sent["headers"] == {"Authorization": f"Bearer {TOKEN}"}
    assert sent["json"] == {"client": {"app": "stock-bot", "task": "daily_brief", "ref": "2330"},
                            "message": "你好"}
    assert text == "好" and meta["model"] == "pro" and meta["gateway_request_id"] == "r1"
    assert meta["attached"] is False and "error" not in meta
    assert TOKEN not in json.dumps(meta) and TOKEN not in repr(client)


def test_long_prompt_becomes_attachment_and_model_is_passed():
    session = FakeSession()
    client = _client(session, model="pro", attach_threshold_chars=1000)
    prompt = "資料" * 600
    _, meta = client.generate(prompt)
    body = session.posts[0]["json"]
    assert body["message"] == ATTACHMENT_INSTRUCTION and body["model"] == "pro"
    (attachment,) = body["attachments"]
    assert attachment["name"] == "prompt.md"
    assert base64.b64decode(attachment["content_base64"]).decode("utf-8") == prompt
    assert meta["attached"] is True


def test_threshold_never_exceeds_gateway_message_limit():
    assert _client(FakeSession(), attach_threshold_chars=10**9).attach_threshold_chars == 100_000


@pytest.mark.parametrize("status,body,headers,needle", [
    (429, {"detail": "今日額度用完"}, {"Retry-After": "30"}, "rate limit"),
    (401, {"detail": "bad token"}, {}, "unauthorized"),
    (503, {"detail": "未登入"}, {}, "HTTP 503"),
    (502, None, {}, "HTTP 502"),
])
def test_http_errors_are_reported_without_text(status, body, headers, needle):
    session = FakeSession(post=FakeResponse(status, body, headers))
    text, meta = _client(session).generate("x")
    assert text == "" and needle in meta["error"] and TOKEN not in meta["error"]
    if status == 429:
        assert meta["retry_after_seconds"] == 30


def test_unreachable_and_empty_reply_are_errors():
    text, meta = _client(FakeSession(boom=True)).generate("x")
    assert text == "" and meta["error"].startswith("gateway unreachable")
    _, meta = _client(FakeSession(post=FakeResponse(body={"reply": "  "}))).generate("x")
    assert meta["error"] == "gateway returned an empty reply"


def test_health_states():
    assert _client(FakeSession()).health()["available"] is True
    h = _client(FakeSession(health=FakeResponse(body={"ready": True, "logged_in": False}))).health()
    assert h["available"] is False and "login" in h["error"]
    h = _client(FakeSession(me=FakeResponse(401, {"detail": "bad"}))).health()
    assert h["available"] is False and h["authenticated"] is False
    h = _client(FakeSession(me=FakeResponse(body={"enabled": True, "daily_limit": 5,
                                                  "used_today": 5}))).health()
    assert h["quota_blocked"] is True and h["available"] is False
    h = _client(FakeSession(boom=True)).health()
    assert h["available"] is False and h["reachable"] is False


def _settings(**kw):
    return Settings(_env_file=None, llm_provider="gemini_gateway", **kw)


def test_settings_enable_only_with_url_and_token():
    assert _settings().llm_enabled is False
    assert _settings(gemini_gateway_url="http://nas.test:8816").llm_enabled is False
    assert _settings(gemini_gateway_url="ftp://nas.test",
                     gemini_gateway_token=TOKEN).llm_enabled is False
    s = _settings(gemini_gateway_url="http://nas.test:8816", gemini_gateway_token=TOKEN)
    assert s.llm_enabled is True
    client = client_from_settings(s)
    assert client.url == "http://nas.test:8816" and client.model == "auto" and client.timeout == 600


def test_env_io_provider_ready():
    from bot.env_io import llm_provider_ready
    base = {"LLM_PROVIDER": "gemini_gateway", "GEMINI_GATEWAY_URL": "http://nas.test:8816"}
    assert llm_provider_ready(base) is False
    assert llm_provider_ready({**base, "GEMINI_GATEWAY_TOKEN": TOKEN}) is True


def test_llm_client_routes_through_availability_circuit(tmp_path, monkeypatch):
    """GeminiClient 走閘道時經過 ModelAvailability，並帶上 task／ref。"""
    from bot import gemini_gateway
    from bot.llm_analyzer import GeminiClient

    session = FakeSession()
    monkeypatch.setattr(gemini_gateway, "requests", session)
    (tmp_path / "data").mkdir()
    # 舊提供者留下的「被擋」狀態不能擋住新提供者
    (tmp_path / "data/llm_availability.json").write_text(json.dumps({
        "configuration": "ws://127.0.0.1:4500|gpt-6-sol|max", "status": "blocked",
        "next_retry_at": 9e12, "reason": "model quota unavailable"}), encoding="utf-8")
    settings = _settings(gemini_gateway_url="http://nas.test:8816", gemini_gateway_token=TOKEN)
    client = GeminiClient(settings=settings, root=tmp_path, logger=logging.getLogger("t"))
    assert client.enabled and client.model == "auto"
    text, meta = client.generate_raw("hi", task="research_ticker", ref="1514")
    assert text == "好" and meta["sdk"] == "gemini-gateway"
    assert session.posts[0]["json"]["client"] == {"app": "stock-bot", "task": "research_ticker",
                                                  "ref": "1514"}
    state = json.loads((tmp_path / "data/llm_availability.json").read_text(encoding="utf-8"))
    assert state["status"] == "available" and state["configuration"] == "http://nas.test:8816|auto|"


def test_failed_call_blocks_circuit(tmp_path, monkeypatch):
    from bot import gemini_gateway
    from bot.llm_analyzer import GeminiClient

    session = FakeSession(post=FakeResponse(503, {"detail": "未登入"}))
    monkeypatch.setattr(gemini_gateway, "requests", session)
    (tmp_path / "data").mkdir()
    settings = _settings(gemini_gateway_url="http://nas.test:8816", gemini_gateway_token=TOKEN)
    client = GeminiClient(settings=settings, root=tmp_path, logger=logging.getLogger("t"))
    text, meta = client.generate_raw("hi")
    assert text is None and "HTTP 503" in meta["error"]
    text, meta = client.generate_raw("hi")  # 熔斷中：不再打閘道
    assert text is None and meta.get("deferred") is True and len(session.posts) == 1


def test_recovery_probe_reopens_gate_after_provider_switch(tmp_path, monkeypatch):
    from bot import gemini_gateway
    from bot.model_recovery import refresh_blocked_model

    monkeypatch.setattr(gemini_gateway, "requests", FakeSession())
    (tmp_path / "data").mkdir()
    path = tmp_path / "data/llm_availability.json"
    path.write_text(json.dumps({"configuration": "ws://127.0.0.1:4500|gpt-6-sol|max",
                                "status": "blocked", "next_retry_at": 9e12,
                                "checked_at": 1.0}), encoding="utf-8")
    settings = _settings(gemini_gateway_url="http://nas.test:8816", gemini_gateway_token=TOKEN)
    assert refresh_blocked_model(tmp_path, settings, now=1000.0) == 1000.0
    state = json.loads(path.read_text(encoding="utf-8"))
    assert state["status"] == "recovered" and state["configuration"] == "http://nas.test:8816|auto|"
    # 沒設定好時不探測
    assert refresh_blocked_model(tmp_path, _settings(), now=2000.0) == 0.0
