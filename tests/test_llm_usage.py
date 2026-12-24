"""模型用量紀錄與每日加總：全部用假 client，不連網、不計費。"""
from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

from bot import llm_analyzer
from bot.llm_log import LlmCallLogger, format_usage, usage_for_date
from bot.utils import now_tw


def _prompt(prompt_id="verified_research_batch"):
    return SimpleNamespace(id=prompt_id, version="1", max_output_tokens=100, temperature=0.0,
                           render=lambda **kw: "rendered prompt")


def _registry(prompt_id="verified_research_batch"):
    return SimpleNamespace(get=lambda _id: _prompt(prompt_id))


class _Client:
    """與 GeminiClient 相同的介面；meta 仿 ClaudeClient.generate 經 ModelAvailability 回來的內容。"""
    enabled = True
    model = "claude-opus-5-5"
    _mode = "claude"

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)

    def generate_raw(self, prompt, **kwargs):
        return self.outcomes.pop(0)


def _claude_meta(**extra):
    return {"sdk": "claude", "model": "claude-opus-5-5", "effort": "high", "latency_ms": 1200,
            "stop_reason": "end_turn", "input_tokens": 45000, "output_tokens": 15000,
            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0, **extra}


def _call(tmp_path, client, prompt_id="verified_research_batch", **kwargs):
    return llm_analyzer.gemini_call(
        prompt_id, client=client, registry=_registry(prompt_id),
        call_logger=LlmCallLogger(root=tmp_path), root=tmp_path,
        metadata={"task": prompt_id}, **kwargs)


def test_claude_usage_reaches_run_record_history_and_daily_total(tmp_path):
    client = _Client([
        ('{"reports": []}', _claude_meta()),
        ("半截", _claude_meta(stop_reason="max_tokens", truncated=True, input_tokens=100, output_tokens=64000,
                            model="claude-opus-4-8")),
        (None, {"sdk": "claude", "model": "claude-opus-5-5", "latency_ms": 5, "error": "HTTP 529: Overloaded",
                "error_kind": "provider"}),
        (None, {"sdk": "claude", "error": "model paused", "deferred": True}),   # 熔斷擋下：沒有呼叫
    ])
    for _ in range(4):
        _call(tmp_path, client)

    con = sqlite3.connect(tmp_path / "data" / "stock.db")
    runs = [json.loads(r[0]) for r in con.execute("SELECT metadata_json FROM llm_runs ORDER BY rowid")]
    history = con.execute("SELECT tokens_in, tokens_out, success FROM llm_analysis_history ORDER BY rowid").fetchall()
    con.close()
    assert len(runs) == 3                                   # deferred 不留執行紀錄
    assert runs[0]["usage"] == {"input_tokens": 45000, "output_tokens": 15000, "cache_read_input_tokens": 0,
                                "cache_creation_input_tokens": 0, "stop_reason": "end_turn",
                                "served_model": "claude-opus-5-5"}
    assert runs[1]["usage"]["truncated"] is True and runs[1]["usage"]["served_model"] == "claude-opus-4-8"
    assert "usage" not in runs[2]                           # API 在產生內容前失敗：沒有用量
    assert history[0] == (45000, 15000, 1) and history[2][2] == 0

    total = usage_for_date(tmp_path, now_tw().date().isoformat())
    assert (total["calls"], total["ok"], total["failed"]) == (3, 2, 1)
    assert total["input_tokens"] == 45100 and total["output_tokens"] == 79000
    assert total["calls_without_usage"] == 1 and total["truncated"] == 1
    assert total["by_task"]["verified_research_batch"] == {"calls": 3, "input_tokens": 45100,
                                                           "output_tokens": 79000}
    line = format_usage(total)
    assert "3 次呼叫" in line and "45,100" in line and "79,000" in line
    assert "1 次沒有用量紀錄" in line and "截斷" in line
    assert usage_for_date(tmp_path, "2020-01-01")["calls"] == 0


