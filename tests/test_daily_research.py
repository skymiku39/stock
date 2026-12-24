import datetime as dt
import datetime as dt
import json
from types import SimpleNamespace

import pytest

from bot import daily_research as daily
from bot.config import Settings
from bot.verified_research_batch import write_json


@pytest.fixture(autouse=True)
def daily_inputs_are_isolated(monkeypatch):
    monkeypatch.setattr(daily, "collect_daily_inputs", lambda *a: {
        "complete": True, "news": {"status": "ok"}, "prices": {}, "errors": []})


def test_daily_all_scope_restart_retry_and_day_rollover(tmp_path, monkeypatch):
    from bot import data_pipeline, verified_research_batch
    day = [dt.datetime(2026, 10, 16, 9, tzinfo=dt.timezone(dt.timedelta(hours=8)))]
    monkeypatch.setattr(daily, "now_tw", lambda: day[0])
    monkeypatch.setattr(daily, "Settings", lambda **kw: SimpleNamespace(llm_enabled=True))
    tickers = [str(n) for n in range(1000, 1200)]
    monkeypatch.setattr(daily, "tracked_tickers", lambda *a: tickers)
    collection, calls = [], []
    def collect(config):
        collection.append(config)
        assert not config.auto_research_focus and not config.run_llm_analysis
        assert not config.generate_brief and not config.generate_us_brief
        return SimpleNamespace(run_id="source", errors=[], warnings=[], focus_tickers=tickers)
    monkeypatch.setattr(data_pipeline, "run_full_pipeline", collect)
    monkeypatch.setattr(daily, "refresh_official", lambda *a: [])
    def verified(args):
        calls.append(args)
        targets = args[args.index("--tickers")+1:args.index("--output-dir")]
        assert len(targets) == 200 and "--require-collected-today" in args
        out = tmp_path / "data/daily_research" / day[0].date().isoformat() / "verified"
        results = {t: {"status": "completed", "research_ready": True} for t in targets}
        if len(calls) == 1:
            results[targets[0]] = {"status": "excluded"}
        write_json(out / "verification-summary.json", {"results": results})
        return 3 if len(calls) == 1 else 0
    monkeypatch.setattr(verified_research_batch, "main", verified)
    assert daily.run_daily(tmp_path) == 3
    first = json.loads((tmp_path / "data/daily_research/2026-10-16/status.json").read_text())
    assert first["completed"] == 199 and not first["complete"] and len(first["pending"]) == 1
    assert daily.run_daily(tmp_path) == 0
    assert len(collection) == 1  # resume collection rather than repeat successes
    day[0] += dt.timedelta(days=1)
    assert daily.run_daily(tmp_path) == 0
    assert len(collection) == 2


def test_collection_failure_remains_partial_even_if_analysis_succeeds(tmp_path, monkeypatch):
    from bot import data_pipeline, verified_research_batch
    monkeypatch.setattr(daily, "Settings", lambda **kw: SimpleNamespace(llm_enabled=True))
    monkeypatch.setattr(daily, "tracked_tickers", lambda *a: ["2330", "UNKNOWN HK"])
    monkeypatch.setattr(daily, "refresh_official", lambda *a: [])
    monkeypatch.setattr(data_pipeline, "run_full_pipeline", lambda *a: SimpleNamespace(
        run_id="source", errors=["network"], warnings=[], focus_tickers=[]))
    def verified(args):
        out = args[args.index("--output-dir") + 1]
        from pathlib import Path
        write_json(Path(out) / "verification-summary.json", {"results": {"2330": {"status": "completed"}}})
        assert "UNKNOWN HK" not in args
        return 0
    monkeypatch.setattr(verified_research_batch, "main", verified)
    assert daily.run_daily(tmp_path) == 3
    status = json.loads(next((tmp_path/"data/daily_research").glob("*/status.json")).read_text(encoding="utf-8"))
    assert not status["complete"] and status["excluded"] == ["UNKNOWN HK"]


