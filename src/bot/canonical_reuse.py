"""同一筆財務事實重抓後沒有變，就沿用已經入庫的那一份。

官方端點每天回的是全市場整份檔案，每次抓取都有新的 ``source_document_id``。研究文件、證據與
claim 的識別碼都含來源 id 與抓取時間，因此數值一字未改的月營收／季報／股利／估值，過去每天都會
再存一整套（2026-12-24 抽樣：2,206 筆股利對應約 15 萬份研究文件）。

判斷條件要同時成立，任一不符就照常寫入：
1. 業務欄位與品質狀態都相同；
2. 既有那一份的研究文件與 claim 已完整寫入；
3. 既有那一份引用的原始檔還在，可以回放。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional, Sequence

from bot.source_registry import resolve_source_document_path


def reusable(
    root: Path,
    db: Any,
    existing: Optional[Any],
    incoming: Any,
    fields: Sequence[str],
    last_claim_id: Any,
) -> bool:
    """``last_claim_id(existing)`` 回傳該列最後寫入的 claim id；它存在代表整套都寫完了。"""
    if existing is None or not str(existing.source_record_id or "").startswith("source-doc:"):
        return False
    if any(getattr(existing, name) != getattr(incoming, name) for name in (*fields, "quality_status")):
        return False
    if db.get_claim(last_claim_id(existing)) is None:
        return False
    source = db.get_source_document(existing.source_record_id)
    return source is not None and resolve_source_document_path(Path(root), source).is_file()


__all__ = ["reusable"]
