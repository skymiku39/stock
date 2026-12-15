"""連續寫入的行程定期讓出 SQLite 寫入鎖。

SQLite 同一時間只容許一個寫入者。等待方靠 busy handler 輪詢（前幾次間隔幾毫秒，之後固定每
100 毫秒一次），寫入鎖沒有排隊機制：一個行程一筆接一筆地寫、交易之間只隔幾十微秒時，等待方
幾乎碰不到空檔，可能等滿 busy_timeout（30 秒）就回「database is locked」。2026-12-10
00:25–01:28 的整批具體化跑了一小時，同時段的 daily_inputs 因此連續失敗。

做法是讓寫入方每累積一段寫入時間就停一下。兩個入口共用同一組參數：

* ``StockDB.transaction()`` 在最外層交易**提交之後**自動記帳、到期就讓出（每個資料庫路徑一個
  ``WriterPacer``），所有經過 ``StockDB`` 的寫入都受益，批次不必各自記得呼叫。只在交易邊界
  讓出，不會在呼叫端預期為原子的交易中間提交。
* ``yield_to_other_writers()`` 是早先加在批次迴圈裡的顯式讓出點（每 2 秒牆上時間一次），保留
  給既有呼叫點。它一睡，交易之間就出現空檔，自動記帳會歸零，兩者不會重複讓出。
"""

from __future__ import annotations

import time
from typing import Any, Optional

# 連續握有寫入鎖累積滿 EVERY 秒，就讓出 PAUSE 秒。PAUSE 要比 busy handler 的輪詢間隔
# （100 毫秒）長，等待方才一定碰得到；0.25 秒可讓它至少試兩次。
WRITER_YIELD_EVERY_SECONDS = 2.0
WRITER_YIELD_SECONDS = 0.25
# 兩筆交易之間本來就隔了這麼久（PAUSE 的八成，留一點計時誤差），等於已經讓出過，重新累計。
_IDLE_GAP_FRACTION = 0.8


class WriterPacer:
    def __init__(self, *, every: Optional[float] = None, pause: Optional[float] = None,
                 clock: Any = time.perf_counter, sleep: Any = time.sleep) -> None:
        self.every = WRITER_YIELD_EVERY_SECONDS if every is None else every
        self.pause = WRITER_YIELD_SECONDS if pause is None else pause
        self._clock, self._sleep = clock, sleep
        self._last = clock()
        self._busy = 0.0
        self._last_end: Optional[float] = None
        self._quiet_until = 0.0

    # ---- 顯式讓出點（批次迴圈每寫完一筆呼叫一次） ----

    def tick(self) -> None:
        """距上次讓出超過 every 秒（牆上時間）就停 pause 秒。"""
        if self.pause > 0 and self._clock() - self._last >= self.every:
            self._sleep(self.pause)
            self._last = self._clock()

    # ---- 交易層自動讓出（呼叫端需握有該資料庫路徑的行程內鎖） ----

    def now(self) -> float:
        return self._clock()

    def wait_quiet(self) -> None:
        """同行程的另一條執行緒正在讓出時，先等它讓完再開始交易，否則其他行程還是沒有空檔。"""
        remaining = self._quiet_until - self._clock()
        if remaining > 0:
            self._sleep(remaining)

    def record(self, began_at: float) -> bool:
        """最外層交易結束後記帳；回傳 True 表示該讓出了（由呼叫端放掉行程內鎖後呼叫 ``rest``）。"""
        now = self._clock()
        if self._last_end is not None and began_at - self._last_end >= self.pause * _IDLE_GAP_FRACTION:
            self._busy = 0.0
        self._busy += max(0.0, now - began_at)
        self._last_end = now
        if self.pause <= 0 or self._busy < self.every:
            return False
        self._busy = 0.0
        self._quiet_until = now + self.pause
        return True

    def rest(self) -> None:
        self._sleep(self.pause)


_PACER = WriterPacer()


def yield_to_other_writers() -> None:
    """一筆接一筆寫入的批次共用的顯式讓出點。"""
    _PACER.tick()
