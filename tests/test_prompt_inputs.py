"""送給模型的內容：依資料種類給欄位、只留最近幾期，而且引用仍能對回原始列。"""
import datetime as dt
import json

import pytest

from bot import prompt_inputs
from bot.news_fetcher import NewsItem
from bot.prompt_inputs import (
    pick, research_view, restore_observations, sent_evidence_ids, shown_value, table, within_hours,
)
from bot.research_analysis import analyze
from bot.verified_research_batch import input_payload, model_view_v2, received_evidence_ids, validate_report


def _source(eid, row, **extra):
    return {"evidence_id": eid, "source_document_id": "doc-" + eid, "row": row, **extra}


def _month(eid, period, revenue="100", **row):
    return _source(eid, {"出表日期": "1151217", "資料年月": period, "公司代號": "2303", "公司名稱": "聯電",
                         "產業別": "半導體業", "營業收入-當月營收": revenue, "營業收入-上月營收": "90",
                         "營業收入-上月比較增減(%)": "-0.984072567106969", "營業收入-去年同月增減(%)": "17.5",
                         "備註": "-", **row})


def _quarter(eid, year, season, eps="6.00"):
    return _source(eid, {"年度": year, "季別": season, "公司名稱": "聯電", "營業收入": "204009681.00",
                         "停業單位損益": "", "營業成本": "1.00", "基本每股盈餘（元）": eps})


def _item(*sources, ticker="2303"):
    item = {"ticker": ticker, "sources": list(sources)}
    item["analysis"] = analyze(item)
    return item


def _report(evidence_id, field, value):
    return {"ticker": "2303", "summary": "s", "limitations": ["l"],
            "observations": [{"evidence_id": evidence_id, "field": field, "value": value}]}


def test_domestic_rows_become_tables_with_only_the_needed_columns():
    item = _item(_month("a", "11511"), _month("b", "11510"), _quarter("c", "115", "3"))
    view = research_view(item)
    assert view["name"] == "聯電" and view["industry"] == "半導體業"
    months = view["tables"]["monthly_revenue"]
    assert months["columns"] == ["id", "資料年月", "營業收入-當月營收",
                                 "營業收入-上月比較增減(%)", "營業收入-去年同月增減(%)"]   # 備註整欄是 "-"，不列
    assert months["rows"][0] == ["r1", "11511", "100", "-0.98", "17.5"]
    quarter = view["tables"]["quarterly_report"]
    assert quarter == {"columns": ["id", "年度", "季別", "營業收入", "基本每股盈餘（元）"],
                       "rows": [["r3", "115", "3", "204009681", "6"]]}
    assert "sources" not in view and "comparisons" not in view      # 月增、年增已在列裡


def test_only_recent_periods_are_sent_and_linked_as_evidence():
    months = [_month(f"m{i}", str(period)) for i, period in enumerate(
        (11511, 11510, 11509, 11508, 11507, 11506, 11505, 10712))]
    old_quarter = _quarter("old", "107", "4")
    item = _item(*months, _quarter("new", "115", "3"), old_quarter)
    assert sent_evidence_ids(item) == ["m0", "m1", "m2", "m3", "m4", "m5", "new"]
    variables, receipt, evidence_ids = input_payload([item])
    sent = json.loads(variables["inputs_json"])
    assert evidence_ids == sent_evidence_ids(item) == json.loads(receipt)["evidence_ids"]
    assert received_evidence_ids(item, sent) == evidence_ids
    # 舊版收據當時送了全部來源，仍要求全部連結；別檔的收據不算
    assert received_evidence_ids(item, model_view_v2([item])) == [s["evidence_id"] for s in item["sources"]]
    assert received_evidence_ids(item, []) is None


def test_same_period_from_two_files_is_sent_once_but_corrections_are_kept():
    item = _item(_month("a", "11511"), _month("dup", "11511", 出表日期="1151218"), _month("fix", "11511", revenue="101"))
    assert sent_evidence_ids(item) == ["a", "fix"]


