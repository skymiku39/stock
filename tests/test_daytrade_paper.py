"""當沖模擬盤（#105）：用合成的 tick 序列逐條驗證 docs/daytrade-rule-design.md 的規則分支。"""
from __future__ import annotations

import datetime as dt
import gzip
import json
from pathlib import Path

import pytest

from bot.daytrade_paper import feed, reasons, rules, runner, smile
from bot.daytrade_paper.engine import Engine
from bot.daytrade_paper.store import DayStore, EventLog, ledger_rows

DAY = "2026-12-24"
NEXT = "2026-12-25"
LADDER = {"tiers": [[1.0, 1], [3.0, 2], [5.0, 3], [8.0, 4]], "base_lots": 1, "bottom_dca": True, "bottom_days": 20}


@pytest.fixture(autouse=True)
def roomy_first_entry(monkeypatch):
    """這個檔的例子都用 93 元附近的股票檢查規則的機制，所以把第一筆預算放大到買得起一張。

    實際的第一筆預算（3 萬）與它帶來的行為在 tests/test_daytrade_paper_sizing.py。
    """
    monkeypatch.setattr(rules, "POSITION_BUDGET", 100_000.0)


def at(clock: str, day: str = DAY) -> dt.datetime:
    return dt.datetime.fromisoformat(f"{day}T{clock}")


def make_context(symbols=("AAA",), *, day: str = DAY, prev: float = 100.0, industry: str = "半導體", **market) -> dict:
    rows = {}
    for item in symbols:
        symbol, extra = (item, {}) if isinstance(item, str) else item
        rows[symbol] = {"prev_close": prev, "in_universe": True, "exclude_reason": None, "industry": industry,
                        "run5": -0.02, "run5_met": False, "alerts": [], "dividend_ok": True, **extra}
    base = {"prev_session": "2026-12-23", "prev_index_ret": -0.001, "prev_index_met": False, "w2_met": False,
            "support_period": True, "support_within_20": False}
    return {"date": day, "symbols": rows, "market": {**base, **market}, "ladder": LADDER,
            "universe_size": len(rows), "universe_covered": len(rows)}


def play(engine: Engine, ticks) -> list:
    events = []
    for symbol, clock, price in ticks:
        events += engine.on_tick(symbol, at(clock, engine.date), price)
    return events


def trades(engine: Engine, symbol: str = "AAA") -> dict:
    record = next(t for t in engine.records()["triggers"] if t["symbol"] == symbol)
    return {s: track["trades"] for s, track in record["stability"].items()}


def kinds(events) -> list:
    return [e["kind"] for e in events]


# 前一日收盤 100：觸發價 93.0、跌停 90.0、碰跌停 90.5；93 元附近 10 萬買 1 張
OPEN = ("AAA", "09:00:05", 99.0)
TRIGGER = ("AAA", "09:10:00", 93.0)


# ---------------------------------------------------------------- 價格與共同設定
def test_rule_prices_follow_the_frozen_document():
    assert rules.trigger_price(100.0) == 93.0
    assert rules.trigger_price(37.45) == 34.8               # 34.8285 向下取到 0.05
    assert rules.limit_down_price(100.0) == 90.0
    assert rules.limit_down_price(37.45) == 33.75           # 33.705 向上取到 0.05
    assert rules.touch_price(100.0) == pytest.approx(90.5)
    assert rules.up_tick(93.0) == 93.1 and rules.down_tick(93.0) == 92.9
    assert rules.down_tick(50.0) == 49.95 and rules.up_tick(49.95) == 50.0   # 升降單位交界
    assert rules.lots_for(93.2) == 1 and rules.lots_for(18.7) == 5 and rules.lots_for(101.0) == 0
    assert (rules.ENTRY_START, rules.ENTRY_END, rules.EXIT_TIME) == (dt.time(9, 5), dt.time(12, 30), dt.time(13, 15))
    assert [(b.code, b.max_positions, b.entries_per_symbol, b.loss_pct) for b in rules.RISK_BOOKS] == [
        ("R1", 5, 1, 0.02), ("R2", 3, 1, 0.015), ("R3", 5, 2, 0.03)]


def test_no_trigger_above_trigger_price():
    engine = Engine(make_context())
    events = play(engine, [OPEN, ("AAA", "09:30:00", 93.1), ("AAA", "13:30:00", 95.0)]) + engine.finish()
    assert "trigger" not in kinds(events) and engine.records()["triggers"] == []


def test_gap_open_below_trigger_counts_from_the_open():
    engine = Engine(make_context())
    events = play(engine, [("AAA", "09:00:07", 92.0), ("AAA", "09:02:00", 92.3), ("AAA", "09:05:30", 92.2)])
    trigger = next(e for e in events if e["kind"] == "trigger")
    assert trigger["gap"] is True and trigger["at"] == at("09:00:07").isoformat()
    # 09:00:07 之後 5 分鐘沒有新低，而且已經過了 09:05：S1 在 09:05:07 成立，下一筆 09:05:30 進場
    s1 = trades(engine)["S1"][0]
    assert s1["signal_at"] == at("09:05:07").isoformat() and s1["entry_at"] == at("09:05:30").isoformat()
    assert s1["entry_price"] == 92.3 and s1["stop_price"] == 91.9


# ---------------------------------------------------------------- S1／S2／S3
def test_s1_enters_after_five_quiet_minutes_and_exits_at_1315():
    engine = Engine(make_context())
    play(engine, [OPEN, TRIGGER, ("AAA", "09:12:00", 93.2), ("AAA", "09:15:30", 93.1)])
    got = trades(engine)
    assert got["S2"] == [] and got["S3"] == []                # 回升只有 0.2%
    s1 = got["S1"][0]
    assert s1["signal_at"] == at("09:15:00").isoformat()      # 最低點 09:10:00 + 5 分鐘
    assert s1["entry_price"] == 93.2 and s1["shares"] == 1000  # 下一筆成交 93.1 加一檔
    assert s1["low_at_entry"] == 93.0 and s1["stop_price"] == 92.9
    assert sorted(s1["books"]) == ["R1", "R2", "R3"]
    events = play(engine, [("AAA", "13:14:59", 94.0), ("AAA", "13:15:20", 94.0)]) + engine.finish()
    s1 = trades(engine)["S1"][0]
    assert s1["status"] == "closed" and s1["exit_reason"] == "time" and s1["exit_price"] == 93.9
    assert s1["exit_signal_at"] == at("13:15:00").isoformat() and s1["exit_at"] == at("13:15:20").isoformat()
    expected = 93.9 * 1000 * (1 - rules.FEE - rules.DAY_TAX) - 93.2 * 1000 * (1 + rules.FEE)
    assert s1["net"] == pytest.approx(expected, abs=0.01)
    assert engine.records()["books"]["S1R1"]["realized"] == pytest.approx(expected, abs=0.01)
    assert kinds(events).count("exit") == 1


def test_s1_never_holds_while_new_lows_keep_coming_and_not_after_1230():
    engine = Engine(make_context())
    falling = [("AAA", (at("11:50:00") + dt.timedelta(minutes=4 * i)).time().isoformat(), round(93.0 - 0.1 * i, 1))
               for i in range(10)]                                    # 11:50～12:26 每 4 分鐘一個新低
    play(engine, [OPEN] + falling)
    assert trades(engine)["S1"] == []
    # 最後一個新低在 12:27，5 分鐘後是 12:32，超過 12:30：不進場
    play(engine, [("AAA", "12:27:00", 92.0), ("AAA", "12:40:00", 92.1), ("AAA", "13:00:00", 92.2)])
    engine.finish()
    assert trades(engine)["S1"] == [] and trades(engine)["S2"] == []


def test_s2_needs_one_percent_rebound_and_two_minutes():
    # 回升 1.08% 但最低點才過 1 分鐘：還不算；滿 2 分鐘（09:12:00）成立，下一筆進場
    engine = Engine(make_context())
    play(engine, [OPEN, TRIGGER, ("AAA", "09:11:00", 94.0), ("AAA", "09:13:00", 94.0)])
    s2 = trades(engine)["S2"][0]
    assert s2["signal_at"] == at("09:12:00").isoformat() and s2["entry_price"] == 94.1
    assert s2["stop_price"] == 92.9
    assert trades(engine)["S1"] == [] and trades(engine)["S3"] == []
    # 滿 5 分鐘後 S1 成立；這時回升仍在，S3 同時成立
    play(engine, [("AAA", "09:16:00", 94.0)])
    got = trades(engine)
    assert got["S1"][0]["signal_at"] == at("09:15:00").isoformat()
    assert got["S3"][0]["signal_at"] == at("09:15:00").isoformat() and got["S3"][0]["entry_price"] == 94.1


def test_s2_signal_on_the_tick_that_completes_the_rebound_fills_on_the_next_tick():
    engine = Engine(make_context())
    play(engine, [OPEN, TRIGGER, ("AAA", "09:13:00", 93.9)])          # 0.97%：不到
    assert trades(engine)["S2"] == []
    events = play(engine, [("AAA", "09:13:30", 94.0), ("AAA", "09:13:40", 94.2)])
    signal = next(e for e in events if e["kind"] == "signal" and e["stability"] == "S2")
    assert signal["at"] == at("09:13:30").isoformat()
    assert trades(engine)["S2"][0]["entry_price"] == 94.3


