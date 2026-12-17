"""llm_analyzer -- Google Gemini 法說會語意解析與邏輯反查。

V2 重構：
* 所有 prompt 從 PromptRegistry 載入 (prompts/*.yaml)
* 每筆 LLM 呼叫透過 LlmCallLogger 寫入 JSONL
* 提供統一的 gemini_call() helper，給 etf_holdings_fetcher / data_pipeline 共用
"""

from __future__ import annotations

import dataclasses
import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from bot.llm_log import LlmCallLogger, LlmCallRecord, analysis_record_id, get_call_logger
from bot.prompt_registry import PromptRegistry, PromptTemplate, get_registry
from bot.utils import get_logger
from bot.config import Settings
from bot.codex_app_server import CodexAppServerClient

try:
    from google import genai  # type: ignore
    _HAS_GENAI = True
except Exception:
    try:
        import google.generativeai as genai  # type: ignore  # noqa: F401
        _HAS_GENAI = True
    except Exception:
        _HAS_GENAI = False


DEFAULT_MODEL = "gemini-2.5-flash"


# ----------------------------------------------------------------------
# 資料模型 (保留與 v1 相容)
# ----------------------------------------------------------------------


@dataclass
class PresentationAnalysis:
    ticker: str
    summary: str = ""
    sentiment: str = "neutral"
    sentiment_score: float = 0.0
    confidence: float = 0.5
    key_metrics: Dict[str, Any] = field(default_factory=dict)
    growth_drivers: List[str] = field(default_factory=list)
    risks: List[str] = field(default_factory=list)
    capex_signal: str = ""
    margin_outlook: str = ""
    raw_response: str = ""
    model: str = DEFAULT_MODEL
    enabled: bool = True
    prompt_id: str = ""
    prompt_version: str = ""
    validation_errors: List[str] = field(default_factory=list)


@dataclass
class ChipsContext:
    foreign_net: float = 0.0
    investment_trust_net: float = 0.0
    dealer_net: float = 0.0
    margin_buy_change_pct: float = 0.0
    short_borrow_change_pct: float = 0.0
    block_trade_net: float = 0.0
    notes: str = ""


@dataclass
class LogicCheckResult:
    ticker: str
    verdict: str = "inconclusive"
    reasoning: str = ""
    confidence: float = 0.5
    suggestion: str = "hold"
    prompt_id: str = ""
    prompt_version: str = ""
    validation_errors: List[str] = field(default_factory=list)


# ----------------------------------------------------------------------
# Gemini Client (薄包裝)
# ----------------------------------------------------------------------