def test_scheduler_daily_mode_covers_weekends_without_ticker_limit(tmp_path):
    from bot.scheduler import Scheduler
    s = Scheduler(Settings(_env_file=None, scheduler_daily_all_enabled=True), project_root=tmp_path)
    job = next(j for j in s.jobs if j.name == "research")
    assert job.module == "bot.daily_research" and job.extra_args == ["--root", str(tmp_path)]
    assert job.interval_min == 30 and not job.market_hours_only
    assert s._job_eligible(job, dt.datetime(2026, 10, 17, 20), once=False)


def test_tracking_includes_all_holdings_not_only_consensus(tmp_path, monkeypatch):
    from bot import watchlist, active_etf
    monkeypatch.setattr(watchlist, "load", lambda root: SimpleNamespace(items=[SimpleNamespace(ticker="2330")]))
    monkeypatch.setattr(active_etf, "load_active_etfs", lambda root: [SimpleNamespace(symbol="ETF")])
    monkeypatch.setattr(active_etf, "list_holdings_dates", lambda *a: [dt.date(2026, 10, 16)])
    monkeypatch.setattr(active_etf, "load_holdings", lambda *a: SimpleNamespace(holdings=[SimpleNamespace(ticker="NVDA US")]))
    assert daily.tracked_tickers(tmp_path, SimpleNamespace(symbols=["0050"])) == ["0050", "2330", "NVDA US"]


def test_old_raw_cannot_satisfy_daily_collection(tmp_path, monkeypatch):
    from bot.source_registry import SourceRegistry
    from bot import verified_research_batch as batch
    with SourceRegistry(tmp_path) as registry:
        source = registry.capture_document("monthly_revenue_twse", '[{"公司代號":"2330","營收":"100"}]',
            source_url="https://openapi.twse.com.tw/data", suffix="json")
        registry.db.conn.execute("UPDATE source_documents SET retrieved_at=? WHERE document_id=?",
                                 ("2026-01-01T00:00:00+08:00", source.document_id))
        registry.db.conn.commit()
    out = tmp_path / "output"
    assert batch.main(["--root", str(tmp_path), "--tickers", "2330", "--output-dir", str(out),
                       "--require-collected-today", "--execute"]) == 3
    summary = json.loads((out / "verification-summary.json").read_text())
    assert not summary["complete"] and summary["excluded_tickers"] == ["2330"]
    assert not list(out.glob("response-*.json"))


def test_daily_successes_are_not_resubmitted_with_pending_symbols(tmp_path, monkeypatch):
    from bot import data_pipeline, verified_research_batch, verified_research_audit
    date = daily.now_tw().date().isoformat()
    out = tmp_path / "data/daily_research" / date
    write_json(out / "status.json", {"collection_complete": True, "official_complete": True,
                                     "tickers": ["2330", "2317"]})
    write_json(out / "verified/reports/2330.json", {"generated_at": date + "T08:00:00+08:00", "input": {}})
    monkeypatch.setattr(daily, "Settings", lambda **kw: SimpleNamespace(llm_enabled=True))
    monkeypatch.setattr(daily, "tracked_tickers", lambda *a: ["2330", "2317"])
    monkeypatch.setattr(verified_research_audit, "verify_saved", lambda *a: None)
    def verified(args):
        assert args[args.index("--tickers") + 1:args.index("--output-dir")] == ["2317"]
        write_json(out / "verified/verification-summary.json", {"results": {"2317": {"status": "completed"}}})
        return 0
    monkeypatch.setattr(verified_research_batch, "main", verified)
    assert daily.run_daily(tmp_path) == 0
    result = json.loads((out / "status.json").read_text())
    assert result["completed"] == 2 and result["results"]["2330"]["reused"]
    # 研究條件不齊備另外列出，不擋「完成」（2026-12-17 起）
    assert result["research_completed"] == 0 and result["complete"] and len(result["research_pending"]) == 2