def test_s3_requires_both_and_skips_when_rebound_is_gone():
    engine = Engine(make_context())
    # 5 分鐘沒新低但回升不到 1%：S1 進、S3 不進
    play(engine, [OPEN, TRIGGER, ("AAA", "09:14:00", 93.5), ("AAA", "09:15:10", 93.5)])
    assert len(trades(engine)["S1"]) == 1 and trades(engine)["S3"] == []
    # 之後回升到 1% 以上（S1 的狀態還在）：S3 在那一筆成立
    events = play(engine, [("AAA", "09:20:00", 94.0), ("AAA", "09:20:05", 94.0)])
    signal = next(e for e in events if e["kind"] == "signal" and e["stability"] == "S3")
    assert signal["at"] == at("09:20:00").isoformat() and len(trades(engine)["S3"]) == 1


def test_signals_before_0905_wait_for_the_entry_window():
    engine = Engine(make_context())
    play(engine, [("AAA", "09:00:01", 92.0), ("AAA", "09:02:30", 93.0), ("AAA", "09:04:00", 93.0)])
    assert trades(engine)["S2"] == []                               # 09:05 前不進場
    play(engine, [("AAA", "09:06:00", 93.0)])
    s2 = trades(engine)["S2"][0]
    assert s2["signal_at"] == at("09:05:00").isoformat() and s2["entry_at"] == at("09:06:00").isoformat()


# ---------------------------------------------------------------- 停損、再進場、碰跌停
def enter_s1(engine: Engine, symbol: str = "AAA", minute: int = 10) -> None:
    play(engine, [(symbol, "09:00:05", 99.0), (symbol, f"09:{minute:02d}:00", 93.0),
                  (symbol, f"09:{minute + 5:02d}:30", 93.1)])


def test_stop_when_price_breaks_the_low_before_entry():
    engine = Engine(make_context())
    enter_s1(engine)
    events = play(engine, [("AAA", "09:20:00", 93.0)])               # 等於低點：不算跌破
    assert "exit_signal" not in kinds(events)
    events = play(engine, [("AAA", "09:21:00", 92.9), ("AAA", "09:21:05", 92.5)])
    assert kinds(events)[:2] == ["exit_signal", "exit"]
    s1 = trades(engine)["S1"][0]
    assert s1["exit_reason"] == "stop" and s1["exit_price"] == 92.4 and s1["status"] == "closed"
    assert s1["net"] < 0


def test_second_entry_is_only_taken_by_r3():
    engine = Engine(make_context())
    enter_s1(engine)
    play(engine, [("AAA", "09:21:00", 92.9), ("AAA", "09:21:05", 92.5)])     # 停損出場，92.5 是新低
    play(engine, [("AAA", "09:26:10", 92.6)])                               # 09:21:05 + 5 分鐘後再止穩
    second = trades(engine)["S1"][1]
    assert second["seq"] == 2 and second["books"] == ["R3"]
    assert second["rejected"] == {"R1": "entries_per_symbol", "R2": "entries_per_symbol"}
    assert second["stop_price"] == 92.4
    # 第二筆也停損後，當天不再有第三筆
    play(engine, [("AAA", "09:30:00", 92.4), ("AAA", "09:30:05", 92.3), ("AAA", "09:40:00", 92.4)])
    assert len(trades(engine)["S1"]) == 2


def test_touching_limit_down_stops_new_entries_for_the_day():
    engine = Engine(make_context())
    play(engine, [OPEN, TRIGGER, ("AAA", "09:11:00", 90.5), ("AAA", "09:20:00", 92.0), ("AAA", "09:30:00", 92.5)])
    engine.finish()
    got = trades(engine)
    assert got["S1"] == [] and got["S2"] == [] and got["S3"] == []
    assert engine.records()["triggers"][0]["touched_limit_at"] == at("09:11:00").isoformat()


def test_pending_entry_is_cancelled_when_the_fill_tick_touches_limit_down():
    engine = Engine(make_context())
    events = play(engine, [OPEN, TRIGGER, ("AAA", "09:16:00", 90.4)])
    cancelled = next(e for e in events if e["kind"] == "entry_cancelled")
    assert cancelled["stability"] == "S1" and cancelled["reason"] == "limit_touch"
    assert trades(engine)["S1"] == []


def test_stock_too_expensive_for_one_lot_is_not_entered():
    engine = Engine(make_context(prev=120.0))                       # 觸發價 111.5，一張超過 10 萬
    events = play(engine, [("AAA", "09:00:05", 119.0), ("AAA", "09:10:00", 111.5), ("AAA", "09:15:30", 111.5),
                           ("AAA", "09:30:00", 111.5)])
    assert [e["reason"] for e in events if e["kind"] == "entry_cancelled"] == ["cannot_afford_one_lot"] * 1
    assert trades(engine)["S1"] == []


# ---------------------------------------------------------------- 13:15、賣不掉、留倉
def test_time_exit_without_a_later_tick_uses_the_last_price():
    engine = Engine(make_context())
    enter_s1(engine)
    play(engine, [("AAA", "12:50:00", 93.6)])
    events = engine.finish()
    s1 = trades(engine)["S1"][0]
    assert s1["status"] == "closed" and s1["exit_reason"] == "time" and s1["exit_basis"] == "last_price"
    assert s1["exit_price"] == 93.5 and kinds(events).count("exit") == 1


def test_sell_blocked_at_limit_down_then_filled_when_it_reopens():
    engine = Engine(make_context())
    enter_s1(engine)
    events = play(engine, [("AAA", "10:00:00", 92.0), ("AAA", "10:00:05", 90.0), ("AAA", "10:01:00", 90.0),
                           ("AAA", "10:30:00", 90.6)])
    assert kinds(events) == ["exit_signal", "sell_blocked", "exit"]
    s1 = trades(engine)["S1"][0]
    assert s1["sell_blocked"] == 2 and s1["exit_price"] == 90.5 and s1["status"] == "closed"


def carried_engine() -> Engine:
    engine = Engine(make_context())
    enter_s1(engine)
    play(engine, [("AAA", "10:00:00", 92.0), ("AAA", "10:00:05", 90.0), ("AAA", "13:20:00", 90.0),
                  ("AAA", "13:30:00", 90.0)])
    engine.finish()
    return engine


def test_first_signal_missed_by_a_full_book_is_not_replaced_by_the_second():
    engine = Engine(make_context(many(5) + ["AAA"]))
    ticks = []
    for name in many(5):
        ticks += [(name, "09:00:05", 99.0), (name, "09:10:00", 93.0), (name, "09:15:30", 93.2)]
    ticks += [("AAA", "09:00:06", 99.0), ("AAA", "09:20:00", 93.0), ("AAA", "09:25:30", 93.2),     # 五檔已滿，第 1 筆沒人收
              ("AAA", "09:26:00", 92.8), ("AAA", "09:26:10", 92.7),
              ("S00", "09:27:00", 92.5), ("S00", "09:27:10", 92.4),                               # 騰出名額
              ("AAA", "09:31:30", 92.9)]
    play(engine, sorted(ticks, key=lambda t: t[1]))
    first, second = trades(engine)["S1"]
    assert first["books"] == [] and second["seq"] == 2 and second["books"] == ["R3"]
    assert second["rejected"] == {"R1": "entries_per_symbol", "R2": "entries_per_symbol"}


def test_signal_before_1230_without_a_fill_by_then_is_cancelled():
    engine = Engine(make_context())
    play(engine, [OPEN, ("AAA", "12:24:00", 93.0), ("AAA", "12:30:01", 93.2), ("AAA", "12:40:00", 93.2)])
    track = engine.records()["triggers"][0]["stability"]["S1"]
    assert track["trades"] == [] and [c["reason"] for c in track["cancelled"]] == ["no_fill_before_entry_end"]
    engine = Engine(make_context())
    play(engine, [OPEN, ("AAA", "12:24:00", 93.0), ("AAA", "12:30:00", 93.2)])            # 剛好 12:30 還算
    assert len(trades(engine)["S1"]) == 1


def test_books_do_not_buy_a_symbol_they_still_carry():
    engine = Engine(make_context(["AAA"], day=NEXT, prev=90.0), carry_in=carried_engine().carry_out())
    play(engine, [("AAA", "09:00:05", 83.0), ("AAA", "09:06:00", 83.2)])
    got = trades(engine)["S1"]
    assert len(got) == 1 and got[0]["books"] == []                       # 樣本照記，帳本不收
    assert got[0]["rejected"] == dict.fromkeys(("R1", "R2", "R3"), "carried_symbol")


def test_carried_loss_is_marked_for_the_evaluation():
    engine = carried_engine()
    s1 = trades(engine)["S1"][0]
    expected = 90.0 * 1000 * (1 - rules.FEE - rules.FULL_TAX) - 93.2 * 1000 * (1 + rules.FEE)
    assert s1["net"] is None and s1["mark_net"] == pytest.approx(expected, abs=0.02)
    book = engine.records()["books"]["S1R1"]
    assert book["carry_unrealized"] == pytest.approx(expected, abs=0.02)
    assert book["equity_marked"] == pytest.approx(rules.CAPITAL + expected, abs=0.02)
    # 隔天沒有成交：沿用最後看到的價格，不會變回沒有虧損
    quiet = Engine(make_context(["AAA"], day=NEXT, prev=90.0), carry_in=engine.carry_out())
    quiet.finish()
    assert quiet.records()["books"]["S1R1"]["equity_marked"] == book["equity_marked"]


