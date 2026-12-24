"""SEC 財報數據：公司停用的舊會計項目不能當成最新一期。"""
from bot.foreign_research_sources import select_facts


def _facts(**ends):
    def units(end):
        return {"units": {"USD": [{"val": 1, "end": end, "filed": end, "accn": "a", "start": end[:4] + "-01-01"}]}}
    return {"entityName": "X", "cik": 1, "facts": {"us-gaap": {k: units(v) for k, v in ends.items()}}}


SUBMISSIONS = {"filings": {"recent": {"accessionNumber": ["a"]}}}


def _concepts(facts):
    return {key[1] for key in select_facts(facts, SUBMISSIONS, "2026-12-24")}


def test_abandoned_concept_is_dropped_but_a_recent_one_is_kept():
    assert _concepts(_facts(SalesRevenueNet="2018-06-30", NetIncomeLoss="2026-09-30", Assets="2026-06-30")) == {
        "NetIncomeLoss", "Assets"}


def test_replacement_revenue_concept_wins_over_the_abandoned_one():
    facts = _facts(SalesRevenueNet="2018-06-30", RevenuesNetOfInterestExpense="2026-09-30", Assets="2026-09-30")
    assert _concepts(facts) == {"RevenuesNetOfInterestExpense", "Assets"}


def test_annual_only_filer_keeps_its_latest_year():
    assert _concepts(_facts(Revenues="2025-12-31", Assets="2025-12-31")) == {"Revenues", "Assets"}
