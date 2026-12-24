"""ETF 加減碼要看股數：只有股價漲跌造成的權重變化不算。"""
import pytest

from bot.etf_consensus import HoldingChange


@pytest.mark.parametrize("weights, shares, expected", [
    ((5.0, 6.0), (1000, 1200), "加碼"),
    ((5.0, 6.0), (1000, 1000), "持平"),     # 股價上漲
    ((5.0, 6.0), (1000, 900), "持平"),      # 股價上漲，實際在賣
    ((6.0, 5.0), (1000, 800), "減碼"),
    ((6.0, 5.0), (1000, 1000), "持平"),
    ((5.0, 6.0), (0, 0), "持平"),           # 來源沒有股數
    ((0.0, 1.0), (0, 100), "新建倉"),
    ((1.0, 0.0), (100, 0), "清倉"),
])
def test_change_type_needs_shares_to_move(weights, shares, expected):
    change = HoldingChange("0050", "2330", weight_pct_before=weights[0], weight_pct_after=weights[1],
                           shares_before=shares[0], shares_after=shares[1])
    assert change.change_type == expected