def test_locked_limit_down_until_close_is_carried_into_smile():
    engine = carried_engine()
    s1 = trades(engine)["S1"][0]
    assert s1["status"] == "carried" and s1["carried"] is True and s1["exit_price"] is None and s1["net"] is None
    out = engine.carry_out()
    assert len(out) == 1 and out[0]["symbol"] == "AAA" and sorted(out[0]["books"]) == ["R1", "R2", "R3"]
    assert out[0]["switch"] == {"W1": True, "W2": False, "W3": True}
    assert out[0]["A"]["shares"] == 1000 and out[0]["B"]["reference"] == 93.2
    books = engine.records()["books"]
    assert books["S1R1"]["open"] == [] and books["S1R1"]["carried_slots"] == 1 and books["S1R1"]["realized"] == 0
    assert engine.book_realized_out()["S1R1"] == 0


def test_time_exit_blocked_all_the_way_is_also_carried():
    engine = Engine(make_context())
    enter_s1(engine)                                                 # 進場後一路沒有跌破 92.9……
    play(engine, [("AAA", "13:14:00", 93.0), ("AAA", "13:15:30", 90.0), ("AAA", "13:30:00", 90.0)])
    engine.finish()                                                  # ……13:15 之後直接跳到跌停鎖死
    s1 = trades(engine)["S1"][0]
    assert s1["status"] == "carried" and s1["exit_reason"] == "time" and s1["sell_blocked"] == 2


def test_carried_position_next_day_both_smile_books():
    first = carried_engine()
    carry = first.carry_out()
    second = Engine(make_context(day=NEXT, prev=90.0), carry_in=carry, book_realized=first.book_realized_out())
    assert second.records()["books"]["S1R1"]["carried_slots"] == 1
    # 隔天續跌到 88：B 照階梯想加碼（跌 5.6%，三階），但單檔上限 20%（10 萬）已被原始部位用掉
    events = play(second, [("AAA", "09:00:10", 88.0)])
    skipped = [e for e in events if e["kind"] == "smile_add_skipped"]
    assert [e["reason"] for e in skipped] == ["dip_1%", "dip_3%", "dip_5%"]
    assert "smile_add" not in kinds(events)
    # 回到成本以上：兩本都在下一筆賣出，課 0.3%
    events = play(second, [("AAA", "10:00:00", 94.0), ("AAA", "10:00:05", 94.0)])
    exits = {e["variant"]: e for e in events if e["kind"] == "smile_exit"}
    assert set(exits) == {"A", "B"} and exits["A"]["price"] == 93.9
    expected = 93.9 * 1000 * (1 - rules.FEE - rules.FULL_TAX) - 93.2 * 1000 * (1 + rules.FEE)
    assert exits["A"]["net"] == pytest.approx(expected, abs=0.01)
    second.finish()
    assert second.carry_out() == []
    assert second.records()["books"]["S1R1"]["smile_realized"] == pytest.approx(expected, abs=0.01)
    assert second.book_realized_out()["S1R1"] == pytest.approx(expected, abs=0.01)
    assert second.records()["books"]["S1R1"]["carried_slots"] == 0


def test_smile_no_add_book_does_not_sell_below_cost_and_counts_sessions():
    carry = carried_engine().carry_out()
    second = Engine(make_context(day=NEXT, prev=90.0), carry_in=carry)
    events = play(second, [("AAA", "09:00:10", 93.2), ("AAA", "09:10:00", 93.3), ("AAA", "13:30:00", 93.3)])
    assert "smile_exit" not in kinds(events)                          # 93.3 扣稅費後還是虧
    second.finish()
    out = second.carry_out()
    assert len(out) == 1 and out[0]["sessions"] == 1
    assert Engine(make_context(day="2026-12-28", prev=93.3), carry_in=out).carried[0]["sessions"] == 2


def test_smile_ladder_adds_within_cap_and_stops_after_sixty_sessions():
    trade = {"id": f"{DAY}|AAA|S1|1", "date": DAY, "symbol": "AAA", "stability": "S1", "seq": 1,
             "entry_price": 20.0, "shares": 1000, "cost": round(rules.buy_cost(20.0, 1000), 2), "books": ["R1"]}
    position = smile.new_position(trade, DAY, {"W1": False, "W2": False, "W3": None}, LADDER)
    smile.start_day(position)
    events = smile.on_tick(position, at("09:01:00", NEXT), 19.3, 18.0)   # 跌 3.5%：第一、二階
    adds = [e for e in events if e["kind"] == "smile_add"]
    assert [(e["reason"], e["shares"], e["price"]) for e in adds] == [("dip_1%", 1000, 19.35), ("dip_3%", 2000, 19.35)]
    # 單檔上限 10 萬：已投入約 7.8 萬，第三階要 3 張只買得起 1 張
    events = smile.on_tick(position, at("09:05:00", NEXT), 18.9, 18.0)
    assert [(e["kind"], e.get("shares")) for e in events] == [("smile_add", 1000)]
    assert sum(l["cost"] for l in position["B"]["lots"]) <= rules.CAPITAL * rules.SMILE_SINGLE_CAP_PCT
    # 留倉滿 60 個交易日之後不再加碼
    position["sessions"] = 61
    assert smile.on_tick(position, at("09:10:00", NEXT), 18.0, 17.5) == []
    # B 要回到標準價（原進場價）而且整個部位有淨利才賣；A 在這之前不會動（還在成本以下）
    assert position["A"]["status"] == "open" and position["B"]["exit_signal_at"] is None
    smile.on_tick(position, at("11:00:00", NEXT), 20.2, 18.0)
    events = smile.on_tick(position, at("11:00:05", NEXT), 20.2, 18.0)
    assert {e["variant"] for e in events if e["kind"] == "smile_exit"} == {"A", "B"}
    assert position["B"]["net"] > position["A"]["net"] > 0


# ---------------------------------------------------------------- R1／R2／R3
def many(n: int) -> list:
    return [f"S{i:02d}" for i in range(n)]


def test_position_limits_differ_by_risk_book():
    names = many(6)
    engine = Engine(make_context(names))
    for i, name in enumerate(names):
        play(engine, [(name, "09:00:05", 99.0), (name, f"09:10:{i:02d}", 93.0), (name, f"09:15:{30 + i:02d}", 93.1)])
    taken = {name: trades(engine, name)["S1"][0] for name in names}
    assert [sorted(taken[n]["books"]) for n in names[:3]] == [["R1", "R2", "R3"]] * 3
    assert [sorted(taken[n]["books"]) for n in names[3:5]] == [["R1", "R3"]] * 2
    assert taken[names[5]]["books"] == [] and set(taken[names[5]]["rejected"].values()) == {"max_positions"}
    books = engine.records()["books"]
    assert (books["S1R1"]["accepted"], books["S1R2"]["accepted"], books["S1R3"]["accepted"]) == (5, 3, 5)
    assert books["S1R2"]["rejected"] == {"max_positions": 3}


def test_carried_positions_count_toward_the_position_limit():
    carry = carried_engine().carry_out()
    names = many(3)
    engine = Engine(make_context(names + ["AAA"], day=NEXT), carry_in=carry)
    for i, name in enumerate(names):
        play(engine, [(name, "09:00:05", 99.0), (name, f"09:10:{i:02d}", 93.0), (name, f"09:15:{30 + i:02d}", 93.1)])
    third = trades(engine, names[2])["S1"][0]
    assert "R2" not in third["books"] and third["rejected"]["R2"] == "max_positions"      # R2：留倉 1 + 2 檔就滿
    assert "R1" in third["books"]


def test_daily_loss_limit_halts_new_entries_per_book():
    names = many(6)
    engine = Engine(make_context(names))
    events = []
    for i, name in enumerate(names):                                  # 每檔進場後跳空停損，一筆賠約 2,500
        m = 10 + 8 * i
        events += play(engine, [(name, "09:00:05", 99.0), (name, f"09:{m:02d}:00", 93.0),
                                (name, f"09:{m + 5:02d}:30", 93.1), (name, f"09:{m + 6:02d}:00", 92.9),
                                (name, f"09:{m + 6:02d}:05", 91.0)])
    books = engine.records()["books"]
    one = trades(engine, names[0])["S1"][0]["net"]
    assert -2600 < one < -2400
    # R2 上限 7,500：第 3 筆之後停止；R1 上限 10,000：第 4 筆之後；R3 上限 15,000：第 6 筆之後
    assert books["S1R2"]["accepted"] == 3 and books["S1R2"]["halted_at"] is not None
    assert books["S1R1"]["accepted"] == 4 and books["S1R1"]["rejected"] == {"daily_loss_limit": 2}
    assert books["S1R3"]["accepted"] == 6 and books["S1R3"]["halted_at"] is not None
    assert trades(engine, names[4])["S1"][0]["books"] == ["R3"]
    halts = [e["book"] for e in events if e["kind"] == "halt"]
    assert halts.count("S1R1") == 1 and halts.count("S1R2") == 1
    assert books["S1R2"]["realized"] == pytest.approx(3 * one, abs=0.05)


def test_unrealized_loss_counts_toward_the_daily_limit():
    names = many(4)
    engine = Engine(make_context(names))
    for i, name in enumerate(names[:3]):
        play(engine, [(name, "09:00:05", 99.0), (name, f"09:10:{i:02d}", 93.0), (name, f"09:15:{30 + i:02d}", 93.1)])
    # 三檔都還沒停損（沒跌破 92.9），但 R2 的未實現加起來還不到 7,500
    assert engine.records()["books"]["S1R2"]["halted_at"] is None
    book = engine.books["S1R2"]
    book.realized = -7000.0                                           # 已實現加未實現一起算
    play(engine, [(names[0], "09:20:00", 93.0)])
    assert engine.books["S1R2"].halted_at is not None and engine.books["S1R1"].halted_at is None


