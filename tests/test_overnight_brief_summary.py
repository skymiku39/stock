"""美股隔夜重點的模型摘要：用假的模型用戶端，不連網。"""
from __future__ import annotations

import datetime as dt
import json
from types import SimpleNamespace

import pytest

from bot import overnight_brief_summary as obs

TZ = dt.timezone(dt.timedelta(hours=8))
NOW = dt.datetime(2026, 12, 9, 8, 0, tzinfo=TZ)


def _brief(n=3):
    return {
        "date": "2026-12-09",
        "market": {"status": "ok", "usdtwd": 32.9,
                   "indices": [{"symbol": "^GSPC", "name": "S&P 500", "price": 7257.08, "pct_change": 0.48}],
                   "stocks": [{"symbol": "TSM", "name": "台積電 ADR", "price": 337.6, "pct_change": -0.93}],
                   "adr_premiums": [{"adr_symbol": "TSM", "tw_ticker": "2330", "premium_pct": 4.51}]},
        "night_futures": {"status": "ok", "front": {"last": 38942.0, "pct_change": -0.26, "high": 39159.0,
                                                    "low": 38531.0, "vs_spot_close_pct": -0.09}},
        "news": {"candidates": [
            {"title": f"News {i}", "url": f"http://x/{i}", "desc": "d " * 300, "source_count": 2,
             "topics": ["AI"], "related_tickers": ["2330"], "us_tickers": ["NVDA"]}
            for i in range(1, n + 1)]},
    }


class FakeClient:
    def __init__(self, text=None, meta=None, enabled=True):
        self.enabled, self.model, self.text, self.meta = enabled, "fake-model", text, meta or {}
        self.prompts = []

    def generate_raw(self, prompt, **kw):
        self.prompts.append((prompt, kw))
        return self.text, self.meta


def _settings(**kw):
    base = dict(llm_enabled=True, llm_provider="codex_app_server",
                codex_app_server_model="gpt-6-sol", codex_app_server_effort="max")
    base.update(kw)
    return SimpleNamespace(**base)


GOOD = json.dumps({"headline": "科技股反彈", "outlook": "留意半導體",
                   "points": [{"text": "重點一", "impact": "利多", "tw": ["2330", "AI 伺服器"], "refs": [2, 99, "x", 0]},
                              {"text": "重點二", "impact": "亂寫", "refs": []},
                              {"text": "  "}]}, ensure_ascii=False)


def test_prompt_contains_market_and_numbered_candidates():
    prompt, candidates = obs.build_prompt(_brief(40))
    assert len(candidates) == obs.PROMPT_CANDIDATES
    assert "S&P 500（^GSPC）7,257.08，+0.48%" in prompt
    assert "TSM ADR 對台股 2330 溢價 +4.51%" in prompt
    assert "收 38,942，-0.26%" in prompt
    assert "1. News 1（2 家報導；主題：AI；台股：2330；美股：NVDA）" in prompt
    assert "30. News 30" in prompt and "31. News 31" not in prompt


def test_ok_summary_maps_refs_to_urls(tmp_path):
    client = FakeClient("```json\n" + GOOD + "\n```", {"model": "real-model"})
    out = obs.model_summarizer(tmp_path, settings=_settings(), client=client, now=lambda: NOW)(_brief())
    assert out["status"] == "ok" and out["headline"] == "科技股反彈" and out["outlook"] == "留意半導體"
    assert out["points"] == [
        {"text": "重點一", "impact": "利多", "tw": ["2330", "AI 伺服器"], "urls": ["http://x/2"]},
        {"text": "重點二", "impact": "中性", "tw": [], "urls": []}]
    assert out["model"] == "real-model" and out["generated_at"] == "2026-12-09T08:00:00+08:00"
    assert client.prompts[0][1] == {"task": "overnight_brief", "ref": "2026-12-09"}


@pytest.mark.parametrize("text", ["不是 JSON", '{"points": []}', '{"points": "x"}', "[1, 2]"])
def test_bad_format_is_failed(tmp_path, text):
    out = obs.model_summarizer(tmp_path, settings=_settings(), client=FakeClient(text))(_brief())
    assert out["status"] == "failed" and "格式不對" in out["note"] and out["points"] == []


