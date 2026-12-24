"""問答的資料蒐集階段：來源失敗要回報成失敗的資源，不能丟例外，也不能看起來像查無資料。

這裡不呼叫模型（client=None）。
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path
from unittest.mock import patch

import pytest

from bot.ask import AskEngine
from bot.query_plan import plan_query
from bot.utils import now_tw


@pytest.fixture
def engine(tmp_path: Path):
    eng = AskEngine(root=tmp_path, client=None, use_llm_planner=False, enable_live_sources=False)
    try:
        yield eng
    finally:
        eng.close()


def _statuses(pack) -> dict:
    return {row["resource"]: row["status"] for row in pack.resource_outcomes}


def test_local_table_read_failure_is_reported_not_raised(engine: AskEngine) -> None:
    plan = plan_query("2330 最近營收如何？")
    with patch.object(engine.db, "get_stock_info", side_effect=RuntimeError("database is locked")):
        pack = engine._collect_evidence(plan)
    assert _statuses(pack)["canonical_local"] == "resource_failed"
    assert pack.collection_status == "resource_failed"
    assert any("本地資料讀取失敗" in w and "database is locked" in w for w in pack.warnings)


def test_ask_returns_a_result_when_the_local_tables_cannot_be_read(engine: AskEngine) -> None:
    with patch.object(engine.db, "get_stock_info", side_effect=RuntimeError("database is locked")):
        result = engine.ask("2330 最近營收如何？")
    assert result.status != "ok"
    assert result.evidence.collection_status == "resource_failed"


@pytest.mark.parametrize("method, resource", [
    ("search_evidence", "evidence_search"),
    ("search_memory_rows", "memory_search"),
])
def test_search_failure_is_not_reported_as_no_evidence(engine: AskEngine, method: str, resource: str) -> None:
    plan = plan_query("2330 技術面與籌碼")
    baseline = engine._collect_evidence(plan)
    assert baseline.collection_status == "no_evidence"      # 空資料庫：真的沒有資料
    with patch.object(engine.db, method, side_effect=RuntimeError("fts broken")):
        pack = engine._collect_evidence(plan)
    assert _statuses(pack)[resource] == "resource_failed"
    assert pack.collection_status == "resource_failed"
    # 同一個失敗只記一次，不是每個搜尋詞一筆
    assert [row["resource"] for row in pack.resource_outcomes].count(resource) == 1
    assert sum(1 for w in pack.warnings if w.startswith(f"{resource} 失敗")) == 1


def test_taifex_local_adapter_failure_has_an_outcome(engine: AskEngine) -> None:
    plan = plan_query("台指期夜盤現在如何")
    assert "taifex" in plan.resource_needs and not plan.ticker
    with patch("bot.ask_adapters.collect_snapshot_resource_evidence", side_effect=RuntimeError("adapter broken")):
        pack = engine._collect_evidence(plan)
    assert _statuses(pack)["taifex"] == "resource_failed"
    assert pack.collection_status == "resource_failed"


def test_snapshot_adapter_failure_keeps_other_resources(engine: AskEngine) -> None:
    plan = plan_query("2330 最新新聞？")
    with patch("bot.ask_adapters.collect_snapshot_resource_evidence", side_effect=RuntimeError("adapter broken")):
        pack = engine._collect_evidence(plan)
    statuses = _statuses(pack)
    assert statuses["snapshot"] == "resource_failed"
    assert statuses["news"] == "live_disabled" and statuses["mops"] == "live_disabled"
    assert pack.collection_status == "partial"


def test_swallowed_adapter_lookup_failure_is_logged(tmp_path: Path) -> None:
    from bot import ask_adapters

    with patch("bot.stock_db.StockDB.open", side_effect=RuntimeError("cannot open")), \
            patch.object(ask_adapters, "get_logger") as get_logger:
        assert ask_adapters._local_taifex_evidence(tmp_path) == []
        assert ask_adapters._replayable_source_document_ids(tmp_path, ["source-doc:x"]) == []
    assert get_logger.return_value.warning.call_count == 2


def test_follow_up_with_unknown_trace_exits_2_without_traceback(tmp_path: Path, capsys) -> None:
    from bot import ask_cli

    assert ask_cli.main(["--root", str(tmp_path), "--no-llm", "--follow-up", "trace:does-not-exist"]) == 2
    captured = capsys.readouterr()
    assert "找不到 ask trace" in captured.err
    assert "Traceback" not in captured.err

def test_the_evidence_index_is_not_searched_when_the_tables_already_answer(engine: AskEngine) -> None:
    """索引有幾十萬筆、逐筆比對要好幾分鐘；正式資料表已經有需要的資料時不必搜尋。"""
    today = now_tw()
    month = (today.replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")
    with engine.db.transaction() as c:
        c.execute("INSERT INTO monthly_revenue (symbol, year_month, revenue, yoy_pct, quality_status, source_date, "
                  "retrieved_at) VALUES ('2330', ?, 561906541, 63.53, 'ok', ?, ?)",
                  (month, today.date().isoformat(), today.isoformat()))

    def searched(question: str) -> int:
        with patch.object(engine.db, "search_evidence", return_value=[]) as search:
            pack = engine._collect_evidence(plan_query(question))
        assert any("561906541" in str(item.get("excerpt")) for item in pack.items)
        return search.call_count
    assert searched("2330 月營收") == 0
    assert searched("2330 月營收與籌碼") > 0          # 籌碼沒有：照樣搜尋
    assert searched("2330 月營收與最新公告") > 0
