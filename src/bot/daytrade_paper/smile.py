"""留倉（賣不掉）部位的兩本微笑帳：A「不加碼、回到成本以上就賣」，B「照現有階梯加碼」。

兩本都記；W1～W3 只是記在部位上的旗標，決定「主帳」算哪一本的事留給報表（規則文件二之 3）。
階梯沿用既有微笑方案的設定（``Settings.smile_buy_tiers`` 的預設值與 ``parse_smile_buy_tiers``），
每階一張 × 倍數；跌破最深一階後每天最多再加一張，最多 ``smile_max_bottom_dca_days`` 天。

純函式：只吃 tick、回傳事件，狀態是可以存成 JSON 的 dict。
"""
from __future__ import annotations

import datetime as dt
from typing import Any, Dict, List, Optional

from bot.daytrade_paper import rules


def ladder_settings() -> dict:
    """既有微笑方案的階梯設定（只讀類別上的預設值，不建立 Settings、不讀 .env）。"""
    from bot.config import Settings
    from bot.smile_curve import parse_smile_buy_tiers
    fields = Settings.model_fields
    tiers = parse_smile_buy_tiers(str(fields["smile_buy_tiers"].default))
    return {"tiers": [[t.drop_pct, t.multiplier] for t in tiers],
            "base_lots": int(fields["smile_base_lot"].default),
            "bottom_dca": bool(fields["smile_bottom_dca_enabled"].default),
            "bottom_days": int(fields["smile_max_bottom_dca_days"].default)}


def new_position(trade: dict, date: str, flags: Dict[str, Optional[bool]], ladder: dict) -> dict:
    """當沖賣不掉的那一筆轉成留倉部位。trade 是引擎的交易紀錄。"""
    lot = {"date": trade["date"], "price": trade["entry_price"], "shares": trade["shares"],
           "cost": trade["cost"], "reason": "daytrade_entry"}
    return {"id": trade["id"], "symbol": trade["symbol"], "stability": trade["stability"], "seq": trade["seq"],
            "entry_date": trade["date"], "entry_price": trade["entry_price"], "carried_on": date,
            "books": list(trade.get("books") or []), "sessions": 0, "switch": dict(flags), "ladder": ladder,
            "A": {"status": "open", "shares": trade["shares"], "cost": trade["cost"], "exit_signal_at": None,
                  "exit_at": None, "exit_price": None, "net": None},
            "B": {"status": "open", "reference": trade["entry_price"], "lots": [lot], "tiers_done": [],
                  "bottom_days": [], "exit_signal_at": None, "exit_at": None, "exit_price": None, "net": None,
                  "skipped_cap": 0}}


def _b_shares(book: dict) -> int:
    return sum(l["shares"] for l in book["lots"])


def _b_cost(book: dict) -> float:
    return sum(l["cost"] for l in book["lots"])


def start_day(position: dict) -> None:
    position["sessions"] = int(position.get("sessions", 0)) + 1


def is_open(position: dict) -> bool:
    return position["A"]["status"] == "open" or position["B"]["status"] == "open"


def occupies_slot(position: dict) -> bool:
    """同時持有上限用哪一本算：A（規則文件「留倉部位預設不加碼」）。"""
    return position["A"]["status"] == "open"


