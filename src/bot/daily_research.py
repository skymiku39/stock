"""Calendar-day, all-tracked research with durable recovery and exact evidence."""
from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path

from bot.config import Settings
from bot.daily_collection import collect_daily_inputs, write_daily_summary
from bot.utils import now_tw
from bot.verified_research_batch import write_json
from bot.research_symbols import permanent_exclusion, supported_ticker, unsupported_reason


def tracked_tickers(root, settings):
    from bot.watchlist import load
    from bot.active_etf import load_active_etfs, list_holdings_dates, load_holdings
    tickers = set(settings.symbols)
    tickers.update(item.ticker for item in load(root).items)
    for etf in load_active_etfs(root):
        dates = list_holdings_dates(etf.symbol, root)
        if dates:
            snapshot = load_holdings(etf.symbol, dates[0], root)
            if snapshot:
                tickers.update(h.ticker for h in snapshot.holdings)
    return sorted(t.strip() for t in tickers if t and t.strip())


def refresh_official(root):
    from bot import fundamentals_fetcher as fetcher
    from bot.fundamentals_research_batch import materialize_all_fundamentals
    errors = []
    for name in ("fetch_monthly_revenue_all", "fetch_valuation_all",
                 "fetch_quarterly_financials_all", "fetch_dividend_all"):
        try:
            rows = getattr(fetcher, name)(root=root, use_cache=False)
            if not rows:
                errors.append(name + ": no rows")
        except Exception as exc:
            errors.append(name + ": " + str(exc))
    try:
        result = materialize_all_fundamentals(root, include_history=True)
        write_json(root / "data/daily_research" / now_tw().date().isoformat()
                   / "fundamentals-materialization.json", result)
        for domain in ("monthly_revenue", "valuation", "quarterly", "dividend_history"):
            stats = result[domain]
            if stats["failed"] or not stats["attempted"]:
                errors.append(f"{domain}: materialization failed={stats['failed']}, "
                              f"attempted={stats['attempted']}; " + "; ".join(stats["errors"]))
    except Exception as exc:
        errors.append("fundamentals materialization: " + str(exc))
    return errors


def _tally(state, tickers):
    """由 state["results"] 重算各項計數；開始分析、每批結束、整輪結束都用同一套算法。"""
    results = state["results"]
    state["completed"] = sum(v.get("status") == "completed" for v in results.values())
    # 其中資料沒有實質改變、沿用前一份報告而沒有送模型的檔數
    state["carried_forward"] = sum(v.get("status") == "completed" and bool(v.get("carried_forward"))
                                   for v in results.values())
    state["excluded"] = [t for t, v in results.items() if v.get("status") == "excluded"]
    # 排除分兩種：重跑也不會變的（沒有來源、同公司重複代號）不算待完成；
    # 其餘的排除（連線逾時、當天沒收集到、解析失敗）下一輪會再試，仍算待完成。
    breakdown = {}
    for t in state["excluded"]:
        label = permanent_exclusion(results[t].get("reason"))
        if label:
            breakdown.setdefault(label, []).append(t)
    state["excluded_breakdown"] = {label: len(items) for label, items in breakdown.items()}
    state["excluded_permanent"] = sorted(t for items in breakdown.values() for t in items)
    permanent = set(state["excluded_permanent"])
    state["pending"] = [t for t in tickers if t not in permanent
                        and results.get(t, {}).get("status") != "completed"]
    # 當天拒收已達上限、停到隔天的標的（仍算在 pending 裡，因為沒有產出；但不會再送模型）。
    state["rejected_capped"] = [t for t in tickers if results.get(t, {}).get("capped")
                                and results[t].get("status") != "failed"]
    # 當天失敗（拒答、截斷、執行例外）已達上限、停到隔天的標的。
    state["failed_capped"] = [t for t in tickers if results.get(t, {}).get("capped")
                              and results[t].get("status") == "failed"]
    state["research_completed"] = sum(bool(r.get("research_ready")) for r in results.values())
    state["research_pending"] = [t for t in tickers if not results.get(t, {}).get("research_ready")]
    state["unique_input_sets"] = len({r["input_fingerprint"] for r in results.values() if r.get("input_fingerprint")})


def _llm_usage(root, date):
    """當天的模型呼叫次數與 token 加總；讀不到時回報原因，不讓研究流程中斷。

    有設定價格（LLM_PRICE_*_PER_MTOK）時多一個 ``estimated_cost_usd``（估計值）。
    """
    from bot.llm_log import add_cost, load_prices, usage_for_date
    try:
        return add_cost(usage_for_date(root, date), load_prices(root))
    except Exception as exc:
        return {"date": date, "error": f"{type(exc).__name__}: {exc}"}