class GeminiClient:
    """共用 LLM 入口：依設定使用 Codex App Server 或 Gemini SDK。"""

    def __init__(
        self,
        api_key: str = "",
        model: str = DEFAULT_MODEL,
        logger: Optional[logging.Logger] = None,
        *,
        settings: Optional[Settings] = None,
        root: Optional[Path] = None,
    ):
        self.logger = logger or get_logger("llm")
        self._client: Optional[Any] = None
        self._mode: str = "none"
        if settings is None:
            settings = (
                Settings(_env_file=str(Path(root) / ".env"))
                if root is not None
                else Settings()
            )
        self.settings = settings
        self.root = Path(root).resolve() if root is not None else Path.cwd()
        self.api_key = api_key or settings.gemini_api_key
        self.model = model
        if settings.llm_provider == "codex_app_server":
            self.model = settings.codex_app_server_model
            self._mode = "codex_app_server"
            self._enabled = settings.llm_enabled
            if self._enabled:
                try:
                    self._client = CodexAppServerClient(
                        url=settings.codex_app_server_url,
                        model=settings.codex_app_server_model,
                        effort=settings.codex_app_server_effort,
                        timeout=settings.codex_app_server_timeout_seconds,
                        cwd=str(Path(root).resolve()) if root is not None else str(Path.cwd()),
                    )
                    self.logger.info(
                        "Codex App Server 已啟用 (model=%s, effort=%s)",
                        self.model,
                        settings.codex_app_server_effort,
                    )
                except Exception:
                    self.logger.exception("Codex App Server 初始化失敗")
                    self._enabled = False
            else:
                self.logger.info("Codex App Server 尚未設定，LLM 停用")
            return

        if settings.llm_provider == "gemini_gateway":
            from bot.gemini_gateway import client_from_settings
            self._mode = "gemini_gateway"
            self._enabled = settings.llm_enabled
            if self._enabled:
                self._client = client_from_settings(settings)
                self.model = self._client.model
                self.logger.info("Gemini 閘道已啟用 (model=%s)", self.model)
            else:
                self.model = settings.gemini_gateway_model or "auto"
                self.logger.info("Gemini 閘道尚未設定網址或 token，LLM 停用")
            return

        if settings.llm_provider == "claude":
            from bot.claude_client import client_from_settings as claude_from_settings
            self._mode = "claude"
            self.model = settings.claude_api_model
            self._enabled = settings.llm_enabled
            if self._enabled:
                self._client = claude_from_settings(settings)
                self.logger.info("Claude API 已啟用 (model=%s, effort=%s)", self.model,
                                 settings.claude_api_effort)
            else:
                self.logger.info("Claude API 尚未設定 ANTHROPIC_API_KEY，LLM 停用")
            return

        self._enabled = bool(self.api_key) and _HAS_GENAI
        if self._enabled:
            try:
                if hasattr(genai, "Client"):
                    self._client = genai.Client(api_key=self.api_key)
                    self._mode = "new"
                else:
                    genai.configure(api_key=self.api_key)  # type: ignore[attr-defined]
                    self._client = genai.GenerativeModel(model)  # type: ignore[attr-defined]
                    self._mode = "legacy"
                self.logger.info("Gemini 已啟用 (model=%s, sdk=%s)", model, self._mode)
            except Exception:
                self.logger.exception("Gemini 初始化失敗")
                self._enabled = False
        elif not _HAS_GENAI:
            self.logger.info("未安裝 google-genai，LLM 停用")
        else:
            self.logger.info("未提供 GEMINI_API_KEY，LLM 停用")

    @property
    def enabled(self) -> bool:
        return self._enabled

    def generate_raw(
        self,
        prompt: str,
        *,
        max_output_tokens: int = 2048,
        temperature: float = 0.2,
        task: str = "",
        ref: str = "",
    ) -> tuple[Optional[str], Dict[str, Any]]:
        """回傳 (text, metadata)。metadata 包含 latency_ms / tokens 等。

        ``task``、``ref`` 只有 Gemini 閘道會用到（寄件者標記）。
        """
        meta: Dict[str, Any] = {"sdk": self._mode}
        if not self._enabled or self._client is None:
            return None, meta

        if self._mode == "codex_app_server":
            from bot.model_recovery import refresh_blocked_model
            refresh_blocked_model(Path(getattr(self._client, "cwd", None) or Path.cwd()), self.settings)
            from bot.model_availability import ModelAvailability
            text, codex_meta = ModelAvailability(self.root, self._client).generate(prompt)
            meta.update(codex_meta)
            return (text if text and "error" not in codex_meta else None), meta

        if self._mode == "gemini_gateway":
            from bot.model_availability import ModelAvailability
            self._client.set_context(task=task, ref=ref)
            text, gateway_meta = ModelAvailability(self.root, self._client).generate(prompt)
            meta.update(gateway_meta)
            return (text if text and "error" not in gateway_meta else None), meta

        if self._mode == "claude":
            from bot.model_recovery import refresh_blocked_model
            refresh_blocked_model(self.root, self.settings)
            from bot.model_availability import ModelAvailability
            text, claude_meta = ModelAvailability(self.root, self._client).generate(prompt)
            meta.update(claude_meta)
            return (text if text and "error" not in claude_meta else None), meta

        t0 = time.time()
        # gemini-2.5 系列預設會 reasoning，會把 max_output_tokens 吃掉但不輸出
        # → 在這類「資料 → 結構化文字」任務上要求 thinking_budget=0
        is_25 = "2.5" in (self.model or "")
        try:
            if self._mode == "new":
                cfg: Dict[str, Any] = {
                    "temperature": temperature,
                    "top_p": 0.9,
                    "max_output_tokens": max_output_tokens,
                }
                if is_25:
                    cfg["thinking_config"] = {"thinking_budget": 0}
                resp = self._client.models.generate_content(
                    model=self.model,
                    contents=prompt,
                    config=cfg,
                )
            else:
                gcfg: Dict[str, Any] = {
                    "temperature": temperature,
                    "top_p": 0.9,
                    "max_output_tokens": max_output_tokens,
                }
                resp = self._client.generate_content(
                    prompt,
                    generation_config=gcfg,
                )
            text = getattr(resp, "text", "") or ""
            usage = getattr(resp, "usage_metadata", None)
            if usage is not None:
                meta["tokens_in"] = getattr(usage, "prompt_token_count", None)
                meta["tokens_out"] = getattr(usage, "candidates_token_count", None)
                meta["thoughts_tokens"] = getattr(usage, "thoughts_token_count", None)
            meta["latency_ms"] = int((time.time() - t0) * 1000)
            return text, meta
        except Exception as e:
            meta["latency_ms"] = int((time.time() - t0) * 1000)
            meta["error"] = str(e)
            self.logger.exception("Gemini 呼叫失敗")
            return None, meta


