"""單一實例鎖：同一個鎖檔同時只能有一個行程持有（非阻塞的 OS 檔案鎖）。

鎖住的是檔案第一個位元組；持有者把自己的 PID 寫在後面，拿不到鎖的行程可以讀出來說明是誰在跑。
行程被強制結束時 OS 會自動釋放鎖，不會留下要手動清的殘骸。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional


class ProcessLock:
    """Hold a non-blocking OS file lock for the lifetime of a process."""

    def __init__(self, path):
        self.path = Path(path)
        self._handle = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        try:
            if self.path.stat().st_size == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self._handle = handle
        self._record_pid(str(os.getpid()).encode("ascii"))
        return True

    def _record_pid(self, data: bytes) -> None:
        # 只動第一個位元組之後的內容；寫不進去不影響鎖本身。
        handle = self._handle
        if handle is None:
            return
        try:
            handle.truncate(1)
            if data:
                handle.write(data)  # a+b 模式一律寫在檔尾，也就是第 1 個位元組之後
            handle.flush()
        except OSError:
            pass

    def holder_pid(self) -> Optional[int]:
        """目前持有者記下的 PID；沒有記錄或讀不到時回傳 None。"""
        try:
            with self.path.open("rb") as fh:
                fh.seek(1)
                text = fh.read(32).decode("ascii", errors="ignore").strip("\0 \r\n")
        except OSError:
            return None
        return int(text) if text.isdigit() else None

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            try:
                handle.truncate(1)
                handle.flush()
            except OSError:
                pass
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            handle.close()


def busy_message(name: str, lock: ProcessLock) -> str:
    """拿不到鎖時印的一行說明。"""
    pid = lock.holder_pid()
    who = f"PID {pid}" if pid else "PID 不明"
    return f"已經有另一個 {name} 在執行（{who}，鎖檔 {lock.path}），這次不啟動"