def test_missing_news_blocks_daily_completion_and_has_readable_summary(tmp_path, monkeypatch):
    from bot import data_pipeline, verified_research_batch
    monkeypatch.setattr(daily, "Settings", lambda **kw: SimpleNamespace(llm_enabled=True))
    monkeypatch.setattr(daily, "tracked_tickers", lambda *a: ["2330"])
    monkeypatch.setattr(daily, "refresh_official", lambda *a: [])
    monkeypatch.setattr(daily, "collect_daily_inputs", lambda *a: {
        "complete": False, "errors": ["news: source unavailable"]})
    monkeypatch.setattr(data_pipeline, "run_full_pipeline", lambda *a: SimpleNamespace(
        run_id="source", errors=[], warnings=[], focus_tickers=[]))
    def verified(args):
        from pathlib import Path
        write_json(Path(args[args.index("--output-dir") + 1]) / "verification-summary.json",
                   {"results": {"2330": {"status": "completed"}}})
        return 0
    monkeypatch.setattr(verified_research_batch, "main", verified)
    assert daily.run_daily(tmp_path) == 3
    summary = next((tmp_path / "data/daily_research").glob("*/summary.txt")).read_text(encoding="utf-8")
    assert "news: source unavailable" in summary and "partial" in summary


def test_disabled_llm_still_collects_inputs_and_writes_summary(tmp_path, monkeypatch):
    from bot import data_pipeline
    called = []
    monkeypatch.setattr(daily, "Settings", lambda **kw: SimpleNamespace(llm_enabled=False))
    monkeypatch.setattr(daily, "tracked_tickers", lambda *a: ["2330"])
    monkeypatch.setattr(daily, "refresh_official", lambda *a: [])
    monkeypatch.setattr(daily, "collect_daily_inputs", lambda *a: called.append(True) or {
        "complete": True, "news": {"status": "ok", "today_count": 4}, "prices": {}, "errors": []})
    monkeypatch.setattr(data_pipeline, "run_full_pipeline", lambda *a: SimpleNamespace(
        run_id="source", errors=[], warnings=[], focus_tickers=[]))
    assert daily.run_daily(tmp_path) == 2
    assert called == [True]
    summary = next((tmp_path / "data/daily_research").glob("*/summary.txt")).read_text(encoding="utf-8")
    assert "今天發布 4 則" in summary and "LLM disabled" in summary


def test_official_refresh_materializes_history_and_propagates_failures(tmp_path, monkeypatch):
    from bot import fundamentals_fetcher, fundamentals_research_batch
    for name in ("fetch_monthly_revenue_all", "fetch_valuation_all",
                 "fetch_quarterly_financials_all", "fetch_dividend_all"):
        monkeypatch.setattr(fundamentals_fetcher, name, lambda **kw: [{"data": 1}])
    domains = {d: {"attempted": 1, "failed": 0, "errors": []} for d in
               ("monthly_revenue", "valuation", "quarterly", "dividend_history")}
    def materialize(root, *, include_history):
        assert root == tmp_path and include_history
        return domains
    monkeypatch.setattr(fundamentals_research_batch, "materialize_all_fundamentals", materialize)
    assert daily.refresh_official(tmp_path) == []
    assert list((tmp_path / "data/daily_research").glob("*/fundamentals-materialization.json"))
    domains["quarterly"] = {"attempted": 1, "failed": 1, "errors": ["bad raw hash"]}
    assert "bad raw hash" in daily.refresh_official(tmp_path)[0]