# ----------------------------------------------------------------------
# 統一 helper：渲染 prompt → 呼叫 LLM → 寫 log → 回傳結果
# ----------------------------------------------------------------------


_USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens",
               "cache_creation_input_tokens")


def call_usage(meta: Dict[str, Any]) -> Dict[str, Any]:
    """從各提供者回傳的 metadata 取出這次呼叫的用量，統一成 Claude API 的欄位名。

    Claude 用戶端回 ``input_tokens``／``output_tokens``／快取兩項；Gemini SDK 回
    ``tokens_in``／``tokens_out``。沒有任何用量數字時回空 dict（Codex、閘道不回報）。
    """
    usage: Dict[str, Any] = {}
    for key, legacy in zip(_USAGE_KEYS, ("tokens_in", "tokens_out", "", "")):
        value = meta.get(key)
        if not isinstance(value, int) or isinstance(value, bool):
            value = meta.get(legacy) if legacy else None
        if isinstance(value, int) and not isinstance(value, bool):
            usage[key] = value
    if not usage:
        return usage
    # processing／batch_id：Message Batches 的結果（半價；llm_log.add_cost 據此打折）
    for key in ("stop_reason", "truncated", "processing", "batch_id"):
        if meta.get(key):
            usage[key] = meta[key]
    if meta.get("model"):
        usage["served_model"] = str(meta["model"])   # 拒答後援時可能和設定的模型不同
    return usage


# gemini_call 的 info 帶 truncated=True 時（輸出停在 max_tokens），直接使用文字的呼叫端要附上這則警告。
TRUNCATED_WARNING = "模型輸出因長度上限被截斷，內容不完整"


def prepare_call(
    prompt_id: str,
    *,
    registry: Optional[PromptRegistry] = None,
    root: Optional[Path] = None,
    metadata: Optional[Dict[str, Any]] = None,
    variables: Optional[Dict[str, Any]] = None,
) -> tuple[PromptTemplate, Dict[str, Any]]:
    """渲染前的準備：載入 prompt、整理執行紀錄要用的 metadata。

    ``gemini_call`` 與每日研究的 Message Batches 路徑共用，兩邊寫出的紀錄才會相同。
    """
    variables = variables if variables is not None else {}
    # Keep prompt loading scoped to the same root as the DB/audit log.  Without
    # this, ``stock-ask --root X`` launched from another CWD could silently use
    # a different project's prompt set (or fail to find query_plan at all).
    reg = registry or get_registry(
        (Path(root) / "prompts") if root is not None else None
    )
    prompt = reg.get(prompt_id)
    if prompt is None:
        raise KeyError(f"Prompt 不存在: {prompt_id}")

    record_metadata = dict(metadata or {})
    if prompt_id in {"daily_brief", "us_market_brief"}:
        from bot.pipeline_brief import validate_brief_call
        validate_brief_call(root=root or Path.cwd(), task=prompt_id,
                            variables=variables, metadata=record_metadata)
    # 呼叫端常把 ticker 放在 prompt 變數而非 metadata；在 audit mirror
    # 前自動補上，避免分析歷史失去股票關聯。
    if not record_metadata.get("ticker"):
        for candidate in ("ticker", "symbol"):
            if variables.get(candidate):
                record_metadata["ticker"] = str(variables[candidate])
                break
    if root is not None:
        record_metadata.setdefault("project_root", str(Path(root)))
    return prompt, record_metadata


