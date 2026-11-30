"""Gemini 網頁閘道（skymiku39/gemini-browser-gateway）的 LLM 用戶端。

閘道跑在使用者自己的 NAS 上，走 Google One 訂閱額度。這個用戶端的介面
（``url``、``model``、``effort``、``timeout``、``health()``、``generate()``）與
``CodexAppServerClient`` 相同，所以能直接交給 ``ModelAvailability`` 做跨行程的
熔斷與排隊，不必另寫一套。

- 訊息超過 ``attach_threshold_chars`` 時，整份 prompt 改成文字附件，訊息只放指令
  （閘道單則訊息上限 100,000 字）。
- 每次請求帶寄件者標記（``app``、``task``、``ref``），方便在 NAS 的請求紀錄裡分辨。
- 日誌與回傳的 metadata 都不含 token。
"""
from __future__ import annotations

import argparse
import base64
import sys
import time
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import requests

MESSAGE_LIMIT_CHARS = 100_000
DEFAULT_ATTACH_THRESHOLD_CHARS = 90_000
ATTACHMENT_NAME = "prompt.md"
ATTACHMENT_INSTRUCTION = (
    "附件 prompt.md 是完整的任務說明與資料。請讀完整份附件，"
    "嚴格依照其中的指示與輸出格式作答；只輸出附件要求的內容，不要摘要或評論附件本身。"
)


def valid_gateway_url(url: str) -> bool:
    parsed = urlparse(str(url or "").strip())
    return parsed.scheme in {"http", "https"} and bool(parsed.hostname)


def _error_text(response: Any) -> str:
    """把閘道的錯誤回應整理成一行；不含請求標頭。"""
    detail = ""
    try:
        body = response.json()
        if isinstance(body, dict):
            detail = str(body.get("detail") or (body.get("error") or {}).get("message") or "")
    except Exception:  # noqa: BLE001
        detail = ""
    return f"HTTP {response.status_code}" + (f"：{detail[:300]}" if detail else "")


def _retry_after(response: Any) -> Optional[float]:
    try:
        value = float(response.headers.get("Retry-After", ""))
    except (TypeError, ValueError, AttributeError):
        return None
    return value if value >= 0 else None