def test_no_candidates_skips_model(tmp_path):
    client = FakeClient(GOOD)
    out = obs.model_summarizer(tmp_path, settings=_settings(), client=client)(_brief(0))
    assert out["status"] == "unavailable" and client.prompts == []


def _health(tmp_path, **health):
    path = tmp_path / "data" / "llm_availability.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"health": health}), encoding="utf-8")


def test_unavailable_reasons(tmp_path):
    run = lambda meta=None, **kw: obs.model_summarizer(  # noqa: E731
        tmp_path, settings=_settings(**kw), client=FakeClient(None, meta or {"deferred": True}))(_brief())

    _health(tmp_path, reachable=True, authenticated=True, quota_blocked=False, model_supported=False)
    out = run()
    assert out["status"] == "unavailable"
    assert "gpt-6-sol 不在這個 Codex 帳號目前可用的清單" in out["note"] and "CODEX_APP_SERVER_MODEL" in out["note"]

    _health(tmp_path, reachable=True, authenticated=True, quota_blocked=True,
            next_retry_epoch=dt.datetime.fromisoformat("2026-12-20T09:30:00+08:00").timestamp())
    assert "額度用完，預計 12-20 09:30" in run()["note"]

    _health(tmp_path, reachable=True, authenticated=True, model_supported=True, effort_supported=False)
    assert "不支援努力度 max" in run()["note"]
    _health(tmp_path, reachable=False)
    assert "連不到 Codex App Server" in run()["note"]
    _health(tmp_path, reachable=True, authenticated=False)
    assert "登入已失效" in run()["note"]

    _health(tmp_path, reachable=True, authenticated=True, model_supported=True, effort_supported=True)
    assert "另一個模型工作正在執行" in run({"error": "busy", "error_kind": "busy"})["note"]
    assert run({"error": "boom"})["note"] == "模型呼叫失敗：boom"
    assert "沒有設定可用的模型" in run(llm_enabled=False)["note"]


def test_disabled_client(tmp_path):
    out = obs.model_summarizer(tmp_path, settings=_settings(llm_enabled=False),
                               client=FakeClient(GOOD, enabled=False))(_brief())
    assert out["status"] == "unavailable" and "沒有設定可用的模型" in out["note"]


def test_claude_unavailable_reasons(tmp_path):
    def run(meta=None, state=None, **kw):
        path = tmp_path / "data" / "llm_availability.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state or {}), encoding="utf-8")
        settings = _settings(llm_provider="claude", claude_api_model="claude-opus-5-5", **kw)
        return obs.model_summarizer(tmp_path, settings=settings,
                                    client=FakeClient(None, meta or {"deferred": True}))(_brief())["note"]

    assert run(llm_enabled=False) == "LLM_PROVIDER=claude 但 .env 沒有 ANTHROPIC_API_KEY"
    assert "金鑰無效" in run(state={"health": {"error": "authentication: API 金鑰無效"}})
    assert "餘額用完" in run({"error": "quota: HTTP 400: Your credit balance is too low"})
    billing = {"status": "blocked", "error_kind": "billing",
               "reason": "餘額或帳單問題，需要人工處理：billing: HTTP 400: Your credit balance is too low"}
    assert "餘額或帳單問題，需要人工處理" in run(state=billing)
    assert "餘額或帳單問題，需要人工處理" in run({"error": "billing: HTTP 402: payment required"})
    assert "被限流" in run(state={"reason": "rate limit: slow down"})
    assert "CLAUDE_API_MODEL" in run(state={"health": {"model_supported": False, "error": "找不到模型"}})
    assert run({"error": "boom"}) == "模型呼叫失敗：boom"


