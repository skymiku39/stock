"""llm_log -- 所有 LLM 呼叫的 append-only JSONL 日誌。

每筆紀錄包含：
* ts (台灣時區 ISO8601)
* prompt_id / prompt_version
* model
* input (rendered prompt 全文)
* output (raw response)
* latency_ms
* tokens_in / tokens_out (若 SDK 有提供)
* success / error
* metadata (任意 key-value)
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from bot.utils import get_logger, mk_folder, now_tw
from bot.llm_provenance import evidence_ids as normalize_evidence_ids, evidence_receipt


@dataclass
class LlmCallRecord:
    ts: str
    prompt_id: str
    prompt_version: str
    model: str
    input: str
    output: str
    latency_ms: int = 0
    tokens_in: Optional[int] = None
    tokens_out: Optional[int] = None
    success: bool = True
    error: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    call_id: str = ""


def analysis_record_id(record: LlmCallRecord) -> str:
    """回傳與 ``llm_analysis_history.id`` 相同的穩定識別。"""
    metadata = record.metadata or {}
    ticker = str(metadata.get("ticker") or metadata.get("symbol") or "")
    return f"{record.call_id or record.ts}_{record.prompt_id}_{ticker or 'NA'}"


def research_run_id(record: LlmCallRecord) -> str:
    """New calls have their own identity; replay preserves historical IDs."""
    if record.call_id:
        return f"llm:{record.call_id}"
    md = record.metadata or {}
    return str(md.get("run_id") or "llm:" + hashlib.sha256(
        "|".join((record.ts, record.prompt_id, str(md.get("task") or ""), record.input)).encode("utf-8")
    ).hexdigest()[:24])


def research_metadata(record: LlmCallRecord) -> Dict[str, Any]:
    md = dict(record.metadata or {})
    md["analysis_id"] = analysis_record_id(record)
    if record.call_id:
        md["call_id"] = record.call_id
        if md.get("run_id"):
            md["pipeline_run_id"] = md.pop("run_id")
    return md


# 帶證據的成功呼叫寫入資料庫時遇到鎖，額外重試的次數。每次本身已等 busy_timeout（30 秒），
# 所以最多再等約 2 分鐘；模型呼叫一批要 2～12 分鐘與一次費用，等比重送划算。
MIRROR_LOCK_RETRIES = 4


def _database_busy(exc: BaseException) -> bool:
    import sqlite3
    return isinstance(exc, sqlite3.OperationalError) and any(w in str(exc).lower() for w in ("locked", "busy"))


class LlmCallLogger:
    """以日為單位切檔的 JSONL writer。"""

    def __init__(
        self,
        log_dir: Optional[Path] = None,
        logger: Optional[logging.Logger] = None,
        root: Optional[Path] = None,
    ):
        # JSONL 測試／匯入目錄不一定屬於本專案；若沒有明確 root，不能
        # 猜測並把 audit record 寫入 cwd 的正式 stock.db。只有以下兩種
        # 情況允許 mirror：呼叫端明確指定 root，或 log_dir 明確是
        # <project-root>/log/llm_calls。
        if root is not None:
            self.root: Optional[Path] = Path(root)
        elif log_dir is None:
            self.root = Path.cwd()
        else:
            candidate = Path(log_dir).expanduser().resolve()
            if candidate.name == "llm_calls" and candidate.parent.name == "log":
                self.root = candidate.parent.parent
            else:
                self.root = None
        self.log_dir = Path(log_dir) if log_dir is not None else self.root / "log" / "llm_calls"
        self.logger = logger or get_logger("llm-log")
        mk_folder(str(self.log_dir))
        self._lock = threading.Lock()

    def _path_for(self, ts: dt.datetime) -> Path:
        return self.log_dir / f"llm_calls_{ts.strftime('%Y-%m-%d')}.jsonl"

    def record(
        self,
        *,
        prompt_id: str,
        prompt_version: str,
        model: str,
        input_text: str,
        output_text: str,
        latency_ms: int = 0,
        tokens_in: Optional[int] = None,
        tokens_out: Optional[int] = None,
        success: bool = True,
        error: str = "",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> LlmCallRecord:
        ts = now_tw()
        rec = LlmCallRecord(
            ts=ts.isoformat(timespec="seconds"),
            prompt_id=prompt_id,
            prompt_version=prompt_version,
            model=model,
            input=input_text,
            output=output_text,
            latency_ms=latency_ms,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            success=success,
            error=error,
            metadata=dict(metadata or {}),
            call_id=uuid.uuid4().hex,
        )
        path = self._path_for(ts)
        try:
            with self._lock:
                with path.open("a", encoding="utf-8") as f:
                    json.dump(rec.__dict__, f, ensure_ascii=False)
                    f.write("\n")
        except Exception:
            self.logger.exception("LLM call log 寫入失敗")

        # Best-effort: 同步寫入 stock_db.llm_analysis_history 供 Google Sheet 同步。
        # 自訂的孤立 log_dir 沒有資料庫邊界時，只落 JSONL，避免測試／匯入
        # 意外污染正式資料庫。失敗時也不影響呼叫流程 (JSONL 已落地)。
        if self.root is not None:
            # 帶證據的成功呼叫（每日研究）之後要靠資料庫裡的 run 與證據連結才驗得過；寫不進去的話，
            # 剛付費拿到的結果會被拒收、整批重送。被別的行程鎖住時多等幾次比重送便宜得多。
            # 2026-12-23 01:44：一批 8 檔就是這樣白送（successful model evidence links missing）。
            attempts = 1 + (MIRROR_LOCK_RETRIES if rec.success and (rec.metadata or {}).get("evidence_ids") else 0)
            for attempt in range(1, attempts + 1):
                try:
                    _mirror_to_stock_db(rec, logger=self.logger, root=self.root)
                    break
                except Exception as exc:
                    if attempt < attempts and _database_busy(exc):
                        self.logger.warning("LLM analysis mirror 遇到資料庫鎖，重試（第 %d／%d 次失敗）",
                                            attempt, attempts)
                        continue
                    self.logger.warning("LLM analysis mirror 失敗；保留 JSONL 供重播", exc_info=True)
                    break
        else:
            self.logger.debug("自訂 LLM log_dir 未指定 project root，略過 DB mirror")
        return rec

    # ------------------------------------------------------------------
    # 查詢
    # ------------------------------------------------------------------

    def list_dates(self) -> List[dt.date]:
        out: List[dt.date] = []
        if not self.log_dir.exists():
            return out
        for f in self.log_dir.glob("llm_calls_*.jsonl"):
            stem = f.stem.replace("llm_calls_", "")
            try:
                out.append(dt.date.fromisoformat(stem))
            except ValueError:
                continue
        return sorted(out, reverse=True)

    def read(
        self,
        date: Optional[dt.date] = None,
        limit: int = 500,
    ) -> List[LlmCallRecord]:
        if date is None:
            dates = self.list_dates()
            if not dates:
                return []
            date = dates[0]
        path = self.log_dir / f"llm_calls_{date.isoformat()}.jsonl"
        if not path.exists():
            return []
        records: List[LlmCallRecord] = []
        try:
            with path.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                        records.append(LlmCallRecord(**d))
                    except Exception:
                        continue
        except Exception:
            self.logger.exception("LLM call log 讀取失敗")
            return []
        return records[-limit:]

    def iter_records(
        self,
        dates: Optional[Iterable[dt.date]] = None,
    ) -> Iterable[LlmCallRecord]:
        ds = list(dates) if dates is not None else self.list_dates()
        for d in ds:
            for r in self.read(d, limit=10_000):
                yield r


# ----------------------------------------------------------------------
# Mirror to stock_db.llm_analysis_history (for Google Sheet sync)
# ----------------------------------------------------------------------


def _mirror_to_stock_db(
    rec: LlmCallRecord,
    *,
    logger: logging.Logger,
    root: Optional[Path] = None,
    db: Any = None,
    mirror_memory: bool = True,
) -> None:
    """把單筆 LLM 呼叫鏡像到 stock_db.llm_analysis_history。

    解析 output 嘗試抽出 sentiment / sentiment_score / summary / drivers / risks。
    失敗時欄位留空。
    """
    from bot.stock_db import LlmAnalysisRow, get_db

    md = rec.metadata or {}
    ticker = str(md.get("ticker") or md.get("symbol") or "")

    sentiment = ""
    sentiment_score = 0.0
    confidence = 0.0
    summary = ""
    drivers = ""
    risks = ""
    parsed: Any = {}
    try:
        if rec.output:
            cleaned = rec.output.strip()
            if cleaned.startswith("```"):
                cleaned = cleaned.strip("`")
                if cleaned.lower().startswith("json"):
                    cleaned = cleaned[4:].strip()
            parsed = None
            try:
                parsed = json.loads(cleaned)
            except Exception:
                # try to find outermost {...}
                start = cleaned.find("{")
                end = cleaned.rfind("}")
                if start >= 0 and end > start:
                    try:
                        parsed = json.loads(cleaned[start : end + 1])
                    except Exception:
                        parsed = None
            if isinstance(parsed, dict):
                sentiment = str(parsed.get("sentiment", "") or parsed.get("report_tone", ""))
                try:
                    sentiment_score = float(
                        parsed.get("sentiment_score", parsed.get("report_score", 0.0)) or 0.0
                    )
                except Exception:
                    sentiment_score = 0.0
                try:
                    confidence = float(parsed.get("confidence", 0.0) or 0.0)
                except Exception:
                    confidence = 0.0
                summary = str(parsed.get("summary", "") or parsed.get("interpretation", ""))[:1500]
                ds = parsed.get("growth_drivers") or []
                if isinstance(ds, list):
                    drivers = "; ".join(str(d) for d in ds)[:1500]
                rs = parsed.get("risks") or []
                if isinstance(rs, list):
                    risks = "; ".join(str(r) for r in rs)[:1500]
    except Exception:
        logger.debug("LLM output 解析失敗 (mirror)", exc_info=True)

    row = LlmAnalysisRow(
        id=analysis_record_id(rec),
        ts=rec.ts,
        ticker=ticker,
        prompt_id=rec.prompt_id,
        prompt_version=rec.prompt_version,
        model=rec.model,
        sentiment=sentiment,
        sentiment_score=sentiment_score,
        confidence=confidence,
        summary=summary,
        drivers=drivers,
        risks=risks,
        raw_output=(rec.output or "")[:8000],
        latency_ms=int(rec.latency_ms or 0),
        tokens_in=int(rec.tokens_in or 0),
        tokens_out=int(rec.tokens_out or 0),
        success=1 if rec.success else 0,
        error=str(rec.error or "")[:1000],
        source=str(md.get("task") or md.get("source") or "llm_call"),
        evidence_json=json.dumps(
            normalize_evidence_ids(md.get("evidence_ids")),
            ensure_ascii=False,
        ),
        source_record_id=str(
            md.get("source_record_id") or md.get("trace_id") or ""
        ),
    )
    metadata_root = md.get("project_root")
    mirror_root = root
    if mirror_root is None and metadata_root:
        mirror_root = Path(str(metadata_root))
    db = db if db is not None else get_db(root=mirror_root)
    _persist_research_llm_run(
        db,
        rec=rec,
        parsed=parsed if isinstance(parsed, dict) else {},
        run_id=research_run_id(rec),
        analysis=row,
    )
    # 完整 prompt/output 另外落到短期記憶；失敗呼叫仍保存，但搜尋層會排除
    # failed/invalid，避免錯誤輸出污染長期研究上下文。
    if not mirror_memory:
        return
    try:
        from bot.memory_store import MemoryStore

        MemoryStore(db).record_llm_call(rec, source_record_id=row.id)
    except Exception:
        logger.debug("LLM short memory mirror 失敗", exc_info=True)


def _started_at(finished: str, latency_ms: Any) -> str:
    """紀錄的時間戳是呼叫結束時寫的；用耗時回推開始時間。沒有耗時或時間戳不是 ISO 格式時維持與結束時間相同。"""
    try:
        latency = int(latency_ms or 0)
        if latency <= 0:
            return finished
        started = dt.datetime.fromisoformat(finished) - dt.timedelta(milliseconds=latency)
        return started.isoformat(timespec="seconds")
    except (TypeError, ValueError, OverflowError):
        return finished


def _persist_research_llm_run(
    db: Any,
    *,
    rec: LlmCallRecord,
    parsed: Dict[str, Any],
    run_id: str,
    analysis: Any = None,
) -> None:
    """Best-effort mirror into the relational research layer.

    The legacy JSONL and ``llm_analysis_history`` remain intact.  A missing
    evidence registration is recorded as an unlinked run rather than guessed
    or silently attached by URL/title.
    """
    from bot.stock_db import LlmOutputRow, LlmRunEvidenceRow, LlmRunRow

    # The existence check reads before the first write. Reserve the writer so
    # another process cannot invalidate that WAL snapshot during the upgrade.
    with db.transaction(immediate=True):
        if analysis is not None:
            existing = db.conn.execute("SELECT 1 FROM llm_analysis_history WHERE id = ?", (analysis.id,)).fetchone()
            if rec.call_id or not existing:
                db.upsert_llm_analysis(analysis)
        md = research_metadata(rec)
        receipt = evidence_receipt(db, md, rec.prompt_id)
        md["input_evidence"] = receipt
        status = "ok" if rec.success else "failed"
        finished = rec.ts
        db.upsert_llm_run(LlmRunRow(
            run_id=run_id,
            task_type=str(md.get("task") or rec.prompt_id),
            model=rec.model,
            prompt_id=rec.prompt_id,
            prompt_version=rec.prompt_version,
            started_at=_started_at(finished, rec.latency_ms),
            finished_at=finished,
            status=status,
            input_hash=hashlib.sha256((rec.input or "").encode("utf-8")).hexdigest(),
            output_hash=hashlib.sha256((rec.output or "").encode("utf-8")).hexdigest(),
            error=str(rec.error or "")[:2000],
            trace_id=str(md.get("trace_id") or ""),
            metadata_json=json.dumps(md, ensure_ascii=False, default=str),
        ))
        # Known missing IDs stay in the receipt. Unexpected write failures must
        # abort the entire record, leaving the JSONL available for exact replay.
        db.conn.execute("DELETE FROM llm_run_evidence WHERE run_id = ?", (run_id,))
        for ordinal, evidence_id in enumerate(receipt["linked_ids"]):
            db.link_llm_run_evidence(LlmRunEvidenceRow(
                run_id=run_id, evidence_id=evidence_id, ordinal=ordinal,
            ))
        structured = json.dumps(parsed, ensure_ascii=False, default=str)
        try:
            output_confidence = float(parsed.get("confidence") or 0.0) if parsed else 0.0
        except (TypeError, ValueError):
            output_confidence = 0.0
        db.upsert_llm_output(LlmOutputRow(
            output_id=f"{run_id}:output",
            run_id=run_id,
            output_format="json" if parsed else "text",
            structured_json=structured,
            markdown=str(parsed.get("answer") or parsed.get("summary") or rec.output or "")[:20_000],
            confidence=output_confidence,
            limitation=(str(parsed.get("uncertainty") or parsed.get("limitation") or "")
                        + f"\nInput evidence: {receipt['state']}; output has not passed business verification.")[:4000],
            is_publishable=0,
        ))


# ----------------------------------------------------------------------
# 每日用量（從 llm_runs.metadata_json 的 usage 加總）
# ----------------------------------------------------------------------

USAGE_TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens",
                    "cache_creation_input_tokens")


def usage_for_date(root: Path, date: str) -> Dict[str, Any]:
    """加總某一天（台灣時間 ``YYYY-MM-DD``）實際送出的模型呼叫次數與 token。

    只讀資料庫，不建立資料表；資料庫不存在或還沒有 ``llm_runs`` 時回 0。被熔斷擋下
    （deferred）的呼叫沒有執行紀錄，所以不計入。``calls_without_usage`` 是提供者沒有
    回報用量的呼叫數（Codex、閘道，或 API 在產生內容前就失敗），這些不在 token 加總裡。
    ``priced`` 是其中可以換算金額的部分：只收模型名稱以 ``claude`` 開頭、而且有用量的呼叫
    （見 ``add_cost``）。``priced_batch`` 是 ``priced`` 裡經 Message Batches 送出的部分
    （``usage.processing == "batch"``，半價）；沒有這種呼叫時不出現。
    ``priced_by_model`` 把 ``priced`` 依實際回答的模型拆開（各自的 ``batch`` 是其中的批次部分），
    不同模型單價不同時據此分開計價（``LLM_PRICE_BY_MODEL``）。
    """
    import sqlite3

    totals: Dict[str, Any] = {"date": date, "calls": 0, "ok": 0, "failed": 0,
                              "calls_without_usage": 0, "truncated": 0,
                              **{key: 0 for key in USAGE_TOKEN_KEYS}, "by_task": {},
                              "priced": {"calls": 0, **{key: 0 for key in USAGE_TOKEN_KEYS}}}
    path = Path(root) / "data" / "stock.db"
    if not path.exists():
        return totals
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        rows = con.execute(
            "SELECT task_type, status, metadata_json, model FROM llm_runs "
            "WHERE run_id LIKE 'llm:%' AND started_at >= ? AND started_at < ?",
            (date, date + "U")).fetchall()   # ISO 時間字串的第 11 個字元是 'T'，'U' 剛好在它之後
    except sqlite3.OperationalError:
        return totals
    finally:
        con.close()
    for task, status, raw, model in rows:
        try:
            usage = json.loads(raw or "{}").get("usage")
        except (TypeError, ValueError):
            usage = None
        usage = usage if isinstance(usage, dict) else {}
        bucket = totals["by_task"].setdefault(
            str(task or "unknown"), {"calls": 0, "input_tokens": 0, "output_tokens": 0})
        totals["calls"] += 1
        bucket["calls"] += 1
        totals["ok" if status == "ok" else "failed"] += 1
        counted = False
        # 實際回答的模型（拒答後援時和設定的不同）優先；舊紀錄沒有就用執行紀錄的 model 欄。
        model_name = str(usage.get("served_model") or model or "").strip().lower()
        priced = model_name.startswith(PRICED_MODEL_PREFIX)
        per_model = None
        for key in USAGE_TOKEN_KEYS:
            value = usage.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                totals[key] += value
                counted = True
                if key in bucket:
                    bucket[key] += value
                if priced:
                    totals["priced"][key] += value
        if not counted:
            totals["calls_without_usage"] += 1
        elif priced:
            totals["priced"]["calls"] += 1
            per_model = totals.setdefault("priced_by_model", {}).setdefault(
                model_name, {"calls": 0, **{key: 0 for key in USAGE_TOKEN_KEYS}})
            per_model["calls"] += 1
            in_batch = usage.get("processing") == "batch"
            model_batch = per_model.setdefault("batch", {key: 0 for key in USAGE_TOKEN_KEYS}) if in_batch else None
            for key in USAGE_TOKEN_KEYS:
                value = usage.get(key)
                if isinstance(value, int) and not isinstance(value, bool):
                    per_model[key] += value
                    if model_batch is not None:
                        model_batch[key] += value
            if in_batch:
                batch = totals.setdefault("priced_batch", {"calls": 0, **{key: 0 for key in USAGE_TOKEN_KEYS}})
                batch["calls"] += 1
                for key in USAGE_TOKEN_KEYS:
                    value = usage.get(key)
                    if isinstance(value, int) and not isinstance(value, bool):
                        batch[key] += value
        if usage.get("truncated"):
            totals["truncated"] += 1
    return totals


# ----------------------------------------------------------------------
# 估計金額：價格來自設定（LLM_PRICE_*_PER_MTOK，美元／每百萬 token），程式不內建任何價格
# ----------------------------------------------------------------------

# 只有這個提供者按 token 計費而且價格設定是為它準備的；Codex 走訂閱、閘道不計 token，
# Gemini SDK 的單價不同，套同一組價格會算錯，所以都不估。
PRICED_MODEL_PREFIX = "claude"

_PRICE_FIELDS = (("input", "input_tokens", "llm_price_input_per_mtok"),
                 ("output", "output_tokens", "llm_price_output_per_mtok"),
                 ("cache_write", "cache_creation_input_tokens", "llm_price_cache_write_per_mtok"),
                 ("cache_read", "cache_read_input_tokens", "llm_price_cache_read_per_mtok"))


# Message Batches 的價格是原價的一半：扣掉的比例
BATCH_DISCOUNT = 0.5


def parse_model_prices(text: Any) -> Dict[str, Dict[str, float]]:
    """解析 ``LLM_PRICE_BY_MODEL``：``模型=輸入/輸出[/快取寫入[/快取讀取]]``，多個用逗號或分號隔開。

    例：``claude-haiku-5-5=0.1/0.5, claude-opus-5-5=4/20``。寫錯的項目略過並記警告——
    不讓一個打錯的價格讓整個設定（進而所有工作）起不來。
    """
    result: Dict[str, Dict[str, float]] = {}
    for part in str(text or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        model, sep, numbers = part.partition("=")
        try:
            values = [float(v) for v in numbers.split("/")]
            if not sep or not model.strip() or not 2 <= len(values) <= 4 or any(v < 0 or v != v for v in values):
                raise ValueError(part)
        except ValueError:
            get_logger("llm-log").warning("LLM_PRICE_BY_MODEL 這一項看不懂，已略過：%s", part)
            continue
        result[model.strip().lower()] = dict(zip((name for name, _k, _f in _PRICE_FIELDS), values))
    return result


def prices_from(settings: Any) -> Dict[str, Any]:
    """從 Settings 取出有設定的價格；沒設定的項目不放進結果。

    四個基本價格之外，另有 ``by_model``（``LLM_PRICE_BY_MODEL`` 的各模型價格，沒列到的模型用基本價格）
    與 ``alert_usd``（``LLM_DAILY_COST_ALERT_USD``，當天估計金額達到就提醒）。
    """
    prices: Dict[str, Any] = {}
    for name, _token_key, field_name in _PRICE_FIELDS:
        value = getattr(settings, field_name, None)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            prices[name] = float(value)
    by_model = parse_model_prices(getattr(settings, "llm_price_by_model", ""))
    if by_model:
        prices["by_model"] = by_model
    alert = getattr(settings, "llm_daily_cost_alert_usd", None)
    if isinstance(alert, (int, float)) and not isinstance(alert, bool) and alert > 0:
        prices["alert_usd"] = float(alert)
    return prices


def load_prices(root: Path) -> Dict[str, float]:
    """讀 ``<root>/.env``（與環境變數）的價格設定；讀不到就當作沒設定，不拋例外。"""
    try:
        from bot.config import Settings
        return prices_from(Settings(_env_file=str(Path(root) / ".env")))
    except Exception:
        return {}


def estimate_cost(usage: Optional[Dict[str, Any]], prices: Optional[Dict[str, float]]) -> Optional[float]:
    """用量 × 每百萬 token 價格 = 估計美元金額；算不出可信的數字時回 None。

    輸入價與輸出價一定要有。快取寫入／讀取有 token 而對應價格沒設定時也回 None：
    不拿輸入價代替，因為快取的單價和輸入價不同，代替出來的數字會被當真。
    """
    usage, prices = usage or {}, prices or {}
    if prices.get("input") is None or prices.get("output") is None:
        return None
    total, seen = 0.0, False
    for name, token_key, _field_name in _PRICE_FIELDS:
        tokens = usage.get(token_key)
        if not isinstance(tokens, int) or isinstance(tokens, bool):
            continue
        seen = True
        if not tokens:
            continue
        if prices.get(name) is None:
            return None
        total += tokens * float(prices[name]) / 1_000_000
    return total if seen else None


def add_cost(usage: Dict[str, Any], prices: Optional[Dict[str, float]]) -> Dict[str, Any]:
    """在 ``usage_for_date`` 的結果加上 ``estimated_cost_usd``；估不出來就不加這個欄位。

    Message Batches 的呼叫（``priced_batch``）打五折：先照原價算全部，再扣掉批次那部分的一半。
    有 ``priced_by_model`` 時逐模型計價：``LLM_PRICE_BY_MODEL`` 有列的用它的價格，沒列的用基本價格；
    任何一個模型算不出來就整筆不估（少算一個模型的總額會被當真），算得出來時另加 ``cost_by_model``。
    金額達到 ``alert_usd`` 時加 ``cost_alert_usd``（門檻值）。
    """
    priced = usage.get("priced") if isinstance(usage, dict) else None
    if not (isinstance(priced, dict) and int(priced.get("calls") or 0) > 0):
        return usage
    prices = prices or {}
    by_model = usage.get("priced_by_model")
    cost: Optional[float]
    if isinstance(by_model, dict) and by_model:
        overrides = prices.get("by_model") or {}
        parts: Dict[str, float] = {}
        for model, bucket in by_model.items():
            model_prices = overrides.get(model) or prices
            part = estimate_cost(bucket, model_prices)
            batch = bucket.get("batch")
            if part is not None and isinstance(batch, dict):
                batch_cost = estimate_cost(batch, model_prices)
                part = None if batch_cost is None else part - batch_cost * BATCH_DISCOUNT
            if part is None:
                parts = {}
                break
            parts[model] = part
        cost = sum(parts.values()) if parts else None
        if cost is not None and len(parts) > 1:
            usage["cost_by_model"] = {model: round(value, 4) for model, value in parts.items()}
    else:  # 舊格式的用量（沒有逐模型的拆分）
        cost = estimate_cost(priced, prices)
        batch = usage.get("priced_batch")
        if cost is not None and isinstance(batch, dict) and int(batch.get("calls") or 0) > 0:
            batch_cost = estimate_cost(batch, prices)
            cost = None if batch_cost is None else cost - batch_cost * BATCH_DISCOUNT
    if cost is not None:
        usage["estimated_cost_usd"] = round(cost, 4)
        alert = prices.get("alert_usd")
        if isinstance(alert, (int, float)) and cost >= alert:
            usage["cost_alert_usd"] = float(alert)
    return usage


def format_cost_alert(usage: Dict[str, Any]) -> str:
    """當天估計金額達到提醒門檻時的一句話；沒達到回空字串。"""
    alert = usage.get("cost_alert_usd") if isinstance(usage, dict) else None
    if not isinstance(alert, (int, float)) or isinstance(alert, bool):
        return ""
    text = f"當天模型花費{format_cost(usage.get('estimated_cost_usd'))}，已達提醒門檻 US${alert:,.2f}"
    parts = usage.get("cost_by_model")
    if isinstance(parts, dict) and parts:
        text += "（" + "、".join(f"{model} US${value:,.2f}" for model, value in sorted(
            parts.items(), key=lambda kv: -kv[1])) + "）"
    return text


def format_cost(cost: Any) -> str:
    """「估計約 US$X.XX」；沒有金額時回空字串。"""
    if not isinstance(cost, (int, float)) or isinstance(cost, bool):
        return ""
    return "估計不到 US$0.01" if 0 < cost < 0.005 else f"估計約 US${cost:,.2f}"


def format_usage(usage: Dict[str, Any]) -> str:
    """把 ``usage_for_date`` 的結果寫成每日摘要用的一行。"""
    calls = int(usage.get("calls") or 0)
    if not calls:
        return "模型用量：當天還沒有模型呼叫紀錄。"
    line = f"模型用量：當天 {calls} 次呼叫（成功 {usage.get('ok', 0)}、失敗 {usage.get('failed', 0)}）；"
    if int(usage.get("calls_without_usage") or 0) >= calls:
        return line + "都沒有用量紀錄（提供者沒有回報，或是開始記錄用量之前的呼叫）。"
    line += f"輸入 {usage.get('input_tokens', 0):,}、輸出 {usage.get('output_tokens', 0):,} tokens"
    cached = int(usage.get("cache_read_input_tokens") or 0)
    written = int(usage.get("cache_creation_input_tokens") or 0)
    if cached or written:
        line += f"（另有快取讀取 {cached:,}、快取寫入 {written:,}）"
    line += "。"
    cost = format_cost(usage.get("estimated_cost_usd"))
    if cost:
        priced_calls = int((usage.get("priced") or {}).get("calls") or 0)
        scope = f"只算 Claude 的 {priced_calls} 次呼叫；" if priced_calls else ""
        line += f"{cost}（{scope}依設定的每百萬 token 價格估計，實際帳單以供應商為準）。"
        parts = usage.get("cost_by_model")
        if isinstance(parts, dict) and parts:
            line += "各模型：" + "、".join(f"{model} US${value:,.2f}" for model, value in sorted(
                parts.items(), key=lambda kv: -kv[1])) + "。"
        alert = format_cost_alert(usage)
        if alert:
            line += "注意：" + alert + "。"
    if usage.get("calls_without_usage"):
        line += f"其中 {usage['calls_without_usage']} 次沒有用量紀錄，不在加總內。"
    if usage.get("truncated"):
        line += f"{usage['truncated']} 次輸出被 max_tokens 截斷。"
    return line


# ----------------------------------------------------------------------
# Singleton
# ----------------------------------------------------------------------

_logger_instance: Optional[LlmCallLogger] = None
_lock = threading.Lock()


def get_call_logger(
    log_dir: Optional[Path] = None,
    *,
    root: Optional[Path] = None,
) -> LlmCallLogger:
    global _logger_instance
    requested_dir = Path(log_dir) if log_dir is not None else (
        (Path(root) if root is not None else Path.cwd()) / "log" / "llm_calls"
    )
    with _lock:
        same_dir = (
            _logger_instance is not None
            and Path(_logger_instance.log_dir).resolve() == requested_dir.resolve()
        )
        if not same_dir:
            _logger_instance = LlmCallLogger(
                log_dir=requested_dir,
                root=root,
            )
    return _logger_instance


__all__ = ["LlmCallLogger", "LlmCallRecord", "analysis_record_id", "research_run_id", "get_call_logger",
           "usage_for_date", "format_usage", "estimate_cost", "add_cost", "format_cost",
           "format_cost_alert", "parse_model_prices", "prices_from", "load_prices"]