class GeminiGatewayClient:
    def __init__(self, *, url: str, token: str, model: str = "", timeout: int = 600,
                 attach_threshold_chars: int = DEFAULT_ATTACH_THRESHOLD_CHARS,
                 app: str = "stock-bot", session: Any = None):
        self.url = str(url or "").strip().rstrip("/")
        self._token = str(token or "").strip()
        self.model = str(model or "").strip() or "auto"
        self.effort = ""  # ModelAvailability 的設定指紋需要這個欄位
        self.timeout = int(timeout)
        self.attach_threshold_chars = min(int(attach_threshold_chars), MESSAGE_LIMIT_CHARS)
        self.app = app
        self.task = ""
        self.ref = ""
        self._session = session or requests

    def __repr__(self) -> str:  # 避免 token 出現在例外或日誌
        return f"GeminiGatewayClient(url={self.url!r}, model={self.model!r})"

    @property
    def configured(self) -> bool:
        return valid_gateway_url(self.url) and bool(self._token)

    def set_context(self, *, task: str = "", ref: str = "") -> None:
        """下一次 ``generate`` 要帶的寄件者標記。"""
        self.task = str(task or "")[:128]
        self.ref = str(ref or "")[:200]

    def _headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    # -- 健康檢查（不耗用 Gemini 額度）-------------------------------------
    def health(self, *, timeout: int = 10, full: bool = True) -> Dict[str, Any]:
        result: Dict[str, Any] = {"reachable": False, "authenticated": False,
                                  "quota_blocked": False, "available": False}
        try:
            response = self._session.get(f"{self.url}/health", timeout=timeout)
            result["reachable"] = response.status_code == 200
            state = response.json() if result["reachable"] else {}
            result["gateway_ready"] = bool(state.get("ready")) and bool(state.get("logged_in"))
            me = self._session.get(f"{self.url}/v1/me", headers=self._headers(), timeout=timeout)
            if me.status_code != 200:
                result["error"] = "gateway token rejected: " + _error_text(me)
                result["next_retry_epoch"] = time.time() + 1800
                return result
            account = me.json()
            result["authenticated"] = bool(account.get("enabled", True))
            limit, used = account.get("daily_limit"), account.get("used_today")
            if isinstance(limit, (int, float)) and isinstance(used, (int, float)) and used >= limit:
                result["quota_blocked"] = True
            if result["quota_blocked"]:
                result["next_retry_epoch"] = _next_local_midnight() + 60
            else:
                result["next_retry_epoch"] = time.time() + 1800
            if not result["gateway_ready"]:
                result["error"] = "gateway not ready or Google login expired"
            result["available"] = (result["reachable"] and result["authenticated"]
                                   and result["gateway_ready"] and not result["quota_blocked"])
            return result
        except Exception as exc:  # noqa: BLE001
            result.update(available=False, error=f"{type(exc).__name__}: {str(exc)[:200]}",
                          next_retry_epoch=time.time() + 1800)
            return result

    # -- 產生 --------------------------------------------------------------
    def build_payload(self, prompt: str) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"client": {"app": self.app}}
        if self.task:
            payload["client"]["task"] = self.task
        if self.ref:
            payload["client"]["ref"] = self.ref
        if self.model and self.model != "auto":
            payload["model"] = self.model
        if len(prompt) > self.attach_threshold_chars:
            payload["message"] = ATTACHMENT_INSTRUCTION
            payload["attachments"] = [{
                "name": ATTACHMENT_NAME,
                "mime_type": "text/markdown",
                "content_base64": base64.b64encode(prompt.encode("utf-8")).decode("ascii"),
            }]
        else:
            payload["message"] = prompt
        return payload

    def generate(self, prompt: str) -> tuple[str, Dict[str, Any]]:
        started = time.monotonic()
        metadata: Dict[str, Any] = {"sdk": "gemini-gateway", "model": self.model}
        payload = self.build_payload(prompt)
        metadata["attached"] = "attachments" in payload
        try:
            response = self._session.post(f"{self.url}/v1/chat", json=payload,
                                          headers=self._headers(), timeout=self.timeout)
        except Exception as exc:  # noqa: BLE001
            metadata["latency_ms"] = int((time.monotonic() - started) * 1000)
            metadata["error"] = f"gateway unreachable: {type(exc).__name__}: {str(exc)[:200]}"
            return "", metadata
        metadata["latency_ms"] = int((time.monotonic() - started) * 1000)
        metadata["http_status"] = response.status_code
        if response.status_code != 200:
            text = _error_text(response)
            if response.status_code == 429:
                # ModelAvailability 以錯誤字串分類；額度用完與排隊已滿都先歸為 rate limit
                text = "rate limit: " + text
                wait = _retry_after(response)
                if wait is not None:
                    metadata["retry_after_seconds"] = wait
            elif response.status_code == 401:
                text = "unauthorized: " + text
            metadata["error"] = text
            return "", metadata
        try:
            body = response.json()
        except Exception:  # noqa: BLE001
            metadata["error"] = "gateway returned non-JSON body"
            return "", metadata
        reply = str(body.get("reply") or "")
        if body.get("model"):
            metadata["model"] = str(body["model"])
        if body.get("request_id"):
            metadata["gateway_request_id"] = str(body["request_id"])
        if not reply.strip():
            metadata["error"] = "gateway returned an empty reply"
        return reply, metadata


def _next_local_midnight() -> float:
    now = time.localtime()
    return time.mktime((now.tm_year, now.tm_mon, now.tm_mday + 1, 0, 0, 0, 0, 0, -1))


def client_from_settings(settings: Any) -> GeminiGatewayClient:
    return GeminiGatewayClient(
        url=settings.gemini_gateway_url,
        token=settings.gemini_gateway_token,
        model=settings.gemini_gateway_model,
        timeout=settings.gemini_gateway_timeout_seconds,
        attach_threshold_chars=settings.gemini_gateway_attach_threshold_chars,
    )


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Gemini 閘道連線檢查")
    parser.add_argument("--test", metavar="訊息", default=None,
                        help="實際送一則訊息（會用掉一次每日額度）；不給就只做健康檢查")
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass
    from bot.config import Settings

    client = client_from_settings(Settings())
    if not client.configured:
        print("尚未設定 GEMINI_GATEWAY_URL 與 GEMINI_GATEWAY_TOKEN")
        return 2
    health = client.health()
    print("健康檢查：" + ("可用" if health.get("available") else "不可用")
          + "".join(f"；{k}={health[k]}" for k in ("reachable", "authenticated", "gateway_ready",
                                                   "quota_blocked", "error") if k in health))
    if args.test is None:
        return 0 if health.get("available") else 1
    client.set_context(task="connectivity_test")
    text, meta = client.generate(args.test)
    if meta.get("error"):
        print("送出失敗：" + str(meta["error"]))
        return 1
    print(f"模型 {meta.get('model')}，{meta.get('latency_ms')} ms：\n{text}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
