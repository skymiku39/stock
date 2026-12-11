"""檢查 LLM 呼叫記錄的輸出格式（適用所有提示詞的通用檢查）。

讀 `log/llm_calls/llm_calls_<日期>.jsonl`，對每筆呼叫檢查：

1. 呼叫成功且有輸出。
2. 提示詞要求 JSON 時（`output_format` 是 json，或沒有宣告但範本裡有 JSON 範例），
   輸出能解析成 JSON。
3. 輸出有沒有被 code fence 包住（警告；`--strict-fence` 時視為錯誤）。
4. 頂層欄位與提示詞範本中的 JSON 範例一致。
5. 輸出引用的 `evidence_id`／`evidence_ids` 都存在於這次呼叫的輸入。

不檢查各提示詞專屬的規則（字數上限、條數、欄位值逐字比對等），
也不判斷內容是否正確。

用法：
    uv run --offline --no-sync python scripts/check_llm_calls.py --date 2026-12-11
    uv run --offline --no-sync python scripts/check_llm_calls.py --date 2026-12-11 \
        --prompt-id verified_research_batch --at 11:59:30

有任何錯誤時結束碼為 1。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple

ROOT = Path(__file__).resolve().parents[1]

ERROR = "error"
WARNING = "warning"


@dataclass
class Finding:
    level: str
    code: str
    message: str


@dataclass
class CallResult:
    ts: str
    prompt_id: str
    prompt_version: str
    model: str
    findings: List[Finding] = field(default_factory=list)

    @property
    def errors(self) -> List[Finding]:
        return [f for f in self.findings if f.level == ERROR]

    @property
    def warnings(self) -> List[Finding]:
        return [f for f in self.findings if f.level == WARNING]


@dataclass
class PromptSpec:
    """檢查一個提示詞所需的資訊。"""

    version: str
    output_format: str
    example_keys: Optional[Set[str]]

    @property
    def expects_json(self) -> bool:
        # 有些要求 JSON 的提示詞（ask_answer、query_plan）沒有宣告 output_format，
        # 所以未宣告但範本裡有 JSON 範例的也算。宣告成 markdown 的一律不算。
        if self.output_format == "json":
            return True
        return self.output_format == "text" and self.example_keys is not None


# ----------------------------------------------------------------------
# 提示詞範本
# ----------------------------------------------------------------------


def _blocks_with_keys(text: str) -> List[Set[str]]:
    """找出文字中每個最外層 `{...}` 區塊的頂層欄位名稱。

    不用 JSON 解析，因為範本裡的範例常常不是合法 JSON
    （例如 `"side": "受惠 | 受壓"` 之外還有省略號或說明文字）。
    """
    blocks: List[Set[str]] = []
    depth = 0
    keys: Set[str] = set()
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if depth == 0:
            if ch == "{":
                depth = 1
                keys = set()
        elif ch == '"':
            end = i + 1
            while end < n and text[end] != '"':
                end += 2 if text[end] == "\\" else 1
            if end >= n:
                return blocks  # 引號沒有結束，後面無法判斷
            if depth == 1:
                rest = text[end + 1 : end + 20].lstrip()
                if rest.startswith(":"):
                    keys.add(text[i + 1 : end])
            i = end
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth == 0:
                blocks.append(keys)
        i += 1
    return blocks


def example_keys_from_template(template: str) -> Optional[Set[str]]:
    """取出範本中最後一個 JSON 物件範例的頂層欄位。

    範本用 `str.format`，所以 `{{`、`}}` 先還原成大括號；`{變數}` 這類
    沒有欄位的區塊會略過。找不到時回傳 None，代表無法檢查頂層欄位。
    """
    text = template.replace("{{", "{").replace("}}", "}")
    with_keys = [keys for keys in _blocks_with_keys(text) if keys]
    return with_keys[-1] if with_keys else None


def load_prompt_specs(prompts_dir: Path) -> Dict[str, PromptSpec]:
    from bot.prompt_registry import PromptRegistry

    quiet = logging.getLogger("check-llm-calls")
    quiet.setLevel(logging.WARNING)
    registry = PromptRegistry(prompts_dir=prompts_dir, logger=quiet)
    specs: Dict[str, PromptSpec] = {}
    for prompt_id in registry.list_ids():
        prompt = registry.get(prompt_id)
        if prompt is None:
            continue
        specs[prompt_id] = PromptSpec(
            version=str(prompt.version),
            output_format=str(prompt.output_format or "text").strip().lower(),
            example_keys=example_keys_from_template(prompt.template),
        )
    return specs


# ----------------------------------------------------------------------
# 單筆檢查
# ----------------------------------------------------------------------

_FENCE_OPEN = re.compile(r"^```(?:json)?\s*")
_FENCE_CLOSE = re.compile(r"\s*```$")


def strip_fence(text: str) -> Tuple[str, bool]:
    """去掉頭尾的 code fence；做法與 `bot.llm_analyzer.extract_json` 的第一步相同。"""
    stripped = text.strip()
    fenced = stripped.startswith("```")
    body = _FENCE_CLOSE.sub("", _FENCE_OPEN.sub("", stripped))
    return body, fenced


def cited_evidence_ids(value: Any) -> Iterator[str]:
    """遞迴取出輸出中 `evidence_id` 與 `evidence_ids` 欄位的值。"""
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "evidence_id" and isinstance(item, str):
                yield item
            elif key == "evidence_ids" and isinstance(item, list):
                for entry in item:
                    if isinstance(entry, str):
                        yield entry
            else:
                yield from cited_evidence_ids(item)
    elif isinstance(value, list):
        for item in value:
            yield from cited_evidence_ids(item)


def check_call(
    record: Dict[str, Any],
    specs: Dict[str, PromptSpec],
    *,
    strict_fence: bool = False,
) -> CallResult:
    prompt_id = str(record.get("prompt_id") or "")
    version = str(record.get("prompt_version") or "")
    result = CallResult(
        ts=str(record.get("ts") or ""),
        prompt_id=prompt_id,
        prompt_version=version,
        model=str(record.get("model") or ""),
    )

    def add(level: str, code: str, message: str) -> None:
        result.findings.append(Finding(level, code, message))

    output = str(record.get("output") or "")
    if record.get("success") is False or not output.strip():
        reason = str(record.get("error") or "輸出是空的")
        add(ERROR, "call_failed", f"呼叫失敗或沒有輸出：{reason}")
        return result

    spec = specs.get(prompt_id)
    if spec is None:
        add(WARNING, "unknown_prompt", "prompts 目錄裡沒有這個提示詞，只檢查了呼叫是否成功")
        return result
    if not spec.expects_json:
        return result

    body, fenced = strip_fence(output)
    if fenced:
        add(
            ERROR if strict_fence else WARNING,
            "code_fence",
            "輸出被 code fence 包住，不是純 JSON",
        )
    try:
        parsed = json.loads(body)
    except ValueError as exc:
        add(ERROR, "not_json", f"輸出無法解析成 JSON：{exc}")
        return result

    if spec.example_keys is not None:
        if version != spec.version:
            add(
                WARNING,
                "version_differs",
                f"記錄的版本是 {version}，目前範本是 {spec.version}，略過頂層欄位檢查",
            )
        elif not isinstance(parsed, dict):
            add(
                WARNING,
                "top_level_not_object",
                f"頂層是 {type(parsed).__name__} 不是物件，略過頂層欄位檢查",
            )
        else:
            missing = sorted(spec.example_keys - set(parsed))
            extra = sorted(set(parsed) - spec.example_keys)
            if missing:
                add(ERROR, "missing_keys", f"頂層缺少欄位：{', '.join(missing)}")
            if extra:
                add(ERROR, "extra_keys", f"頂層多出欄位：{', '.join(extra)}")

    cited = list(dict.fromkeys(cited_evidence_ids(parsed)))
    if cited:
        metadata = record.get("metadata")
        listed = metadata.get("evidence_ids") if isinstance(metadata, dict) else None
        if isinstance(listed, list):
            allowed = {str(item) for item in listed}
            unknown = [eid for eid in cited if eid not in allowed]
        else:
            # 記錄沒有列出 evidence_ids 時，退而檢查 ID 是否出現在輸入文字中。
            prompt_input = str(record.get("input") or "")
            unknown = [eid for eid in cited if eid not in prompt_input]
        if unknown:
            shown = ", ".join(unknown[:5]) + (" …" if len(unknown) > 5 else "")
            add(ERROR, "unknown_evidence", f"引用了輸入沒有的 evidence（{len(unknown)} 個）：{shown}")
    return result


# ----------------------------------------------------------------------
# 讀檔與篩選
# ----------------------------------------------------------------------


def read_records(path: Path) -> Tuple[List[Dict[str, Any]], int]:
    """回傳（記錄, 無法解析的行數）。"""
    records: List[Dict[str, Any]] = []
    unreadable = 0
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except ValueError:
                unreadable += 1
                continue
            if isinstance(value, dict):
                records.append(value)
            else:
                unreadable += 1
    return records, unreadable


def select_records(
    records: Iterable[Dict[str, Any]],
    *,
    prompt_id: Optional[str] = None,
    model: Optional[str] = None,
    at: Optional[str] = None,
    call_id: Optional[str] = None,
    last: Optional[int] = None,
) -> List[Dict[str, Any]]:
    selected: List[Dict[str, Any]] = []
    for record in records:
        if prompt_id and record.get("prompt_id") != prompt_id:
            continue
        if model and not str(record.get("model") or "").startswith(model):
            continue
        if call_id and record.get("call_id") != call_id:
            continue
        if at:
            # ts 形如 2026-12-11T11:59:30+08:00；--at 比對 T 之後的開頭。
            time_part = str(record.get("ts") or "").partition("T")[2]
            if not time_part.startswith(at):
                continue
        selected.append(record)
    if last is not None:
        selected = selected[-last:] if last > 0 else []
    return selected


# ----------------------------------------------------------------------
# 報告
# ----------------------------------------------------------------------


def format_report(results: List[CallResult], *, max_listed: int = 30) -> str:
    lines: List[str] = []
    groups: Dict[Tuple[str, str, str], List[CallResult]] = {}
    for result in results:
        groups.setdefault((result.prompt_id, result.prompt_version, result.model), []).append(result)

    lines.append(f"檢查了 {len(results)} 筆呼叫")
    for (prompt_id, version, model), group in sorted(groups.items()):
        with_errors = sum(1 for r in group if r.errors)
        codes = Counter(f.code for r in group for f in r.findings)
        detail = "、".join(f"{code} {count}" for code, count in sorted(codes.items())) or "沒有問題"
        lines.append(
            f"- {prompt_id} v{version}｜{model}：{len(group)} 筆，"
            f"{with_errors} 筆有錯誤（{detail}）"
        )

    flagged = [r for r in results if r.findings]
    if flagged:
        lines.append("")
        lines.append("明細：")
        for result in flagged[:max_listed]:
            for finding in result.findings:
                mark = "錯誤" if finding.level == ERROR else "警告"
                lines.append(
                    f"  [{mark}] {result.ts} {result.prompt_id}｜{result.model}：{finding.message}"
                )
        if len(flagged) > max_listed:
            lines.append(f"  … 其餘 {len(flagged) - max_listed} 筆省略（用 --max-listed 調整）")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="檢查 LLM 呼叫記錄的輸出格式")
    parser.add_argument("--date", help="記錄檔日期 YYYY-MM-DD，預設今天")
    parser.add_argument("--prompt-id", help="只檢查這個提示詞")
    parser.add_argument("--model", help="只檢查模型名稱以此開頭的呼叫，例如 claude")
    parser.add_argument("--at", help="只檢查這個時間開頭的呼叫，例如 11:59 或 11:59:30")
    parser.add_argument("--call-id", help="只檢查這個 call_id")
    parser.add_argument("--last", type=int, help="篩選後只留最後 N 筆")
    parser.add_argument("--strict-fence", action="store_true", help="把 code fence 視為錯誤")
    parser.add_argument("--max-listed", type=int, default=30, help="明細最多列出幾筆呼叫")
    parser.add_argument("--log-dir", type=Path, default=ROOT / "log" / "llm_calls")
    parser.add_argument("--prompts-dir", type=Path, default=ROOT / "prompts")
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    date = args.date or dt.date.today().isoformat()
    path = args.log_dir / f"llm_calls_{date}.jsonl"
    if not path.exists():
        print(f"找不到記錄檔：{path}")
        return 2

    records, unreadable = read_records(path)
    selected = select_records(
        records,
        prompt_id=args.prompt_id,
        model=args.model,
        at=args.at,
        call_id=args.call_id,
        last=args.last,
    )
    if not selected:
        print(f"{path.name} 共 {len(records)} 筆，沒有符合條件的呼叫")
        return 2

    specs = load_prompt_specs(args.prompts_dir)
    results = [check_call(record, specs, strict_fence=args.strict_fence) for record in selected]

    print(f"記錄檔：{path}")
    if unreadable:
        print(f"有 {unreadable} 行無法解析，已略過")
    print(format_report(results, max_listed=args.max_listed))
    return 1 if any(r.errors for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