def test_run_record_start_time_is_derived_from_latency(tmp_path):
    import datetime as dt
    client = _Client([('{"reports": []}', _claude_meta(latency_ms=90000)),
                      (None, {"sdk": "claude", "error": "HTTP 529: Overloaded", "error_kind": "provider"})])
    _call(tmp_path, client)
    _call(tmp_path, client)
    con = sqlite3.connect(tmp_path / "data" / "stock.db")
    rows = con.execute("SELECT started_at, finished_at FROM llm_runs ORDER BY rowid").fetchall()
    con.close()
    started, finished = (dt.datetime.fromisoformat(v) for v in rows[0])
    assert finished - started == dt.timedelta(seconds=90)   # 開始時間＝結束時間－耗時
    assert started.utcoffset() == finished.utcoffset() == dt.timedelta(hours=8)
    assert rows[1][0] == rows[1][1]                         # 沒有耗時：維持與結束時間相同
    # 每日用量仍算得到這兩筆
    assert usage_for_date(tmp_path, now_tw().date().isoformat())["calls"] == 2


def test_gemini_sdk_token_names_are_still_recorded(tmp_path):
    client = _Client([("ok", {"sdk": "new", "tokens_in": 11, "tokens_out": 7, "thoughts_tokens": 3})])
    _call(tmp_path, client)
    total = usage_for_date(tmp_path, now_tw().date().isoformat())
    assert total["input_tokens"] == 11 and total["output_tokens"] == 7 and total["calls_without_usage"] == 0


def test_usage_without_database_or_table_is_zero(tmp_path):
    assert usage_for_date(tmp_path, "2026-12-10")["calls"] == 0
    (tmp_path / "data").mkdir()
    sqlite3.connect(tmp_path / "data" / "stock.db").close()
    assert usage_for_date(tmp_path, "2026-12-10")["calls"] == 0
    assert "還沒有模型呼叫紀錄" in format_usage(usage_for_date(tmp_path, "2026-12-10"))
    # 全部呼叫都沒有用量（Codex、閘道，或舊紀錄）時不顯示看起來像真的「0 tokens」
    line = format_usage({"calls": 2, "ok": 2, "failed": 0, "calls_without_usage": 2})
    assert "2 次呼叫" in line and "都沒有用量紀錄" in line and "tokens" not in line


def test_truncated_brief_is_not_cached(tmp_path, monkeypatch):
    from bot import brief_cache, pipeline_brief

    saved = []
    monkeypatch.setattr(pipeline_brief, "validate_brief_call", lambda **kw: None)
    monkeypatch.setattr(brief_cache, "prepare", lambda *a: tmp_path / "cache.json")
    monkeypatch.setattr(brief_cache, "load", lambda *a: None)
    monkeypatch.setattr(brief_cache, "save", lambda path, text, info: saved.append(text))
    client = _Client([("半截簡報", _claude_meta(stop_reason="max_tokens", truncated=True)),
                      ("完整簡報", _claude_meta())])
    text, info = _call(tmp_path, client, "daily_brief")
    assert text == "半截簡報" and info["truncated"] is True and saved == []
    text, info = _call(tmp_path, client, "daily_brief")
    assert saved == ["完整簡報"]
    # 用量只寫進執行紀錄，不混進簡報的輸入來源資訊
    assert "usage" not in info["input_provenance"]


# ----------------------------------------------------------------------
# 估計金額（價格由設定提供；測試用的價格是假數字，不是任何模型的定價）
# ----------------------------------------------------------------------

_PRICES = {"input": 2.0, "output": 10.0, "cache_write": 3.0, "cache_read": 0.5}


def test_estimate_cost_needs_every_price_it_uses():
    from bot.llm_log import estimate_cost
    usage = {"input_tokens": 1_000_000, "output_tokens": 500_000}
    assert estimate_cost(usage, _PRICES) == 7.0
    assert estimate_cost({**usage, "cache_creation_input_tokens": 1_000_000,
                          "cache_read_input_tokens": 2_000_000}, _PRICES) == 11.0
    # 沒設定任何價格、或缺輸入／輸出價：不估
    assert estimate_cost(usage, {}) is None
    assert estimate_cost(usage, {"input": 2.0}) is None
    assert estimate_cost(usage, {"output": 10.0}) is None
    # 沒有快取 token 時不需要快取價；有快取 token 而缺對應價格時不估（不拿輸入價代替）
    only_io = {"input": 2.0, "output": 10.0}
    assert estimate_cost(usage, only_io) == 7.0
    assert estimate_cost({**usage, "cache_read_input_tokens": 1}, only_io) is None
    assert estimate_cost({**usage, "cache_creation_input_tokens": 1}, {**only_io, "cache_read": 0.5}) is None
    assert estimate_cost({}, _PRICES) is None and estimate_cost(None, _PRICES) is None