def test_model_retry_deadline_reaches_daily_status_and_clears_on_recovery(tmp_path, monkeypatch):
    from bot import verified_research_batch
    date = daily.now_tw().date().isoformat()
    out = tmp_path / 'data/daily_research' / date
    write_json(out / 'status.json', {'collection_complete': True, 'official_complete': True})
    monkeypatch.setattr(daily, 'Settings', lambda **kw: SimpleNamespace(llm_enabled=True))
    monkeypatch.setattr(daily, 'tracked_tickers', lambda *a: ['2330'])
    results = {'2330': {'status': 'blocked', 'reason': 'fixture timeout', 'next_retry_at': 2000000000}}

    def verified(args):
        write_json(out / 'verified/verification-summary.json', {'results': results})
        return 3 if results['2330']['status'] == 'blocked' else 0

    monkeypatch.setattr(verified_research_batch, 'main', verified)
    assert daily.run_daily(tmp_path) == 3
    state = json.loads((out / 'status.json').read_text(encoding='utf-8'))
    assert state['model_blocked'] and state['outcome'] == 'blocked'
    assert state['next_retry_epoch'] == 2000000000
    assert 'fixture timeout' in (out / 'summary.txt').read_text(encoding='utf-8')
    assert 'retry after' in state['error']

    results['2330'] = {'status': 'completed', 'research_ready': True}
    assert daily.run_daily(tmp_path) == 0
    state = json.loads((out / 'status.json').read_text(encoding='utf-8'))
    assert not state['model_blocked'] and state['outcome'] == 'complete'
    assert state['next_retry_epoch'] == 0 and not state.get('error')


def test_collect_only_runs_collection_without_model_and_scheduler_has_the_job(tmp_path, monkeypatch):
    from bot import data_pipeline, verified_research_batch
    from bot.scheduler import Scheduler
    monkeypatch.setattr(daily, "tracked_tickers", lambda *a: ["2330"])
    monkeypatch.setattr(daily, "collect_daily_inputs", lambda *a, **k: {"complete": True})
    monkeypatch.setattr(daily, "write_daily_summary", lambda *a: None)
    runs = []
    monkeypatch.setattr(data_pipeline, "run_full_pipeline", lambda cfg: runs.append(cfg) or SimpleNamespace(
        run_id="r1", errors=[], warnings=[], focus_tickers=["2330"]))
    official = [["mops down"], []]
    monkeypatch.setattr(daily, "refresh_official", lambda root: official.pop(0))
    monkeypatch.setattr(verified_research_batch, "main", lambda argv: pytest.fail("model must not be called"))
    assert daily.run_daily(tmp_path, collect_only=True) == 3
    assert daily.run_daily(tmp_path, collect_only=True) == 0
    assert len(runs) == 1 and not runs[0].run_llm_analysis
    assert daily.run_daily(tmp_path, collect_only=True) == 0 and not official
    s = Scheduler(Settings(_env_file=None, scheduler_daily_all_enabled=True), project_root=tmp_path)
    job = next(j for j in s.jobs if j.name == "collection")
    assert job.module == "bot.daily_research" and job.extra_args[-1] == "--collect-only"


def test_pause_file_keeps_collecting_but_never_calls_the_model(tmp_path, monkeypatch):
    from bot import data_pipeline, verified_research_batch
    monkeypatch.setattr(daily, "tracked_tickers", lambda *a: ["2330"])
    monkeypatch.setattr(daily, "collect_daily_inputs", lambda *a, **k: {"complete": True})
    monkeypatch.setattr(daily, "write_daily_summary", lambda *a: None)
    monkeypatch.setattr(daily, "refresh_official", lambda root: [])
    runs = []
    monkeypatch.setattr(data_pipeline, "run_full_pipeline", lambda cfg: runs.append(cfg) or SimpleNamespace(
        run_id="r1", errors=[], warnings=[], focus_tickers=["2330"]))
    monkeypatch.setattr(verified_research_batch, "main", lambda argv: pytest.fail("model must not be called"))
    write_json(tmp_path / daily.PAUSE_REL, {"reason": "testing"})
    assert daily.run_daily(tmp_path) == 0 and len(runs) == 1


def test_pause_ends_at_its_time_and_a_broken_file_still_pauses(tmp_path):
    now = daily.now_tw()
    assert daily.research_pause(tmp_path) == ""
    path = tmp_path / daily.PAUSE_REL
    for hours, paused in ((1, True), (-1, False)):
        write_json(path, {"until": (now + dt.timedelta(hours=hours)).isoformat()})
        assert bool(daily.research_pause(tmp_path, now)) is paused
    for text in ("not json", "[]", '{"until": "soon"}'):
        path.write_text(text, encoding="utf-8")
        assert daily.research_pause(tmp_path, now)