def on_tick(position: dict, at: dt.datetime, price: float, limit_down: Optional[float], *,
            equity: float = rules.CAPITAL) -> List[dict]:
    """留倉之後的交易日，每一筆成交都呼叫一次。回傳事件（賣出、加碼、加碼被上限擋掉）。"""
    events: List[dict] = []
    locked = limit_down is not None and price <= limit_down + 1e-9
    stamp, day = at.isoformat(), at.date().isoformat()

    def event(kind: str, variant: str, suffix: str, **extra: Any) -> None:
        events.append({"id": f"{day}|{position['id']}|smile|{variant}|{suffix}", "kind": kind, "at": stamp,
                       "symbol": position["symbol"], "carry_id": position["id"], "variant": variant, **extra})

    def try_exit(book: dict, variant: str, shares: int, cost: float, ready: bool) -> None:
        if book["exit_signal_at"] is not None:
            if locked:
                return                                   # 跌停鎖死：賣不掉，下一筆再試
            sell = max(rules.down_tick(price), limit_down or 0.0)
            net = rules.sell_proceeds(sell, shares, rules.FULL_TAX) - cost
            book.update(status="closed", exit_at=stamp, exit_price=sell, net=round(net, 2))
            event("smile_exit", variant, "exit", price=sell, shares=shares, net=round(net, 2),
                  signal_at=book["exit_signal_at"], sessions=position["sessions"])
        elif ready and rules.sell_proceeds(rules.down_tick(price), shares, rules.FULL_TAX) - cost > 0:
            book["exit_signal_at"] = stamp               # 下一筆成交價減一檔賣出

    a = position["A"]
    if a["status"] == "open":
        try_exit(a, "A", a["shares"], a["cost"], True)

    b = position["B"]
    if b["status"] == "open":
        try_exit(b, "B", _b_shares(b), _b_cost(b), price >= b["reference"] - 1e-9)
    if b["status"] == "open" and b["exit_signal_at"] is None and not locked \
            and position["sessions"] <= rules.SMILE_STOP_ADD_SESSIONS:
        ladder = position["ladder"]
        drop = (b["reference"] - price) / b["reference"] * 100
        buy = rules.up_tick(price)
        cap = equity * rules.SMILE_SINGLE_CAP_PCT

        def add(want_lots: int, reason: str, suffix: str) -> bool:
            room = int(max(0.0, cap - _b_cost(b)) // (buy * rules.LOT * (1 + rules.FEE)))
            lots = min(want_lots, room)
            if lots <= 0:
                b["skipped_cap"] += 1
                event("smile_add_skipped", "B", suffix, reason=reason, wanted_lots=want_lots,
                      invested=round(_b_cost(b), 2), cap=round(cap, 2))
                return False
            shares = lots * rules.LOT
            b["lots"].append({"date": day, "price": buy, "shares": shares,
                              "cost": round(rules.buy_cost(buy, shares), 2), "reason": reason})
            event("smile_add", "B", suffix, reason=reason, price=buy, shares=shares, wanted_lots=want_lots)
            return True

        for index, (tier_drop, multiplier) in enumerate(ladder["tiers"]):
            if drop + 1e-9 >= tier_drop and index not in b["tiers_done"]:
                b["tiers_done"].append(index)            # 買不買得到都只試一次：上限不會因為等待而變寬
                add(int(ladder["base_lots"]) * int(multiplier), f"dip_{tier_drop:g}%", f"tier{index}")
        deepest = ladder["tiers"][-1][0]
        if ladder.get("bottom_dca") and drop + 1e-9 >= deepest and day not in b["bottom_days"] \
                and (not ladder.get("bottom_days") or len(b["bottom_days"]) < int(ladder["bottom_days"])):
            b["bottom_days"].append(day)
            add(int(ladder["base_lots"]), f"bottom_dca_{deepest:g}%", f"bottom{len(b['bottom_days'])}")
    return events


def mark(position: dict, price: Optional[float]) -> dict:
    """給對帳報告用的現況：兩本各自的股數、成本、以 price 計的未實現淨損益；price 是 None 時用最後一次看到的成交價。"""
    price = price or position.get("last_price")
    out = {"id": position["id"], "symbol": position["symbol"], "stability": position["stability"],
           "carried_on": position["carried_on"],
           "sessions": position["sessions"], "switch": position["switch"], "books": position["books"]}
    for variant, shares, cost in (("A", position["A"]["shares"], position["A"]["cost"]),
                                  ("B", _b_shares(position["B"]), _b_cost(position["B"]))):
        book = position[variant]
        row = {"status": book["status"], "shares": shares, "cost": round(cost, 2), "net": book["net"]}
        if book["status"] == "open" and price:
            row["unrealized"] = round(rules.sell_proceeds(price, shares, rules.FULL_TAX) - cost, 2)
        out[variant] = row
    return out