def test_prices_come_from_settings_and_blank_means_unset(tmp_path, monkeypatch):
    from bot.config import Settings
    from bot.llm_log import load_prices, prices_from
    names = ("LLM_PRICE_INPUT_PER_MTOK", "LLM_PRICE_OUTPUT_PER_MTOK",
             "LLM_PRICE_CACHE_WRITE_PER_MTOK", "LLM_PRICE_CACHE_READ_PER_MTOK")
    for name in names:
        monkeypatch.delenv(name, raising=False)
    blank = Settings(_env_file=None)
    assert [getattr(blank, n.lower()) for n in names] == [None] * 4 and prices_from(blank) == {}
    (tmp_path / ".env").write_text(
        "LLM_PRICE_INPUT_PER_MTOK=2\nLLM_PRICE_OUTPUT_PER_MTOK=10\nLLM_PRICE_CACHE_WRITE_PER_MTOK=\n",
        encoding="utf-8")
    assert load_prices(tmp_path) == {"input": 2.0, "output": 10.0}
    assert load_prices(tmp_path / "missing") == {}
    assert prices_from(SimpleNamespace(llm_enabled=True)) == {}


def test_daily_cost_only_covers_claude_calls(tmp_path):
    from bot.llm_log import add_cost
    client = _Client([
        ("ok", _claude_meta(input_tokens=1_000_000, output_tokens=100_000, cache_read_input_tokens=200_000)),
        ("ok", {"sdk": "new", "tokens_in": 500_000, "tokens_out": 500_000}),      # Gemini SDK：有 token、不套 Claude 價
        ("ok", {"sdk": "codex", "latency_ms": 5}),                                # 訂閱制：沒有用量
    ])
    for model in ("claude-opus-5-5", "gemini-2.5-flash", "gpt-6-sol"):
        client.model = model
        _call(tmp_path, client)
    total = usage_for_date(tmp_path, now_tw().date().isoformat())
    assert total["input_tokens"] == 1_500_000 and total["calls"] == 3
    assert total["priced"] == {"calls": 1, "input_tokens": 1_000_000, "output_tokens": 100_000,
                               "cache_read_input_tokens": 200_000, "cache_creation_input_tokens": 0}

    # 沒設定價格：不出現金額欄位，也不出現金額或警告字樣
    assert "estimated_cost_usd" not in add_cost(dict(total), {})
    plain = format_usage(add_cost(dict(total), {}))
    assert "US$" not in plain and "估計" not in plain and "價格" not in plain

    priced = add_cost(dict(total), _PRICES)
    assert priced["estimated_cost_usd"] == 3.1            # 1M*2 + 0.1M*10 + 0.2M*0.5
    line = format_usage(priced)
    assert "估計約 US$3.10" in line and "只算 Claude 的 1 次呼叫" in line and "供應商" in line
    # 有快取 token 但沒設定快取價：不估，維持只顯示 token
    partial = add_cost(dict(total), {"input": 2.0, "output": 10.0})
    assert "estimated_cost_usd" not in partial and "US$" not in format_usage(partial)


def test_cost_is_absent_when_no_claude_call_has_usage(tmp_path):
    from bot.llm_log import add_cost, format_cost
    client = _Client([("ok", {"sdk": "new", "tokens_in": 11, "tokens_out": 7})])
    client.model = "gemini-2.5-flash"
    _call(tmp_path, client)
    total = add_cost(usage_for_date(tmp_path, now_tw().date().isoformat()), _PRICES)
    assert total["priced"]["calls"] == 0 and "estimated_cost_usd" not in total
    assert "US$" not in format_usage(total)
    assert format_cost(None) == "" and format_cost(0.004) == "估計不到 US$0.01"
    assert format_cost(12.346) == "估計約 US$12.35"


