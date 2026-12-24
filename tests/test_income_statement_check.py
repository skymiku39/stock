"""季報欄名校正與加減核對；樣本是 2026-12-24 證交所 OpenAPI 的 115Q3 原始列（仟元）。"""
from types import SimpleNamespace

import pytest

from bot.income_statement_check import checked_rows, problems, with_official_names

BASE = {"年度": "115", "季別": "3"}
FH_2882 = {**BASE, "公司代號": "2882", "利息淨收益": "238536483.00", "其他收益及費損淨額": "-2335881.00",
           "利息以外淨收益": "236200602.00", "淨收益": "8053759.00", "呆帳費用、承諾及保證責任準備提存": "41304270.00",
           "保險負債準備淨變動": "62443303.00", "營業費用": "124399270.00", "繼續營業單位稅前損益": "19040883.00",
           "繼續營業單位本期淨利（淨損）": "105358387.00", "停業單位損益": "", "本期稅後淨利（淨損）": "105358387.00",
           "基本每股盈餘（元）": "6.94"}
FH_2881 = {**BASE, "公司代號": "2881", "利息淨收益": "170698220.00", "其他收益及費損淨額": "72420106.00",
           "利息以外淨收益": "243118326.00", "淨收益": "9581887.00", "呆帳費用、承諾及保證責任準備提存": "24481711.00",
           "保險負債準備淨變動": "58444290.00", "營業費用": "150610438.00", "繼續營業單位稅前損益": "22765519.00",
           "繼續營業單位本期淨利（淨損）": "127844919.00", "本期稅後淨利（淨損）": "127844919.00", "基本每股盈餘（元）": "8.80"}
INS_2816 = {**BASE, "公司代號": "2816", "營業收入": "1527731.00", "營業成本": "1380306.00", "營業費用": "-350598.00",
            "營業利益（損失）": "2557439.00", "營業外收入及支出": "12343.00", "繼續營業單位稅前純益（純損）": "2569782.00",
            "所得稅費用（利益）": "307546.00", "繼續營業單位本期純益（純損）": "2262236.00", "本期淨利（淨損）": "2262236.00",
            "基本每股盈餘（元）": "10.12"}
BANK_2801 = {**BASE, "公司代號": "2801", "利息淨收益": "23481667.00", "利息以外淨損益": "15882278.00",
             "呆帳費用、承諾及保證責任準備提存": "2145002.00", "營業費用": "17127866.00",
             "繼續營業單位稅前淨利（淨損）": "20091077.00", "所得稅費用（利益）": "2721037.00",
             "繼續營業單位本期淨利（淨損）": "17370040.00", "本期淨利（淨損）": "17370040.00"}
BROKER_2855 = {**BASE, "公司代號": "2855", "收益": "25920959.00", "支出及費用": "14753628.00", "營業利益": "11167331.00",
               "營業外損益": "4771741.00", "稅前淨利（淨損）": "15939072.00", "所得稅費用（利益）": "1705831.00",
               "繼續營業單位本期淨利（淨損）": "14233241.00", "本期淨利（淨損）": "14233241.00"}
OTHER_2207 = {**BASE, "公司代號": "2207", "收入": "245656165.00", "支出": "220108825.00",
              "繼續營業單位稅前淨利（淨損）": "25547340.00", "所得稅費用（利益）": "4979873.00",
              "繼續營業單位本期淨利（淨損）": "20567467.00", "本期淨利（淨損）": "20567467.00"}


@pytest.mark.parametrize("raw, net, provision, insurance, expense, pretax, tax", [
    (FH_2882, "236200602.00", "8053759.00", "41304270.00", "62443303.00", "124399270.00", "19040883.00"),
    (FH_2881, "243118326.00", "9581887.00", "24481711.00", "58444290.00", "150610438.00", "22765519.00"),
])
def test_shifted_holding_company_columns_get_the_official_names(raw, net, provision, insurance, expense, pretax, tax):
    row = checked_rows([raw])[0]
    assert (row["淨收益"], row["呆帳費用、承諾及保證責任準備提存"], row["保險其他營業成本"], row["營業費用"],
            row["繼續營業單位稅前損益"], row["所得稅（費用）利益"]) == (net, provision, insurance, expense, pretax, tax)
    assert row["利息以外淨收益"] == raw["其他收益及費損淨額"] and "其他收益及費損淨額" not in row
    assert row["本期稅後淨利（淨損）"] == raw["本期稅後淨利（淨損）"]
    assert with_official_names(row) == row


