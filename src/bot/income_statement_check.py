"""季報綜合損益表的欄名校正與加減核對：數字對不起來的列不往下送。

為什麼需要（2026-12-24 查證）：證交所 OpenAPI 的季報 JSON 有兩個業別欄名和數字對不上，
官方 CSV 與公開資訊觀測站網頁都正確，三者的數字與順序相同，只有 JSON 的欄名錯：

- 金控（t187ap06_L_fh）：多了「其他收益及費損淨額」、少了所得稅，中間各欄往後錯一格。國泰金
  2026Q3 的「繼續營業單位稅前損益」是 19,040,883（其實是所得稅），正確值 124,399,270 仟元。
- 保險（t187ap06_L_ins）：前三欄仍用舊制名稱「營業收入、營業成本、營業費用」，內容已是新制的
  「保險服務結果、財務結果、其他營業結果」，拿來算毛利率會得到錯的數字。

欄名只在「照原名對不起來、換成官方名稱後對得起來」時才換，所以來源哪天修好，這裡不會再改動它。
所有業別最後都要通過加減核對；空白或缺少的欄位不能證明有錯，該條不檢查。
"""
from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Mapping, Optional

from bot.utils import get_logger

SOURCE_PREFIX = "quarterly_financials_"
TOLERANCE = 5.0             # 仟元；來源各欄各自四捨五入

_FH_SHIFTED = ("利息淨收益", "其他收益及費損淨額", "利息以外淨收益", "淨收益", "呆帳費用、承諾及保證責任準備提存",
               "保險負債準備淨變動", "營業費用", "繼續營業單位稅前損益")
_FH_OFFICIAL = ("利息淨收益", "利息以外淨收益", "淨收益", "呆帳費用、承諾及保證責任準備提存", "保險其他營業成本",
                "營業費用", "繼續營業單位稅前損益", "所得稅（費用）利益")
_INSURANCE = {"營業收入": "保險服務結果", "營業成本": "財務結果", "營業費用": "其他營業結果"}


def _number(value: Any) -> Optional[float]:
    try:
        number = float(str(value).replace(",", "").strip())
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _get(row: Mapping[str, Any], *prefixes: str) -> Optional[float]:
    """第一個欄名以 prefixes 開頭的數值（各來源的括號與字尾寫法不同）；空白或沒有這欄回 None。"""
    return next((_number(v) for k, v in row.items() if k.startswith(prefixes)), None)


def _differs(label: str, *terms: Optional[float]) -> List[str]:
    """terms 相加應為 0；任何一項是 None 就不檢查。"""
    if any(t is None for t in terms):
        return []
    gap = sum(terms)
    return [f"{label} 差 {gap:,.0f} 仟元"] if abs(gap) > TOLERANCE else []


def _neg(value: Optional[float]) -> Optional[float]:
    return None if value is None else -value


def problems(row: Mapping[str, Any]) -> List[str]:
    """這一列損益表加減對不起來的地方；空清單代表能檢查的都成立。"""
    pretax, tax = _get(row, "繼續營業單位稅前", "稅前淨利"), _get(row, "所得稅")
    operating = _get(row, "營業利益")
    out = _differs("營業利益＋營業外＝稅前", operating, _get(row, "營業外"), _neg(pretax))
    out += _differs("稅前－所得稅＝繼續營業單位本期淨利", pretax, _neg(tax), _neg(_get(row, "繼續營業單位本期")))
    interest, other = _get(row, "利息淨收益"), _get(row, "利息以外淨")
    if interest is not None and other is not None:                              # 金控、銀行
        out += _differs("利息淨收益＋利息以外淨收益＝淨收益", interest, other, _neg(_get(row, "淨收益")))
        out += _differs("淨收益－呆帳－保險成本－營業費用＝稅前", interest, other, -(_get(row, "呆帳費用") or 0.0),
                        -(_get(row, "保險其他營業成本", "保險負債準備淨變動") or 0.0),
                        _neg(_get(row, "營業費用")), _neg(pretax))
    out += _differs("收益－支出及費用＝營業利益", _get(row, "收益"), _neg(_get(row, "支出及費用")), _neg(operating))
    if "收入" in row and "支出" in row:                                          # 其他業
        out += _differs("收入－支出＝稅前", _number(row["收入"]), _neg(_number(row["支出"])), _neg(pretax))
    if all(name in row for name in _INSURANCE) and not any(k.startswith("營業毛利") for k in row):     # 舊制保險
        out += _differs("營業收入－營業成本－營業費用＝營業利益", _number(row["營業收入"]), _neg(_number(row["營業成本"])),
                        _neg(_number(row["營業費用"])), _neg(operating))
    out += _differs("保險服務＋財務＋其他營業結果＝營業利益", _get(row, "保險服務結果"), _get(row, "財務結果"),
                    _get(row, "其他營業結果"), _neg(operating))
    return out


def _renamed(row: Mapping[str, Any], names: Mapping[str, str]) -> Dict[str, Any]:
    return {names.get(k, k): v for k, v in row.items()}


def with_official_names(row: Mapping[str, Any]) -> Dict[str, Any]:
    """把已知錯位的欄名換成官方 CSV 的欄名；只有換完對得起來才換。"""
    row = dict(row)
    if all(name in row for name in _FH_SHIFTED) and not any(k.startswith("所得稅") for k in row):
        fixed = _renamed(row, dict(zip(_FH_SHIFTED, _FH_OFFICIAL)))
        if problems(row) and not problems(fixed):
            return fixed
    if all(name in row for name in _INSURANCE) and problems(row):
        fixed = _renamed(row, _INSURANCE)
        if not problems(fixed):
            return fixed
    return row


def checked_rows(rows: Iterable[Mapping[str, Any]], source: str = "") -> List[Dict[str, Any]]:
    """校正欄名後，只留加減對得起來的列；擋下的列寫警告。"""
    out = []
    for raw in rows:
        row = with_official_names(raw)
        found = problems(row)
        if found:
            get_logger("income_statement").warning(
                "%s 季報 %s %sQ%s 加減對不起來，不採用：%s", source,
                row.get("公司代號") or row.get("SecuritiesCompanyCode"), row.get("年度") or row.get("Year"),
                row.get("季別") or row.get("Season"), "；".join(found))
            continue
        out.append(row)
    return out