def test_collect_only_completes_when_only_advisory_warnings_remain(tmp_path, monkeypatch):
    from bot import data_pipeline
    monkeypatch.setattr(daily, "Settings", lambda **kw: SimpleNamespace(llm_enabled=False))
    monkeypatch.setattr(daily, "tracked_tickers", lambda *a: ["2330"])
    monkeypatch.setattr(daily, "refresh_official", lambda *a: [])
    advisory = "macro: source_date_status=mixed"
    runs = []

    def collect(config):
        runs.append(config)
        return SimpleNamespace(run_id="source", errors=[], warnings=[advisory],
                               advisory_warnings=[advisory], focus_tickers=["2330"])

    monkeypatch.setattr(data_pipeline, "run_full_pipeline", collect)
    assert daily.run_daily(tmp_path, collect_only=True) == 0
    status = json.loads(next((tmp_path / "data/daily_research").glob("*/status.json")).read_text(encoding="utf-8"))
    assert status["collection_complete"] is True
    assert status["collection_warnings"] == [advisory]
    assert status["collection_advisory_warnings"] == [advisory]
    # 當天已完成就不再重跑整條收集管線。
    assert daily.run_daily(tmp_path, collect_only=True) == 0
    assert len(runs) == 1


def test_collect_only_stays_incomplete_on_blocking_warning(tmp_path, monkeypatch):
    from bot import data_pipeline
    monkeypatch.setattr(daily, "Settings", lambda **kw: SimpleNamespace(llm_enabled=False))
    monkeypatch.setattr(daily, "tracked_tickers", lambda *a: ["2330"])
    monkeypatch.setattr(daily, "refresh_official", lambda *a: [])
    monkeypatch.setattr(data_pipeline, "run_full_pipeline", lambda *a: SimpleNamespace(
        run_id="source", errors=[], warnings=["chips: 1 個焦點標的沒有可用交易日資料"],
        advisory_warnings=[], focus_tickers=["2330"]))
    assert daily.run_daily(tmp_path, collect_only=True) == 3
    status = json.loads(next((tmp_path / "data/daily_research").glob("*/status.json")).read_text(encoding="utf-8"))
    assert status["collection_complete"] is False


def test_status_and_summary_follow_the_running_batch_and_carry_llm_usage(tmp_path, monkeypatch):
    from bot import llm_log, verified_research_batch
    date = daily.now_tw().date().isoformat()
    out = tmp_path / "data/daily_research" / date
    # 上一輪留下「全部被擋」的結果
    write_json(out / "status.json", {
        "collection_complete": True, "official_complete": True, "date": date, "tickers": ["2317", "2330"],
        "model_blocked": True, "next_retry_epoch": 1, "completed": 0, "outcome": "blocked",
        "results": {t: {"status": "blocked", "reason": "old provider"} for t in ("2317", "2330")}})
    monkeypatch.setattr(daily, "Settings", lambda **kw: SimpleNamespace(llm_enabled=True))
    monkeypatch.setattr(daily, "tracked_tickers", lambda *a: ["2317", "2330"])
    usage = {"calls": 0}
    monkeypatch.setattr(llm_log, "usage_for_date", lambda root, day: {
        "date": day, "calls": usage["calls"], "ok": usage["calls"], "failed": 0,
        "input_tokens": 45000 * usage["calls"], "output_tokens": 15000 * usage["calls"]})
    seen = []

    def snapshot():
        state = json.loads((out / "status.json").read_text(encoding="utf-8"))
        seen.append((state["phase"], state["completed"], state["model_blocked"], len(state["pending"]),
                     state["llm_usage"]["calls"], (out / "summary.txt").read_text(encoding="utf-8")))

    def verified(args):
        assert verified_research_batch.on_batch is not None
        snapshot()                                           # 開始分析時就不再顯示上一輪的「被擋」
        usage["calls"] = 1
        verified_research_batch.on_batch({"results": {"2317": {"status": "completed"},
                                                      "2330": {"status": "pending"}}})
        snapshot()                                           # 第一批結束
        usage["calls"] = 2
        write_json(out / "verified/verification-summary.json", {"results": {
            "2317": {"status": "completed", "research_ready": True},
            "2330": {"status": "completed", "research_ready": True}}})
        return 0

    monkeypatch.setattr(verified_research_batch, "main", verified)
    assert daily.run_daily(tmp_path) == 0
    assert verified_research_batch.on_batch is None          # 結束後還原
    assert [s[:5] for s in seen] == [("analysing", 0, False, 2, 0), ("analysing", 1, False, 1, 1)]
    assert "資料摘要：1 / 2" in seen[1][5] and "模型用量：當天 1 次呼叫" in seen[1][5]
    final = json.loads((out / "status.json").read_text(encoding="utf-8"))
    assert final["complete"] and final["completed"] == 2
    assert final["llm_usage"]["calls"] == 2 and final["llm_usage"]["input_tokens"] == 90000
    summary = (out / "summary.txt").read_text(encoding="utf-8")
    assert "模型用量：當天 2 次呼叫" in summary and "輸入 90,000、輸出 30,000 tokens" in summary


