"""Claude Message Batches API（半價、非同步）的薄包裝；每日研究的第一輪用它（``CLAUDE_API_BATCH``）。

- 建立、查詢、取回、取消、列出：``client.messages.batches.create／retrieve／results／cancel／list``
  （anthropic SDK 2.18，``anthropic/resources/messages/batches.py``）。
- 請求參數和同步呼叫相同（``ClaudeClient.build_request``）；批次不接受 ``stream`` 與 ``fallbacks``，
  所以主模型拒答時沒有後援，呼叫端要自己改走同步重送。
- 結果的順序不保證，一律依 ``custom_id`` 對應。
- SDK 的例外一律轉成 ``BatchError``，訊息用 ``claude_client.describe_error`` 的字串
  （帳單以 ``billing:`` 開頭、額度是 ``rate limit``……），``model_availability.error_kind`` 照常分類。
- 這是計費 API：建立批次就會花錢（成功的請求才計費）。測試一律換掉 ``sdk_for``，不連網。
"""
from __future__ import annotations

from typing import Any, Dict, Iterator, List

# custom_id 的前綴：狀態檔遺失時，用它從 batches.list 認出自己送的批次（之後接 YYYYMMDD）。
CUSTOM_ID_PREFIX = "vr-"


class BatchError(RuntimeError):
    """批次 API 呼叫失敗；``str(exc)`` 是 ``describe_error`` 的分類字串。

    ``status`` 是 HTTP 狀態碼（連線錯誤、逾時與其他例外是 None）。
    """

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status

    @property
    def definite(self) -> bool:
        """伺服器明確拒絕（4xx，但不含 408 逾時、409 衝突、429 限流）：可以確定這次沒有建立任何東西。

        逾時、連線錯誤、5xx、429 都可能已經在伺服器端完成，要先用 batches.list 確認。
        """
        return self.status is not None and 400 <= self.status < 500 and self.status not in (408, 409, 429)


def sdk_for(client: Any) -> Any:
    """``ClaudeClient`` 底下的 anthropic SDK 用戶端（金鑰與逾時沿用同步呼叫的設定）。"""
    return client._sdk()


def custom_id(attempt_id: str, batch_id: str) -> str:
    """``vr-<attempt_id>-<batch_id>``；attempt_id 以日期開頭（YYYYMMDD_HHMMSS_ffffff），長度遠低於 64。"""
    return f"{CUSTOM_ID_PREFIX}{attempt_id}-{batch_id}"


def day_prefix(day: str) -> str:
    """某一天（``YYYY-MM-DD``）送出的 custom_id 共同前綴。"""
    return CUSTOM_ID_PREFIX + day.replace("-", "")


def parse_custom_id(value: str) -> tuple[str, str] | None:
    """``vr-<attempt_id>-<batch_id>`` → (attempt_id, batch_id)；不是這個格式回 None。"""
    if not str(value).startswith(CUSTOM_ID_PREFIX):
        return None
    attempt, sep, batch = str(value)[len(CUSTOM_ID_PREFIX):].rpartition("-")
    return (attempt, batch) if sep and attempt and batch else None


def _call(model: str, fn, *args, **kwargs):
    from bot.claude_client import describe_error
    try:
        return fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - 分類見 describe_error
        status = getattr(exc, "status_code", None)
        raise BatchError(describe_error(exc, model), status if isinstance(status, int) else None) from exc


def create(sdk: Any, requests: List[Dict[str, Any]], *, model: str = "") -> Any:
    """送出一個批次；``requests`` 是 ``[{"custom_id": ..., "params": {...}}]``。回傳 ``MessageBatch``。

    關掉 SDK 的自動重試（預設 2 次）：建立批次沒有冪等鍵，逾時或 5xx 後自動重送可能建立兩個批次。
    失敗時由呼叫端依 ``BatchError.definite`` 判斷，不確定的先用 batches.list 確認。
    """
    quiet = sdk.with_options(max_retries=0) if hasattr(sdk, "with_options") else sdk
    return _call(model, quiet.messages.batches.create, requests=requests)


def retrieve(sdk: Any, batch_id: str, *, model: str = "") -> Any:
    return _call(model, sdk.messages.batches.retrieve, batch_id)


def cancel(sdk: Any, batch_id: str, *, model: str = "") -> Any:
    """要求取消；狀態先變成 canceling，處理中的請求做完後才 ended（已完成的照樣計費）。"""
    return _call(model, sdk.messages.batches.cancel, batch_id)


def results(sdk: Any, batch_id: str, *, model: str = "") -> List[Any]:
    """批次結束後的所有結果（``MessageBatchIndividualResponse``）；一次讀完，讀到一半失敗就整個重來。"""
    return _call(model, lambda: list(sdk.messages.batches.results(batch_id)))


def recent(sdk: Any, *, limit: int = 100, model: str = "") -> Iterator[Any]:
    """最近的批次（自動翻頁），最多 ``limit`` 個。"""
    def collect():
        found = []
        for batch in sdk.messages.batches.list(limit=min(limit, 100)):
            found.append(batch)
            if len(found) >= limit:
                break
        return found
    return iter(_call(model, collect))


def outcome(result: Any) -> Dict[str, Any]:
    """一筆結果 → ``{"custom_id", "type", "message"}``（succeeded）或 ``{"error_type", "error"}``（errored）。

    type 是 succeeded／errored／canceled／expired。
    """
    body = getattr(result, "result", None)
    kind = str(getattr(body, "type", "") or "")
    out: Dict[str, Any] = {"custom_id": str(getattr(result, "custom_id", "")), "type": kind}
    if kind == "succeeded":
        out["message"] = getattr(body, "message", None)
    elif kind == "errored":
        error = getattr(getattr(body, "error", None), "error", None)
        out["error_type"] = str(getattr(error, "type", "") or "")
        out["error"] = str(getattr(error, "message", "") or out["error_type"] or "errored")[:300]
    return out
