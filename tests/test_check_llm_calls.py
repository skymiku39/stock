from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _load_module():
    path = ROOT / "scripts" / "check_llm_calls.py"
    spec = importlib.util.spec_from_file_location("check_llm_calls", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


mod = _load_module()

SPECS = {
    "batch": mod.PromptSpec(version="1.5", output_format="json", example_keys={"reports"}),
    "brief": mod.PromptSpec(version="1.0", output_format="markdown", example_keys=None),
}


def _record(output: str, **overrides):
    record = {
        "ts": "2026-12-11T11:59:30+08:00",
        "prompt_id": "batch",
        "prompt_version": "1.5",
        "model": "claude-opus-5-5",
        "input": '輸入：[{"ticker": "1733", "sources": [{"evidence_id": "row:aaa", "row": {}}]}]',
        "output": output,
        "success": True,
        "error": "",
        "metadata": {"evidence_ids": ["row:aaa"]},
    }
    record.update(overrides)
    return record


def _codes(result):
    return [(f.level, f.code) for f in result.findings]


GOOD = json.dumps(
    {"reports": [{"ticker": "1733", "observations": [{"evidence_id": "row:aaa", "field": "f", "value": "v"}]}]}
)


def test_clean_json_output_has_no_findings() -> None:
    assert _codes(mod.check_call(_record(GOOD), SPECS)) == []


def test_code_fence_is_a_warning_unless_strict() -> None:
    fenced = f"```json\n{GOOD}\n```"

    assert _codes(mod.check_call(_record(fenced), SPECS)) == [("warning", "code_fence")]
    assert _codes(mod.check_call(_record(fenced), SPECS, strict_fence=True)) == [("error", "code_fence")]


def test_text_around_json_is_not_json() -> None:
    result = mod.check_call(_record(f"以下是結果：{GOOD}"), SPECS)

    assert _codes(result) == [("error", "not_json")]


def test_failed_or_empty_call_is_reported_without_further_checks() -> None:
    failed = mod.check_call(_record("", success=False, error="timed out"), SPECS)
    empty = mod.check_call(_record("   "), SPECS)

    assert _codes(failed) == [("error", "call_failed")]
    assert "timed out" in failed.findings[0].message
    assert _codes(empty) == [("error", "call_failed")]


def test_top_level_keys_must_match_template_example() -> None:
    result = mod.check_call(_record(json.dumps({"report": [], "note": ""})), SPECS)

    assert _codes(result) == [("error", "missing_keys"), ("error", "extra_keys")]


def test_non_object_top_level_skips_key_check_with_warning() -> None:
    assert _codes(mod.check_call(_record("[]"), SPECS)) == [("warning", "top_level_not_object")]


def test_version_mismatch_skips_key_check() -> None:
    result = mod.check_call(_record(json.dumps({"other": 1}), prompt_version="1.4"), SPECS)

    assert _codes(result) == [("warning", "version_differs")]


def test_cited_evidence_must_be_listed_in_metadata() -> None:
    output = json.dumps({"reports": [{"observations": [{"evidence_id": "row:zzz"}], "evidence_ids": ["row:aaa"]}]})

    result = mod.check_call(_record(output), SPECS)

    assert _codes(result) == [("error", "unknown_evidence")]
    assert "row:zzz" in result.findings[0].message
    assert "row:aaa" not in result.findings[0].message


def test_evidence_falls_back_to_input_text_without_metadata_list() -> None:
    known = json.dumps({"reports": [{"evidence_ids": ["row:aaa"]}]})
    unknown = json.dumps({"reports": [{"evidence_ids": ["row:bbb"]}]})

    assert _codes(mod.check_call(_record(known, metadata={}), SPECS)) == []
    assert _codes(mod.check_call(_record(unknown, metadata={}), SPECS)) == [("error", "unknown_evidence")]


def test_non_json_prompt_only_checks_success() -> None:
    assert _codes(mod.check_call(_record("# 簡報", prompt_id="brief", prompt_version="1.0"), SPECS)) == []


def test_unknown_prompt_is_a_warning() -> None:
    assert _codes(mod.check_call(_record(GOOD, prompt_id="gone"), SPECS)) == [("warning", "unknown_prompt")]


def test_example_keys_come_from_last_json_object_in_template() -> None:
    template = (
        '例如 row={{"concept":"Assets","val":100}}，不得輸出別的。\n'
        '回傳 JSON：{{"reports":[{{"ticker":"代碼"}}]}}\n'
        "輸入：{inputs_json}"
    )

    assert mod.example_keys_from_template(template) == {"reports"}
    assert mod.example_keys_from_template("只有文字 {name}") is None


def test_example_keys_work_when_the_example_is_not_valid_json() -> None:
    template = (
        "輸出合法 JSON 物件：\n"
        "{{\n"
        '  "themes": [\n'
        '    {{"ticker": "代號", "side": "受惠 | 受壓", ...}}\n'
        "  ],\n"
        '  "note": "含 \\" 引號與 {{大括號}} 的說明"\n'
        "}}\n"
        "資料：{payload}"
    )

    assert mod.example_keys_from_template(template) == {"themes", "note"}


def test_undeclared_format_with_json_example_is_checked_as_json() -> None:
    specs = {"plan": mod.PromptSpec(version="1.0", output_format="text", example_keys={"keywords"})}
    record = _record("不是 JSON", prompt_id="plan", prompt_version="1.0")

    assert _codes(mod.check_call(record, specs)) == [("error", "not_json")]


def test_select_records_filters_by_time_prompt_model_and_last() -> None:
    records = [
        _record(GOOD, ts="2026-12-11T10:00:00+08:00", model="gpt-6-sol"),
        _record(GOOD, ts="2026-12-11T11:59:30+08:00"),
        _record(GOOD, ts="2026-12-11T13:21:40+08:00"),
        _record(GOOD, ts="2026-12-11T13:30:00+08:00", prompt_id="brief"),
    ]

    assert [r["ts"] for r in mod.select_records(records, at="11:59")] == ["2026-12-11T11:59:30+08:00"]
    assert len(mod.select_records(records, model="claude", prompt_id="batch")) == 2
    assert [r["ts"] for r in mod.select_records(records, prompt_id="batch", last=1)] == [
        "2026-12-11T13:21:40+08:00"
    ]


def _write_fixture(tmp_path: Path, outputs: list[str]) -> tuple[Path, Path]:
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "batch.yaml").write_text(
        'id: batch\nversion: "1.5"\noutput_format: json\n'
        "inputs:\n  - name: inputs_json\n    required: true\n"
        'template: |\n  回傳 JSON：{{"reports":[]}}\n  輸入：{inputs_json}\n',
        encoding="utf-8",
    )
    logs = tmp_path / "logs"
    logs.mkdir()
    lines = [json.dumps(_record(output), ensure_ascii=False) for output in outputs]
    (logs / "llm_calls_2026-12-11.jsonl").write_text("\n".join(lines) + "\nnot json\n", encoding="utf-8")
    return logs, prompts


def test_main_exit_code_reflects_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    logs, prompts = _write_fixture(tmp_path, [GOOD, f"```json\n{GOOD}\n```"])
    base = ["--date", "2026-12-11", "--log-dir", str(logs), "--prompts-dir", str(prompts)]

    assert mod.main(base) == 0
    out = capsys.readouterr().out
    assert "檢查了 2 筆呼叫" in out
    assert "有 1 行無法解析" in out
    assert "code_fence 1" in out

    assert mod.main(base + ["--strict-fence"]) == 1


def test_main_returns_2_when_nothing_matches(tmp_path: Path) -> None:
    logs, prompts = _write_fixture(tmp_path, [GOOD])
    base = ["--log-dir", str(logs), "--prompts-dir", str(prompts)]

    assert mod.main(base + ["--date", "2026-12-11", "--at", "09:00"]) == 2
    assert mod.main(base + ["--date", "2026-01-01"]) == 2