def test_capped_rejections_are_listed_and_keep_the_round_partial_not_failed(tmp_path, monkeypatch):
    from bot import verified_research_batch
    date = daily.now_tw().date().isoformat()
    out = tmp_path / "data/daily_research" / date
    write_json(out / "status.json", {"collection_complete": True, "official_complete": True,
                                     "tickers": ["2317", "2330"]})
    monkeypatch.setattr(daily, "Settings", lambda **kw: SimpleNamespace(llm_enabled=True))
    monkeypatch.setattr(daily, "tracked_tickers", lambda *a: ["2317", "2330"])
    capped = {"status": "rejected_output", "capped": True, "rejected_today": 2,
              "reason": "observation is not an exact source field；當天已拒收 2 次，停到隔天"}

    def verified(args):
        # 批次模組對「剩下的都已達上限」回 3（不是 2）
        write_json(out / "verified/verification-summary.json", {"results": {
            "2317": {"status": "completed", "research_ready": True}, "2330": capped}})
        return 3

    monkeypatch.setattr(verified_research_batch, "main", verified)
    assert daily.run_daily(tmp_path) == 3                   # 排程器把 3 當 partial，不當失敗、不累計連續失敗
    state = json.loads((out / "status.json").read_text(encoding="utf-8"))
    assert state["outcome"] == "partial" and not state["complete"] and not state["model_blocked"]
    assert state["rejected_capped"] == ["2330"] and state["pending"] == ["2330"] and state["completed"] == 1
    assert state["results"]["2330"] == capped and state["next_retry_epoch"] == 0
    summary = (out / "summary.txt").read_text(encoding="utf-8")
    assert "1 檔當天拒收已達上限" in summary and "2330" in summary
    # 沒有達上限的標的時不顯示這一行
    def clean(args):
        write_json(out / "verified/verification-summary.json", {"results": {
            t: {"status": "completed", "research_ready": True} for t in ("2317", "2330")}})
        return 0
    monkeypatch.setattr(verified_research_batch, "main", clean)
    assert daily.run_daily(tmp_path) == 0
    state = json.loads((out / "status.json").read_text(encoding="utf-8"))
    assert state["rejected_capped"] == []
    assert "拒收已達上限" not in (out / "summary.txt").read_text(encoding="utf-8")