def test_summary_status_and_dashboard_show_cost_only_when_prices_are_set(tmp_path, monkeypatch):
    from bot import daily_collection, daily_research
    from bot.dashboard.cache_helpers import cached_llm_today_cost
    for name in ("INPUT", "OUTPUT", "CACHE_WRITE", "CACHE_READ"):
        monkeypatch.delenv(f"LLM_PRICE_{name}_PER_MTOK", raising=False)
    _call(tmp_path, _Client([("ok", _claude_meta(input_tokens=1_000_000, output_tokens=100_000))]))
    today = now_tw().date().isoformat()
    cached_llm_today_cost.clear()
    assert "US$" not in daily_collection._llm_usage_line(tmp_path, today)
    assert "estimated_cost_usd" not in daily_research._llm_usage(tmp_path, today)
    assert cached_llm_today_cost(str(tmp_path)) == ""

    (tmp_path / ".env").write_text("LLM_PRICE_INPUT_PER_MTOK=2\nLLM_PRICE_OUTPUT_PER_MTOK=10\n", encoding="utf-8")
    cached_llm_today_cost.clear()
    assert "估計約 US$3.00" in daily_collection._llm_usage_line(tmp_path, today)
    assert daily_research._llm_usage(tmp_path, today)["estimated_cost_usd"] == 3.0
    assert cached_llm_today_cost(str(tmp_path)) == "估計約 US$3.00"
    cached_llm_today_cost.clear()


def test_research_notify_mentions_cost_only_when_estimated():
    from bot.research_notify import summary_text
    state = {"date": "2026-12-11", "requested": 2, "completed": 1, "pending": ["2317"],
             "llm_usage": {"calls": 3, "input_tokens": 10, "output_tokens": 5}}
    assert "US$" not in summary_text(state) and "模型" not in summary_text(state)
    state["llm_usage"]["estimated_cost_usd"] = 3.1
    text = summary_text(state)
    assert "模型用量：當天 3 次呼叫，估計約 US$3.10" in text and "供應商" in text


# ---- 分模型計價與每日花費提醒（LLM_PRICE_BY_MODEL、LLM_DAILY_COST_ALERT_USD）----

def test_model_price_list_is_parsed_and_bad_entries_are_skipped():
    from bot.llm_log import parse_model_prices, prices_from
    assert parse_model_prices("claude-haiku-5-5=0.1/0.5, Claude-Opus-5-5=4/20/5/0.4; ") == {
        "claude-haiku-5-5": {"input": 0.1, "output": 0.5},
        "claude-opus-5-5": {"input": 4.0, "output": 20.0, "cache_write": 5.0, "cache_read": 0.4}}
    assert parse_model_prices("x=1, y=a/b, =1/2, z=-1/2, ok=1/2") == {"ok": {"input": 1.0, "output": 2.0}}
    assert parse_model_prices("") == {} and parse_model_prices(None) == {}
    settings = SimpleNamespace(llm_price_input_per_mtok=4, llm_price_output_per_mtok=20,
                               llm_price_by_model="claude-haiku-5-5=0.1/0.5", llm_daily_cost_alert_usd=5)
    assert prices_from(settings) == {"input": 4.0, "output": 20.0, "alert_usd": 5.0,
                                     "by_model": {"claude-haiku-5-5": {"input": 0.1, "output": 0.5}}}
    assert "alert_usd" not in prices_from(SimpleNamespace(llm_daily_cost_alert_usd=0))


