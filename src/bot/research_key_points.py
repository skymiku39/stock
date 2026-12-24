"""研究摘要一定要寫到的重點：由程式從官方列算好，模型只負責說明，不負責挑哪些數字重要。

為什麼：2026-12-24 用 Haiku 試跑 4 檔，數字全部正確，卻漏掉國泰金累計營收由增轉減這類關鍵變化。
輸入裡有這些數字，但提示詞只寫「優先說明變化」，漏不漏全看模型。由程式列出後可以逐項檢查，
漏寫的直接補在摘要後面（``missing_points``），不必整份重送。

只處理台股公司的月營收、季報、估值；其他資料沒有共同的重點定義，回空清單。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from bot.income_statement_check import _number

_REVENUE = ("營業收入", "淨收益", "收益", "收入")
_OPERATING = ("營業利益（損失）", "營業利益")
_PRETAX = ("繼續營業單位稅前損益", "繼續營業單位稅前淨利（淨損）", "繼續營業單位稅前純益（純損）", "稅前淨利（淨損）")
_NET = ("淨利（淨損）歸屬於母公司業主", "淨利（損）歸屬於母公司業主", "本期淨利（淨損）", "本期稅後淨利（淨損）")
_EPS = ("基本每股盈餘（元）", "基本每股盈餘")


@dataclass(frozen=True)
class KeyPoint:
    text: str                                   # 給模型與讀者看的一句話
    numbers: Tuple[Tuple[str, ...], ...]        # 每個必寫的數字：任一種寫法出現就算寫到


def _first(row: Mapping[str, Any], names: Sequence[str]) -> Optional[float]:
    return next((n for n in (_number(row.get(name)) for name in names) if n is not None), None)


def _pct(value: float) -> Tuple[str, ...]:
    """百分比的寫法；正負由「增／減」表達，所以只比對絕對值。"""
    value = abs(value)
    return tuple(dict.fromkeys((f"{value:.2f}", f"{value:.1f}", f"{value:g}")))


def _money(thousands: float) -> Tuple[str, ...]:
    """金額的寫法：原始的千元，或換成億元。"""
    hundred_million = abs(thousands) / 1e5
    return (f"{abs(thousands):.0f}", f"{hundred_million:.2f}", f"{hundred_million:.1f}")


def _money_text(thousands: float) -> str:
    return f"{thousands / 1e5:,.2f} 億元"


def _change_text(change: float) -> str:
    return f"{'增加' if change >= 0 else '減少'} {abs(change):.2f}%"


def _turn(now: Optional[float], before: Optional[float]) -> str:
    if now is None or before is None or (now < 0) == (before < 0):
        return ""
    return "，由增轉減" if now < 0 else "，由減轉增"


def _month(row: Mapping[str, Any]) -> str:
    digits = re.sub(r"\D", "", str(row.get("資料年月") or ""))
    return f"{int(digits[:-2]) + 1911} 年 {int(digits[-2:])} 月" if len(digits) >= 4 else str(row.get("資料年月"))


def _revenue_points(rows: Sequence[Mapping[str, Any]]) -> List[KeyPoint]:
    latest, previous = rows[0], rows[1] if len(rows) > 1 else {}
    out = []
    revenue = _number(latest.get("營業收入-當月營收"))
    if revenue is not None:
        text, numbers = f"{_month(latest)}營收 {_money_text(revenue)}", [_money(revenue)]
        for label, field in (("較上月", "營業收入-上月比較增減(%)"), ("較去年同月", "營業收入-去年同月增減(%)")):
            change = _number(latest.get(field))
            if change is None:
                continue
            text += f"，{label}{_change_text(change)}"
            if label == "較去年同月":
                text += _turn(change, _number(previous.get(field)))
            numbers.append(_pct(change))
        out.append(KeyPoint(text, tuple(numbers)))
    total, field = _number(latest.get("累計營業收入-當月累計營收")), "累計營業收入-前期比較增減(%)"
    change, before = _number(latest.get(field)), _number(previous.get(field))
    if total is not None and change is not None:
        text, numbers = f"今年累計營收 {_money_text(total)}，較去年同期{_change_text(change)}", [_pct(change)]
        if _turn(change, before):
            text += f"{_turn(change, before)}（上月累計為{_change_text(before)}）"
            numbers.append(_pct(before))
        out.append(KeyPoint(text, tuple(numbers)))
    return out


def _quarter(row: Mapping[str, Any]) -> Tuple[int, int]:
    return (int(_number(row.get("年度", row.get("Year"))) or 0), int(_number(row.get("季別", row.get("Season"))) or 0))


def _statement_points(rows: Sequence[Mapping[str, Any]]) -> List[KeyPoint]:
    latest = rows[0]
    year, quarter = _quarter(latest)
    last_year = next((r for r in rows if _quarter(r) == (year - 1, quarter)), {})
    period = f"{year + 1911 if year < 1911 else year} 年" + ("全年" if quarter == 4 else f"前 {quarter} 季累計" if quarter > 1 else "第 1 季")
    out = []
    # 金控、銀行沒有營業利益這一欄，改用稅前損益
    profit = ("營業利益", _OPERATING) if _first(latest, _OPERATING) is not None else ("稅前損益", _PRETAX)
    revenue = next((n for n in _REVENUE if _number(latest.get(n)) is not None), "營業收入")
    for label, names in ((revenue, _REVENUE), profit, ("淨利", _NET), ("每股盈餘", _EPS)):
        now, before = _first(latest, names), _first(last_year, names)
        if now is None:
            continue
        eps = names is _EPS
        text = f"{period}{label} {f'{now:g} 元' if eps else _money_text(now)}"
        numbers = [(f"{abs(now):.2f}", f"{abs(now):g}") if eps else _money(now)]
        if now < 0:
            text += "（虧損）"
        if before is not None and before > 0 and now >= 0:
            change = (now / before - 1) * 100
            text += f"，較去年同期{_change_text(change)}"
            numbers.append(_pct(change))
        elif before is not None and (before < 0) != (now < 0):
            text += f"，去年同期為{'虧損' if before < 0 else '獲利'} {f'{abs(before):g} 元' if eps else _money_text(abs(before))}"
            numbers.append((f"{abs(before):.2f}", f"{abs(before):g}") if eps else _money(before))
        out.append(KeyPoint(text, tuple(numbers)))
    return out


def _valuation_points(rows: Sequence[Mapping[str, Any]]) -> List[KeyPoint]:
    row, parts, numbers = rows[0], [], []
    for label, names, unit in (("本益比", ("PEratio", "PriceEarningRatio"), " 倍"),
                               ("股價淨值比", ("PBratio", "PriceBookRatio"), " 倍"),
                               ("殖利率", ("DividendYield", "YieldRatio"), "%")):
        value = _first(row, names)
        if value:                                       # 0 或空白代表來源沒有這個數字
            parts.append(f"{label} {value:g}{unit}")
            numbers.append((f"{value:.2f}", f"{value:g}"))
    return [KeyPoint("、".join(parts), tuple(numbers))] if parts else []


def key_points(tables: Mapping[str, Sequence[Mapping[str, Any]]]) -> List[KeyPoint]:
    """``tables``：每種資料由新到舊的原始列（``monthly_revenue``、``quarterly_report``、``valuation``）。"""
    makers: Dict[str, Any] = {"monthly_revenue": _revenue_points, "quarterly_report": _statement_points,
                              "valuation": _valuation_points}
    return [point for name, make in makers.items() if tables.get(name) for point in make(tables[name])]


def missing_points(summary: str, points: Sequence[KeyPoint]) -> List[KeyPoint]:
    """摘要沒有完整寫到的重點：同一點裡只要有一個數字沒出現就算漏。"""
    written = set(re.findall(r"\d+(?:\.\d+)?", str(summary or "").replace(",", "")))
    return [p for p in points if not all(written & set(forms) for forms in p.numbers)]