def record_call(
    prompt: PromptTemplate,
    *,
    model: str,
    rendered: str,
    text: Optional[str],
    meta: Dict[str, Any],
    record_metadata: Dict[str, Any],
    call_logger: Optional[LlmCallLogger] = None,
    root: Optional[Path] = None,
) -> tuple[bool, LlmCallRecord]:
    """把一次實際送出的模型呼叫寫進 JSONL 與 ``llm_runs``（含用量）；回傳 (是否成功, 紀錄)。

    同步呼叫（``gemini_call``）與 Message Batches 的結果都經過這裡，稽核找得到同樣的欄位。
    """
    log = call_logger or get_call_logger(root=root)
    success = text is not None and not meta.get("error")
    usage = call_usage(meta)
    record = log.record(
        prompt_id=prompt.id,
        prompt_version=prompt.version,
        model=model,
        input_text=rendered,
        output_text=text or "",
        latency_ms=meta.get("latency_ms", 0),
        tokens_in=usage.get("input_tokens"),
        tokens_out=usage.get("output_tokens"),
        success=success,
        error=str(meta.get("error", "")),
        # 用量另外複製一份寫進執行紀錄（llm_runs.metadata_json）；不放進 record_metadata，
        # 因為簡報的 input_provenance 與快取用的是同一個物件。
        metadata={**record_metadata, "usage": usage} if usage else record_metadata,
    )
    return success, record


def gemini_call(
    prompt_id: str,
    *,
    client: GeminiClient,
    registry: Optional[PromptRegistry] = None,
    call_logger: Optional[LlmCallLogger] = None,
    root: Optional[Path] = None,
    metadata: Optional[Dict[str, Any]] = None,
    **vars: Any,
) -> tuple[Optional[str], Dict[str, Any]]:
    """渲染指定 prompt + 呼叫 Gemini + 自動記錄 JSONL。

    Returns:
        (raw_text, info)，info 包含 prompt_id/prompt_version/latency_ms/tokens 等。
    """
    prompt, record_metadata = prepare_call(prompt_id, registry=registry, root=root,
                                           metadata=metadata, variables=vars)
    log = call_logger or get_call_logger(root=root)
    info: Dict[str, Any] = {
        "prompt_id": prompt.id,
        "prompt_version": prompt.version,
        "model": client.model,
    }
    if prompt_id in {"daily_brief", "us_market_brief"}:
        info["input_provenance"] = record_metadata

    try:
        rendered = prompt.render(**vars)
    except ValueError as exc:
        message = str(exc)
        record = log.record(
            prompt_id=prompt.id,
            prompt_version=prompt.version,
            model=client.model,
            input_text="",
            output_text="",
            success=False,
            error=message,
            metadata={**record_metadata, "validation_error": True},
        )
        info.update({"validation_error": message, "analysis_id": analysis_record_id(record)})
        return None, info

    brief_cache_path = None
    if prompt_id in {'daily_brief', 'us_market_brief'}:
        from bot import brief_cache
        brief_cache_path = brief_cache.prepare(root or Path.cwd(), prompt, vars, record_metadata, client)
        reused = brief_cache.load(root or Path.cwd(), brief_cache_path)
        if reused is not None:
            return reused

    if not client.enabled:
        record = log.record(
            prompt_id=prompt.id,
            prompt_version=prompt.version,
            model=client.model,
            input_text=rendered,
            output_text="",
            success=False,
            error="LLM disabled (no API key or SDK)",
            metadata=record_metadata,
        )
        info.update({
            "disabled": True,
            "analysis_id": analysis_record_id(record),
        })
        return None, info

    call_kwargs: Dict[str, Any] = {}
    if getattr(client, "_mode", "") == "gemini_gateway":
        # 只有閘道認得寄件者標記；測試用的假 client 不必支援這兩個參數
        call_kwargs = {"task": prompt.id, "ref": str(record_metadata.get("ticker") or "")}
    text, meta = client.generate_raw(
        rendered,
        max_output_tokens=prompt.max_output_tokens,
        temperature=prompt.temperature,
        **call_kwargs,
    )
    info.update(meta)
    if meta.get('deferred'):
        # No model call occurred. Do not manufacture a failed execution receipt.
        return None, info
    success, record = record_call(prompt, model=client.model, rendered=rendered, text=text, meta=meta,
                                  record_metadata=record_metadata, call_logger=log, root=root)
    info["analysis_id"] = analysis_record_id(record)
    if "input_provenance" in info:
        info["input_provenance"]["analysis_id"] = info["analysis_id"]
    # 被 max_tokens 截斷的簡報不進快取，否則半截內容會被當成完整結果重複使用
    if brief_cache_path is not None and success and not meta.get("truncated"):
        brief_cache.save(brief_cache_path, text, info)
    return text, info