PAUSE_REL = "data/research_paused.json"


def research_pause(root, now=None):
    """暫停送模型的說明文字；沒有暫停時回傳空字串。

    建立 ``data/research_paused.json``（``{"reason": "...", "until": "2026-12-28T00:00:00+08:00"}``，
    兩欄都可省略）就會暫停，下一輪生效，不用重啟排程器；刪掉檔案或過了 until 就恢復。
    檔案在但讀不出來時照樣暫停：放這個檔案的人就是不想花錢，不能因為格式錯而照跑。
    """
    path = Path(root) / PAUSE_REL
    if not path.exists():
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        until = str(data.get("until") or "")
        reason = str(data.get("reason") or "manual")
    except (OSError, ValueError, AttributeError):
        return "manual (pause file unreadable)"
    if until:
        try:
            end = dt.datetime.fromisoformat(until)
        except ValueError:
            return f"{reason} (invalid until: {until})"
        now = now or now_tw()
        if now >= (end if end.tzinfo else end.replace(tzinfo=now.tzinfo)):
            return ""
        return f"{reason} (until {until})"
    return reason


def run_daily(root, collect_only=False):
    paused = "" if collect_only else research_pause(root)
    if paused:
        print(f"Daily research paused: {paused}; collecting only, no model calls", flush=True)
        collect_only = True
    from bot.data_pipeline import PipelineConfig, blocking_warnings, run_full_pipeline
    from bot.verified_research_batch import main as verified
    settings = Settings(_env_file=str(root / ".env"))
    date = now_tw().date().isoformat()
    out = root / "data/daily_research" / date
    path = out / "status.json"
    state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if collect_only and state.get("date") == date and (
            state.get("complete") or (state.get("collection_complete") and state.get("official_complete"))):
        return 0
    state.pop("error", None)
    state.update(complete=False, phase="discovering", attempted_at=now_tw().isoformat())
    write_json(path, state)
    # Preserve the day's membership and add newly followed symbols on each retry.
    tickers = sorted(set(state.get("tickers", [])) | set(tracked_tickers(root, settings)))
    state.update(date=date, tickers=tickers, requested=len(tickers), complete=False, phase="collecting",
                 attempted_at=now_tw().isoformat(), attempts=state.get("attempts", 0) + 1)
    write_json(path, state)
    # News and watched prices must not depend on the optional auto-LLM path.
    try:
        state["daily_inputs"] = collect_daily_inputs(root, settings)
    except Exception as exc:
        state["daily_inputs"] = {"complete": False, "errors": [str(exc)]}
    write_json(path, state)
    write_daily_summary(root, state)
    if not state.get("collection_complete"):
        try:
            run = run_full_pipeline(PipelineConfig(
                project_root=root, llm_settings=settings, focus_tickers=tickers,
                auto_research_focus=False, run_llm_analysis=False,
                generate_brief=False, generate_us_brief=False))
            state["collection_run"] = run.run_id
            state["collection_errors"] = list(run.errors)
            state["collection_warnings"] = list(run.warnings)
            state["collection_advisory_warnings"] = list(getattr(run, "advisory_warnings", None) or [])
            tickers = sorted(set(tickers) | set(run.focus_tickers) | set(tracked_tickers(root, settings)))
            # 只需註明限制的 warnings（來源觀測日不同、個股少幾天籌碼）不算未完成；
            # 否則每輪都會重跑整條收集管線（約 20 分鐘）。
            state["collection_complete"] = not run.errors and not blocking_warnings(run)
        except Exception as exc:
            state["collection_errors"] = [str(exc)]
            state["collection_complete"] = False
    # Retry bulk official sources only until a complete fetch is recorded today.
    if not state.get("official_complete"):
        state["official_errors"] = refresh_official(root)
        state["official_complete"] = not state["official_errors"]
    if collect_only:
        # 模型被擋時排程不會啟動研究；資料收集不該跟著停。
        done = state.get("collection_complete", False) and state.get("official_complete", False)
        state.update(tickers=tickers, requested=len(tickers), phase="collected" if done else "collecting",
                     collected_at=now_tw().isoformat())
        write_json(path, state)
        write_daily_summary(root, state)
        print(f"Daily {date} collect-only: tickers={len(tickers)} collection={state.get('collection_complete')} "
              f"official={state.get('official_complete')}", flush=True)
        return 0 if done else 3
    state.update(tickers=tickers, requested=len(tickers), phase="analysing")
    write_json(path, state)
    # Never infer identities for unrecognized source symbols.
    valid = [t for t in tickers if supported_ticker(t)]
    unsupported = {t: {"status": "excluded", "reason": unsupported_reason(t)}
                   for t in tickers if t not in valid}
    if not settings.llm_enabled:
        state.update(phase="failed", error="LLM disabled; no analysis executed")
        write_json(path, state)
        write_daily_summary(root, state)
        return 2
    # Resume only the unfinished symbols; validated daily successes are not
    # invalidated by an unrelated source refresh's retrieval timestamp.
    from bot.verified_research_audit import verify_saved
    from bot.research_analysis import analyze
    accepted = {}
    for ticker in valid:
        try:
            report = json.loads((out / "verified/reports" / (ticker + ".json")).read_text(encoding="utf-8"))
            # 沿用的報告（資料沒變、沒有重送模型）保留原本的 generated_at，今天檢查過的時間在 carried_forward。
            carried = report.get("carried_forward") or {}
            if not (report.get("generated_at", "").startswith(date)
                    or str(carried.get("checked_at", "")).startswith(date)):
                continue
            verify_saved(root, {k: v for k, v in report.items() if k != "carried_forward"}, report["input"])
            analysis = analyze(report["input"])
            accepted[ticker] = {"status": "completed", "reused": True,
                                **({"carried_forward": True, "carried_from": carried.get("from_generated_at")}
                                   if carried else {}),
                                "research_ready": analysis["research_ready"],
                                "missing_objectives": analysis["missing"],
                                "input_fingerprint": analysis["input_fingerprint"]}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    valid = [t for t in valid if t not in accepted]
    result = 0
    if valid:
        # 一輪可能跑兩小時：先把上一輪留下的「被擋」結果換成這一輪的實際狀態，
        # 之後每批結束更新一次，status.json／summary.txt 才不會整輪都顯示舊數字。
        from bot import verified_research_batch as batch_module
        waiting = {t: {"status": "pending"} for t in valid}

        def progress(batch_state=None):
            done = (batch_state or {}).get("results", {})
            state["results"] = {**accepted, **waiting, **done, **unsupported}
            state["model_blocked"] = any(v.get("status") == "blocked" for v in state["results"].values())
            _tally(state, tickers)
            state["llm_usage"] = _llm_usage(root, date)
            state["progress_at"] = now_tw().isoformat()
            write_json(path, state)
            write_daily_summary(root, state)

        state["next_retry_epoch"] = 0
        progress()
        previous_hook, batch_module.on_batch = batch_module.on_batch, progress
        try:
            result = verified(["--root", str(root), "--tickers", *valid,
                               "--output-dir", str(out / "verified"),
                               "--require-collected-today", "--execute", "--message-batch",
                               "--reuse-unchanged"])
        finally:
            batch_module.on_batch = previous_hook
    summary_path = out / "verified/verification-summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8")) if valid and summary_path.exists() else {}
    state["results"] = {**accepted, **summary.get("results", {}), **unsupported}
    blocked = [v for v in state["results"].values() if v.get("status") == "blocked"]
    state["model_blocked"] = bool(blocked)
    # The scheduler consumes this deadline; report generation must carry it
    # through rather than retry every symbol while the provider is cooling down.
    state["next_retry_epoch"] = max((v.get("next_retry_at", 0) for v in blocked
                                     if isinstance(v.get("next_retry_at"), (int, float))), default=0)
    # Message Batches（CLAUDE_API_BATCH）還沒結束：排程器在批次指定的時間回來查，這段期間不送研究摘要通知。
    batch_waiting = [v for v in state["results"].values() if v.get("status") == "waiting_batch"]
    if batch_waiting:
        state["next_retry_epoch"] = min((v["next_retry_at"] for v in batch_waiting
                                         if isinstance(v.get("next_retry_at"), (int, float))),
                                        default=state["next_retry_epoch"])
    if blocked:
        reasons = list(dict.fromkeys(str(v.get("reason") or "model unavailable") for v in blocked))
        state["error"] = f"Model blocked {len(blocked)} symbols: " + "; ".join(reasons)
        if state["next_retry_epoch"]:
            import datetime as dt
            retry = dt.datetime.fromtimestamp(state["next_retry_epoch"], now_tw().tzinfo)
            state["error"] += f"; retry after {retry.isoformat()}"
    _tally(state, tickers)
    state["llm_usage"] = _llm_usage(root, date)
    # 完成＝能做的都做完、資料收集齊全。「研究條件齊備」不列入：那是資料目標湊不湊得齊，
    # 重跑不會改變，列進來會讓每天都停在部分完成（2026-12-14 有 154 檔做完但不齊備）。
    state["complete"] = (now_tw().date().isoformat() == date and state["completed"] > 0
                         and not state["pending"]
                         and state.get("collection_complete", False) and state.get("official_complete", False)
                         and state["daily_inputs"].get("complete", False))
    state["outcome"] = ("complete" if state["complete"] else "waiting_batch" if batch_waiting
                        else "blocked" if blocked else "partial")
    if batch_waiting:
        state["waiting_batch"] = len(batch_waiting)
    else:
        state.pop("waiting_batch", None)
    state.update(phase="complete" if state["complete"] else "waiting_batch" if batch_waiting else "partial",
                 finished_at=now_tw().isoformat())
    write_json(path, state)
    write_daily_summary(root, state)
    if not state["complete"]:
        print(f"Daily {date}: 未完成原因：{'；'.join(_incomplete_reasons(state)) or '沒有記錄'}", flush=True)
    print(f"Daily {date}: requested={len(tickers)} completed={state['completed']} excluded={len(state['excluded'])} pending={len(state['pending'])}"
          + (f" waiting_batch={len(batch_waiting)}" if batch_waiting else ""), flush=True)
    return 0 if state["complete"] else (result or 3)


