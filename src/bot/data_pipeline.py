"""data_pipeline -- 把 ETF 抓取、籌碼面、法說會、LLM 分析、每日報告一條龍串起來。

每執行一次 `run_full_pipeline()` 會：
1. 自動抓所有有 holdings_url 的主動式 ETF 持股，存為當日 CSV
2. 計算共識持股 / 共識新建倉 / 共識加碼
3. 對被多檔 ETF 持有的「焦點個股」抓近 N 日籌碼面 (TWSE)
4. 若有指定法說會文字 (PDF/逐字稿)，呼叫 Gemini 解析
5. 結合 (3) + (4) 做 logic_check
6. 用 daily_brief prompt 產出當日 markdown 簡報
7. 全部結果寫到 data/pipeline_runs/<timestamp>/，並 append 一筆 manifest
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import logging
import math
import os
import re
import time
import traceback
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from bot.active_etf import (
    ActiveEtf,
    HoldingsSnapshot,
    list_holdings_dates,
    load_active_etfs,
    load_holdings,
    sync_etf_meta_to_db,
)
from bot.chips_fetcher import ChipSummary, build_chip_summary, summary_to_chips_context, summary_to_dict
from bot.etf_consensus import (
    ConsensusHolding,
    FollowSignal,
    build_consensus,
    consensus_additions,
    consensus_new_builds,
    diff_snapshots,
)
from bot.etf_holdings_fetcher import FetchResult, fetch_all_active_etfs
from bot.llm_analyzer import (
    GeminiClient,
    LogicCheckResult,
    PresentationAnalysis,
    analyze_presentation,
    extract_json,
    gemini_call,
    logic_check,
)
from bot.cloud_file_cache import mirror_file_to_cloud, restore_file_from_cloud
from bot.events.pipeline_helpers import PipelineProgress, publish_pipeline_completed
from bot.utils import get_logger, mk_folder, now_tw
from bot.pipeline_brief import prepare_brief_metadata

# 台股（TWSE／TPEx）代號；ETF 持股中的海外標的（如 "NVDA US"）不符合。
_TW_CHIP_SYMBOL = re.compile(r"^\d{4,6}[A-Z]?$")


def _is_date_alignment_note(note: str) -> bool:
    """macro 備註中只說明各來源觀測日不同（資料本身有取得）的項目。"""
    return (
        (note.startswith("ADR ") and "來源日期未對齊" in note)
        or note.startswith("macro 來源日期混合")
    )


def _trading_days(root: Path, dates: List[str]) -> Optional[List[str]]:
    """dates 中資料庫有任何日 K 的日子（交易日）。沒有資料庫或查詢失敗回 None。"""
    if not dates:
        return []
    import sqlite3
    from bot.stock_db import default_db_path
    path = default_db_path(Path(root))
    if not path.exists():
        return None
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
        try:
            marks = ",".join("?" * len(dates))
            found = {r[0] for r in conn.execute(
                f"SELECT DISTINCT date FROM price_history WHERE date IN ({marks})", dates)}
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return [d for d in dates if d in found]


def blocking_warnings(run: "PipelineRun") -> List[str]:
    """代表收集沒有完成的 warnings（扣除只需註明限制的項目）。"""
    advisory = set(getattr(run, "advisory_warnings", None) or [])
    return [w for w in run.warnings if w not in advisory]


# ----------------------------------------------------------------------
# 資料模型
# ----------------------------------------------------------------------


@dataclass
class PresentationInput:
    """要送進 LLM 分析的法說會原文。"""

    ticker: str
    text: str
    source: str = "manual"  # manual / pdf_path / url
    label: str = ""


@dataclass
class PipelineConfig:
    project_root: Path
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    llm_settings: Optional[Any] = None
    focus_tickers: List[str] = field(default_factory=list)
    chip_lookback_days: int = 5
    fetch_etf_holdings: bool = True
    fetch_chips: bool = True
    fetch_macro: bool = True
    update_calendar: bool = True
    auto_focus_upcoming_days: int = 14
    auto_research_focus: bool = True
    auto_research_limit: Optional[int] = None
    run_llm_analysis: bool = True
    generate_brief: bool = True
    generate_us_brief: bool = True
    min_consensus_for_focus: int = 2
    presentation_inputs: List[PresentationInput] = field(default_factory=list)


@dataclass
class PipelineRun:
    """單次 pipeline 執行的完整紀錄。"""

    run_id: str
    started_at: str
    ended_at: str = ""
    duration_sec: float = 0.0
    config: Dict[str, Any] = field(default_factory=dict)

    calendar_summary: Dict[str, Any] = field(default_factory=dict)
    auto_research_summary: List[Dict[str, Any]] = field(default_factory=list)
    auto_research_batch: Dict[str, Any] = field(default_factory=dict)

    etf_fetch_summary: Dict[str, Any] = field(default_factory=dict)
    etf_meta_summary: Dict[str, Any] = field(default_factory=dict)
    consensus_top: List[Dict[str, Any]] = field(default_factory=list)
    new_build_signals: List[Dict[str, Any]] = field(default_factory=list)
    add_signals: List[Dict[str, Any]] = field(default_factory=list)
    focus_tickers: List[str] = field(default_factory=list)
    chip_summaries: List[Dict[str, Any]] = field(default_factory=list)
    chip_skipped_foreign: int = 0
    presentation_analyses: List[Dict[str, Any]] = field(default_factory=list)
    logic_checks: List[Dict[str, Any]] = field(default_factory=list)
    daily_brief_md: str = ""
    daily_brief_prompt_id: str = ""
    daily_brief_prompt_version: str = ""
    us_brief_md: str = ""
    us_brief_prompt_id: str = ""
    us_brief_prompt_version: str = ""
    brief_input_metadata: Dict[str, Any] = field(default_factory=dict)
    source_run_id: str = ""
    macro_summary: Dict[str, Any] = field(default_factory=dict)
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    # warnings 中屬於「資料已取得、只是需要註明限制」的項目（例如各來源觀測日
    # 不同、個股停牌少了幾天籌碼）。仍會列在 warnings，但不代表收集失敗。
    advisory_warnings: List[str] = field(default_factory=list)
    output_dir: str = ""


def _select_auto_research_batch(
    focus_tickers: List[str],
    completed_tickers: set[str],
    *,
    limit: Optional[int],
    root: Path,
    logger: logging.Logger,
) -> tuple[List[str], int, int, Optional[Path]]:
    """Select stale research targets, rotating across the full focus list."""
    candidates = [t for t in focus_tickers if t not in completed_tickers]
    if limit is None or limit <= 0:
        return candidates, 0, 0, None

    cursor_path = root / "data" / "auto_research_cursor.json"
    last_ticker = ""
    try:
        cursor_data = json.loads(cursor_path.read_text(encoding="utf-8"))
        last_ticker = str(cursor_data.get("last_ticker") or "")
    except (OSError, ValueError, TypeError):
        pass

    start = 0
    if last_ticker in focus_tickers:
        start = (focus_tickers.index(last_ticker) + 1) % max(1, len(focus_tickers))
    rotated = focus_tickers[start:] + focus_tickers[:start]

    from bot.auto_llm import DEFAULT_AGE_HOURS, load_cached_auto_analysis

    stale: List[str] = []
    fresh_count = 0
    for ticker in rotated:
        if ticker in completed_tickers:
            continue
        try:
            cached = load_cached_auto_analysis(
                ticker, root, max_age_hours=DEFAULT_AGE_HOURS,
            )
        except Exception:
            logger.debug("[%s] 研究快取檢查失敗，列入待研究", ticker, exc_info=True)
            cached = None
        if cached is None:
            stale.append(ticker)
        else:
            fresh_count += 1

    selected = stale[:limit]
    return selected, fresh_count, max(0, len(stale) - len(selected)), cursor_path


def _save_auto_research_cursor(path: Path, ticker: str, run_id: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    payload = {
        "last_ticker": ticker,
        "run_id": run_id,
        "updated_at": now_tw().isoformat(timespec="seconds"),
    }
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


# ----------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------


def run_full_pipeline(
    config: PipelineConfig,
    logger: Optional[logging.Logger] = None,
    publisher=None,
) -> PipelineRun:
    """一鍵跑完整個自動化研究流程。"""
    log = logger or get_logger("pipeline")
    started = now_tw()
    run_id = started.strftime("%Y%m%d_%H%M%S")
    output_dir = config.project_root / "data" / "pipeline_runs" / run_id
    mk_folder(str(output_dir))

    run = PipelineRun(
        run_id=run_id,
        started_at=started.isoformat(timespec="seconds"),
        config={
            "fetch_etf_holdings": config.fetch_etf_holdings,
            "fetch_chips": config.fetch_chips,
            "fetch_macro": config.fetch_macro,
            "update_calendar": config.update_calendar,
            "auto_research_focus": config.auto_research_focus,
            "auto_focus_upcoming_days": config.auto_focus_upcoming_days,
            "run_llm_analysis": config.run_llm_analysis,
            "generate_brief": config.generate_brief,
            "generate_us_brief": config.generate_us_brief,
            "chip_lookback_days": config.chip_lookback_days,
            "gemini_model": config.gemini_model,
            "focus_tickers": config.focus_tickers,
            "presentation_count": len(config.presentation_inputs),
        },
        output_dir=str(output_dir),
    )

    client = GeminiClient(
        api_key=config.gemini_api_key,
        model=config.gemini_model,
        logger=log,
        settings=config.llm_settings,
        root=config.project_root,
    )

    t0 = time.time()
    today = started.date()
    progress = PipelineProgress(publisher, "data_research", total_steps=6)

    # active_etfs.json／內建清單是設定層；先物化到 canonical etf_meta，讓
    # Dashboard、cloud sync 與研究管線共享同一份 metadata。這些列刻意標成
    # unknown/config-only，不會被 Evidence 層當成外部市場證據。
    try:
        run.etf_meta_summary = sync_etf_meta_to_db(config.project_root)
        log.info("ETF metadata 同步完成: %s", run.etf_meta_summary)
    except Exception as e:
        log.exception("ETF metadata 同步失敗")
        run.warnings.append(f"etf_meta_sync: {e}")

    # ---- 0. 法說會行事曆自動更新 (含上月 / 本月 / 下月 / +2 月) ----
    upcoming_calendar_tickers: List[str] = []
    if config.update_calendar:
        log.info("[0/6] 自動更新 MOPS 法說會行事曆 …")
        try:
            from bot.conference_calendar import (
                update_calendar as _update_cal,
                upcoming_conferences,
                upcoming_tickers as _upcoming_tickers,
            )
            from bot.global_event_calendar import (
                upcoming_global_events,
                upcoming_tickers_from_global_events,
                update_global_events,
            )

            summary = _update_cal(root=config.project_root, logger=log)
            global_summary = update_global_events(root=config.project_root, logger=log)
            upcoming = upcoming_conferences(
                days=config.auto_focus_upcoming_days,
                root=config.project_root,
            )
            upcoming_global = upcoming_global_events(
                days=config.auto_focus_upcoming_days,
                root=config.project_root,
            )
            upcoming_calendar_tickers = _upcoming_tickers(
                days=config.auto_focus_upcoming_days, root=config.project_root,
            )
            global_tickers = upcoming_tickers_from_global_events(
                days=config.auto_focus_upcoming_days, root=config.project_root,
            )
            for t in global_tickers:
                if t and t not in upcoming_calendar_tickers:
                    upcoming_calendar_tickers.append(t)
            run.calendar_summary = {
                "months_fetched": summary,
                "global_events_count": global_summary.get("count", 0),
                "upcoming_count": len(upcoming),
                "upcoming_global_count": len(upcoming_global),
                "upcoming_window_days": config.auto_focus_upcoming_days,
                "upcoming_tickers": upcoming_calendar_tickers,
                "upcoming_preview": [
                    {"date": e.date.isoformat(), "ticker": e.ticker,
                     "company": e.company, "note": e.note}
                    for e in upcoming[:30]
                ],
                "upcoming_global_preview": [
                    {"date": e.date.isoformat(), "title": e.title,
                     "tickers": list(e.tickers), "note": e.note}
                    for e in upcoming_global[:20]
                ],
            }
            log.info(
                "行事曆完成: %d 個月, 全球事件 %d 筆, 未來 %d 天法說 %d 場 / 全球 %d 場 (%d 檔)",
                len(summary), global_summary.get("count", 0),
                config.auto_focus_upcoming_days,
                len(upcoming), len(upcoming_global), len(upcoming_calendar_tickers),
            )
        except Exception as e:
            log.exception("行事曆更新失敗")
            run.errors.append(f"calendar: {e}")
    else:
        log.info("[0/6] (略) 行事曆自動更新已關閉")
    progress.complete(
        "calendar",
        success=not any(e.startswith("calendar:") for e in run.errors),
        message="" if config.update_calendar else "skipped",
    )

    # ---- 1. ETF 持股自動抓取 ----
    if config.fetch_etf_holdings:
        log.info("[1/6] 自動抓取 ETF 持股 …")
        try:
            results = fetch_all_active_etfs(
                client=client,
                snapshot_date=today,
                root=config.project_root,
                logger=log,
            )
            etf_warnings: List[str] = []
            etf_errors: List[str] = []
            for result in results:
                if not result.success:
                    reason = result.error or result.research_error or "unknown"
                    message = f"{result.etf.symbol}: {reason}"
                    # 沒有設定 LLM 時，依契約允許保留 raw、暫不建立 canonical；
                    # 這是可預期的 partial，不應偽裝成全成功，也不應阻斷其他來源。
                    if result.error in {
                        "no_data_yet", "llm_disabled", "source_incomplete_top_n",
                    }:
                        etf_warnings.append(f"ETF {message}")
                    else:
                        etf_errors.append(f"ETF {message}")
                elif result.research_status == "failed":
                    # canonical 已保存但 research/evidence 鏈斷裂，不能算完整成功。
                    etf_errors.append(
                        f"ETF {result.etf.symbol}: research {result.research_error or 'failed'}"
                    )
                elif result.research_status not in {"", "ok", "reused", "skipped"}:
                    etf_warnings.append(
                        f"ETF {result.etf.symbol}: research {result.research_status}"
                    )
            run.etf_fetch_summary = {
                "total": len(results),
                "success": sum(1 for r in results if r.success),
                "failed": sum(1 for r in results if not r.success),
                "research_success": sum(
                    1 for r in results if r.success and r.research_status in {"ok", "reused"}
                ),
                "research_failed": sum(1 for r in results if r.research_status == "failed"),
                "status": (
                    "failed" if etf_errors and not any(r.success for r in results)
                    else "partial" if etf_errors or etf_warnings
                    else "ok"
                ),
                "warnings": etf_warnings,
                "errors": etf_errors,
                "details": [
                    {
                        "symbol": r.etf.symbol,
                        "name": r.etf.name,
                        "success": r.success,
                        "holdings_count": r.holdings_count,
                        "error": r.error,
                        "research_status": r.research_status,
                        "research_document_id": r.research_document_id,
                        "research_evidence_id": r.research_evidence_id,
                        "research_error": r.research_error,
                        "saved_path": str(r.saved_path) if r.saved_path else "",
                    } for r in results
                ],
            }
            run.warnings.extend(etf_warnings)
            run.errors.extend(etf_errors)
        except Exception as e:
            log.exception("ETF 抓取階段例外")
            run.errors.append(f"etf_fetch: {e}")
    else:
        log.info("[1/6] (略) ETF 抓取已關閉")
    progress.complete(
        "etf_holdings",
        success=not any(
            e.startswith(("etf_fetch:", "ETF ")) for e in run.errors
        ),
        message=(
            run.etf_fetch_summary.get("status", "")
            if config.fetch_etf_holdings else "skipped"
        ),
    )

    # ---- 2. 共識計算 ----
    log.info("[2/6] 計算 ETF 共識與變動 …")
    etfs = load_active_etfs(config.project_root)
    etf_meta = {e.symbol: e for e in etfs}

    latest: Dict[str, HoldingsSnapshot] = {}
    prev: Dict[str, HoldingsSnapshot] = {}
    for e in etfs:
        dates = list_holdings_dates(e.symbol, config.project_root)
        if not dates:
            continue
        l = load_holdings(e.symbol, dates[0], config.project_root)
        if l:
            latest[e.symbol] = l
        if len(dates) >= 2:
            p = load_holdings(e.symbol, dates[1], config.project_root)
            if p:
                prev[e.symbol] = p

    consensus: List[ConsensusHolding] = build_consensus(
        latest, etf_meta, min_etf_count=1,
    )
    run.consensus_top = [
        {
            "ticker": c.ticker, "name": c.name,
            "etf_count": c.etf_count,
            "total_weight": round(c.total_weight, 2),
            "held_by": [w.etf_symbol for w in c.held_by],
        } for c in consensus[:50]
    ]

    changes = []
    for sym, after in latest.items():
        before = prev.get(sym)
        if before:
            changes.extend(diff_snapshots(before, after))
    news = consensus_new_builds(changes, min_etfs=config.min_consensus_for_focus)
    adds = consensus_additions(changes, min_etfs=max(2, config.min_consensus_for_focus + 1))
    run.new_build_signals = [_signal_dict(s) for s in news]
    run.add_signals = [_signal_dict(s) for s in adds]

    # ---- 3. 焦點個股 ----
    focus = set(config.focus_tickers)
    for c in consensus:
        if c.etf_count >= config.min_consensus_for_focus:
            focus.add(c.ticker)
    for s in news + adds:
        focus.add(s.ticker)
    for t in upcoming_calendar_tickers:
        if t:
            focus.add(t)
    focus_list = sorted(focus)
    run.focus_tickers = focus_list
    log.info(
        "[3/6] 焦點個股 %d 檔 (含未來 %d 天法說會/全球事件 %d 檔): %s",
        len(focus_list), config.auto_focus_upcoming_days,
        len(upcoming_calendar_tickers), focus_list[:10],
    )
    progress.complete(
        "consensus_focus",
        success=True,
        message=f"{len(focus_list)} tickers",
    )

    # ---- 4. 籌碼面 ----
    chip_map: Dict[str, ChipSummary] = {}
    chip_no_data: List[str] = []
    chip_absent: List[str] = []
    chip_partial: List[str] = []
    # 籌碼只有 TWSE／TPEx 的資料；海外持股（如 "NVDA US"）一定查不到，
    # 不該每天被當成缺資料而讓收集永遠不完整。
    chip_tickers = [t for t in focus_list if _TW_CHIP_SYMBOL.match(str(t))]
    run.chip_skipped_foreign = len(focus_list) - len(chip_tickers)
    if config.fetch_chips and chip_tickers:
        log.info(
            "[4/6] 自動抓籌碼面 (近 %d 日，%d 檔；略過非台股代號 %d 檔) …",
            config.chip_lookback_days, len(chip_tickers), run.chip_skipped_foreign,
        )
        for t in chip_tickers:
            try:
                summary = build_chip_summary(
                    t, end_date=today,
                    days=config.chip_lookback_days,
                    root=config.project_root,
                    logger=log,
                )
                chip_map[t] = summary
                run.chip_summaries.append(summary_to_dict(summary))
                observed_rows = len(summary.rows)
                # 預期天數以全市場實際有資料的日數為準：當天盤後才公布、
                # 或國定假日的平日，全市場都沒有資料，不算個股缺漏。
                expected_rows = (
                    summary.market_days if summary.market_days >= 0
                    else int(summary.days or config.chip_lookback_days)
                )
                if observed_rows == 0:
                    if expected_rows > 0:
                        (chip_absent if summary.absent_from_sources else chip_no_data).append(t)
                elif observed_rows < expected_rows:
                    chip_partial.append(t)
            except Exception as e:
                log.exception("[%s] 籌碼面抓取失敗", t)
                run.errors.append(f"chips_{t}: {e}")
    else:
        log.info("[4/6] (略) 籌碼面抓取已關閉")
    if chip_no_data:
        sample = ", ".join(chip_no_data[:12])
        suffix = "…" if len(chip_no_data) > 12 else ""
        run.warnings.append(
            f"chips: {len(chip_no_data)} 個焦點標的沒有可用交易日資料"
            f"（{sample}{suffix}）；不等於籌碼為 0"
        )
    if chip_absent:
        # 官方檔案都抓到了，只是沒有這幾檔：重跑也不會有，不能讓收集整天重跑（2026-12-25 的 4192、8084）
        sample = ", ".join(chip_absent[:12])
        suffix = "…" if len(chip_absent) > 12 else ""
        message = (f"chips: {len(chip_absent)} 個焦點標的不在官方籌碼檔案裡"
                   f"（{sample}{suffix}）；可能停止交易或沒有法人與信用交易，不等於籌碼為 0")
        run.warnings.append(message)
        run.advisory_warnings.append(message)
    # 全市場都沒有籌碼的日子若是「已經過去的交易日」，代表來源中斷（403、逾時），
    # 不是假日也不是盤後尚未公布；這時個股不會被列為缺資料，必須另外擋下。
    market_missing = sorted({
        d for summary in chip_map.values() for d in summary.market_missing_dates
        if d < today.isoformat()
    })
    outage_days = _trading_days(config.project_root, market_missing)
    if outage_days is None:
        outage_days = market_missing          # 沒有日 K 可對照時保守處理
    if outage_days:
        run.warnings.append(
            f"chips: 全市場籌碼在 {len(outage_days)} 個交易日沒有資料"
            f"（{', '.join(outage_days[:5])}）；來源可能中斷，下一輪重試"
        )
    if chip_partial:
        sample = ", ".join(chip_partial[:12])
        suffix = "…" if len(chip_partial) > 12 else ""
        message = (
            f"chips: {len(chip_partial)} 個焦點標的只有部分回顧日資料"
            f"（{sample}{suffix}）；分析需保留期間限制"
        )
        run.warnings.append(message)
        run.advisory_warnings.append(message)
    progress.complete(
        "chips",
        success=not any(e.startswith("chips_") for e in run.errors),
        message="" if (config.fetch_chips and chip_tickers) else "skipped",
    )

    # ---- 5. 法說會 LLM 分析 + 言行反查 ----
    analyses: List[PresentationAnalysis] = []
    logic_results: List[LogicCheckResult] = []
    if config.run_llm_analysis and config.presentation_inputs:
        log.info("[5/6] 用 Gemini 解析 %d 場法說會 …", len(config.presentation_inputs))
        for pi in config.presentation_inputs:
            try:
                a = analyze_presentation(
                    pi.text, ticker=pi.ticker, client=client, logger=log,
                )
                analyses.append(a)
                run.presentation_analyses.append(_analysis_dict(a, pi))
                chip_ctx = None
                if pi.ticker in chip_map:
                    chip_ctx = summary_to_chips_context(chip_map[pi.ticker])
                if chip_ctx is not None:
                    r = logic_check(a, chip_ctx, client=client, logger=log)
                    logic_results.append(r)
                    run.logic_checks.append(asdict(r))
            except Exception as e:
                log.exception("[%s] LLM 解析失敗", pi.ticker)
                run.errors.append(f"llm_{pi.ticker}: {e}")
    else:
        log.info("[5/6] (略) 法說會 LLM 分析未啟用或無輸入")

    # ---- 5a. 自動研究 (網路搜尋 + 行事曆 + LLM)：補強無逐字稿的個股 ----
    if (
        config.run_llm_analysis
        and config.auto_research_focus
        and client.enabled
        and focus_list
    ):
        log.info(
            "[5a/6] 對 %d 檔焦點個股自動研究 (網路搜尋 + 行事曆 + LLM) …",
            len(focus_list),
        )
        try:
            from bot.auto_llm import auto_analyze_ticker

            already_done = {pi.ticker for pi in config.presentation_inputs}
            selected, fresh_count, deferred_count, cursor_path = (
                _select_auto_research_batch(
                    focus_list,
                    already_done,
                    limit=config.auto_research_limit,
                    root=config.project_root,
                    logger=log,
                )
            )
            run.auto_research_batch = {
                "limit": config.auto_research_limit,
                "focus_count": len(focus_list),
                "fresh_cache_count": fresh_count,
                "selected_tickers": selected,
                "deferred_count": deferred_count,
                "no_result_tickers": [],
            }
            if deferred_count:
                run.warnings.append(
                    "auto_research: "
                    f"{deferred_count} 個缺少或過期快取的焦點標的延後至後續排程輪次"
                )
            log.info(
                "[5a/6] 本輪研究 %d 檔；有效快取略過 %d 檔；延後 %d 檔%s",
                len(selected), fresh_count, deferred_count,
                f" (limit={config.auto_research_limit})"
                if config.auto_research_limit and config.auto_research_limit > 0
                else "",
            )
            for t in selected:
                try:
                    chip_ctx = (
                        summary_to_chips_context(chip_map[t])
                        if t in chip_map else None
                    )
                    res = auto_analyze_ticker(
                        t,
                        root=config.project_root,
                        name_hint="",
                        client=client,
                        chips=chip_ctx,
                        force_refresh=False,
                        logger=log,
                    )
                    if res:
                        run.auto_research_summary.append({
                            "ticker": t,
                            "sentiment": res.get("sentiment"),
                            "sentiment_score": res.get("sentiment_score"),
                            "confidence": res.get("confidence"),
                            "catalyst_outlook": res.get("catalyst_outlook", "")[:160],
                            "logic_verdict": (res.get("logic_check") or {}).get("verdict"),
                            "source": res.get("source"),
                        })
                    else:
                        run.auto_research_batch["no_result_tickers"].append(t)
                        warning = (
                            f"auto_research_{t}: 本輪未產出可保存的分析結果；"
                            "將在輪替游標下次經過時重試"
                        )
                        run.warnings.append(warning)
                        log.warning("%s", warning)
                except Exception as e:
                    log.exception("[%s] 自動研究例外 (繼續)", t)
                    run.errors.append(f"auto_research_{t}: {e}")
                finally:
                    if cursor_path is not None:
                        try:
                            _save_auto_research_cursor(cursor_path, t, run_id)
                        except Exception as e:
                            log.exception("自動研究輪替游標寫入失敗")
                            run.errors.append(f"auto_research_cursor: {e}")
        except Exception as e:
            log.exception("自動研究批次失敗")
            run.errors.append(f"auto_research: {e}")
    else:
        log.info("[5a/6] (略) 自動研究未啟用或 LLM 未啟用")

    # ---- 5b. 美股 / 跨市場資料 ----
    macro_snap_dict: Dict[str, Any] = {}
    if config.fetch_macro:
        log.info("[5b/6] 抓 macro (yfinance: US 指數 + 重點美股 + ADR 溢價) …")
        try:
            from bot.market_macro import (
                fetch_macro_snapshot,
                load_supply_chain,
                macro_to_dict,
            )

            macro_snap = fetch_macro_snapshot(
                root=config.project_root, force_refresh=True, logger=log,
            )
            macro_snap_dict = macro_to_dict(macro_snap)
            macro_notes = [
                str(note).strip()
                for note in (macro_snap.notes or [])
                if str(note).strip()
            ]
            macro_warnings: List[str] = []
            macro_advisory: List[str] = []
            for note in macro_notes:
                message = f"macro: {note}"
                if message not in macro_warnings:
                    macro_warnings.append(message)
                    if _is_date_alignment_note(note):
                        macro_advisory.append(message)

            source_date_status = str(
                macro_snap.source_date_status or "unknown"
            ).strip().lower()
            if source_date_status not in {"", "aligned"}:
                message = f"macro: source_date_status={source_date_status}"
                if message not in macro_warnings:
                    macro_warnings.append(message)
                    # 台股白天時美股與 ADR 只到前一個交易日、匯率已是當天，
                    # 日期混合是常態；未知（unknown）才代表缺日期。
                    if source_date_status == "mixed":
                        macro_advisory.append(message)

            futures = macro_snap.futures_basis
            futures_summary: Optional[Dict[str, Any]] = None
            if futures is not None:
                futures_summary = {
                    "asof_date": str(futures.asof_date or ""),
                    "quality_status": str(futures.quality_status or "unknown"),
                    "cached": bool(futures.cached),
                    "source_document_id": str(futures.source_document_id or ""),
                    "note": str(futures.note or ""),
                }
                if str(futures.quality_status or "ok").strip().lower() != "ok":
                    message = (
                        "macro: futures_basis quality_status="
                        f"{futures.quality_status or 'unknown'}"
                    )
                    if message not in macro_warnings:
                        macro_warnings.append(message)
                if futures.cached:
                    message = "macro: futures_basis 使用 exact raw cache，非即時資料"
                    if message not in macro_warnings:
                        macro_warnings.append(message)

            run.macro_summary = {
                "asof_date": macro_snap.asof_date,
                "source_document_id": macro_snap.source_document_id,
                "usdtwd": macro_snap.usdtwd,
                "indices_count": len(macro_snap.indices),
                "stocks_count": len(macro_snap.stocks),
                "adr_premiums_count": len(macro_snap.adr_premiums),
                "top_movers": _top_movers(macro_snap_dict),
                "source_date_status": source_date_status,
                "source_dates": dict(macro_snap.source_dates or {}),
                "notes": macro_notes,
                "futures_basis": futures_summary,
                "status": "partial" if macro_warnings else "ok",
            }
            run.warnings.extend(macro_warnings)
            run.advisory_warnings.extend(macro_advisory)
        except Exception as e:
            log.exception("macro 抓取失敗")
            run.errors.append(f"macro: {e}")
    else:
        log.info("[5b/6] (略) macro 抓取已關閉")

    # ---- 5c. 美股盤後 → 台股早盤簡報 (LLM) ----
    if config.generate_us_brief and client.enabled and macro_snap_dict:
        log.info("[5c/6] 產出美股 → 台股早盤簡報 …")
        try:
            from bot.market_macro import load_supply_chain

            sc = load_supply_chain(config.project_root)
            brief_variables = dict(
                asof_date=today.isoformat(),
                indices_json=json.dumps(
                    macro_snap_dict.get("indices", {}),
                    ensure_ascii=False, indent=2,
                ),
                stocks_json=json.dumps(
                    macro_snap_dict.get("stocks", {}),
                    ensure_ascii=False, indent=2,
                ),
                adr_premiums_json=json.dumps(
                    macro_snap_dict.get("adr_premiums", []),
                    ensure_ascii=False, indent=2,
                ),
                supply_chain_json=json.dumps(
                    sc.get("us_stocks", {}),
                    ensure_ascii=False, indent=2,
                ),
            )
            brief_metadata = prepare_brief_metadata(
                root=config.project_root, task="us_market_brief", run_id=run_id,
                variables=brief_variables, macro_snapshot=macro_snap_dict,
            )
            raw, info = gemini_call(
                "us_market_brief", client=client, root=config.project_root,
                metadata=brief_metadata, **brief_variables,
            )
            run.brief_input_metadata["us_market_brief"] = info.get("input_provenance", brief_metadata)
            from bot.pipeline_brief import require_brief_text
            run.us_brief_md = require_brief_text(raw, info)
            run.us_brief_prompt_id = info.get("prompt_id", "")
            run.us_brief_prompt_version = info.get("prompt_version", "")
        except Exception as e:
            log.exception("us_market_brief 失敗")
            run.errors.append(f"us_brief: {e}")

    progress.complete(
        "research",
        success=not any(
            e.startswith(("llm_", "auto_research", "macro:", "us_brief:"))
            for e in run.errors
        ),
    )

    # ---- 6. 每日簡報 ----
    if config.generate_brief and client.enabled:
        log.info("[6/6] 產出每日簡報 …")
        try:
            brief_variables = dict(
                date=today.isoformat(),
                consensus_signals_json=json.dumps({
                    "consensus_top": run.consensus_top[:20],
                    "new_build_signals": run.new_build_signals[:20],
                    "add_signals": run.add_signals[:20],
                }, ensure_ascii=False, indent=2),
                presentation_analyses_json=json.dumps(
                    run.presentation_analyses, ensure_ascii=False, indent=2,
                ),
                chips_summary_json=json.dumps(
                    [{k: v for k, v in d.items() if k != "rows"} for d in run.chip_summaries],
                    ensure_ascii=False, indent=2,
                ),
                macro_summary=_pipeline_macro_text(macro_snap_dict),
            )
            brief_metadata = prepare_brief_metadata(
                root=config.project_root, task="daily_brief", run_id=run_id,
                variables=brief_variables, macro_snapshot=macro_snap_dict,
                latest=latest, previous=prev, chip_summaries=run.chip_summaries,
                etf_meta=etf_meta, min_consensus=config.min_consensus_for_focus,
            )
            if brief_metadata["excluded_inputs"]:
                run.warnings.append(f"daily_brief: excluded {len(brief_metadata['excluded_inputs'])} unverifiable inputs; see input receipt")
            raw, info = gemini_call(
                "daily_brief", client=client, root=config.project_root,
                metadata=brief_metadata, **brief_variables,
            )
            run.brief_input_metadata["daily_brief"] = info.get("input_provenance", brief_metadata)
            from bot.pipeline_brief import require_brief_text
            run.daily_brief_md = require_brief_text(raw, info)
            run.daily_brief_prompt_id = info.get("prompt_id", "")
            run.daily_brief_prompt_version = info.get("prompt_version", "")
        except Exception as e:
            log.exception("daily_brief 失敗")
            run.errors.append(f"daily_brief: {e}")
    else:
        log.info("[6/6] (略) 每日簡報未啟用或 LLM 未啟用")
    progress.complete(
        "daily_brief",
        success=not any(e.startswith("daily_brief:") for e in run.errors),
        message="" if (config.generate_brief and client.enabled) else "skipped",
    )

    # ---- 收尾 ----
    ended = now_tw()
    run.ended_at = ended.isoformat(timespec="seconds")
    run.duration_sec = round(time.time() - t0, 2)
    _persist_run(run, output_dir, log)
    _append_manifest(run, config.project_root, log)
    log.info(
        "Pipeline 完成 (%s, %.1fs, 焦點 %d, 錯誤 %d, 警告 %d)",
        run_id, run.duration_sec, len(run.focus_tickers), len(run.errors), len(run.warnings),
    )
    publish_pipeline_completed(
        publisher,
        pipeline="data_research",
        run_id=run_id,
        output_dir=str(output_dir),
        success=len(run.errors) == 0,
        error_count=len(run.errors),
        duration_sec=run.duration_sec,
        extra={
            "focus_tickers": len(run.focus_tickers),
            "warnings_count": len(run.warnings),
            "status": "failed" if run.errors else "partial" if run.warnings else "ok",
        },
    )
    return run


# ----------------------------------------------------------------------
# 持久化
# ----------------------------------------------------------------------


def _replace_non_finite(value: Any, path: str, found: List[str]) -> Any:
    """把 NaN／Infinity 換成 None 並記下位置；JSON 不接受這兩種值。"""
    if isinstance(value, float) and not math.isfinite(value):
        found.append(path)
        return None
    if isinstance(value, dict):
        return {k: _replace_non_finite(v, f"{path}.{k}", found) for k, v in value.items()}
    if isinstance(value, list):
        return [_replace_non_finite(v, f"{path}[{i}]", found) for i, v in enumerate(value)]
    return value


def _persist_run(run: PipelineRun, out_dir: Path, log: logging.Logger) -> None:
    try:
        run_path = out_dir / "run.json"
        from bot.runtime_state import atomic_json, atomic_text
        found: List[str] = []
        payload = _replace_non_finite(asdict(run), "run", found)
        if found:
            # 一個欄位的 NaN 不該讓整份執行紀錄存不下來（2026-11-10～17 發生過 5 次）。
            message = f"run.json: {len(found)} 個非有限數值已存成 null（{', '.join(found[:5])}）"
            log.warning(message)
            payload["warnings"] = list(payload.get("warnings") or []) + [message]
        atomic_json(run_path, payload)
        mirror_file_to_cloud(run_path)
        if run.daily_brief_md:
            p = out_dir / "daily_brief.md"
            atomic_text(p, run.daily_brief_md)
            mirror_file_to_cloud(p)
        if run.us_brief_md:
            p = out_dir / "us_market_brief.md"
            atomic_text(p, run.us_brief_md)
            mirror_file_to_cloud(p)
    except Exception:
        log.exception("Pipeline run 寫檔失敗")
        raise


def resume_prepared_briefs(root, source_run_id, settings):
    """A new execution record consumes pinned inputs; no source collection repeats."""
    from dataclasses import replace
    from bot.runtime_state import read_json
    from bot.pipeline_brief import require_brief_text
    root = Path(root)
    source = load_pipeline_run(root, source_run_id)
    if source is None:
        raise ValueError('source pipeline run is unavailable')
    run_id = now_tw().strftime('%Y%m%d_%H%M%S_%f') + '_brief'
    out = root / 'data/pipeline_runs' / run_id
    out.mkdir(parents=True, exist_ok=True)
    run = replace(source, run_id=run_id, started_at=now_tw().isoformat(), ended_at='',
                  output_dir=str(out), source_run_id=source_run_id,
                  errors=[e for e in source.errors if not e.startswith(('daily_brief:', 'us_brief:'))],
                  warnings=list(source.warnings), daily_brief_md='', us_brief_md='', brief_input_metadata={})
    client = GeminiClient(settings=settings, root=root)
    started = time.time()
    for task, attr, prefix in (('daily_brief', 'daily_brief_md', 'daily_brief'),
                               ('us_market_brief', 'us_brief_md', 'us_brief')):
        try:
            pending = read_json(root / 'data/brief_pending' / now_tw().date().isoformat() / (task + '.json'))
            from bot.daily_collection import collection_period
            if pending.get('metadata', {}).get('collection_period') != collection_period(now_tw()):
                raise ValueError('no prepared inputs for current collection period')
            metadata = {**pending['metadata'], 'run_id': run_id, 'source_run_id': source_run_id}
            raw, info = gemini_call(task, client=client, root=root, metadata=metadata, **pending['variables'])
            run.brief_input_metadata[task] = info.get('input_provenance', metadata)
            setattr(run, attr, require_brief_text(raw, info))
        except Exception as exc:
            run.errors.append(f'{prefix}: {exc}')
    run.ended_at = now_tw().isoformat()
    run.duration_sec = time.time() - started
    logger = get_logger('pipeline')
    _persist_run(run, out, logger)
    _append_manifest(run, root, logger)
    return run


def _append_manifest(run: PipelineRun, root: Path, log: logging.Logger) -> None:
    manifest = root / "data" / "pipeline_runs" / "manifest.jsonl"
    mk_folder(str(manifest.parent))
    try:
        restore_file_from_cloud(manifest, root=root)
        with manifest.open("a", encoding="utf-8") as f:
            json.dump({
                "run_id": run.run_id,
                "started_at": run.started_at,
                "ended_at": run.ended_at,
                "duration_sec": run.duration_sec,
                "focus_tickers_count": len(run.focus_tickers),
                "errors": len(run.errors),
                "warnings": len(run.warnings),
                "status": "failed" if run.errors else "partial" if run.warnings else "ok",
                "etf_success": run.etf_fetch_summary.get("success", 0),
                "etf_failed": run.etf_fetch_summary.get("failed", 0),
                "output_dir": run.output_dir,
            }, f, ensure_ascii=False)
            f.write("\n")
        mirror_file_to_cloud(manifest, root=root)
    except Exception:
        log.exception("manifest 寫入失敗")


def list_pipeline_runs(root: Path) -> List[Dict[str, Any]]:
    manifest = root / "data" / "pipeline_runs" / "manifest.jsonl"
    restore_file_from_cloud(manifest, root=root)
    if not manifest.exists():
        return []
    out: List[Dict[str, Any]] = []
    with manifest.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                continue
    out.sort(key=lambda x: x.get("started_at", ""), reverse=True)
    return out


def load_pipeline_run(root: Path, run_id: str) -> Optional[PipelineRun]:
    p = root / "data" / "pipeline_runs" / run_id / "run.json"
    restore_file_from_cloud(p, root=root)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        run = PipelineRun(**{k: data[k] for k in PipelineRun.__dataclass_fields__ if k in data})
        from bot.pipeline_brief import validate_saved_brief
        for task, attr in (("daily_brief", "daily_brief_md"), ("us_market_brief", "us_brief_md")):
            if getattr(run, attr) and not validate_saved_brief(root, task, run.brief_input_metadata.get(task, {})):
                setattr(run, attr, "")
                run.warnings.append(f"{task}: unverified historical brief excluded; original file retained")
        return run
    except Exception:
        return None


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------


def _pipeline_macro_text(macro_dict: Dict[str, Any]) -> str:
    """組合給 daily_brief 用的「總經 + 期貨領先指標」摘要文字。"""
    if not macro_dict:
        return "(無 macro 資料)"
    try:
        from bot.pipeline_shared import macro_summary_text
        return macro_summary_text(macro_dict)
    except Exception:
        return "(macro 摘要產生失敗)"


def _top_movers(macro_dict: Dict[str, Any]) -> List[Dict[str, Any]]:
    """從 macro_snapshot 取美股漲跌前 5 名，給 manifest 用。"""
    stocks = macro_dict.get("stocks") or {}
    items = [
        {"symbol": sym, "name": info.get("name", sym), "pct_change": float(info.get("pct_change", 0) or 0)}
        for sym, info in stocks.items()
    ]
    items.sort(key=lambda x: abs(x["pct_change"]), reverse=True)
    return items[:8]


def _signal_dict(s: FollowSignal) -> Dict[str, Any]:
    return {
        "ticker": s.ticker,
        "name": s.name,
        "signal_type": s.signal_type,
        "etf_count": s.etf_count,
        "total_weight_delta": round(s.total_weight_delta, 2),
        "note": s.note,
        "related_etfs": s.related_etfs,
    }


def _analysis_dict(a: PresentationAnalysis, src: PresentationInput) -> Dict[str, Any]:
    return {
        "ticker": a.ticker,
        "source": src.source,
        "label": src.label,
        "sentiment": a.sentiment,
        "sentiment_score": a.sentiment_score,
        "confidence": a.confidence,
        "summary": a.summary,
        "growth_drivers": a.growth_drivers,
        "risks": a.risks,
        "capex_signal": a.capex_signal,
        "margin_outlook": a.margin_outlook,
        "key_metrics": a.key_metrics,
        "prompt_id": a.prompt_id,
        "prompt_version": a.prompt_version,
    }


__all__ = [
    "PipelineConfig",
    "PipelineRun",
    "PresentationInput",
    "list_pipeline_runs",
    "load_pipeline_run",
    "run_full_pipeline",
]
