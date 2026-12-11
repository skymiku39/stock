"""intraday_llm_advisor 單元測試。"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from bot.config import Settings
from bot.intraday_llm_advisor import IntradayLlmAdvisor


def test_advisor_skips_when_disabled() -> None:
    settings = Settings(llm_intraday_review_enabled=False)
    advisor = IntradayLlmAdvisor(settings)
    advisor._trigger.set()
    with patch.object(advisor, "_run_cycle") as run_cycle:
        advisor.run_loop(lambda: False)
    run_cycle.assert_not_called()


def test_request_refresh_sets_trigger_when_enabled() -> None:
    settings = Settings(llm_intraday_review_enabled=True)
    advisor = IntradayLlmAdvisor(settings)
    advisor.request_refresh("fill:buy:2330")
    assert advisor._trigger.is_set()
    assert advisor._pending_reason == "fill:buy:2330"


def test_run_cycle_refreshes_symbols_only_without_intraday_report() -> None:
    settings = Settings(
        llm_intraday_review_enabled=True,
        gemini_api_key="test-key",
        symbols=["2330", "0050"],
    )
    risk = MagicMock()
    risk.open_positions_count = 0
    advisor = IntradayLlmAdvisor(settings, risk=risk)
    with patch("bot.auto_llm.auto_analyze_ticker") as refresh:
        with patch(
            "bot.intraday_pipeline.load_intraday_by_date",
            return_value=None,
        ):
            advisor._run_cycle("test")
    assert refresh.call_count == 2


def test_review_interval_shorter_when_flat() -> None:
    risk = MagicMock()
    risk.open_positions_count = 0
    advisor = IntradayLlmAdvisor(
        Settings(
            llm_intraday_review_interval_min=60,
            llm_intraday_review_interval_flat_min=10,
        ),
        risk=risk,
    )
    assert advisor._review_interval_sec() == 600


def test_review_interval_longer_when_holding() -> None:
    risk = MagicMock()
    risk.open_positions_count = 1
    advisor = IntradayLlmAdvisor(
        Settings(
            llm_intraday_review_interval_min=60,
            llm_intraday_review_interval_flat_min=10,
        ),
        risk=risk,
    )
    assert advisor._review_interval_sec() == 3600


def test_truncated_live_review_is_saved_with_a_warning(tmp_path) -> None:
    from bot.llm_analyzer import TRUNCATED_WARNING

    advisor = IntradayLlmAdvisor(Settings(_env_file=None, llm_intraday_review_enabled=True),
                                 project_root=tmp_path)
    saved: list = []

    def run(info):
        saved.clear()
        with patch("bot.intraday_pipeline.load_intraday_by_date", return_value={"brief_md": "早盤", "themes": []}), \
                patch("bot.intraday_live.build_live_tracking_rows", return_value={"rows": []}), \
                patch("bot.market_macro.fetch_macro_snapshot", return_value=object()), \
                patch("bot.market_macro.macro_to_dict", return_value={}), \
                patch("bot.news_fetcher.fetch_today_news", return_value=[]), \
                patch("bot.news_fetcher.news_to_compact_text", return_value=""), \
                patch("bot.prompt_registry.get_registry", return_value=MagicMock()), \
                patch("bot.llm_analyzer.GeminiClient", return_value=MagicMock()), \
                patch("bot.llm_analyzer.gemini_call", return_value=("盤中檢視前半段", info)), \
                patch("bot.intraday_live.save_live_review", side_effect=lambda **kw: saved.append(kw)):
            advisor._maybe_run_live_review(["2330"], "test")
        return saved[0]

    result = run({"prompt_id": "intraday_live_review", "truncated": True, "stop_reason": "max_tokens"})
    assert result["markdown"].startswith("盤中檢視前半段") and TRUNCATED_WARNING in result["markdown"]
    assert result["payload"]["truncated"] is True and result["payload"]["warnings"] == [TRUNCATED_WARNING]
    assert TRUNCATED_WARNING == "模型輸出因長度上限被截斷，內容不完整"
    result = run({"prompt_id": "intraday_live_review"})
    assert result["markdown"] == "盤中檢視前半段"
    assert "truncated" not in result["payload"] and "warnings" not in result["payload"]
