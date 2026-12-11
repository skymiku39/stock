"""Claude API 用戶端：全部用假的 SDK 物件，不連網、不計費。"""
from __future__ import annotations

from types import SimpleNamespace

import anthropic
import httpx
import pytest

from bot import claude_client as cc
from bot.config import Settings


def _status_error(cls, status, message):
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls(message, response=httpx.Response(status, request=request), body=None)


def _message(text="答案", stop_reason="end_turn", model="claude-opus-5-5", category=None):
    return SimpleNamespace(
        model=model, stop_reason=stop_reason,
        stop_details=SimpleNamespace(category=category) if stop_reason == "refusal" else None,
        usage=SimpleNamespace(input_tokens=120, output_tokens=30, cache_read_input_tokens=None,
                              cache_creation_input_tokens=0),
        content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)])


class _Stream:
    def __init__(self, outcome):
        self.outcome = outcome

    def __enter__(self):
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self.outcome


class FakeSDK:
    def __init__(self, outcome=None, retrieve=None):
        self.calls = []
        self.options = None
        outer = self

        def stream(kind):
            def _stream(**kw):
                outer.calls.append((kind, kw))
                return _Stream(outcome if outcome is not None else _message())
            return _stream

        def retrieve_model(model):
            outer.calls.append(("retrieve", model))
            if isinstance(retrieve, Exception):
                raise retrieve
            return SimpleNamespace(id=model)

        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=stream("beta")))
        self.messages = SimpleNamespace(stream=stream("stable"))
        self.models = SimpleNamespace(retrieve=retrieve_model)

    def with_options(self, **kw):
        self.options = kw
        return self


def test_generate_streams_with_adaptive_thinking_effort_and_fallback():
    sdk = FakeSDK()
    client = cc.ClaudeClient(api_key="sk-secret", client=sdk)
    text, meta = client.generate("整理重點")
    kind, kw = sdk.calls[0]
    assert kind == "beta" and kw["betas"] == [cc.FALLBACK_BETA] and kw["fallbacks"] == "default"
    assert kw["model"] == "claude-opus-5-5" and kw["max_tokens"] == 64000
    assert kw["thinking"] == {"type": "adaptive"} and kw["output_config"] == {"effort": "high"}
    assert kw["messages"] == [{"role": "user", "content": "整理重點"}]
    assert "temperature" not in kw
    assert text == "答案" and "error" not in meta
    assert meta["model"] == "claude-opus-5-5" and meta["stop_reason"] == "end_turn"
    assert meta["input_tokens"] == 120 and meta["output_tokens"] == 30
    assert "cache_read_input_tokens" not in meta and "sk-secret" not in repr(client)


def test_generate_without_fallback_uses_stable_endpoint():
    sdk = FakeSDK()
    cc.ClaudeClient(client=sdk, fallbacks=False, model="claude-haiku-5-5", effort="low").generate("x")
    kind, kw = sdk.calls[0]
    assert kind == "stable" and "fallbacks" not in kw and "betas" not in kw
    assert kw["model"] == "claude-haiku-5-5" and kw["output_config"] == {"effort": "low"}


def test_fallback_model_refusal_empty_and_truncated():
    text, meta = cc.ClaudeClient(client=FakeSDK(_message(model="claude-opus-4-8"))).generate("x")
    assert text == "答案" and meta["model"] == "claude-opus-4-8"
    text, meta = cc.ClaudeClient(client=FakeSDK(_message("", "refusal", category="cyber"))).generate("x")
    assert text == "" and meta["error"] == "refusal: 模型拒絕回答（cyber）"
    text, meta = cc.ClaudeClient(client=FakeSDK(_message("  "))).generate("x")
    assert meta["error"] == "Claude returned an empty reply"
    text, meta = cc.ClaudeClient(client=FakeSDK(_message("半截", "max_tokens"))).generate("x")
    assert text == "半截" and meta["truncated"] is True and "error" not in meta


