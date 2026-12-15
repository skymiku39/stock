"""風控中心的持倉安全快檢：按按鈕才向券商查庫存，全部用假物件。"""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from bot.portfolio import BrokerPosition, BrokerPositionsSnapshot

SCRIPT = Path(__file__).resolve().parents[1] / "src" / "bot" / "dashboard" / "nav.py"
PAGE = "🛡 風控中心"
RUN_KEY = "risk_center_position_check_run"
STATE_KEY = "risk_center_position_check"


def _snapshot(positions=(), error=""):
    return BrokerPositionsSnapshot(
        broker="shioaji", account="fake", asof="2026-12-10T09:00:00",
        simulation=True, positions=list(positions), error=error,
    )


@pytest.fixture
def broker(monkeypatch, tmp_path):
    """假的券商查詢：記錄呼叫次數；任何真正的登入路徑都改成直接失敗。"""
    monkeypatch.chdir(tmp_path)
    for module in ("common", "cache_helpers", "pages", "tasks", "workspace", "memory_page"):
        monkeypatch.setattr(importlib.import_module(f"bot.dashboard.{module}"), "PROJECT_ROOT", tmp_path)
    from bot.dashboard.cache_helpers import cached_env_values, cached_llm_today_stats
    cached_env_values.clear()
    cached_llm_today_stats.clear()
    monkeypatch.setenv("API_KEY", "fake-key")
    monkeypatch.setenv("SECRET_KEY", "fake-secret")
    monkeypatch.setenv("SYMBOLS", "1101,1102")
    monkeypatch.setenv("SIMULATION", "true")
    monkeypatch.setenv("RUN_MODE", "watch")

    def real_login_forbidden(*args, **kwargs):
        raise AssertionError("測試不得真的登入券商")

    monkeypatch.setattr("bot.portfolio.fetch_shioaji_positions", real_login_forbidden)
    monkeypatch.setattr("bot.position_safety.fetch_broker_positions", real_login_forbidden)

    state = {"calls": 0, "response": _snapshot()}

    def fake_fetch(settings, **kwargs):
        state["calls"] += 1
        response = state["response"]
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr("bot.dashboard.pages.fetch_broker_positions", fake_fetch)
    yield state
    cached_env_values.clear()
    cached_llm_today_stats.clear()


def _open_page():
    at = AppTest.from_file(str(SCRIPT))
    at.session_state["page"] = PAGE
    at.run(timeout=30)
    assert not at.exception, [e.message for e in at.exception]
    assert at.title[0].value.startswith("風控中心")
    return at


def _texts(elements):
    return [str(e.value) for e in elements]


def test_opening_and_refreshing_the_page_does_not_query_the_broker(broker):
    at = _open_page()
    assert broker["calls"] == 0
    assert at.button(key=RUN_KEY).label == "向券商查詢庫存並對帳"
    assert any("不會在開啟或重新整理頁面時自動執行" in t for t in _texts(at.info))
    assert STATE_KEY not in at.session_state

    at.run(timeout=30)
    assert not at.exception
    assert broker["calls"] == 0


def test_button_queries_once_and_a_refresh_reuses_the_stored_result(broker):
    at = _open_page()
    at.button(key=RUN_KEY).click().run(timeout=30)
    assert not at.exception, [e.message for e in at.exception]
    # 重疊稽核與對帳共用同一份快照：一次按鈕只查一次。
    assert broker["calls"] == 1
    assert any("監控 2 檔：無手動持股重疊、對帳一致" in t for t in _texts(at.success))
    checked_at = at.session_state[STATE_KEY]["checked_at"]
    assert any(checked_at in t for t in _texts(at.caption))

    at.run(timeout=30)
    assert not at.exception
    assert broker["calls"] == 1
    assert at.session_state[STATE_KEY]["checked_at"] == checked_at
    assert any("無手動持股重疊" in t for t in _texts(at.success))
    assert at.button(key=RUN_KEY).label == "重新查詢"

    at.button(key=RUN_KEY).click().run(timeout=30)
    assert not at.exception
    assert broker["calls"] == 2


def test_overlap_found_by_the_check_is_shown(broker):
    broker["response"] = _snapshot([BrokerPosition(symbol="1101", qty=2.0)])
    at = _open_page()
    at.button(key=RUN_KEY).click().run(timeout=30)
    assert not at.exception, [e.message for e in at.exception]
    assert broker["calls"] == 1
    assert any("1101 券商總量 2 張" in t and "疑似手動/外部 2 張" in t for t in _texts(at.error))
    assert not any("無手動持股重疊" in t for t in _texts(at.success))


def test_exception_from_the_broker_query_is_shown_without_breaking_the_page(broker):
    broker["response"] = RuntimeError("連線逾時")
    at = _open_page()
    at.button(key=RUN_KEY).click().run(timeout=30)
    assert not at.exception, [e.message for e in at.exception]
    assert broker["calls"] == 1
    assert any("持倉安全快檢失敗" in t and "RuntimeError: 連線逾時" in t for t in _texts(at.error))
    # 頁面其餘部分照常顯示。
    assert any("今日即時概況" in t for t in _texts(at.markdown))

    at.run(timeout=30)
    assert not at.exception
    assert broker["calls"] == 1
    assert any("連線逾時" in t for t in _texts(at.error))


def test_snapshot_error_is_reported_as_failure_not_as_a_clean_result(broker):
    broker["response"] = _snapshot(error="登入成功但沒有 stock_account")
    at = _open_page()
    at.button(key=RUN_KEY).click().run(timeout=30)
    assert not at.exception, [e.message for e in at.exception]
    assert any("登入成功但沒有 stock_account" in t for t in _texts(at.error))
    assert not any("無手動持股重疊" in t for t in _texts(at.success))
