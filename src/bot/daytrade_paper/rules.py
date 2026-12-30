"""當沖模擬盤的規則常數（#105）。數字與定義全部來自 ``docs/daytrade-rule-design.md``（#102，2026-12-23 凍結）。

這個檔只放「規則文件寫死的東西」與價格小工具。要改任何一個數字，先照規則文件的程序另開 issue；
不要在這裡調整。文件沒寫清楚、由實作解讀的地方列在 ``docs/daytrade-paper.md``「實作解讀」。
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass
from typing import Optional, Tuple

from bot.overnight_research import CAPITAL, EXCLUDED, FEE, MIN_AVG_VALUE, TAX, WINDOW, tick_size

RULES_VERSION = "102-frozen-2026-12-30"   # 12-30 第一筆改 3 萬（規則文件二之 6）；之前的版本沒有任何成交
PREVIOUS_RULES_VERSION = "102-frozen-2026-12-24"   # 沒有標版本的舊帳列都算這一版

# ---- 二、共同設定
TRIGGER_DROP = 0.07                    # 觸發價：前一日收盤 ×(1 − 7%)
ENTRY_START = dt.time(9, 5)            # 進場時間 09:05～12:30
ENTRY_END = dt.time(12, 30)
EXIT_TIME = dt.time(13, 15)            # 13:15 全出
SESSION_START = dt.time(9, 0)
LIMIT_TOUCH = 0.095                    # 當天最低曾 ≤ 前一日收盤 −9.5% 就不再進場
LIMIT_MOVE = 0.10                      # 跌停幅度（判斷賣不掉用）

# ---- 二之 1 止穩定義
STABILITY = ("S1", "S2", "S3")
S1_QUIET = dt.timedelta(minutes=5)     # 連續 5 分鐘沒有創當日新低
S2_REBOUND = 0.01                      # 從當日最低回升 ≥ 1.0%
S2_MIN_AGE = dt.timedelta(minutes=2)   # 最低點出現至今 ≥ 2 分鐘

# ---- 二之 2 單日損失上限與部位
POSITION_BUDGET = 30_000.0             # 第一筆 3 萬（使用者 2026-12-30；原本 10 萬，留倉後沒有錢加碼）
LOT = 1000                             # 現股當沖只能整張


@dataclass(frozen=True)
class RiskBook:
    code: str
    max_positions: int                 # 同時持有上限（留倉中的部位也算）
    entries_per_symbol: int            # 每檔每天進場次數；只收當天前這麼多筆，錯過不遞補
    loss_pct: float                    # 當日已實現加未實現淨損達權益這個比例就停止新進場


RISK_BOOKS: Tuple[RiskBook, ...] = (
    RiskBook("R1", 5, 1, 0.02), RiskBook("R2", 3, 1, 0.015), RiskBook("R3", 5, 2, 0.03))
MAIN_RISK = "R1"
MAX_ENTRIES_PER_SYMBOL = max(b.entries_per_symbol for b in RISK_BOOKS)

# ---- 二之 3 微笑
SMILE_SINGLE_CAP_PCT = 0.20            # 單檔投入（含原始部位）不超過權益 20%（當日開始時的權益，不是固定 50 萬）
SMILE_STOP_ADD_SESSIONS = 60           # 留倉滿 60 個交易日仍未解套就停止加碼
W2_LOOKBACK = 20                       # 留倉當天往前 20 個交易日
W2_CUM3 = -0.05                        # 指數前 3 日累計 ≤ −5%
SUPPORT_EARLY_SESSIONS = 20            # 國安基金進場後 20 個交易日內（只記錄）

# ---- 一、三個市場狀態條件（只記錄）
OPEN_BREADTH_SHARE = 0.10              # 開盤時名單內 ≥ 10% 的股票跌 3% 以上
BREADTH_DROP = 0.03
PREV_INDEX_DROP = -0.02                # 前一日指數跌 ≥ 2%
RUN5_DROP = -0.10                      # 個股前 5 日累計跌 ≥ 10%

# ---- 二之 4 下跌原因
REASON_MARKET_SHARE = 0.10
REASON_INDUSTRY_SHARE = 0.30
REASON_INDUSTRY_MIN = 5
MODEL_DAILY_CALLS = 30

# ---- 成本（沿用 #109、#127 的假設）
DAY_TAX = 0.0015                       # 現股當沖證交稅
FULL_TAX = TAX                         # 留倉後賣出課全額 0.3%

# ---- 一、標的名單（同 #127）
UNIVERSE_WINDOW = WINDOW
UNIVERSE_MIN_AVG_VALUE = MIN_AVG_VALUE
UNIVERSE_EXCLUDED = EXCLUDED

# ---- 一、第一次評估的時點
EVALUATION_MIN_CLOSED = 60
EVALUATION_MIN_MONTHS = 3

__all__ = [name for name in dir() if name.isupper()] + [
    "RiskBook", "up_tick", "down_tick", "floor_tick", "ceil_tick", "trigger_price", "limit_down_price",
    "touch_price", "lots_for", "buy_cost", "sell_proceeds", "total_exposure_cap", "CAPITAL", "FEE"]


def _round(price: float) -> float:
    return round(price + 0.0, 4)


def floor_tick(price: float) -> float:
    tick = tick_size(price)
    return _round(math.floor(price / tick + 1e-9) * tick)


def ceil_tick(price: float) -> float:
    tick = tick_size(price)
    return _round(math.ceil(price / tick - 1e-9) * tick)


def up_tick(price: float) -> float:
    """高一檔（買進的滑價）。"""
    return _round(price + tick_size(price))


def down_tick(price: float) -> float:
    """低一檔（賣出的滑價、停損價）。剛好在升降單位交界時用下面那一級的單位。"""
    return _round(price - tick_size(price - 1e-9))


def trigger_price(prev_close: float) -> float:
    """觸發價：前一日收盤 ×(1 − 7%)，向下取到升降單位（同 #127）。"""
    return floor_tick(prev_close * (1 - TRIGGER_DROP))


def limit_down_price(prev_close: float) -> float:
    """跌停價：前一日收盤 ×0.9，向上取到升降單位。"""
    return ceil_tick(prev_close * (1 - LIMIT_MOVE))


def touch_price(prev_close: float) -> float:
    """最低價 ≤ 這個價位就算「碰跌停」，當天不再進場。"""
    return prev_close * (1 - LIMIT_TOUCH)


def lots_for(price: float, budget: Optional[float] = None) -> int:
    """budget（預設第一筆的預算）買得起幾張（含手續費）。買不起一張回 0。"""
    budget = POSITION_BUDGET if budget is None else budget
    return int(budget // (price * LOT * (1 + FEE)))


def total_exposure_cap() -> float:
    """一本帳最壞情況的總投入佔權益的比例：同時持有上限 × 單檔上限。不得超過 1（不借錢）。"""
    return max(b.max_positions for b in RISK_BOOKS) * SMILE_SINGLE_CAP_PCT


def buy_cost(price: float, shares: int) -> float:
    return price * shares * (1 + FEE)


def sell_proceeds(price: float, shares: int, tax: float) -> float:
    return price * shares * (1 - FEE - tax)
