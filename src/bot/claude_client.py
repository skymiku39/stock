"""Claude API（Anthropic 官方 SDK）的 LLM 用戶端，`LLM_PROVIDER=claude` 時使用。

介面（``url``、``model``、``effort``、``timeout``、``health()``、``generate()``）與
``CodexAppServerClient``、``GeminiGatewayClient`` 相同，所以直接交給 ``ModelAvailability``
做跨行程的熔斷與排隊。

    python -m bot.claude_client                # 只檢查金鑰與模型（不產生內容、不計費）
    python -m bot.claude_client --test "訊息"   # 實際送一則訊息（會計費）

- 這是計費 API：每次 ``generate`` 都會花錢，花費記在回傳 metadata 的 token 數裡。
- 金鑰只從設定（``ANTHROPIC_API_KEY``）或 SDK 自己的憑證來源取得；日誌、例外訊息與 metadata 都不含金鑰。
- 用串流取完整回覆：長輸入或大 ``max_tokens`` 的請求不串流會碰到 HTTP 逾時。
- 預設開啟伺服器端的拒答後援（``fallbacks="default"``）：主模型因安全分類拒答時，
  由 API 在同一次呼叫內改用後援模型；實際回答的模型記在 metadata 的 ``model``。
"""
from __future__ import annotations

import argparse
import sys
import time
from typing import Any, Dict, Optional

API_URL = "https://api.anthropic.com"
DEFAULT_MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class ClaudeClient:
    def __init__(self, *, api_key: str = "", model: str = DEFAULT_MODEL, effort: str = "high",
                 max_tokens: int = 64000, timeout: int = 900, fallbacks: bool = True,
                 client: Any = None):
        self.url = API_URL  # ModelAvailability 的設定指紋需要這個欄位
        self.model = str(model or "").strip() or DEFAULT_MODEL
        self.effort = str(effort or "").strip() or "high"
        self.max_tokens = int(max_tokens)
        self.timeout = int(timeout)
        self.fallbacks = bool(fallbacks)
        self._api_key = str(api_key or "").strip()
        self._client = client

    def __repr__(self) -> str:  # 避免金鑰出現在例外或日誌
        return f"ClaudeClient(model={self.model!r}, effort={self.effort!r})"

    @property
    def configured(self) -> bool:
        return bool(self._api_key) or self._client is not None

    def _sdk(self) -> Any:
        if self._client is None:
            import anthropic

            kwargs: Dict[str, Any] = {"timeout": float(self.timeout)}
            if self._api_key:
                kwargs["api_key"] = self._api_key
            self._client = anthropic.Anthropic(**kwargs)
        return self._client

    # -- 健康檢查（只查模型資訊，不產生內容、不計費）---------------------------
    def health(self, *, timeout: int = 10, full: bool = True) -> Dict[str, Any]:
        import anthropic

        result: Dict[str, Any] = {"reachable": False, "authenticated": False,
                                  "quota_blocked": False, "available": False,
                                  "next_retry_epoch": time.time() + 1800}
        try:
            self._sdk().with_options(timeout=float(timeout), max_retries=0).models.retrieve(self.model)
        except anthropic.AuthenticationError:
            result.update(reachable=True, error="authentication: API 金鑰無效")
        except anthropic.PermissionDeniedError:
            result.update(reachable=True, authenticated=True, model_supported=False,
                          error="這把金鑰沒有使用這個模型的權限")
        except anthropic.NotFoundError:
            result.update(reachable=True, authenticated=True, model_supported=False,
                          error=f"找不到模型 {self.model}")
        except anthropic.RateLimitError:
            result.update(reachable=True, authenticated=True, quota_blocked=True,
                          error="rate limit")
        except anthropic.APIStatusError as exc:
            result.update(reachable=True, error=f"HTTP {exc.status_code}")
        except anthropic.APIConnectionError as exc:
            result.update(error=f"連不到 Claude API：{type(exc).__name__}")
        except Exception as exc:  # noqa: BLE001 - 例如沒有任何憑證時 SDK 在建構階段就會拋
            result.update(error=f"{type(exc).__name__}: {str(exc)[:200]}")
        else:
            result.update(reachable=True, authenticated=True, model_supported=True, available=True)
        return result

    # -- 產生 --------------------------------------------------------------
    def build_request(self, prompt: str) -> Dict[str, Any]:
        """一則請求的參數；同步呼叫與 Message Batches（``bot.claude_batch``）共用，兩邊才會一致。

        不含 ``stream`` 與 ``fallbacks``：批次不接受這兩個參數，同步呼叫另外加上。
        """
        return {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": self.effort},
            "messages": [{"role": "user", "content": prompt}],
        }

    def generate(self, prompt: str) -> tuple[str, Dict[str, Any]]:
        started = time.monotonic()
        metadata: Dict[str, Any] = {"sdk": "claude", "model": self.model, "effort": self.effort}
        request = self.build_request(prompt)
        try:
            sdk = self._sdk()
            if self.fallbacks:
                stream_cm = sdk.beta.messages.stream(betas=[FALLBACK_BETA], fallbacks="default",
                                                     **request)
            else:
                stream_cm = sdk.messages.stream(**request)
            with stream_cm as stream:
                message = stream.get_final_message()
        except Exception as exc:  # noqa: BLE001 - 分類見 describe_error
            return "", self._failed(metadata, started, describe_error(exc, self.model))

        metadata["latency_ms"] = int((time.monotonic() - started) * 1000)
        return read_message(message, metadata, self.model)

    @staticmethod
    def _failed(metadata: Dict[str, Any], started: float, error: str) -> Dict[str, Any]:
        metadata["latency_ms"] = int((time.monotonic() - started) * 1000)
        metadata["error"] = error
        return metadata