# ---------------------------------------------------------------- 市場狀態與下跌原因（只記錄）
def test_open_breadth_and_market_flags_are_recorded_not_gating():
    names = many(10)
    engine = Engine(make_context(names, prev_index_met=True, prev_index_ret=-0.025, support_within_20=True))
    ticks = [(n, "09:00:05", 96.5 if i < 2 else 99.0) for i, n in enumerate(names)]       # 2/10 開盤跌 3% 以上
    ticks += [(names[0], "09:03:00", 93.0), (names[0], "09:06:00", 93.2), (names[0], "09:08:30", 93.2)]
    events = play(engine, ticks)
    breadth = next(e for e in events if e["kind"] == "open_breadth")
    assert (breadth["symbols"], breadth["down"], breadth["met"]) == (10, 2, True)
    record = engine.records()["triggers"][0]
    assert record["conditions"] == {"open_breadth": True, "prev_index": True, "run5": False, "run5_value": -0.02,
                                    "prev_index_value": -0.025}
    assert record["support_period"] is True and record["support_within_20"] is True
    assert len(trades(engine, names[0])["S1"]) == 1                    # 條件成立與否都照樣進場


def reason_of(engine: Engine, symbol: str) -> dict:
    return next(t for t in engine.records()["triggers"] if t["symbol"] == symbol)["reason"]


def test_reason_market_when_ten_percent_of_the_list_is_down_three_percent():
    names = many(10)
    engine = Engine(make_context(names))
    play(engine, [(n, "09:00:05", 99.0) for n in names] + [(names[1], "09:05:00", 96.9), (names[0], "09:06:00", 93.0)])
    reason = reason_of(engine, names[0])
    assert reason["category"] == "market" and reason["market_down"] == 2 and reason["market_symbols"] == 10


def test_reason_industry_needs_five_peers_and_thirty_percent():
    semis, others = [f"C{i}" for i in range(5)], [f"O{i:02d}" for i in range(26)]
    context = make_context([(s, {"industry": "半導體"}) for s in semis] + [(o, {"industry": "航運"}) for o in others])
    engine = Engine(context)
    play(engine, [(n, "09:00:05", 99.0) for n in semis + others]
         + [(semis[1], "09:05:00", 96.0), (semis[0], "09:06:00", 93.0)])
    reason = reason_of(engine, semis[0])                              # 全市場 2/31 = 6.5%，同產業 2/5 = 40%
    assert reason["category"] == "industry" and reason["industry_symbols"] == 5 and reason["industry_down"] == 2
    # 同產業只有 4 檔時不判斷產業
    few = make_context([(s, {"industry": "半導體"}) for s in semis[:4]] + [(o, {"industry": "航運"}) for o in others])
    engine = Engine(few)
    play(engine, [(n, "09:00:05", 99.0) for n in semis[:4] + others]
         + [(semis[1], "09:05:00", 96.0), (semis[0], "09:06:00", 93.0)])
    assert reason_of(engine, semis[0])["category"] == "stock_news_unavailable"


def test_reason_for_single_stock_depends_on_news_and_alerts():
    names = many(30)

    def run(news=None, alerts=()):
        context = make_context([(names[0], {"alerts": list(alerts)})] + names[1:])
        engine = Engine(context, news_lookup=news)
        play(engine, [(n, "09:00:05", 99.0) for n in names] + [(names[0], "09:06:00", 93.0)])
        return reason_of(engine, names[0])

    assert run()["category"] == "stock_news_unavailable"              # 預設：重大訊息資料不可用
    assert run(alerts=["注意股 2026-12-23"])["category"] == "stock_news"
    assert run(news=lambda s, t: {"status": "available", "items": []})["category"] == "stock_unknown"
    hit = run(news=lambda s, t: {"status": "partial", "items": [{"title": "下修財測", "url": "u"}]})
    assert hit["category"] == "stock_news" and hit["news_items"][0]["title"] == "下修財測"

    def broken(symbol, moment):
        raise RuntimeError("boom")
    assert run(news=broken)["category"] == "stock_news_unavailable"   # 查消息出錯不影響記帳


def test_symbols_outside_the_list_and_reference_mismatch_are_not_traded():
    context = make_context([("AAA", {}), ("BBB", {"in_universe": False, "exclude_reason": "disposal"})])
    engine = Engine(context)
    events = play(engine, [("BBB", "09:00:05", 92.0), ("BBB", "09:10:00", 92.5), ("ZZZ", "09:00:05", 10.0)])
    events += engine.on_tick("AAA", at("09:00:05"), 92.0, reference=98.0)    # 除權息：參考價不是前一日收盤
    events += engine.on_tick("AAA", at("09:10:00"), 92.0, reference=98.0)
    assert [e["kind"] for e in events if e["kind"] != "open_breadth"] == ["excluded"]
    assert engine.records()["triggers"] == [] and engine.ignored["unknown_symbol"] == 1
    assert engine.symbols["AAA"].limit_down == rules.limit_down_price(98.0)


def test_other_dates_and_pre_open_ticks_are_ignored():
    engine = Engine(make_context())
    assert engine.on_tick("AAA", at("09:10:00", NEXT), 92.0) == []
    assert engine.on_tick("AAA", at("08:59:59"), 92.0) == []
    assert engine.ignored["other_date"] == 1 and engine.ignored["before_open"] == 1


# ---------------------------------------------------------------- 模型摘要：快取與每日上限
class FakeClient:
    def __init__(self, reply=None, fail=False):
        self.prompts, self.reply, self.fail = [], reply, fail

    def generate(self, prompt):
        self.prompts.append(prompt)
        if self.fail:
            raise RuntimeError("network")
        text = self.reply or '{"reason": "下修財測", "source_url": "https://x/1", "bearish_type": "財報／營收"}'
        return text, {"model": "fake", "usage": {"input_tokens": 10}}


def trigger_record(symbol: str, category: str = "stock_news", clock: str = "09:10:00", items=None) -> dict:
    news = [{"title": "某公司下修財測", "url": "https://x/1", "seen": f"{DAY}T08:00:00"}] if items is None else items
    return {"id": f"{DAY}|{symbol}|trigger", "date": DAY, "symbol": symbol, "triggered_at": at(clock).isoformat(),
            "prev_close": 100.0, "tick_price": 93.0,
            "reason": {"category": category, "market_share": 0.02, "market_down": 1, "market_symbols": 50,
                       "industry": "半導體", "industry_share": 0.1, "industry_down": 1, "industry_symbols": 10,
                       "alerts": [], "news_items": news}}


def test_model_summary_is_off_by_default_and_never_calls(tmp_path):
    client = FakeClient()
    summarizer = reasons.ReasonSummarizer(tmp_path / "s.json", DAY, client=client)
    assert summarizer.summarize(trigger_record("AAA")) == {"status": "disabled"}
    assert client.prompts == [] and not (tmp_path / "s.json").exists()
    assert runner.DEFAULTS["model_summary"] is False


def test_model_summary_once_per_symbol_and_cached_on_disk(tmp_path):
    client = FakeClient()
    path = tmp_path / "s.json"
    summarizer = reasons.ReasonSummarizer(path, DAY, client=client, enabled=True)
    first = summarizer.summarize(trigger_record("AAA"))
    assert first["status"] == "ok" and first["bearish_type"] == "財報／營收" and first["source_url"] == "https://x/1"
    assert summarizer.summarize(trigger_record("AAA", clock="11:00:00")) == first
    assert len(client.prompts) == 1 and "某公司下修財測" in client.prompts[0]
    again = reasons.ReasonSummarizer(path, DAY, client=client, enabled=True)       # 重啟後沿用快取
    assert again.summarize(trigger_record("AAA")) == first and again.calls == 1 and len(client.prompts) == 1
    other_day = reasons.ReasonSummarizer(path, NEXT, client=client, enabled=True)   # 隔天重新計數
    assert other_day.calls == 0 and other_day.items == {}


def test_market_reason_is_queried_once_and_shared(tmp_path):
    class News:
        def headlines(self, moment):
            return [{"title": "美股重挫", "url": "https://x/m", "seen": f"{DAY}T07:00:00"}]
    client = FakeClient('```json\n{"reason": "美股重挫", "source_url": "", "bearish_type": "亂寫"}\n```')
    summarizer = reasons.ReasonSummarizer(tmp_path / "s.json", DAY, client=client, enabled=True, news=News())
    a = summarizer.summarize(trigger_record("AAA", "market"))
    b = summarizer.summarize(trigger_record("BBB", "market"))
    assert a == b and len(client.prompts) == 1 and "美股重挫" in client.prompts[0]
    assert a["bearish_type"] == "沒有找到" and a["bearish_type_raw"] == "亂寫"     # 不在固定選項裡
    assert summarizer.get(trigger_record("CCC", "market")) == a


def test_model_summary_daily_cap_marks_the_rest_not_queried(tmp_path):
    client = FakeClient()
    summarizer = reasons.ReasonSummarizer(tmp_path / "s.json", DAY, client=client, enabled=True)
    results = [summarizer.summarize(trigger_record(f"S{i:02d}")) for i in range(33)]
    assert len(client.prompts) == rules.MODEL_DAILY_CALLS == 30
    assert [r["status"] for r in results[30:]] == ["not_queried"] * 3
    assert summarizer.summarize(trigger_record("S31"))["status"] == "not_queried"   # 不補查
    assert len(client.prompts) == 30