def test_insurance_result_columns_are_not_called_revenue_and_cost():
    from bot.fundamentals_fetcher import _decumulate_quarterlies, _parse_quarterly_raw

    row = checked_rows([INS_2816])[0]
    assert row["保險服務結果"] == "1527731.00" and "營業收入" not in row
    item = _decumulate_quarterlies("2816", [_parse_quarterly_raw(row, "2816")])[0]
    assert item.revenue is None and item.gross_margin is None and item.eps == 10.12


def test_old_insurance_statement_keeps_its_names():
    old = {**INS_2816, "營業成本": "900000", "營業費用": "100000", "營業利益（損失）": "527731",
           "繼續營業單位稅前純益（純損）": "540074", "繼續營業單位本期純益（純損）": "232528"}
    assert checked_rows([old]) == [old]


@pytest.mark.parametrize("raw", [BANK_2801, BROKER_2855, OTHER_2207])
def test_correct_statements_pass_unchanged(raw):
    assert checked_rows([raw]) == [raw]


@pytest.mark.parametrize("raw, field", [
    (BANK_2801, "營業費用"), (BANK_2801, "所得稅費用（利益）"), (BROKER_2855, "收益"), (BROKER_2855, "營業外損益"),
    (OTHER_2207, "支出"), (FH_2882, "營業費用"), (INS_2816, "營業收入"),
])
def test_rows_that_do_not_add_up_are_withheld(raw, field):
    assert problems({**raw, field: "123"})
    assert checked_rows([{**raw, field: "123"}, OTHER_2207]) == [OTHER_2207]


def test_blank_columns_are_not_treated_as_errors():
    assert not problems({**OTHER_2207, "所得稅費用（利益）": "", "支出": "--"})


def test_research_input_and_database_replay_read_corrected_rows(tmp_path):
    import json

    from bot.fundamentals_research_batch import _raw_rows
    from bot.source_registry import SourceRegistry
    from bot.verified_research_batch import company_rows, ticker_rows

    broken = {**BANK_2801, "營業費用": "1"}
    content = json.dumps([FH_2882, broken], ensure_ascii=False).encode()
    with SourceRegistry(tmp_path) as registry:
        document = registry.register_document("quarterly_financials_twse_fh", content, suffix="json",
                                              url="https://openapi.twse.com.tw/v1/opendata/t187ap06_L_fh")
        rows = _raw_rows(tmp_path, registry.db.get_source_document(document.document_id))
    assert [r["公司代號"] for r in rows] == ["2882"] and rows[0]["繼續營業單位稅前損益"] == "124399270.00"
    source = SimpleNamespace(source="quarterly_financials_twse_fh", mime_type="")
    raw = company_rows(source, content)
    assert ticker_rows(source, raw, "2882") == rows and ticker_rows(source, raw, "2801") == []


def test_collect_keeps_the_newest_periods_even_when_old_years_were_fetched_later(tmp_path, monkeypatch):
    """舊年度比較晚回補時，近一年的季報不能被擠掉（去年同季是年增率的基準）。"""
    import json

    from bot import source_registry, verified_research_batch as batch

    quarters = [(y, q) for y in range(110, 116) for q in range(1, 5) if (y, q) <= (115, 3)]
    recent_first = sorted(quarters, key=lambda p: p[0] < 113)       # 113 年以後先抓，110～112 年最後才補
    with source_registry.SourceRegistry(tmp_path) as registry:
        for n, (year, quarter) in enumerate(recent_first):
            row = {**OTHER_2207, "年度": str(year), "季別": str(quarter)}
            document = registry.register_document("quarterly_financials_twse_mim", json.dumps([row], ensure_ascii=False).encode(),
                                                  suffix="json", url="https://openapi.twse.com.tw/v1/opendata/t187ap06_L_mim")
            registry.db.conn.execute("UPDATE source_documents SET retrieved_at=? WHERE document_id=?",
                                     (f"2026-11-{n + 1:02d}T00:00:00+08:00", document.document_id))
        registry.db.conn.commit()
    entries, excluded = batch.collect(tmp_path, ["2207"])
    got = sorted((int(e["row"]["年度"]), int(e["row"]["季別"])) for e in entries["2207"])
    assert got == quarters[-12:] and not excluded


def test_period_order_reads_every_notation():
    from bot.verified_research_batch import _period_order

    assert _period_order("11511") == _period_order("115/11") == (115, 11)
    assert _period_order("115Q3") > _period_order("114Q4") and _period_order("") == ()