def test_same_period_written_two_ways_counts_once():
    """每日檔寫 11511、歷史回補檔寫 115/11；重複的列不能佔掉較早月份的名額。"""
    daily = [_month(f"d{p}", str(p)) for p in (11511, 11510)]
    history = [_month(f"h{m}", f"115/{m:02d}", **{"營業收入-去年同月增減(%)": "17.50"}) for m in range(11, 4, -1)]
    quarters = [_quarter("q", "115", "3"), _source("hq", {"年度": "115", "季別": "3", "營業收入": "204,009,681"})]
    assert sent_evidence_ids(_item(*daily, *history, *quarters)) == ["d11511", "d11510", "h9", "h8", "h7", "h6", "q"]


def test_citations_are_restored_to_the_original_row_values():
    item = _item(_month("a", "11511"), _quarter("c", "115", "3"))
    for short, field, shown, original in (("r1", "營業收入-上月比較增減(%)", "-0.98", "-0.984072567106969"),
                                          ("r2", "基本每股盈餘（元）", "6", "6.00"),
                                          ("r2", "營業收入", "204009681.00", "204009681.00")):
        reply = restore_observations(_report(short, field, shown), item)
        assert reply["observations"][0]["value"] == original
        validate_report(reply, item)


@pytest.mark.parametrize("reference,field,value", [
    ("r1", "營業收入-上月比較增減(%)", "-0.99"),       # 不是看到的值
    ("r1", "營業收入-當月營收", 100),                  # 型別不同
    ("r9", "營業收入-當月營收", "100"),                # 沒有這一列
    ("r1", "不存在的欄位", "100"),
])
def test_wrong_citations_are_still_rejected(reference, field, value):
    item = _item(_month("a", "11511"))
    with pytest.raises(ValueError):
        validate_report(restore_observations(_report(reference, field, value), item), item)


def test_restore_tolerates_malformed_replies():
    item = _item(_month("a", "11511"))
    for broken in (None, [], {}, {"observations": "x"}, {"observations": [None, {"evidence_id": ["r1"], "field": []}]}):
        restore_observations(broken, item)


def test_blank_values_stay_blank_and_zero_stays_zero():
    item = _item(_quarter("a", "115", "3", eps="0.00"), _quarter("b", "115", "2", eps=""))
    rows = research_view(item)["tables"]["quarterly_report"]["rows"]
    assert [r[-1] for r in rows] == ["0", ""]
    assert shown_value("x", "-0.00") == "0" and shown_value("x", "1,234.50") == "1,234.50"
    assert shown_value("x", "100") == "100"          # 沒有小數點的整數不能去尾端的 0


def test_sec_facts_are_grouped_and_only_latest_comparisons_are_sent():
    def fact(eid, end, val):
        return _source(eid, {"issuer": "Apple Inc.", "taxonomy": "us-gaap", "concept": "Assets", "unit": "USD",
                             "end": end, "val": val, "form": "10-Q", "accn": "1", "filed": end}, format="sec_fact")
    item = _item(fact("a", "2026-09-26", 110), fact("b", "2026-06-27", 105), fact("c", "2026-03-28", 104),
                 fact("d", "2025-09-27", 100), ticker="AAPL US")
    view = research_view(item)
    assert view["issuer"] == "Apple Inc."
    assert view["sec_facts"][0]["columns"] == ["id", "end", "val", "form"]
    assert view["sec_facts"][0]["rows"][0] == ["r1", "2026-09-26", 110, "10-Q"]
    comparisons = view["comparisons"]
    refs = [dict(zip(comparisons["columns"], row))["refs"] for row in comparisons["rows"]]
    assert refs == ["r1,r2", "r1,r4"]                # 最近一期的前期比、年增；更早的前期比不送


def test_unknown_row_formats_are_sent_whole():
    row = {"基金代號": "0050", "備註": ""}
    view = research_view(_item(_source("f", row, format="twse_fund_profile"), ticker="0050"))
    assert view["sources"] == [{"id": "r1", "row": row}]



