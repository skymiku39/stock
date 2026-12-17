"""單次稽核執行內共用的 raw 檔 SHA-256 快取。

``stock-data-audit`` 的三段檢查（manifest 逐檔核對、研究文件 raw 核對、
每日報告／研究來源連結的可重播檢查）原本各自重算同一批 raw 檔的 hash。
這個快取只活在一次執行的記憶體裡，以「解析後的絕對路徑」為鍵；
不用 mtime 或任何跨執行的持久化快取，所以每次稽核仍會實際讀過每個檔案，
exact 檢查的強度不變。

讀檔失敗（``OSError``）也會被記住，之後查同一個路徑會丟出同一個例外，
讓各呼叫端維持原本的錯誤處理方式（有的捕捉、有的讓稽核中斷）。
"""

from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, Iterable, Union

_CHUNK_BYTES = 1024 * 1024
DEFAULT_WORKERS = 8
_NOT_A_FILE = object()


def _sha256_file(path: Path) -> Union[str, OSError]:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(_CHUNK_BYTES), b""):
                digest.update(chunk)
    except OSError as exc:
        return exc
    return digest.hexdigest()


def _prefetch_one(path: Path) -> object:
    # 預先計算只處理「現在是一般檔案」的路徑；不存在的路徑不記錄，
    # 之後若檔案出現，sha256() 會照常當場計算。
    try:
        if not path.is_file():
            return _NOT_A_FILE
    except OSError:
        return _NOT_A_FILE
    return _sha256_file(path)


class RawHashCache:
    """以解析後路徑為鍵的 SHA-256 快取（小寫十六進位）。只在本次執行內有效。"""

    def __init__(self, workers: int = DEFAULT_WORKERS):
        self._workers = max(1, int(workers))
        self._digests: Dict[Path, Union[str, OSError]] = {}

    def __len__(self) -> int:
        return len(self._digests)

    def __contains__(self, path: object) -> bool:
        return path in self._digests

    def sha256(self, path: Path) -> str:
        """回傳檔案的 SHA-256；讀檔失敗時丟出（並記住）原本的 ``OSError``。

        ``path`` 必須是呼叫端已經 ``resolve()`` 過的路徑，快取以它為鍵。
        """
        result = self._digests.get(path)
        if result is None:
            result = _sha256_file(path)
            self._digests[path] = result
        if isinstance(result, OSError):
            raise result
        return result

    def prefetch(self, paths: Iterable[Path]) -> None:
        """用執行緒池平行算一批檔案的 hash（分塊讀檔，不會整檔載入記憶體）。

        已在快取中的路徑、重複的路徑與目前不是一般檔案的路徑會略過；
        讀檔失敗會被記住，不在這裡丟出。
        """
        pending = list(dict.fromkeys(path for path in paths if path not in self._digests))
        if not pending:
            return
        if self._workers == 1 or len(pending) == 1:
            results: Iterable[object] = map(_prefetch_one, pending)
            for path, result in zip(pending, results):
                if result is not _NOT_A_FILE:
                    self._digests[path] = result  # type: ignore[assignment]
            return
        with ThreadPoolExecutor(max_workers=self._workers) as pool:
            for path, result in zip(pending, pool.map(_prefetch_one, pending)):
                if result is not _NOT_A_FILE:
                    self._digests[path] = result  # type: ignore[assignment]


__all__ = ["DEFAULT_WORKERS", "RawHashCache"]