# ----------------------------------------------------------------------
# JSON 抽取
# ----------------------------------------------------------------------


def extract_json(text: str) -> Optional[Any]:
    if not text:
        return None
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except Exception:
        # 試著找最外層的 {...} 或 [...]
        for pattern in (r"\{.*\}", r"\[.*\]"):
            m = re.search(pattern, cleaned, re.S)
            if m:
                try:
                    return json.loads(m.group(0))
                except Exception:
                    continue
        return None


def _safe_float(value: Any, default: float, *, low: float, high: float, errors: List[str], field_name: str) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        errors.append(f"{field_name} is not numeric")
        return default
    if parsed < low or parsed > high:
        errors.append(f"{field_name} out of range [{low}, {high}]")
        return default
    return parsed


def _validated_presentation_payload(data: Any) -> tuple[Dict[str, Any], List[str]]:
    """LLM JSON schema 的最小驗證；錯誤時採保守值並保留錯誤原因。"""
    errors: List[str] = []
    obj = data if isinstance(data, dict) else {}
    if not isinstance(data, dict):
        errors.append("response is not an object")
    sentiment = str(obj.get("sentiment", "neutral")).strip().lower()
    if sentiment not in {"positive", "neutral", "negative"}:
        errors.append("sentiment is not an allowed value")
        sentiment = "neutral"
    drivers = obj.get("growth_drivers", []) or []
    risks = obj.get("risks", []) or []
    if not isinstance(drivers, list):
        errors.append("growth_drivers is not a list")
        drivers = []
    if not isinstance(risks, list):
        errors.append("risks is not a list")
        risks = []
    metrics = obj.get("key_metrics", {}) or {}
    if not isinstance(metrics, dict):
        errors.append("key_metrics is not an object")
        metrics = {}
    return {
        "summary": str(obj.get("summary", ""))[:2000],
        "sentiment": sentiment,
        "sentiment_score": _safe_float(
            obj.get("sentiment_score", 0.0), 0.0,
            low=-1.0, high=1.0, errors=errors, field_name="sentiment_score",
        ),
        "confidence": _safe_float(
            obj.get("confidence", 0.0), 0.0,
            low=0.0, high=1.0, errors=errors, field_name="confidence",
        ),
        "key_metrics": metrics,
        "growth_drivers": [str(x)[:500] for x in drivers if str(x).strip()][:20],
        "risks": [str(x)[:500] for x in risks if str(x).strip()][:20],
        "capex_signal": str(obj.get("capex_signal", ""))[:100],
        "margin_outlook": str(obj.get("margin_outlook", ""))[:100],
    }, errors