def test_model_summary_failure_counts_and_is_not_retried_and_no_material_costs_nothing(tmp_path):
    client = FakeClient(fail=True)
    summarizer = reasons.ReasonSummarizer(tmp_path / "s.json", DAY, client=client, enabled=True)
    assert summarizer.summarize(trigger_record("AAA"))["status"] == "error"
    assert summarizer.summarize(trigger_record("AAA"))["status"] == "error"
    assert len(client.prompts) == 1 and summarizer.calls == 1
    assert summarizer.summarize(trigger_record("BBB", items=[]))["status"] == "no_material"
    assert len(client.prompts) == 1 and summarizer.calls == 1
    assert reasons.parse_reply("不是 JSON") is None


def test_local_news_only_sees_items_already_received(tmp_path):
    folder = tmp_path / "data" / "news"
    folder.mkdir(parents=True)
    items = [
        {"title": "昨天盤中", "url": "u0", "first_seen_at": "2026-12-23T10:00:00+08:00", "related_tickers": '["AAA"]'},
        {"title": "昨天收盤後", "url": "u1", "first_seen_at": "2026-12-23T18:00:00+08:00", "related_tickers": '["AAA"]'},
        {"title": "別檔", "url": "u2", "first_seen_at": "2026-12-23T19:00:00+08:00", "related_tickers": '["BBB"]'}]
    (folder / "rss_2026-12-23.json").write_text(json.dumps({"items": items}, ensure_ascii=False), encoding="utf-8")
    today = [{"title": "今天早上", "url": "u3", "first_seen_at": f"{DAY}T08:10:00+08:00", "related_tickers": ["AAA"]},
             {"title": "今天下午才出現", "url": "u4", "first_seen_at": f"{DAY}T14:00:00+08:00", "related_tickers": ["AAA"]}]
    (folder / f"rss_{DAY}.json").write_text(json.dumps({"items": today}, ensure_ascii=False), encoding="utf-8")
    news = reasons.LocalNews(tmp_path, "2026-12-23")
    found = news("AAA", at("09:30:00"))
    assert [i["title"] for i in found["items"]] == ["昨天收盤後", "今天早上"]
    assert found["status"] == "partial" and found["sources"] == {"rss": "available", "material_news": "unavailable"}
    assert [i["title"] for i in news.headlines(at("09:30:00"))] == ["今天早上", "別檔", "昨天收盤後"]
    with_material = reasons.LocalNews(tmp_path, "2026-12-23", material=lambda s, t: {
        "status": "available", "items": [{"title": "重大訊息", "url": "m"}]})
    found = with_material("CCC", at("09:30:00"))
    assert found["status"] == "available" and found["items"] == [{"source": "material_news", "title": "重大訊息", "url": "m"}]
    assert reasons.LocalNews(tmp_path / "none", "2026-12-23")("AAA", at("09:30:00"))["status"] == "unavailable"


# ---------------------------------------------------------------- tick 存檔讀取
def tick_line(symbol: str, clock: str, price: float, *, day: str = DAY, prev: float = 100.0, kind: str = "tick",
              simtrade: bool = False, odd: bool = False) -> str:
    payload = {"code": symbol, "datetime": f"{day} {clock}.000000", "simtrade": simtrade, "intraday_odd": odd,
               "suspend": False}
    if kind == "tick":
        payload.update(close=str(price), volume=3, price_chg=str(round(price - prev, 2)))
    else:
        payload.update(bid_price=[str(price)], bid_volume=[1], ask_price=[str(price + 0.1)], ask_volume=[1])
    return json.dumps({"kind": kind, "received_at": f"{day}T{clock}.100000+08:00", "payload": payload})


def write_ticks(root: Path, rows, *, day: str = DAY, prev: float = 100.0, packed: bool = False) -> None:
    folder = root / "data" / "ticks" / day
    folder.mkdir(parents=True, exist_ok=True)
    by_symbol = {}
    for symbol, clock, price in rows:
        by_symbol.setdefault(symbol, []).append(tick_line(symbol, clock, price, day=day, prev=prev))
    for symbol, lines in by_symbol.items():
        text = "\n".join(lines) + "\n"
        if packed:
            with gzip.open(folder / f"{symbol}.jsonl.gz", "wt", encoding="utf-8") as handle:
                handle.write(text)
        else:
            with (folder / f"{symbol}.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(text)


def test_feed_parses_only_regular_board_lot_trades():
    tick = feed.parse_line(tick_line("AAA", "09:10:00", 93.0))
    assert (tick.symbol, tick.at, tick.price, tick.reference) == ("AAA", at("09:10:00"), 93.0, 100.0)
    assert feed.parse_line(tick_line("AAA", "08:59:00", 93.0, simtrade=True)) is None
    assert feed.parse_line(tick_line("AAA", "09:10:00", 93.0, odd=True)) is None
    assert feed.parse_line(tick_line("AAA", "09:10:00", 93.0, kind="bidask")) is None
    assert feed.parse_line('{"kind": "tick", "payload": {"code": "AAA", "close": "9') is None


def test_read_day_merges_symbols_in_time_order_including_gz(tmp_path):
    write_ticks(tmp_path, [("AAA", "09:00:05", 99.0), ("AAA", "09:10:00", 93.0)])
    write_ticks(tmp_path, [("BBB", "09:05:00", 98.0)], packed=True)
    ticks = feed.read_day(tmp_path, DAY)
    assert [(t.symbol, t.at.time().isoformat()) for t in ticks] == [
        ("AAA", "09:00:05"), ("BBB", "09:05:00"), ("AAA", "09:10:00")]
    assert feed.day_symbols(tmp_path, DAY) == ["AAA", "BBB"]


def test_tailer_reads_appended_lines_and_keeps_partial_ones(tmp_path):
    tailer = feed.Tailer(tmp_path, DAY)
    assert tailer.poll() == []
    write_ticks(tmp_path, [("AAA", "09:00:05", 99.0)])
    assert [t.price for t in tailer.poll()] == [99.0] and tailer.poll() == []
    path = tmp_path / "data" / "ticks" / DAY / "AAA.jsonl"
    line = tick_line("AAA", "09:10:00", 93.0)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line[:40])                                       # 寫到一半
    assert tailer.poll() == []
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line[40:] + "\n")
    got = tailer.poll()
    assert [(t.price, t.order) for t in got] == [(93.0, 1)]


# ---------------------------------------------------------------- 存檔、重啟接續、每日對帳
SCRIPT = [("AAA", "09:00:05", 99.0), ("BBB", "09:00:06", 99.0), ("AAA", "09:10:00", 93.0), ("BBB", "09:12:00", 93.0),
          ("AAA", "09:15:30", 93.1), ("BBB", "09:17:30", 93.1), ("AAA", "09:21:00", 92.9), ("AAA", "09:21:05", 92.5),
          ("BBB", "10:00:00", 92.0), ("BBB", "10:00:05", 90.0), ("AAA", "13:20:00", 93.0), ("BBB", "13:30:00", 90.0)]


def no_news(symbol, moment):
    return {"status": "unavailable", "items": []}