def test_generic_helpers():
    assert table([{"a": 1, "b": ""}, {"a": 2}], ("a", "b")) == {"columns": ["a"], "rows": [[1], [2]]}
    assert pick({"a": 1.23456, "b": None, "c": 0, "d": []}, ("a", "b", "c", "d", "e")) == {"a": 1.23, "c": 0}
    now = dt.datetime(2026, 12, 24, 12, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    items = ["2026-12-24T11:00:00+08:00", "2026-12-23T11:00:00", "2026-12-24T04:00:00Z", ""]
    assert within_hours(items, now, 6, lambda x: x) == [items[0], items[2], items[3]]


def _chip(ticker, *days):
    return {"ticker": ticker, "observations": [
        {"date": date, "values": values, "evidence_ids": [eid]} for date, values, eid in days]}


def test_chips_are_prefiltered_by_size_and_limited_to_recent_days(monkeypatch):
    monkeypatch.setattr(prompt_inputs, "CHIP_TICKERS", 2)
    monkeypatch.setattr(prompt_inputs, "CHIP_DAYS", 1)
    chips = [_chip("1101", ("2026-12-22", {"foreign_net": 9999.0}, "a"), ("2026-12-23", {"foreign_net": 1.4}, "b")),
             _chip("2303", ("2026-12-23", {"foreign_net": -500.0, "investment_trust_net": 20.0}, "b")),
             _chip("2330", ("2026-12-23", {"margin_balance": 7.0, "foreign_net": 300.0}, "b"))]
    view = prompt_inputs.chips_view(chips, prompt_inputs.short_ids(["a", "b"]))
    assert view["omitted_tickers"] == 1          # 很久以前的大量不算，1101 被排除
    assert view["columns"] == ["ticker", "date", "foreign_net", "investment_trust_net", "margin_balance", "evidence"]
    assert view["rows"] == [["2303", "2026-12-23", -500, 20, None, "E2"], ["2330", "2026-12-23", 300, None, 7, "E2"]]


def test_consensus_lists_top_holders_and_each_etf_source_once():
    holdings = [{"etf": f"0098{i}A", "date": "2026-12-23", "weight_pct": float(i), "evidence_id": f"e{i}"}
                for i in range(1, 8)]
    top = [{"ticker": t, "name": t, "etf_count": 7, "total_weight": 28.0, "holdings": holdings} for t in ("2330", "2454")]
    view = prompt_inputs.consensus_view(top, prompt_inputs.short_ids(h["evidence_id"] for h in holdings))
    assert view["stocks"]["rows"][0][:4] == ["2330", "2330", 7, 28.0]
    assert view["stocks"]["rows"][0][4].startswith("00987A 7.0, ") and "00981A" not in view["stocks"]["rows"][0][4]
    assert len(view["etf_sources"]["rows"]) == 7


def test_exclusions_with_the_same_reason_are_merged():
    assert prompt_inputs.grouped_exclusions([
        {"component": "a", "reason": "x"}, {"component": "b", "reason": "x"}, {"component": "c", "reason": "y"},
    ]) == [{"component": "a、b", "reason": "x"}, {"component": "c", "reason": "y"}]


def test_live_review_only_gets_fields_and_news_for_right_now():
    now = dt.datetime(2026, 12, 24, 12, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    news = [NewsItem(news_id="1", title="盤中新聞", published_at="2026-12-24T11:00:00+08:00"),
            NewsItem(news_id="2", title="昨天的新聞", published_at="2026-12-23T11:00:00+08:00")]
    row = {"ticker": "2330", "name": "台積電", "current_close": 2065.0, "quote_fetched_at": "x", "chip_summary": {"a": 1},
           "refreshed_at": "x", "news_titles": ["甲", "乙"], "signals": ["突破"], "has_current_data": True}
    macro = {"indices": {"^SOX": {"symbol": "^SOX", "name": "費半", "price": 11482.503, "volume": 1.0}}, "notes": ["x"]}
    out = prompt_inputs.live_review_variables(report={"brief_md": "早盤"}, rows=[row], macro=macro, news=news, now=now)
    assert json.loads(out["live_rows_json"]) == {
        "columns": ["ticker", "name", "current_close", "signals", "news_titles"],
        "rows": [["2330", "台積電", 2065.0, "突破", "甲；乙"]]}
    assert json.loads(out["macro_json"]) == {"indices": {"columns": ["symbol", "name", "price"],
                                                          "rows": [["^SOX", "費半", 11482.5]]}}
    assert "盤中新聞" in out["news_text"] and "昨天的新聞" not in out["news_text"]
    assert row["news_titles"] == ["甲", "乙"]          # 存檔用的列不能被改到
