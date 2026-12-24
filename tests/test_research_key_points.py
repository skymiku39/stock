"""摘要必寫重點：由程式從官方列算好，並檢查摘要有沒有漏。"""
from bot.research_key_points import key_points, missing_points

REVENUE = [
    {"資料年月": "11511", "營業收入-當月營收": "4000000", "營業收入-上月比較增減(%)": "-4.26",
     "營業收入-去年同月增減(%)": "-20.5", "累計營業收入-當月累計營收": "90000000", "累計營業收入-前期比較增減(%)": "-5.43"},
    {"資料年月": "11510", "營業收入-去年同月增減(%)": "3", "累計營業收入-前期比較增減(%)": "12.01"},
]
QUARTERS = [
    {"年度": "115", "季別": "3", "營業收入": "1,100,000", "營業利益（損失）": "-50000", "本期淨利（淨損）": "20000",
     "基本每股盈餘（元）": "0.40"},
    {"年度": "115", "季別": "2", "營業收入": "700000"},
    {"年度": "114", "季別": "3", "營業收入": "1000000", "營業利益（損失）": "30000", "本期淨利（淨損）": "-10000",
     "基本每股盈餘（元）": "-0.2"},
]


def _texts(**tables):
    return [p.text for p in key_points(tables)]


def test_revenue_points_name_the_turn_from_growth_to_decline():
    assert _texts(monthly_revenue=REVENUE) == [
        "2026 年 11 月營收 40.00 億元，較上月減少 4.26%，較去年同月減少 20.50%，由增轉減",
        "今年累計營收 900.00 億元，較去年同期減少 5.43%，由增轉減（上月累計為增加 12.01%）"]


def test_statement_points_compare_with_the_same_cumulative_period():
    assert _texts(quarterly_report=QUARTERS) == [
        "2026 年前 3 季累計營收或淨收益 11.00 億元，較去年同期增加 10.00%",
        "2026 年前 3 季累計營業利益 -0.50 億元（虧損），去年同期為獲利 0.30 億元",
        "2026 年前 3 季累計淨利 0.20 億元，去年同期為虧損 0.10 億元",
        "2026 年前 3 季累計每股盈餘 0.4 元，去年同期為虧損 0.2 元"]


def test_missing_valuation_is_not_reported_as_zero():
    assert _texts(valuation=[{"PEratio": "", "PBratio": "1.5", "DividendYield": "0"}]) == ["股價淨值比 1.5 倍"]


def test_missing_points_accepts_either_unit_and_finds_omissions():
    points = key_points({"monthly_revenue": REVENUE})
    first = "11 月營收 4,000,000 千元，月減 4.26%，年減 20.5%"
    assert missing_points(first, points) == [points[1]]
    assert missing_points(first + "；累計年減 5.43%，上月累計仍年增 12.01%", points) == []
    assert missing_points(first.replace("4,000,000 千元", "40.0 億元"), points[:1]) == []
    assert missing_points("", points) == points
