""".env.example 要涵蓋 config.py 的每個設定項，而且整份能被 Settings 讀進來。"""
from __future__ import annotations

import re
from pathlib import Path

from bot.config import Settings

EXAMPLE = Path(__file__).resolve().parents[1] / ".env.example"


def _example_keys() -> set[str]:
    text = EXAMPLE.read_text(encoding="utf-8")
    return set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", text, re.M))


def test_every_setting_is_documented_in_the_example_file() -> None:
    missing = sorted(name.upper() for name in Settings.model_fields if name.upper() not in _example_keys())
    assert missing == [], f".env.example 缺少這些設定的說明：{missing}"


def test_example_file_loads_as_settings(monkeypatch) -> None:
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    settings = Settings(_env_file=str(EXAMPLE))  # type: ignore[call-arg]
    assert settings.simulation is True
    assert settings.run_mode == "watch"
    # 範例檔只能放預留位置，不能有看起來像真實金鑰的值
    for name in ("gemini_api_key", "anthropic_api_key", "telegram_bot_token", "discord_bot_token",
                 "gemini_gateway_token", "finmind_token", "fugle_api_key"):
        assert getattr(settings, name) == ""