@pytest.mark.parametrize("exc, expected, kind", [
    (_status_error(anthropic.AuthenticationError, 401, "invalid x-api-key"), "authentication:", "authentication"),
    (_status_error(anthropic.RateLimitError, 429, "slow down"), "rate limit:", "quota"),
    # 餘額／帳單不足自成一類（billing），和限流（429 → quota）、過載（529 → provider）、金鑰無效（401）分開
    (_status_error(anthropic.BadRequestError, 400, "Your credit balance is too low"), "billing: HTTP 400", "billing"),
    (_status_error(anthropic.APIStatusError, 402, "payment required"), "billing: HTTP 402", "billing"),
    (_status_error(anthropic.PermissionDeniedError, 403, "Billing is not enabled for this organization"),
     "billing: HTTP 403", "billing"),
    (_status_error(anthropic.PermissionDeniedError, 403, "model access denied"), "permission denied:", "provider"),
    (_status_error(anthropic.BadRequestError, 400, "prompt is too long"), "HTTP 400", "provider"),
    (_status_error(anthropic.InternalServerError, 529, "Overloaded"), "HTTP 529", "provider"),
    (_status_error(anthropic.NotFoundError, 404, "nope"), "model not found: claude-opus-5-5", "provider"),
    (_status_error(anthropic.InternalServerError, 500, "boom"), "HTTP 500", "provider"),
    (anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com")), "unreachable:", "provider"),
    (RuntimeError("no credentials"), "RuntimeError: no credentials", "provider"),
])
def test_generate_errors_are_classified_for_model_availability(exc, expected, kind):
    from bot.model_availability import error_kind

    text, meta = cc.ClaudeClient(api_key="sk-secret", client=FakeSDK(exc)).generate("x")
    assert text == "" and meta["error"].startswith(expected) and "sk-secret" not in meta["error"]
    assert error_kind(meta["error"]) == kind and isinstance(meta["latency_ms"], int)


def test_health_checks_model_without_generating():
    sdk = FakeSDK()
    health = cc.ClaudeClient(client=sdk).health(timeout=7)
    assert health["available"] and health["authenticated"] and health["model_supported"]
    assert sdk.calls == [("retrieve", "claude-opus-5-5")]
    assert sdk.options == {"timeout": 7.0, "max_retries": 0}

    bad_key = cc.ClaudeClient(client=FakeSDK(
        retrieve=_status_error(anthropic.AuthenticationError, 401, "bad"))).health()
    assert not bad_key["available"] and bad_key["reachable"] and not bad_key["authenticated"]
    missing = cc.ClaudeClient(client=FakeSDK(
        retrieve=_status_error(anthropic.NotFoundError, 404, "nope"))).health()
    assert not missing["available"] and missing["model_supported"] is False
    limited = cc.ClaudeClient(client=FakeSDK(
        retrieve=_status_error(anthropic.RateLimitError, 429, "slow"))).health()
    assert limited["quota_blocked"] and not limited["available"]
    offline = cc.ClaudeClient(client=FakeSDK(retrieve=anthropic.APIConnectionError(
        request=httpx.Request("GET", "https://api.anthropic.com")))).health()
    assert not offline["reachable"] and offline["next_retry_epoch"] > 0


def test_settings_and_factory():
    off = Settings(_env_file=None, llm_provider="claude")
    assert off.llm_enabled is False and off.claude_api_model == "claude-opus-5-5" and off.claude_api_effort == "high"
    on = Settings(_env_file=None, llm_provider="claude", anthropic_api_key="sk-x",
                  claude_api_model="claude-sonnet-5-5", claude_api_effort="low", claude_api_max_tokens=8000,
                  claude_api_timeout_seconds=120, claude_api_refusal_fallback=False)
    assert on.llm_enabled is True
    client = cc.client_from_settings(on)
    assert (client.model, client.effort, client.max_tokens, client.timeout, client.fallbacks) == (
        "claude-sonnet-5-5", "low", 8000, 120, False)
    assert client.configured and client.url == cc.API_URL
    assert not cc.ClaudeClient().configured


def test_llm_entry_routes_claude_through_model_availability(tmp_path, monkeypatch):
    from bot import llm_analyzer

    sdk = FakeSDK()
    monkeypatch.setattr("bot.claude_client.client_from_settings",
                        lambda s: cc.ClaudeClient(api_key="k", client=sdk, model=s.claude_api_model))
    settings = Settings(_env_file=None, llm_provider="claude", anthropic_api_key="k")
    client = llm_analyzer.GeminiClient(settings=settings, root=tmp_path)
    assert client.enabled and client.model == "claude-opus-5-5" and client._mode == "claude"
    text, meta = client.generate_raw("問題", task="t", ref="r")
    assert text == "答案" and meta["sdk"] == "claude" and meta["model"] == "claude-opus-5-5"
    assert [c[0] for c in sdk.calls] == ["retrieve", "beta"]      # 先健康檢查，再產生
    state = (tmp_path / "data" / "llm_availability.json").read_text(encoding="utf-8")
    assert '"status": "available"' in state and "https://api.anthropic.com|claude-opus-5-5|high" in state

    disabled = llm_analyzer.GeminiClient(
        settings=Settings(_env_file=None, llm_provider="claude"), root=tmp_path)
    assert not disabled.enabled and disabled.generate_raw("x")[0] is None


def test_env_io_and_cli(monkeypatch, capsys):
    from bot.env_io import llm_provider_ready

    assert llm_provider_ready({"LLM_PROVIDER": "claude", "ANTHROPIC_API_KEY": "k"}) is True
    assert llm_provider_ready({"LLM_PROVIDER": "claude", "ANTHROPIC_API_KEY": " "}) is False

    monkeypatch.setattr(cc, "client_from_settings", lambda s: cc.ClaudeClient())
    assert cc.main([]) == 2 and "ANTHROPIC_API_KEY" in capsys.readouterr().out
    sdk = FakeSDK()
    monkeypatch.setattr(cc, "client_from_settings", lambda s: cc.ClaudeClient(client=sdk))
    assert cc.main([]) == 0 and "健康檢查：可用" in capsys.readouterr().out
    assert [c[0] for c in sdk.calls] == ["retrieve"]             # 不帶 --test 不產生內容
    assert cc.main(["--test", "嗨"]) == 0
    out = capsys.readouterr().out
    assert "答案" in out and "輸入 120／輸出 30 tokens" in out
