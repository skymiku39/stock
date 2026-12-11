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