def test_event_log_never_writes_the_same_id_twice(tmp_path):
    log = EventLog(tmp_path / "e.jsonl", tmp_path / "d.jsonl")
    assert len(log.write([{"id": "a", "kind": "x", "v": 1}, {"id": "b", "kind": "x", "v": 2}], "t1")) == 2
    log = EventLog(tmp_path / "e.jsonl", tmp_path / "d.jsonl")           # 重啟
    assert log.write([{"id": "a", "kind": "x", "v": 1}], "t2") == []
    assert log.write([{"id": "b", "kind": "x", "v": 3}], "t2") == [] and log.conflicts == 1
    assert log.write([{"id": "b", "kind": "x", "v": 3}], "t3") == [] and log.conflicts == 1
    lines = (tmp_path / "e.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 and json.loads(lines[1])["v"] == 2             # 已記的不覆蓋
    clash = json.loads((tmp_path / "d.jsonl").read_text(encoding="utf-8"))
    assert clash["recorded"]["v"] == 2 and clash["recomputed"]["v"] == 3


def test_replay_writes_ledger_report_and_carry_state(tmp_path):
    write_ticks(tmp_path, SCRIPT)
    base = tmp_path / "out"
    result = runner.run_replay(tmp_path, DAY, base, context=make_context(["AAA", "BBB"]), news=no_news)
    assert result["triggers"] == 2 and result["orders_sent"] == 0
    # AAA：進場後停損；之後再止穩（09:26:05），但下一筆成交已經是 13:20，不進場。BBB：停損賣不掉，留倉
    assert result["stability"]["S1"] == {"established": 2, "trades": 2, "closed": 1, "carried": 1, "cancelled": 1,
                                         "net": result["stability"]["S1"]["net"]}
    state = json.loads((base / "state.json").read_text(encoding="utf-8"))
    assert state["last_finished"] == DAY and [c["symbol"] for c in state["carries"]] == ["BBB"]
    rows = ledger_rows(base)
    assert sorted((r["symbol"], r["stability"], r["status"]) for r in rows) == [
        ("AAA", "S1", "closed"), ("BBB", "S1", "carried")]
    assert all("conditions" in r and "reason_category" in r for r in rows)
    record = json.loads((base / DAY / "records.json").read_text(encoding="utf-8"))
    trigger = record["triggers"][0]
    for field in ("triggered_at", "stability", "conditions", "support_period", "reason"):      # 規則文件三的欄位
        assert field in trigger
    assert trigger["reason"]["model"] == {"status": "disabled"}
    trade = trigger["stability"]["S1"]["trades"][0]
    for field in ("signal_at", "entry_price", "stop_price", "exit_at", "exit_reason", "carried"):
        assert field in trade
    text = (base / DAY / "report.md").read_text(encoding="utf-8")
    assert "賣不掉、留倉" in text and "S1R1（主）" in text and "送出的委託 0 筆" in text
    # 隔天：留倉接續，佔 R 帳的部位
    write_ticks(tmp_path, [("BBB", "09:00:05", 89.0), ("BBB", "13:30:00", 89.5)], day=NEXT, prev=90.0)
    runner.run_replay(tmp_path, NEXT, base, context=make_context(["AAA", "BBB"], day=NEXT, prev=90.0), news=no_news)
    record = json.loads((base / NEXT / "records.json").read_text(encoding="utf-8"))
    assert record["books"]["S1R1"]["carried_slots"] == 1 and record["carries"][0]["sessions"] == 1
    assert record["carries"][0]["A"]["unrealized"] < 0
    assert json.loads((base / "state.json").read_text(encoding="utf-8"))["days"] == [DAY, NEXT]
    # 已經結算過的日子不能在同一個資料夾裡從頭再算一次起點
    (base / DAY / "carry_in.json").unlink()
    with pytest.raises(RuntimeError, match="已經結算到"):
        DayStore(base, DAY).carry_in()


def test_restart_mid_session_continues_without_duplicate_records(tmp_path):
    write_ticks(tmp_path, SCRIPT)
    context = make_context(["AAA", "BBB"])
    whole = tmp_path / "whole"
    runner.run_replay(tmp_path, DAY, whole, context=context, news=no_news)
    expected = [json.loads(l) for l in (whole / DAY / "events.jsonl").read_text(encoding="utf-8").splitlines()]

    base = tmp_path / "live"
    first = runner.Session(tmp_path, DAY, base, context=context, news=no_news, stamp=lambda: "run1")
    ticks = feed.read_day(tmp_path, DAY)
    for tick in ticks[:8]:                                            # 跑到一半行程被砍：沒有結算
        first.feed(tick)
    written = (base / DAY / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert 0 < len(written) < len(expected) and not (base / "state.json").exists()

    second = runner.Session(tmp_path, DAY, base, context=context, news=no_news, stamp=lambda: "run2")
    for tick in ticks:                                                # 重啟：從今天的存檔開頭重建
        second.feed(tick)
    records = second.finalize()
    rows = [json.loads(l) for l in (base / DAY / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len({r["id"] for r in rows}) == len(rows) == len(expected)
    assert [r["id"] for r in rows] == [e["id"] for e in expected]
    assert {r["recorded_at"] for r in rows[:len(written)]} == {"run1"}   # 第一次記的那些沒有被重寫
    assert {r["recorded_at"] for r in rows[len(written):]} == {"run2"}
    assert records["discrepancies"] == 0 and not (base / DAY / "discrepancies.jsonl").exists()
    assert len(ledger_rows(base)) == 2
    again = runner.Session(tmp_path, DAY, base, context=context, news=no_news)   # 結算後再跑一次也一樣
    for tick in ticks:
        again.feed(tick)
    again.finalize()
    assert len((base / DAY / "events.jsonl").read_text(encoding="utf-8").splitlines()) == len(expected)
    assert len(ledger_rows(base)) == 2
    assert json.loads((base / "state.json").read_text(encoding="utf-8"))["days"] == [DAY]


def crash_without_settling(root: Path, base: Path) -> None:
    write_ticks(root, SCRIPT)
    session = runner.Session(root, DAY, base, context=make_context(["AAA", "BBB"]), news=no_news)
    for tick in feed.read_day(root, DAY):
        session.feed(tick)


def test_an_unsettled_day_blocks_the_next_one_until_it_is_replayed(tmp_path):
    base = tmp_path / "out"
    crash_without_settling(tmp_path, base)
    write_ticks(tmp_path, [("BBB", "09:00:05", 89.0), ("BBB", "13:30:00", 89.5)], day=NEXT, prev=90.0)
    after = make_context(["AAA", "BBB"], day=NEXT, prev=90.0)
    with pytest.raises(RuntimeError, match="沒有結算"):
        runner.run_replay(tmp_path, NEXT, base, context=after, news=no_news)
    runner.run_replay(tmp_path, DAY, base, news=no_news)
    runner.run_replay(tmp_path, NEXT, base, context=after, news=no_news)
    state = json.loads((base / "state.json").read_text(encoding="utf-8"))
    assert state["days"] == [DAY, NEXT] and [c["symbol"] for c in state["carries"]] == ["BBB"]
    assert state["book_realized"]["S1R1"] < 0


def test_an_old_unsettled_day_cannot_be_settled_after_later_days(tmp_path):
    base = tmp_path / "out"
    crash_without_settling(tmp_path, base)
    (base / "state.json").write_text(json.dumps({"last_finished": NEXT, "days": [NEXT]}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="當時沒有結算"):
        DayStore(base, DAY).carry_in()


def test_live_mode_settles_a_crashed_day_first(tmp_path):
    base = tmp_path / "data" / "daytrade_paper"
    crash_without_settling(tmp_path, base)
    write_ticks(tmp_path, [("BBB", "09:00:05", 89.0), ("BBB", "13:30:00", 89.5)], day=NEXT, prev=90.0)
    clock = Clock(f"{NEXT}T13:39:00")
    result = runner.run_live(tmp_path, now=clock, sleep=clock.sleep, poll_seconds=30, base=base, news=no_news,
                             context=make_context(["AAA", "BBB"], day=NEXT, prev=90.0))
    state = json.loads((base / "state.json").read_text(encoding="utf-8"))
    assert result["settled_late"] == [DAY] and state["days"] == [DAY, NEXT]
    assert [c["symbol"] for c in state["carries"]] == ["BBB"] and len(ledger_rows(base)) == 2


def test_trades_are_marked_when_ticks_were_lost_or_late(tmp_path):
    from bot.daytrade_paper import quality

    def line(clock, price, volume, total, delay=0.1):
        moment = at(clock)
        return json.dumps({"kind": "tick", "received_at": (moment + dt.timedelta(seconds=delay)).isoformat() + "+08:00",
                           "payload": {"code": "AAA", "datetime": moment.isoformat(sep=" "), "simtrade": False,
                                       "intraday_odd": False, "close": str(price), "volume": volume,
                                       "total_volume": total, "price_chg": str(price - 100)}})

    def run(name, lines):
        root = tmp_path / name
        folder = root / "data" / "ticks" / DAY
        folder.mkdir(parents=True)
        (folder / "AAA.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        runner.run_replay(root, DAY, root / "out", context=make_context(), news=no_news)
        record = json.loads((root / "out" / DAY / "records.json").read_text(encoding="utf-8"))["triggers"][0]
        return record, ledger_rows(root / "out")[0], (root / "out" / DAY / "report.md").read_text(encoding="utf-8")

    start = [line("09:00:05", 99.0, 5, 5), line("09:10:00", 93.0, 5, 10), line("09:15:30", 93.2, 5, 15)]
    stop = [line("10:00:00", 92.8, 5, 20), line("10:00:05", 92.7, 5, 25)]
    record, trade, text = run("clean", start + stop)
    assert record["data_quality"]["gaps"] == [] and (trade["data_gap"], trade["data_late"]) == (False, False)
    assert "沒有發現缺漏" in text
    # 出場之後才漏的不影響這一筆；整天的數字照列
    record, trade, _ = run("after", start + stop + [line("11:00:00", 92.9, 5, 30), line("11:30:00", 92.9, 5, 65)])
    assert record["data_quality"]["lost_volume"] == 30 and trade["data_gap"] is False
    # 持有中漏了 7 張、一筆晚到 42 秒
    record, trade, text = run("bad", start + [line("10:00:00", 92.8, 5, 27, 42.0), line("10:00:05", 92.7, 5, 32)])
    assert record["data_quality"]["gaps"] == [
        {"after": at("09:15:30").isoformat(), "before": at("10:00:00").isoformat(), "lost_volume": 7.0}]
    assert (trade["data_gap"], trade["data_late"]) == (True, True) and "資料有缺漏" in text and "最多晚 42.0 秒" in text
    # 開盤第一筆之前就漏掉的也算；沒有累計量的舊格式不誤報
    assert quality.assess([line("09:00:05", 99.0, 5, 9)])["gaps"][0]["after"] is None
    assert quality.assess([line("09:00:05", 99.0, 5, None)])["gaps"] == []


class Clock:
    def __init__(self, start: str):
        self.now = dt.datetime.fromisoformat(start).replace(tzinfo=dt.timezone(dt.timedelta(hours=8)))

    def __call__(self):
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += dt.timedelta(seconds=seconds)


def test_live_mode_tails_the_archive_finalizes_and_reconciles(tmp_path):
    write_ticks(tmp_path, SCRIPT[:8])
    clock = Clock(f"{DAY}T09:30:00")
    appended = []

    def sleep(seconds):
        clock.sleep(seconds)
        if not appended and clock.now.time() >= dt.time(13, 31):      # 盤中後來才寫進存檔的 tick
            write_ticks(tmp_path, SCRIPT[8:])
            appended.append(True)

    base = tmp_path / "data" / "daytrade_paper"
    kwargs = dict(now=clock, sleep=sleep, poll_seconds=600, lag_seconds=3, base=base,
                  context=make_context(["AAA", "BBB"]), news=no_news)
    result = runner.run_live(tmp_path, **kwargs)
    assert appended and result["triggers"] == 2 and result["orders_sent"] == 0
    assert result["stability"]["S1"]["carried"] == 1
    assert result["replay_check"]["match"] is True and result["replay_check"]["difference_count"] == 0
    assert result["replay_check"]["ticks_live"] == result["replay_check"]["ticks_replayed"] == len(SCRIPT)
    status = json.loads((base / "status.json").read_text(encoding="utf-8"))
    assert status["note"] == "已結算" and status["orders_sent"] == 0
    assert "全部相同" in (base / DAY / "report.md").read_text(encoding="utf-8")
    lines = (base / DAY / "events.jsonl").read_text(encoding="utf-8").splitlines()
    # 結算後排程器又派了一次：直接結束，不重算、不重複記帳
    clock.now = clock.now.replace(hour=13, minute=50)
    again = runner.run_live(tmp_path, **kwargs)
    assert again["skipped"] == "今天已經結算過"
    assert (base / DAY / "events.jsonl").read_text(encoding="utf-8").splitlines() == lines
    assert len(ledger_rows(base)) == 2


def test_live_mode_without_any_tick_file_does_not_finalize(tmp_path):
    clock = Clock(f"{DAY}T13:39:00")
    base = tmp_path / "data" / "daytrade_paper"
    result = runner.run_live(tmp_path, now=clock, sleep=clock.sleep, poll_seconds=30, base=base,
                             context=make_context(), news=no_news)
    assert "skipped" in result and not (base / "state.json").exists()


def test_replay_check_reports_differences(tmp_path):
    write_ticks(tmp_path, SCRIPT)
    session = runner.Session(tmp_path, DAY, tmp_path / "b", context=make_context(["AAA", "BBB"]), news=no_news)
    for tick in feed.read_day(tmp_path, DAY)[:9]:                     # 即時只處理到一部分就結算
        session.feed(tick)
    records = session.finalize()
    check = runner.replay_check(session, records)
    assert check["match"] is False and check["difference_count"] > 0 and check["ticks_replayed"] == len(SCRIPT)


# ---------------------------------------------------------------- 當日背景（名單、市場狀態）
def write_market_cache(root: Path, closes_by_day: dict) -> None:
    folder = root / "data" / "cache" / "market_daily"
    folder.mkdir(parents=True, exist_ok=True)
    fields = ["證券代號", "證券名稱", "成交股數", "成交金額", "開盤價", "最高價", "最低價", "收盤價", "漲跌(+/-)",
              "最後揭示買價", "最後揭示賣價"]
    for day, rows in closes_by_day.items():
        data = [[code, code, "1,000,000", f"{amount:,.0f}", str(close), str(close), str(close), str(close), "+",
                 str(close), str(close)] for code, (close, amount) in rows.items()]
        (folder / f"twse-{day}.json").write_text(json.dumps({"tables": [{"fields": fields, "data": data}]},
                                                            ensure_ascii=False), encoding="utf-8")
        (folder / f"tpex-{day}.json").write_text(json.dumps({"tables": []}), encoding="utf-8")


def test_context_builds_the_127_list_and_market_flags_from_data_before_the_day(tmp_path):
    import sqlite3
    from bot.daytrade_paper import context as context_module
    start = dt.date(2026, 11, 2)
    days = [d.isoformat() for d in (start + dt.timedelta(days=i) for i in range(60)) if d.weekday() < 5][:27]
    cache = {}
    for i, day in enumerate(days):
        falling = round(100 - (5.0 if i >= 22 else 0.0) * (i - 21), 2)      # 前一日為止連 4 天每天跌 5 元
        cache[day] = {"1101": (50.0, 80_000_000), "2330": (1000.0, 9e9), "1102": (20.0, 10_000_000),
                      "1103": (falling, 90_000_000), "1104": (30.0, 70_000_000), "0050": (180.0, 9e9)}
        if i == 10:
            del cache[day]["1104"]                                         # 有一天沒成交
    write_market_cache(tmp_path, cache)
    (tmp_path / "data").mkdir(exist_ok=True)
    con = sqlite3.connect(tmp_path / "data" / "stock.db")
    con.executescript("""
        CREATE TABLE stock_info(symbol TEXT, industry TEXT);
        CREATE TABLE trading_disposal(symbol TEXT, announced_date TEXT, start_date TEXT, end_date TEXT);
        CREATE TABLE trading_attention(symbol TEXT, notice_date TEXT);
        CREATE TABLE ex_rights_events(symbol TEXT, ex_date TEXT, kind TEXT, cash_dividend REAL);
    """)
    target, prev = days[-1], days[-2]
    con.execute("INSERT INTO stock_info VALUES ('1103', '水泥工業')")
    con.execute("INSERT INTO trading_attention VALUES ('1103', ?)", (prev,))
    con.execute("INSERT INTO trading_disposal VALUES ('1101', ?, ?, ?)", (prev, target, "2027-01-15"))
    from bot.ex_rights import CASH_KINDS
    for year in (2022, 2023, 2025):
        con.execute("INSERT INTO ex_rights_events VALUES ('1103', ?, ?, 1.0)", (f"{year}-07-01", sorted(CASH_KINDS)[0]))
    con.commit()
    con.close()

    built = context_module.build(tmp_path, target, tick_symbols=["1103"])
    rows = built["symbols"]
    assert built["market"]["prev_session"] == prev and "0050" not in rows            # 只用到前一日；ETF 不在名單
    assert rows["1103"]["prev_close"] == cache[prev]["1103"][0]                       # 當天的收盤沒有被讀進來
    assert rows["1103"]["in_universe"] and rows["1103"]["industry"] == "水泥工業"
    assert rows["1103"]["alerts"] == [f"注意股 {prev}"] and rows["1103"]["dividend_ok"] is True
    assert rows["1103"]["run5_met"] is True and rows["1103"]["run5"] < -0.10
    assert rows["1103"]["tick_covered"] is True and rows["1104"]["tick_covered"] is False
    assert (rows["2330"]["exclude_reason"], rows["1102"]["exclude_reason"], rows["1104"]["exclude_reason"],
            rows["1101"]["exclude_reason"]) == ("excluded_symbol", "liquidity", "not_traded_every_day", "disposal")
    assert built["universe_size"] == 1 and built["universe_covered"] == 1 and built["disposal_excluded"] == ["1101"]
    market = built["market"]
    # 指數是名單等權（1101 持平、1103 連跌；處置股只是不交易，仍算在指數裡）
    assert market["prev_index_ret"] == pytest.approx((80 / 85 - 1) / 2)
    assert market["prev_index_met"] is True and market["w2_met"] is True
    assert market["support_period"] is True and market["support_within_20"] is False  # 2026-11-06 起
    assert built["ladder"]["tiers"][0] == [1.0, 1] and market["db_available"] is True
    assert market["index_basis"] == market["w2_basis"] == context_module.INDEX_BASIS   # 沒有加權指數時代用
    assert market["daytrade_list"] == {"listed_on": None, "excluded": 0, "unknown": 2}
    assert rows["1103"]["daytrade_eligible"] is None
    # #140 的加權指數與當沖名單收到之後改用它們；當天的指數不會被讀進來
    con = sqlite3.connect(tmp_path / "data" / "stock.db")
    con.executescript("""
        CREATE TABLE taiex_daily(trade_date TEXT PRIMARY KEY, close REAL);
        CREATE TABLE day_trade_list(trade_date TEXT, market TEXT, symbol TEXT, eligible INTEGER, sell_first_suspended INTEGER);
    """)
    con.executemany("INSERT INTO taiex_daily VALUES (?, ?)",
                    [(d, 20000.0 if d < prev else 19500.0 if d == prev else 1.0) for d in days])
    con.executemany("INSERT INTO day_trade_list VALUES (?, ?, ?, ?, 0)",
                    [(prev, "twse", "1101", 1), (prev, "tpex", "9999", 1)])
    con.commit()
    listed = context_module.build(tmp_path, target)
    market = listed["market"]
    assert market["index_basis"] == market["w2_basis"] == "加權指數"
    assert market["prev_index_ret"] == pytest.approx(-0.025) and market["prev_index_met"] is True
    assert market["cum3_min_20"] == pytest.approx(-0.025) and market["w2_met"] is False
    assert market["prev_index_ret_equal_weight"] == pytest.approx((80 / 85 - 1) / 2)
    assert listed["symbols"]["1103"]["exclude_reason"] == "not_daytrade_eligible" and listed["universe_size"] == 0
    assert market["daytrade_list"] == {"listed_on": prev, "excluded": 1, "unknown": 0}
    # 前一個交易日的指數沒收到：不拿更早的日子算，退回名單等權
    con.execute("DELETE FROM taiex_daily WHERE trade_date=?", (prev,))
    con.commit()
    con.close()
    assert context_module.build(tmp_path, target)["market"]["index_basis"] == context_module.INDEX_BASIS
    # 沒有資料庫時，產業、處置、配息都是不可用，名單照算
    (tmp_path / "data" / "stock.db").unlink()
    bare = context_module.build(tmp_path, target)
    assert bare["market"]["db_available"] is False and bare["symbols"]["1103"]["dividend_ok"] is None
    assert bare["symbols"]["1101"]["in_universe"] is True


def test_tick_archive_flushes_even_when_the_queue_never_empties(tmp_path, monkeypatch):
    import time
    from bot import quote_stream
    monkeypatch.setattr(quote_stream, "ARCHIVE_FLUSH_SECONDS", 0.2)
    archive = quote_stream.TickArchive(tmp_path)
    received = dt.datetime.fromisoformat(f"{DAY}T09:10:00+08:00")
    try:
        archive.put({"kind": "tick", "payload": {"code": "AAA", "close": "93"}}, received)
        deadline = time.monotonic() + 5
        path = tmp_path / "data" / "ticks" / DAY / "AAA.jsonl"
        while time.monotonic() < deadline and not (path.exists() and path.stat().st_size):
            archive.put({"kind": "tick", "payload": {"code": "BBB", "close": "10"}}, received)   # 佇列一直有東西
            time.sleep(0.02)
        assert path.exists() and path.stat().st_size > 0
    finally:
        archive.close()


# ---------------------------------------------------------------- 紅線
def test_module_never_touches_a_broker_or_sends_orders():
    folder = Path(runner.__file__).parent
    for path in folder.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        for banned in ("shioaji", "place_order", "SjBroker", "paper_broker", "api.login"):
            assert banned not in text, f"{path.name} 不應該出現 {banned}"


# ------------------------------------------------------------ 重大訊息（#133）

def material_db(root: Path, rows, *, collected: str = "") -> None:
    import sqlite3

    from bot import material_news

    (root / "data" / "material_news").mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(root / "data" / "stock.db")
    con.execute("CREATE TABLE material_news (ticker TEXT, announced_at TEXT, company TEXT DEFAULT '', "
                "market TEXT DEFAULT '', subject TEXT, clause TEXT DEFAULT '', fact_date TEXT DEFAULT '', "
                "description TEXT DEFAULT '', sources TEXT DEFAULT '', first_seen_at TEXT)")
    con.executemany("INSERT INTO material_news (ticker, announced_at, subject, first_seen_at) VALUES (?, ?, ?, ?)", rows)
    con.commit()
    con.close()
    if collected:
        (root / "data" / "material_news" / "status.json").write_text(json.dumps(
            {"sources": {material_news.SOURCE_REALTIME: {"last_ok_at": collected}}}), encoding="utf-8")


def test_material_news_lookup_reads_the_database_without_looking_ahead(tmp_path):
    material_db(tmp_path, [
        ("AAA", "2026-12-23T12:00:00", "昨天盤中", "2026-12-23T12:01:00+08:00"),
        ("AAA", "2026-12-23T17:30:00", "昨天收盤後", "2026-12-23T17:31:00+08:00"),
        ("AAA", f"{DAY}T08:00:00", "今天早上公告、下午才收到", f"{DAY}T15:00:00+08:00"),
        ("AAA", f"{DAY}T10:00:00", "查詢時間之後才公告", f"{DAY}T10:01:00+08:00"),
        ("BBB", "2026-12-23T18:00:00", "別檔", "2026-12-23T18:01:00+08:00"),
    ], collected=f"{DAY}T09:25:00+08:00")
    lookup = reasons.material_news_lookup(tmp_path, "2026-12-23")
    found = lookup("AAA", at("09:30:00"))
    assert found["status"] == "available" and found["late_items"] == 1
    assert [i["title"] for i in found["items"]] == ["昨天收盤後"]
    assert found["items"][0]["announced_at"] == "2026-12-23T17:30:00"
    # 沒有公告但有在收：查得到、沒有消息
    assert lookup("CCC", at("09:30:00")) == {
        "status": "available", "items": [], "last_collected_at": f"{DAY}T09:25:00+08:00", "late_items": 0}
    merged = reasons.LocalNews(tmp_path, "2026-12-23", material=lookup)("AAA", at("09:30:00"))
    assert merged["sources"]["material_news"] == "available"
    assert [(i["source"], i["title"]) for i in merged["items"]] == [("material_news", "昨天收盤後")]


def test_material_news_window_follows_the_previous_session_over_a_holiday(tmp_path):
    # 前一個交易日是 12-22（12-23 休市）：12-22 收盤後的公告要算進來
    material_db(tmp_path, [("AAA", "2026-12-22T16:00:00", "連假前收盤後", "2026-12-22T16:01:00+08:00"),
                           ("AAA", "2026-12-22T11:00:00", "連假前盤中", "2026-12-22T11:01:00+08:00")],
                collected=f"{DAY}T09:00:00+08:00")
    found = reasons.material_news_lookup(tmp_path, "2026-12-22")("AAA", at("09:30:00"))
    assert [i["title"] for i in found["items"]] == ["連假前收盤後"]
    assert reasons.material_news_lookup(tmp_path, "2026-12-23")("AAA", at("09:30:00"))["items"] == []


def test_material_news_is_unavailable_when_nothing_was_collected(tmp_path):
    import sqlite3

    at_time = at("09:30:00")
    # 沒有資料庫
    assert reasons.material_news_lookup(tmp_path / "none", "2026-12-23")("AAA", at_time)["status"] == "unavailable"
    # 有資料庫、沒有這張表
    (tmp_path / "a" / "data").mkdir(parents=True)
    sqlite3.connect(tmp_path / "a" / "data" / "stock.db").close()
    assert reasons.material_news_lookup(tmp_path / "a", "2026-12-23")("AAA", at_time)["status"] == "unavailable"
    # 有表、但上一次成功收集早於前一個交易日收盤：分不出沒公告還是沒在收
    material_db(tmp_path / "b", [], collected="2026-12-20T09:00:00+08:00")
    assert reasons.material_news_lookup(tmp_path / "b", "2026-12-23")("AAA", at_time)["status"] == "unavailable"
    # 資料庫檔壞掉：查詢丟例外，LocalNews 記成 error，不往外丟
    (tmp_path / "c" / "data").mkdir(parents=True)
    (tmp_path / "c" / "data" / "stock.db").write_bytes(b"not a database" * 100)
    news = reasons.LocalNews(tmp_path / "c", "2026-12-23",
                             material=reasons.material_news_lookup(tmp_path / "c", "2026-12-23"))
    found = news("AAA", at_time)
    assert found["sources"]["material_news"] == "error" and found["items"] == [] and found["status"] == "unavailable"


def test_session_uses_the_material_news_database_by_default(tmp_path):
    material_db(tmp_path, [("AAA", "2026-12-23T17:30:00", "昨天收盤後", "2026-12-23T17:31:00+08:00")],
                collected=f"{DAY}T09:00:00+08:00")
    context = make_context(("AAA",))
    context["market"]["prev_session"] = "2026-12-23"
    session = runner.Session(tmp_path, DAY, tmp_path / "book", context=context)
    found = session.news("AAA", at("09:30:00"))
    assert found["sources"]["material_news"] == "available"
    assert [i["title"] for i in found["items"]] == ["昨天收盤後"]


# ---------------------------------------------------------------- 每日結果通知

class FakeChannel:
    def __init__(self, ok: bool = True, enabled: bool = True):
        self.ok, self.enabled, self.sent = ok, enabled, []

    def send_plain(self, text: str) -> bool:
        self.sent.append(text)
        return self.ok


def test_daily_result_is_sent_once_after_settlement_and_retried_when_it_fails(tmp_path):
    from bot.daytrade_paper import notify
    base = tmp_path / "book"
    assert notify.notify_result(tmp_path, DAY, None, channel=FakeChannel(), base=base) is False   # 還沒結算
    write_ticks(tmp_path, [("AAA", "09:00:00", 100.0), ("AAA", "09:10:00", 92.5), ("AAA", "09:16:00", 93.0),
                           ("AAA", "09:16:05", 93.0), ("AAA", "13:15:00", 95.0), ("AAA", "13:15:05", 95.0)])
    runner.run_replay(tmp_path, DAY, base, context=make_context(["AAA", "BBB"]), news=no_news)
    down = FakeChannel(ok=False)
    assert notify.notify_result(tmp_path, DAY, None, channel=down, base=base) is False
    assert not (base / DAY / "notify.json").exists()                       # 沒送出就不記，下次再試
    assert notify.notify_result(tmp_path, DAY, None, channel=FakeChannel(enabled=False), base=base) is False
    channel = FakeChannel()
    assert notify.notify_result(tmp_path, DAY, None, channel=channel, base=base) is True
    assert notify.notify_result(tmp_path, DAY, None, channel=channel, base=base) is False        # 一天一次
    text, = channel.sent
    assert text.startswith(f"當沖模擬盤｜{DAY}（只在內部記帳，送出的委託 0 筆）")
    assert "觸發 1 檔" in text and "- S1：止穩訊號 1，成交 1 筆" in text
    assert "S1（三本帳相同）：當沖 +" in text and "沒有留倉部位。" in text
    assert "今天沒有對帳結果" in text and "主帳累計平倉：S1 1" in text and len(text) <= 1900


def test_daily_result_says_so_when_nothing_triggered_and_flags_a_failed_reconciliation():
    from bot.daytrade_paper import notify
    books = {f"{s}{r}": {"realized": 0.0, "smile_realized": 0.0, "carried_slots": 0, "carry_unrealized": 0.0,
                         "halted_at": None, "equity_marked": 500000.0, "main": r == "R1"}
             for s in rules.STABILITY for r in ("R1", "R2", "R3")}
    records = {"date": DAY, "triggers": [], "universe": {"with_ticks": 174}, "books": books, "carries": [],
               "discrepancies": 0}
    quiet = notify.result_text(records, {"match": True, "ticks_live": 330467, "compared": 9})
    assert "今天沒有股票跌到觸發價（前一日收盤 −7%），沒有交易。" in quiet
    assert "即時與收盤後重算相同（330,467 筆成交，比對 9 項）" in quiet
    assert quiet.count("三本帳相同") == 3 and "權益 500,000" in quiet
    books["S1R3"]["realized"], books["S1R3"]["halted_at"] = -5200.0, f"{DAY}T10:02:00"
    bad = notify.result_text(records, {"match": False, "difference_count": 2})
    assert "- S1R1（主）：當沖 +0" in bad and "- S1R3：當沖 -5,200（10:02 起停止新進場）" in bad
    assert "**即時與重算有 2 項不同**" in bad