def _incomplete_reasons(state):
    """這一輪為什麼不算全部完成；寫進執行紀錄，才知道結束碼 3 是等資料、等模型，還是有東西壞了。"""
    inputs = state["daily_inputs"]
    reasons = [str(state["error"])] if state.get("error") else []
    if state["pending"]:
        reasons.append(f"待分析 {len(state['pending'])} 檔")
    if not state.get("collection_complete"):
        advisory = set(state.get("collection_advisory_warnings") or [])
        details = [*(state.get("collection_errors") or []),
                   *(w for w in state.get("collection_warnings") or [] if w not in advisory)]
        reasons.append("資料收集未完成" + (f"（{'；'.join(str(d)[:120] for d in details[:3])}）" if details else ""))
    if not state.get("official_complete"):
        reasons.append("官方財務未完成" + "".join(f"（{str(e)[:120]}）" for e in (state.get("official_errors") or [])[:1]))
    if not inputs.get("complete"):
        reasons.append("當日輸入未完成" + (f"（{'；'.join(str(e)[:120] for e in inputs['errors'][:3])}）"
                                       if inputs.get("errors") else ""))
    if not state.get("completed"):
        reasons.append("沒有任何完成的股票")
    return reasons


def _notify(root, collect_only=False):
    """只在命令列進入點送通知；run_daily 本身不連線，測試才不會真的送出。

    等待 Message Batch（phase=waiting_batch）時不送：那時還沒有任何結果，會送出一則「完成 0 檔」。
    """
    from bot.research_notify import notify, notify_collection, notify_paused
    from bot.runtime_state import read_json
    date = now_tw().date().isoformat()
    state = read_json(root / "data/daily_research" / date / "status.json")
    if state.get("date") != date:
        return
    settings = Settings(_env_file=str(root / ".env"))
    # 收集結果自己送，不等研究摘要：研究暫停或模型被擋的日子也要看得到（2026-12-24 使用者回報沒收到）
    notify_collection(root, state, settings)
    paused = research_pause(root)
    if paused:
        notify_paused(root, state, paused, settings)
    if not collect_only and state.get("phase") in {"complete", "partial", "failed"}:
        notify(root, state)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--collect-only", action="store_true",
                        help="只做資料收集（ETF 持股、籌碼、官方財務），不呼叫模型")
    parser.add_argument("--no-notify", action="store_true", help="不送 Telegram／Discord 摘要（#83）")
    args = parser.parse_args(argv)
    from bot.scheduler import _ProcessLock
    # Separate from the daemon lock; also protects manual CLI invocations.
    lock = _ProcessLock(args.root.resolve() / "data/daily_research")
    if not lock.acquire():
        return 4
    try:
        code = run_daily(args.root.resolve(), collect_only=args.collect_only)
        if not args.no_notify:
            _notify(args.root.resolve(), collect_only=args.collect_only)
        return code
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
