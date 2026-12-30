"""當沖模擬盤的部位大小（規則文件二之 6，2026-12-30）：第一筆 3 萬、單檔上限權益 20%、改版前後的紀錄分開。"""
from __future__ import annotations

import pytest

from bot.daytrade_paper import report, rules, smile
from bot.daytrade_paper.engine import Engine
from bot.daytrade_paper.store import DayStore, current_rows
from tests.test_daytrade_paper import DAY, NEXT, at, kinds, make_context, play, trades

LADDER = {"tiers": [[1.0, 1], [3.0, 2], [5.0, 3], [8.0, 4]], "base_lots": 1, "bottom_dca": True, "bottom_days": 20}


def test_first_entry_is_thirty_thousand_and_whole_lots_only():
    assert rules.RULES_VERSION == "102-frozen-2026-12-30"
    assert rules.lots_for(29.9) == 1 and rules.lots_for(14.9) == 2 and rules.lots_for(9.9) == 3
    assert rules.lots_for(30.0) == 0                     # 30 元一張含手續費超過 3 萬
    assert rules.lots_for(93.2, 100_000.0) == 1          # 指定預算時照指定的算


def test_the_worst_case_never_needs_more_than_the_account_has():
    # 同時最多 5 檔、每檔最多投入權益 20%：全部留倉、全部加到上限也剛好是全部本金，不會借錢
    assert rules.total_exposure_cap() <= 1.0
    assert rules.POSITION_BUDGET <= rules.CAPITAL * rules.SMILE_SINGLE_CAP_PCT


def quiet_entry(prev: float, low: float):
    """跌到 low 之後 5 分鐘沒有新低：S1 成立，下一筆成交進場。"""
    engine = Engine(make_context(prev=prev))
    events = play(engine, [("AAA", "09:00:00", prev), ("AAA", "09:10:00", low), ("AAA", "09:15:30", low + 0.1),
                           ("AAA", "09:15:35", low + 0.1)])
    return engine, events


def test_a_thirty_dollar_stock_is_bought_and_a_ninety_dollar_stock_is_not():
    engine, events = quiet_entry(30.0, 27.8)
    assert "entry" in kinds(events)
    assert trades(engine)["S1"][0]["shares"] == 1000 and trades(engine)["S1"][0]["cost"] < 30_000
    engine, events = quiet_entry(100.0, 92.5)
    cancelled = [e for e in events if e["kind"] == "entry_cancelled"]
    assert cancelled and {e["reason"] for e in cancelled} == {"cannot_afford_one_lot"}
    assert "3 萬買不起一張" == report.CANCEL["cannot_afford_one_lot"]


def carried(price: float = 20.0, books=("R1",)) -> dict:
    trade = {"id": f"{DAY}|AAA|S1|1", "date": DAY, "symbol": "AAA", "stability": "S1", "seq": 1,
             "entry_price": price, "shares": 1000, "cost": round(rules.buy_cost(price, 1000), 2), "books": list(books)}
    position = smile.new_position(trade, DAY, {"W1": False, "W2": False, "W3": None}, LADDER)
    smile.start_day(position)
    return position


def test_a_small_first_entry_leaves_room_for_the_ladder_until_the_cap():
    position = carried(20.0)
    events = smile.on_tick(position, at("09:01:00", NEXT), 18.9, 18.0)       # 跌 5.5%：三階，想加 1、2、3 張
    adds = [e["shares"] for e in events if e["kind"] == "smile_add"]
    assert adds == [1000, 2000, 1000]                                       # 第三階只剩 1 張的額度
    invested = sum(l["cost"] for l in position["B"]["lots"])
    assert 90_000 < invested <= rules.CAPITAL * rules.SMILE_SINGLE_CAP_PCT


def test_the_single_stock_cap_follows_the_book_equity_not_a_fixed_half_million():
    position = carried(20.0)
    lost = Engine(make_context(day=NEXT, prev=20.0), carry_in=[position], book_realized={"S1R1": -200_000.0})
    assert lost._carry_equity(lost.carried[0]) == 300_000.0
    play(lost, [("AAA", "09:01:00", 18.9)])
    invested = sum(l["cost"] for l in lost.carried[0]["B"]["lots"])
    assert invested <= 300_000.0 * rules.SMILE_SINGLE_CAP_PCT               # 上限 6 萬，不是 10 萬
    # 主帳沒收這一筆時，用持有它的帳本中最前面那一本
    other = Engine(make_context(day=NEXT, prev=20.0), carry_in=[carried(20.0, books=("R3",))],
                   book_realized={"S1R1": -200_000.0, "S1R3": -100_000.0})
    assert other._carry_equity(other.carried[0]) == 400_000.0


def final(store: DayStore, version: str, triggers=()):
    return store.save_final({"date": store.date, "rules_version": version, "triggers": list(triggers)}, [], {})


def test_a_rule_change_restarts_the_evaluation_clock_and_keeps_old_rows_apart(tmp_path):
    old, new = rules.PREVIOUS_RULES_VERSION, rules.RULES_VERSION
    final(DayStore(tmp_path, "2026-12-29"), old)
    state = final(DayStore(tmp_path, "2026-12-30"), old)
    assert state["first_date"] == "2026-12-29" and state["earlier_versions"] == []
    state = final(DayStore(tmp_path, "2026-12-31"), new)
    assert state["first_date"] == "2026-12-31" and state["rules_version"] == new
    assert state["earlier_versions"] == [{"rules_version": old, "first_date": "2026-12-29", "last_finished": "2026-12-30"}]
    assert final(DayStore(tmp_path, "2027-01-04"), new)["first_date"] == "2026-12-31"      # 同一版不再重來
    assert final(DayStore(tmp_path, "2026-12-31"), new)["first_date"] == "2026-12-31"      # 重複結算結果相同
    rows = [{"stability": "S1", "status": "closed", "books": ["R1"]},
            {"stability": "S1", "status": "closed", "books": ["R1"], "rules_version": new}]
    assert current_rows(rows) == rows[1:]
    text = "\n".join(report.evaluation_progress(tmp_path, DayStore(tmp_path, "2027-01-04").state()))
    assert f"規則版本 `{new}` 的紀錄起始日 2026-12-31，已結算 2 個交易日" in text
    assert f"改版前 `{old}`：2026-12-29～2026-12-30，不計入上表。" in text
