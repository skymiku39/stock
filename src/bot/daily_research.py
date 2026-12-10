"""Calendar-day, all-tracked research with durable recovery and exact evidence."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from bot.config import Settings
from bot.daily_collection import collect_daily_inputs, write_daily_summary
from bot.utils import now_tw
from bot.verified_research_batch import write_json
from bot.research_symbols import supported_ticker, unsupported_reason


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


def run_daily(root, collect_only=False):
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
            if not report.get("generated_at", "").startswith(date):
                continue
            verify_saved(root, report, report["input"])
            analysis = analyze(report["input"])
            accepted[ticker] = {"status": "completed", "reused": True,
                                "research_ready": analysis["research_ready"],
                                "missing_objectives": analysis["missing"],
                                "input_fingerprint": analysis["input_fingerprint"]}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    valid = [t for t in valid if t not in accepted]
    result = 0
    if valid:
        result = verified(["--root", str(root), "--tickers", *valid,
                           "--output-dir", str(out / "verified"),
                           "--require-collected-today", "--execute"])
    summary_path = out / "verified/verification-summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8")) if valid and summary_path.exists() else {}
    state["results"] = {**accepted, **summary.get("results", {}), **unsupported}
    blocked = [v for v in state["results"].values() if v.get("status") == "blocked"]
    state["model_blocked"] = bool(blocked)
    # The scheduler consumes this deadline; report generation must carry it
    # through rather than retry every symbol while the provider is cooling down.
    state["next_retry_epoch"] = max((v.get("next_retry_at", 0) for v in blocked
                                     if isinstance(v.get("next_retry_at"), (int, float))), default=0)
    if blocked:
        reasons = list(dict.fromkeys(str(v.get("reason") or "model unavailable") for v in blocked))
        state["error"] = f"Model blocked {len(blocked)} symbols: " + "; ".join(reasons)
        if state["next_retry_epoch"]:
            import datetime as dt
            retry = dt.datetime.fromtimestamp(state["next_retry_epoch"], now_tw().tzinfo)
            state["error"] += f"; retry after {retry.isoformat()}"
    state["completed"] = sum(v.get("status") == "completed" for v in state["results"].values())
    state["excluded"] = [t for t, v in state["results"].items() if v.get("status") == "excluded"]
    state["pending"] = [t for t in tickers if state["results"].get(t, {}).get("status") != "completed"]
    state["research_completed"] = sum(bool(r.get("research_ready")) for r in state["results"].values())
    state["research_pending"] = [t for t in tickers if not state["results"].get(t, {}).get("research_ready")]
    state["unique_input_sets"] = len({r["input_fingerprint"] for r in state["results"].values() if r.get("input_fingerprint")})
    state["complete"] = now_tw().date().isoformat() == date and bool(tickers) and not state["research_pending"] and state.get("collection_complete", False) and state.get("official_complete", False) and state["daily_inputs"].get("complete", False)
    state["outcome"] = "complete" if state["complete"] else "blocked" if blocked else "partial"
    state.update(phase="complete" if state["complete"] else "partial", finished_at=now_tw().isoformat())
    write_json(path, state)
    write_daily_summary(root, state)
    print(f"Daily {date}: requested={len(tickers)} completed={state['completed']} excluded={len(state['excluded'])} pending={len(state['pending'])}", flush=True)
    return 0 if state["complete"] else (result or 3)


def _notify(root):
    """只在命令列進入點送通知；run_daily 本身不連線，測試才不會真的送出。"""
    from bot.research_notify import notify
    from bot.runtime_state import read_json
    date = now_tw().date().isoformat()
    state = read_json(root / "data/daily_research" / date / "status.json")
    if state.get("date") == date and state.get("phase") in {"complete", "partial", "failed"}:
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
        if not args.collect_only and not args.no_notify:
            _notify(args.root.resolve())
        return code
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