def test_each_model_is_priced_with_its_own_rate_and_the_alert_fires_at_the_threshold(tmp_path):
    from bot.llm_log import add_cost, format_cost_alert
    client = _Client([
        ("ok", _claude_meta(model="claude-haiku-5-5", input_tokens=1_000_000, output_tokens=1_000_000)),
        ("ok", _claude_meta(input_tokens=100_000, output_tokens=50_000)),
        ("ok", _claude_meta(model="claude-haiku-5-5", input_tokens=1_000_000, output_tokens=0, processing="batch")),
    ])
    for model in ("claude-haiku-5-5", "claude-opus-5-5", "claude-haiku-5-5"):
        client.model = model
        _call(tmp_path, client)
    total = usage_for_date(tmp_path, now_tw().date().isoformat())
    haiku = total["priced_by_model"]["claude-haiku-5-5"]
    assert haiku["calls"] == 2 and haiku["input_tokens"] == 2_000_000 and haiku["batch"]["input_tokens"] == 1_000_000
    assert total["priced_by_model"]["claude-opus-5-5"]["calls"] == 1

    prices = {"input": 4.0, "output": 20.0, "by_model": {"claude-haiku-5-5": {"input": 0.1, "output": 0.5}}}
    priced = add_cost(json.loads(json.dumps(total)), prices)
    # Haiku：2M*0.1 + 1M*0.5 − 批次 1M*0.1 的一半 = 0.65；Opus：0.1M*4 + 0.05M*20 = 1.4
    assert priced["cost_by_model"] == {"claude-haiku-5-5": 0.65, "claude-opus-5-5": 1.4}
    assert priced["estimated_cost_usd"] == 2.05 and "cost_alert_usd" not in priced
    assert format_cost_alert(priced) == ""
    assert "各模型：claude-opus-5-5 US$1.40、claude-haiku-5-5 US$0.65" in format_usage(priced)

    # 只有一組價格：兩個模型都用它（和改動前相同的總額）
    flat = add_cost(json.loads(json.dumps(total)), {"input": 4.0, "output": 20.0})
    assert flat["estimated_cost_usd"] == round(2.1 * 4 + 1.05 * 20 - 0.5 * 4, 4)
    # 某個模型沒有價格可用：整筆不估
    assert "estimated_cost_usd" not in add_cost(json.loads(json.dumps(total)), {"by_model": prices["by_model"]})

    alerted = add_cost(json.loads(json.dumps(total)), {**prices, "alert_usd": 2.0})
    assert alerted["cost_alert_usd"] == 2.0
    text = format_cost_alert(alerted)
    assert "已達提醒門檻 US$2.00" in text and "claude-opus-5-5 US$1.40" in text
    assert "注意：" in format_usage(alerted)


def test_cost_alert_reaches_the_research_notice_and_the_health_check(tmp_path, monkeypatch):
    from bot import data_freshness, health_notify
    from bot.research_notify import summary_text
    state = {"date": "2026-12-24", "requested": 1, "completed": 1, "pending": [],
             "llm_usage": {"calls": 3, "estimated_cost_usd": 6.0, "cost_alert_usd": 5.0}}
    assert "注意：當天模型花費估計約 US$6.00，已達提醒門檻 US$5.00" in summary_text(state)
    assert "模型花費" in health_notify.WARN_CHECKS

    for name in ("LLM_PRICE_INPUT_PER_MTOK", "LLM_PRICE_OUTPUT_PER_MTOK", "LLM_PRICE_BY_MODEL",
                 "LLM_DAILY_COST_ALERT_USD"):
        monkeypatch.delenv(name, raising=False)
    _call(tmp_path, _Client([("ok", _claude_meta(input_tokens=1_000_000, output_tokens=100_000))]))
    assert data_freshness._model_cost(tmp_path, now_tw()) == []          # 沒設定門檻：不列這一項
    (tmp_path / ".env").write_text(
        "LLM_PRICE_BY_MODEL=claude-opus-5-5=4/20\nLLM_DAILY_COST_ALERT_USD=10\n", encoding="utf-8")
    (check,) = data_freshness._model_cost(tmp_path, now_tw())
    assert check["status"] == data_freshness.OK and "US$6.00" in check["detail"]
    (tmp_path / ".env").write_text(
        "LLM_PRICE_BY_MODEL=claude-opus-5-5=4/20\nLLM_DAILY_COST_ALERT_USD=5\n", encoding="utf-8")
    (check,) = data_freshness._model_cost(tmp_path, now_tw())
    assert check["status"] == data_freshness.WARN and "已達提醒門檻 US$5.00" in check["detail"]