def test_capped_failures_are_listed_separately_from_capped_rejections(tmp_path, monkeypatch):
    from bot import verified_research_batch
    date = daily.now_tw().date().isoformat()
    out = tmp_path / "data/daily_research" / date
    write_json(out / "status.json", {"collection_complete": True, "official_complete": True,
                                     "tickers": ["1101", "2317", "2330"]})
    monkeypatch.setattr(daily, "Settings", lambda **kw: SimpleNamespace(llm_enabled=True))
    monkeypatch.setattr(daily, "tracked_tickers", lambda *a: ["1101", "2317", "2330"])
    failed = {"status": "failed", "capped": True, "failed_today": 3,
              "reason": "model output truncated at max_tokens; batch not parsed；當天已失敗 3 次，停到隔天"}
    rejected = {"status": "rejected_output", "capped": True, "rejected_today": 2, "reason": "x"}

    def verified(args):
        write_json(out / "verified/verification-summary.json", {"results": {
            "1101": failed, "2317": {"status": "completed", "research_ready": True}, "2330": rejected}})
        return 3

    monkeypatch.setattr(verified_research_batch, "main", verified)
    assert daily.run_daily(tmp_path) == 3
    state = json.loads((out / "status.json").read_text(encoding="utf-8"))
    assert state["failed_capped"] == ["1101"] and state["rejected_capped"] == ["2330"]
    assert state["pending"] == ["1101", "2330"] and state["outcome"] == "partial" and not state["model_blocked"]
    summary = (out / "summary.txt").read_text(encoding="utf-8")
    assert "1 檔當天失敗（拒答、截斷或執行例外）已達上限" in summary and "1 檔當天拒收已達上限" in summary

    def clean(args):
        write_json(out / "verified/verification-summary.json", {"results": {
            t: {"status": "completed", "research_ready": True} for t in ("1101", "2317", "2330")}})
        return 0
    monkeypatch.setattr(verified_research_batch, "main", clean)
    assert daily.run_daily(tmp_path) == 0
    state = json.loads((out / "status.json").read_text(encoding="utf-8"))
    assert state["failed_capped"] == []
    assert "已達上限" not in (out / "summary.txt").read_text(encoding="utf-8")


def test_permanent_exclusions_do_not_keep_the_day_partial(tmp_path, monkeypatch):
    """沒有財報來源、同公司重複代號重跑也不會變：不算待完成；抓不到資料的排除仍要重試。"""
    from bot import verified_research_batch
    from bot.research_symbols import permanent_exclusion, unsupported_reason
    date = daily.now_tw().date().isoformat()
    out = tmp_path / "data/daily_research" / date
    tickers = ["2330", "8411 JP", "ABN NA", "IFX GY", "NVDA", "NVDA US"]
    write_json(out / "status.json", {"collection_complete": True, "official_complete": True, "tickers": tickers})
    monkeypatch.setattr(daily, "Settings", lambda **kw: SimpleNamespace(llm_enabled=True))
    monkeypatch.setattr(daily, "tracked_tickers", lambda *a: tickers)
    monkeypatch.setattr(daily, "collect_daily_inputs", lambda *a: {"complete": True})
    done = {"status": "completed", "research_ready": False}      # 做完但研究條件不齊備：不擋完成
    results = {"2330": done, "NVDA": done,
               "NVDA US": {"status": "excluded", "reason": "same SEC issuer as NVDA; researched once"},
               "8411 JP": {"status": "excluded", "reason": "official issuer release adapter not configured for 8411 JP"},
               "IFX GY": {"status": "excluded", "reason": "HTTPSConnectionPool(host='x'): Max retries exceeded"}}

    def verified(args):
        write_json(out / "verified/verification-summary.json", {"results": results})
        return 3

    monkeypatch.setattr(verified_research_batch, "main", verified)
    assert daily.run_daily(tmp_path) == 3
    state = json.loads((out / "status.json").read_text(encoding="utf-8"))
    assert state["pending"] == ["IFX GY"] and not state["complete"] and len(state["excluded"]) == 4
    assert state["excluded_permanent"] == ["8411 JP", "ABN NA", "NVDA US"]
    assert state["excluded_breakdown"] == {"同公司重複代號": 1, "該公司沒有設定財報來源": 1, "該市場沒有財報來源": 1}
    assert "不研究 3（" in (out / "summary.txt").read_text(encoding="utf-8")
    results["IFX GY"] = dict(done)
    assert daily.run_daily(tmp_path) == 0
    state = json.loads((out / "status.json").read_text(encoding="utf-8"))
    assert state["complete"] and state["pending"] == [] and state["research_completed"] == 0
    assert state["outcome"] == "complete" and len(state["research_pending"]) == 6
    assert permanent_exclusion(unsupported_reason("ABN NA")) and permanent_exclusion(unsupported_reason("??"))
    assert permanent_exclusion("not collected today") is None and permanent_exclusion(None) is None
    # 2026-12-22 每天留在待完成的 REM US（ETF）與 ANT（還沒有財報）也算不研究；解析失敗仍算待完成。
    assert permanent_exclusion("missing or ambiguous directory identity") == "美國證管會名錄沒有這個代號"
    assert permanent_exclusion(
        "no accounting facts or supported financial release with exact filing links") == "該公司還沒有可用的財報"
    assert permanent_exclusion("publication date not recognized") is None
    assert permanent_exclusion("SEC ticker directory unavailable") is None