def test_claude_provider_goes_through_the_real_client_wrapper(tmp_path, monkeypatch):
    """LLM_PROVIDER=claude：GeminiClient → ModelAvailability → Claude 用戶端（假的，不連網）整條走得通。"""
    from bot import claude_client
    from bot.llm_analyzer import GeminiClient

    class FakeClaude:
        url, model, effort, timeout = "https://api.anthropic.com", "claude-test", "high", 30
        prompts: list = []

        def health(self, **kw):
            return {"reachable": True, "authenticated": True, "quota_blocked": False,
                    "available": True, "model_supported": True}

        def generate(self, prompt):
            self.prompts.append(prompt)
            return GOOD, {"model": "claude-test-served"}

    monkeypatch.setattr(claude_client, "client_from_settings", lambda settings: FakeClaude())
    settings = SimpleNamespace(llm_provider="claude", llm_enabled=True, gemini_api_key="",
                               claude_api_model="claude-test", claude_api_effort="high")
    client = GeminiClient(settings=settings, root=tmp_path)
    assert client.enabled and client.model == "claude-test"
    out = obs.model_summarizer(tmp_path, settings=settings, client=client, now=lambda: NOW)(_brief())
    assert out["status"] == "ok" and out["headline"] == "科技股反彈" and out["model"] == "claude-test-served"
    assert len(FakeClaude.prompts) == 1 and "【候選新聞】" in FakeClaude.prompts[0]
    state = json.loads((tmp_path / "data" / "llm_availability.json").read_text(encoding="utf-8"))
    assert state["status"] == "available"

    class Broken(FakeClaude):
        def generate(self, prompt):
            return "", {"error": "authentication: API 金鑰無效"}

    root = tmp_path / "broken"
    monkeypatch.setattr(claude_client, "client_from_settings", lambda settings: Broken())
    client = GeminiClient(settings=settings, root=root)
    out = obs.model_summarizer(root, settings=settings, client=client)(_brief())
    assert out["status"] == "unavailable" and "ANTHROPIC_API_KEY" in out["note"]


OIL = [{"name": "布蘭特原油", "close": 88.22, "date": "2026-12-24", "pct_change": -2.68},
       {"name": "西德州原油", "close": 80.93, "date": "2026-12-24", "pct_change": -2.1}]


@pytest.mark.parametrize("text, corrected", [
    ("油價守在每桶90美元上方，塑化成本壓力升溫。", True),      # 2026-12-25 實際送出的說法
    ("布蘭特原油收 88.22 美元，塑化成本壓力緩和。", False),
    ("西德州原油收 80.93 美元、布蘭特 90 美元", True),
    ("油價回落，航運與塑化受惠。", False),                      # 沒寫價位
    ("美光財測每股盈餘 90 美元", False),                        # 不是油價
])
def test_oil_prices_are_checked_against_the_close(text, corrected):
    out = obs.check_oil_prices(text, OIL)
    assert (out != text) is corrected
    assert not corrected or "12-24 實際收盤：布蘭特原油 88.22 美元、西德州原油 80.93 美元" in out
    assert obs.check_oil_prices(text, []) == text


def test_oil_close_must_be_the_same_day_and_reaches_prompt_and_summary(tmp_path):
    import pandas as pd

    class YF:
        def Ticker(self, symbol):
            days = ["2026-12-23", "2026-12-24", "2026-12-25"] if symbol == "BZ=F" else ["2026-12-23", "2026-12-25"]
            frame = pd.DataFrame({"Close": [90.65, 88.22, 88.9][:len(days)]}, index=pd.to_datetime(days))
            return SimpleNamespace(history=lambda **kw: frame)

    oil = obs.fetch_oil_closes("2026-12-24", yf_module=YF())
    assert [(r["name"], r["close"], round(r["pct_change"], 2)) for r in oil] == [("布蘭特原油", 88.22, -2.68)]

    brief = _brief()
    for row in brief["market"]["indices"]:
        row["source_date"] = "2026-12-24"
    asked = []

    def loader(date):
        asked.append(date)
        return oil

    client = FakeClient(json.dumps({"headline": "油價站上 90 美元", "points": [{"text": "x", "refs": [1]}]}))
    result = obs.model_summarizer(tmp_path, settings=_settings(), client=client, oil_loader=loader)(brief)
    assert asked == ["2026-12-24"] and "布蘭特原油（2026-12-24）每桶 88.22 美元，-2.68%" in client.prompts[0][0]
    assert result["headline"].endswith("（12-24 實際收盤：布蘭特原油 88.22 美元）")


def test_prompt_tells_the_model_when_taiwan_market_is_closed():
    prompt, _ = obs.build_prompt({**_brief(3), "tw_closed": True, "tw_next_session": "2027-01-04"})
    assert "今天台股休市，下一個交易日是 2027-01-04" in prompt
    assert "台股休市" not in obs.build_prompt(_brief(3))[0]