def validate_presentation_payload(data: Any) -> tuple[Dict[str, Any], List[str]]:
    """公開給 research_ticker / analyze_presentation 共用的輸出驗證器。"""
    return _validated_presentation_payload(data)


def _validated_logic_payload(data: Any) -> tuple[Dict[str, Any], List[str]]:
    errors: List[str] = []
    obj = data if isinstance(data, dict) else {}
    if not isinstance(data, dict):
        errors.append("response is not an object")
    verdict = str(obj.get("verdict", "inconclusive")).strip().lower()
    suggestion = str(obj.get("suggestion", "hold")).strip().lower()
    if verdict not in {
        "consistent", "suspicious_distribution", "suspicious_accumulation", "inconclusive",
    }:
        errors.append("verdict is not an allowed value")
        verdict = "inconclusive"
    if suggestion not in {"buy", "sell", "avoid", "hold"}:
        errors.append("suggestion is not an allowed value")
        suggestion = "hold"
    return {
        "verdict": verdict,
        "reasoning": str(obj.get("reasoning", ""))[:2000],
        "confidence": _safe_float(
            obj.get("confidence", 0.0), 0.0,
            low=0.0, high=1.0, errors=errors, field_name="confidence",
        ),
        "suggestion": suggestion,
    }, errors
# ----------------------------------------------------------------------
# 高階 API: 分析法說會 & 言行反查
# ----------------------------------------------------------------------


def analyze_presentation(
    text: str,
    ticker: str = "",
    client: Optional[GeminiClient] = None,
    registry: Optional[PromptRegistry] = None,
    call_logger: Optional[LlmCallLogger] = None,
    root: Optional[Path] = None,
    logger: Optional[logging.Logger] = None,
    evidence_ids: Optional[List[str]] = None,
) -> PresentationAnalysis:
    log = logger or get_logger("llm")
    if client is None or not client.enabled:
        return PresentationAnalysis(
            ticker=ticker, enabled=False,
            summary="(LLM 未啟用，請設定 GEMINI_API_KEY)",
            prompt_id="analyze_presentation",
        )

    raw, info = gemini_call(
        "analyze_presentation",
        client=client,
        registry=registry,
        call_logger=call_logger,
        root=root,
        metadata={
            "ticker": ticker, "task": "analyze_presentation",
            **({"evidence_ids": list(evidence_ids)} if evidence_ids is not None else {}),
        },
        ticker=ticker or "Unknown",
        text=text,
    )

    if raw is None:
        return PresentationAnalysis(
            ticker=ticker, enabled=True,
            summary="(Gemini 回應失敗)",
            prompt_id=info.get("prompt_id", ""),
            prompt_version=info.get("prompt_version", ""),
        )

    data, validation_errors = validate_presentation_payload(extract_json(raw))
    analysis = PresentationAnalysis(
        ticker=ticker,
        summary=data["summary"],
        sentiment=data["sentiment"],
        sentiment_score=data["sentiment_score"],
        confidence=data["confidence"],
        key_metrics=data["key_metrics"],
        growth_drivers=data["growth_drivers"],
        risks=data["risks"],
        capex_signal=str(data.get("capex_signal", "")),
        margin_outlook=str(data.get("margin_outlook", "")),
        raw_response=raw,
        model=client.model,
        prompt_id=info.get("prompt_id", ""),
        prompt_version=info.get("prompt_version", ""),
        validation_errors=validation_errors,
    )
    log.info(
        "LLM 解析 %s -> sentiment=%s score=%.2f confidence=%.2f",
        ticker, analysis.sentiment, analysis.sentiment_score, analysis.confidence,
    )
    return analysis