def _brief(exc: Any) -> str:
    return str(getattr(exc, "message", "") or exc)[:300]


def _is_billing(exc: Any) -> bool:
    """餘額或帳單不足：402、回應的 error.type 是 billing_error，或 400／403 的訊息提到餘額或帳單。

    429（限流）、529（過載）、401（金鑰無效）不在這裡，各自照原本的分類。
    """
    status = getattr(exc, "status_code", None)
    if status == 402 or getattr(exc, "type", None) == "billing_error":
        return True
    low = _brief(exc).lower()
    return status in (400, 403) and ("credit balance" in low or "billing" in low)


def describe_error(exc: Any, model: str) -> str:
    """把 SDK 的例外寫成錯誤字串；``ModelAvailability``（``model_availability.error_kind``）以字串分類。

    同步呼叫與批次（建立、查詢、取回）共用，帳單、額度、金鑰問題的歸類才會一致。
    """
    import anthropic

    if isinstance(exc, anthropic.AuthenticationError):
        return "authentication: API 金鑰無效"
    if isinstance(exc, anthropic.PermissionDeniedError):
        if _is_billing(exc):
            return f"billing: HTTP 403: {_brief(exc)}"
        return f"permission denied: {_brief(exc)}"
    if isinstance(exc, anthropic.NotFoundError):
        return f"model not found: {model}"
    if isinstance(exc, anthropic.RateLimitError):
        return f"rate limit: {_brief(exc)}"
    if isinstance(exc, anthropic.APIStatusError):
        # 餘額用完是 400（帳單問題也可能是 402／403），不是 429。ModelAvailability 以錯誤字串分類：
        # 開頭是 billing 的歸成「餘額／帳單」，等滿熔斷時間、不做提早恢復探測（健康檢查看不到餘額）。
        prefix = "billing: " if _is_billing(exc) else ""
        return f"{prefix}HTTP {exc.status_code}: {_brief(exc)}"
    if isinstance(exc, anthropic.APIConnectionError):
        return f"unreachable: {type(exc).__name__}"
    return f"{type(exc).__name__}: {str(exc)[:200]}"


def read_message(message: Any, metadata: Dict[str, Any], model: str) -> tuple[str, Dict[str, Any]]:
    """從回應（``Message``）取出文字與 metadata：實際回答的模型、stop_reason、用量、拒答與截斷。

    同步呼叫與批次結果共用，拒答、截斷、空回覆的判斷才會一致。
    """
    metadata["model"] = str(getattr(message, "model", "") or model)
    metadata["stop_reason"] = str(getattr(message, "stop_reason", "") or "")
    usage = getattr(message, "usage", None)
    if usage is not None:
        for name in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                     "cache_creation_input_tokens"):
            value = getattr(usage, name, None)
            if isinstance(value, int):
                metadata[name] = value
    text = "".join(block.text for block in (getattr(message, "content", None) or [])
                   if getattr(block, "type", "") == "text")
    if metadata["stop_reason"] == "refusal":
        details = getattr(message, "stop_details", None)
        category = getattr(details, "category", None) or "unspecified"
        metadata["error"] = f"refusal: 模型拒絕回答（{category}）"
        return "", metadata
    if metadata["stop_reason"] == "max_tokens":
        metadata["truncated"] = True
    if not text.strip():
        metadata["error"] = "Claude returned an empty reply"
    return text, metadata


def client_from_settings(settings: Any) -> ClaudeClient:
    return ClaudeClient(
        api_key=settings.anthropic_api_key,
        model=settings.claude_api_model,
        effort=settings.claude_api_effort,
        max_tokens=settings.claude_api_max_tokens,
        timeout=settings.claude_api_timeout_seconds,
        fallbacks=settings.claude_api_refusal_fallback,
    )


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Claude API 連線檢查")
    parser.add_argument("--test", metavar="訊息", default=None,
                        help="實際送一則訊息（會計費）；不給就只檢查金鑰與模型")
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass
    from bot.config import Settings

    client = client_from_settings(Settings())
    if not client.configured:
        print("尚未設定 ANTHROPIC_API_KEY")
        return 2
    health = client.health()
    print("健康檢查：" + ("可用" if health.get("available") else "不可用")
          + f"；模型={client.model}；努力度={client.effort}"
          + (f"；{health['error']}" if health.get("error") else ""))
    if not health.get("available"):
        return 1
    if args.test is None:
        return 0
    text, meta = client.generate(args.test)
    if meta.get("error"):
        print(f"送出失敗：{meta['error']}")
        return 1
    print(f"回覆（{meta.get('model')}，{meta.get('latency_ms')} ms，"
          f"輸入 {meta.get('input_tokens', '?')}／輸出 {meta.get('output_tokens', '?')} tokens）：")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