def test_report_carried_forward_today_counts_as_done_and_is_not_resubmitted(tmp_path, monkeypatch):
    # 資料沒變而沿用的報告保留舊的 generated_at；今天檢查過（carried_forward.checked_at）就算今天完成。
    from bot import verified_research_batch, verified_research_audit
    date = daily.now_tw().date().isoformat()
    out = tmp_path / "data/daily_research" / date
    write_json(out / "status.json", {"collection_complete": True, "official_complete": True,
                                     "tickers": ["2330", "2317", "2454"]})
    write_json(out / "verified/reports/2330.json", {
        "generated_at": "2026-12-01T02:00:00+08:00", "input": {},
        "carried_forward": {"checked_at": date + "T01:10:00+08:00", "from_generated_at": "2026-12-01T02:00:00+08:00"}})
    # 昨天沿用過、今天還沒檢查的不算
    write_json(out / "verified/reports/2454.json", {
        "generated_at": "2026-12-01T02:00:00+08:00", "input": {},
        "carried_forward": {"checked_at": "2026-12-02T01:10:00+08:00"}})
    monkeypatch.setattr(daily, "Settings", lambda **kw: SimpleNamespace(llm_enabled=True))
    monkeypatch.setattr(daily, "tracked_tickers", lambda *a: ["2330", "2317", "2454"])
    checked = []
    monkeypatch.setattr(verified_research_audit, "verify_saved", lambda root, report, item: checked.append(report))

    def verified(args):
        assert args[args.index("--tickers") + 1:args.index("--output-dir")] == ["2317", "2454"]
        write_json(out / "verified/verification-summary.json", {"results": {
            "2317": {"status": "completed"},
            "2454": {"status": "completed", "reused": True, "carried_forward": True}}})
        return 0
    monkeypatch.setattr(verified_research_batch, "main", verified)
    assert daily.run_daily(tmp_path) == 0
    result = json.loads((out / "status.json").read_text())
    assert result["completed"] == 3 and result["carried_forward"] == 2
    assert result["results"]["2330"]["carried_forward"] is True
    assert result["results"]["2330"]["carried_from"] == "2026-12-01T02:00:00+08:00"
    assert all("carried_forward" not in report for report in checked)   # 稽核的是原本那份報告
    assert "其中 2 檔財務資料沒有實質改變，沿用前一份報告（沒有送模型）。" in (out / "summary.txt").read_text(encoding="utf-8")


def test_incomplete_reasons_name_what_is_missing():
    from bot.daily_research import _incomplete_reasons
    state = {"pending": [], "completed": 436, "collection_complete": True, "official_complete": True,
             "daily_inputs": {"complete": False, "errors": ["2330: timeout"]}}
    assert _incomplete_reasons(state) == ["當日輸入未完成（2330: timeout）"]
    state.update(collection_complete=False, collection_warnings=["日期說明", "chips 缺 1 檔"],
                 collection_advisory_warnings=["日期說明"], daily_inputs={"complete": True})
    assert _incomplete_reasons(state) == ["資料收集未完成（chips 缺 1 檔）"]