def logic_check(
    analysis: PresentationAnalysis,
    chips: ChipsContext,
    client: Optional[GeminiClient] = None,
    registry: Optional[PromptRegistry] = None,
    call_logger: Optional[LlmCallLogger] = None,
    root: Optional[Path] = None,
    logger: Optional[logging.Logger] = None,
) -> LogicCheckResult:
    log = logger or get_logger("llm")
    if client is not None and client.enabled and analysis.enabled:
        raw, info = gemini_call(
            "logic_check",
            client=client,
            registry=registry,
            call_logger=call_logger,
            root=root,
            metadata={"ticker": analysis.ticker, "task": "logic_check"},
            ticker=analysis.ticker,
            sentiment=analysis.sentiment,
            sentiment_score=analysis.sentiment_score,
            summary=analysis.summary[:1000],
            drivers="; ".join(analysis.growth_drivers),
            risks="; ".join(analysis.risks),
            foreign=chips.foreign_net,
            trust=chips.investment_trust_net,
            dealer=chips.dealer_net,
            margin=chips.margin_buy_change_pct,
            short_borrow=chips.short_borrow_change_pct,
            block=chips.block_trade_net,
        )
        if raw:
            data, validation_errors = _validated_logic_payload(extract_json(raw))
            return LogicCheckResult(
                ticker=analysis.ticker,
                verdict=data["verdict"],
                reasoning=data["reasoning"],
                confidence=data["confidence"],
                suggestion=data["suggestion"],
                prompt_id=info.get("prompt_id", ""),
                prompt_version=info.get("prompt_version", ""),
                validation_errors=validation_errors,
            )
    return _rule_based_logic_check(analysis, chips, log)


def _rule_based_logic_check(
    analysis: PresentationAnalysis,
    chips: ChipsContext,
    logger: logging.Logger,
) -> LogicCheckResult:
    sentiment_pos = analysis.sentiment_score > 0.2
    sentiment_neg = analysis.sentiment_score < -0.2

    smart_money_buying = (
        chips.foreign_net > 0 and chips.investment_trust_net > 0
        and chips.short_borrow_change_pct < 5
    )
    smart_money_selling = (
        chips.foreign_net < 0 or chips.short_borrow_change_pct > 20
        or chips.block_trade_net < -1000
    )

    verdict = "inconclusive"
    suggestion = "hold"
    reasoning = ""

    if sentiment_pos and smart_money_selling:
        verdict = "suspicious_distribution"
        suggestion = "avoid"
        reasoning = (
            f"法說會正向但外資/借券放空增加，疑似出貨 "
            f"(外資 {chips.foreign_net:+.0f}, 借券+{chips.short_borrow_change_pct:.1f}%)"
        )
    elif sentiment_neg and smart_money_buying:
        verdict = "suspicious_accumulation"
        suggestion = "buy"
        reasoning = "法說保守但外資/投信暗中吸籌，疑似低調吸貨"
    elif sentiment_pos and smart_money_buying:
        verdict = "consistent"
        suggestion = "buy"
        reasoning = "法說正向且籌碼同步流入，言行一致"
    elif sentiment_neg and smart_money_selling:
        verdict = "consistent"
        suggestion = "avoid"
        reasoning = "法說保守且資金同步流出，言行一致"
    else:
        verdict = "inconclusive"
        suggestion = "hold"
        reasoning = "情緒與籌碼方向不明顯，建議觀望"

    logger.info("規則式 logic check %s -> %s", analysis.ticker, verdict)
    return LogicCheckResult(
        ticker=analysis.ticker,
        verdict=verdict,
        reasoning=reasoning,
        confidence=0.4,
        suggestion=suggestion,
        prompt_id="(rule_based)",
        prompt_version="-",
    )


# ----------------------------------------------------------------------
# 序列化
# ----------------------------------------------------------------------


def analysis_to_dict(a: PresentationAnalysis) -> Dict[str, Any]:
    return dataclasses.asdict(a)


def logic_to_dict(r: LogicCheckResult) -> Dict[str, Any]:
    return dataclasses.asdict(r)


__all__ = [
    "ChipsContext",
    "GeminiClient",
    "LogicCheckResult",
    "PresentationAnalysis",
    "analyze_presentation",
    "analysis_to_dict",
    "extract_json",
    "gemini_call",
    "logic_check",
    "logic_to_dict",
    "prepare_call",
    "record_call",
    "validate_presentation_payload",
]
