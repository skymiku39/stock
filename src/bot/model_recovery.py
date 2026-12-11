"""Recheck a cached model outage without spending inference quota."""
from __future__ import annotations

from pathlib import Path
import math
import time

from bot.codex_app_server import CodexAppServerClient
from bot.runtime_state import FileLock, atomic_json, read_json


def refresh_blocked_model(root: Path, settings, *, now: float | None = None) -> float:
    """Return the last confirmed recovery time; throttle outage probes to 5 min.

    A quota reset is an estimate, not a reason to ignore restored access after
    an account/plan change. This only reopens the gate: a real model call still
    has to succeed and its answer still has to pass evidence verification.
    """
    if settings.llm_provider not in {"codex_app_server", "gemini_gateway", "claude"}:
        return 0.0
    path = Path(root) / "data" / "llm_availability.json"
    state = read_json(path)
    if not isinstance(state, dict) or not state:
        return 0.0

    def build_client():
        if settings.llm_provider == "gemini_gateway":
            from bot.gemini_gateway import client_from_settings
            return client_from_settings(settings)
        if settings.llm_provider == "claude":
            from bot.claude_client import client_from_settings as claude_from_settings
            return claude_from_settings(settings)
        return CodexAppServerClient(
            url=settings.codex_app_server_url, model=settings.codex_app_server_model,
            effort=settings.codex_app_server_effort,
        )

    # 指紋要和 ModelAvailability 的 key 相同（url|model|effort）；換提供者後指紋不同，
    # 舊提供者留下的「被擋」狀態會在這裡重新探測，不會讓研究工作等到舊的重試時間。
    if settings.llm_provider in {"gemini_gateway", "claude"}:
        if not settings.llm_enabled:
            return 0.0
        probe = build_client()
        key = f"{probe.url}|{probe.model}|{probe.effort}"
    else:
        key = f"{settings.codex_app_server_url}|{settings.codex_app_server_model}|{settings.codex_app_server_effort}"
    stamp = time.time() if now is None else now

    def timestamp(value):
        try:
            number = float(value or 0)
            return number if math.isfinite(number) else 0.0
        except (TypeError, ValueError):
            return 0.0

    def pending(value):
        same_config = value.get("configuration") == key
        if value.get("status") != "blocked":
            return False
        # 餘額／帳單問題：健康檢查看不到餘額，探測通過也不代表能用；等滿熔斷時間，不做提早探測。
        if same_config and value.get("error_kind") == "billing":
            return False
        checked = timestamp(value.get("recovery_checked_at") or value.get("checked_at"))
        return not same_config or stamp - checked >= 300

    if not pending(state):
        return (timestamp(state.get("recovered_at"))
                if state.get("configuration") == key and state.get("status") != "blocked" else 0.0)
    lock = FileLock(Path(root) / "data" / ".llm-call.lock")
    if not lock.acquire():
        return 0.0
    try:
        state = read_json(path)
        if not isinstance(state, dict) or not pending(state):
            return 0.0
        try:
            client = build_client()
            health = client.health(timeout=10)
        except Exception:
            health = {"available": False, "error_kind": "health_probe_failed"}
        state.update(configuration=key, recovery_checked_at=stamp, health=health)
        if health.get("available"):
            state.update(status="recovered", next_retry_at=0, recovered_at=stamp,
                         reason="", error_kind="")
        atomic_json(path, state)
        return stamp if health.get("available") else 0.0
    finally:
        lock.release()
