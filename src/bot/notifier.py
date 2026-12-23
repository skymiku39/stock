"""TelegramNotifier -- 透過 Telegram Bot API 推播通知。

失敗時的處理（#136，作法同 discord_notify 的 #134）：
- 單次請求：被限流（等待 ≤ 5 秒）、5xx、確定沒連上（見 `never_connected`）各重試一次。讀取逾時、
  連上後才斷線不在這一層重試（對方可能已經收到，馬上再送會重複）。
- `send`（背景送出）：暫時性失敗（429、5xx、連線或逾時例外）依 `RESEND_WAITS` 的間隔補送，
  對方要求等更久（429 的 retry_after）就照對方的，最多 `MAX_RESEND_WAIT` 秒；補送的訊息
  開頭標明原訂時間；token 無效、chat not found 這類永久性失敗不補送。
  補送只在同一個行程內，行程結束時還沒補送的會遺失。
- `send_plain`（同步）不補送，由呼叫端自己決定。
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Optional

import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError

from bot.utils import get_logger, now_tw

MAX_TEXT = 4096  # Telegram 單則訊息上限；超過會整則被拒絕（400 message is too long）
MAX_RETRY_AFTER = 5.0  # 被限流時最多等幾秒重試一次；更久就放棄這則
SERVER_ERROR_WAIT = 1.0  # 5xx 時等這麼久重試一次
CONNECT_ERROR_WAIT = 1.0  # 確定沒連上（拒絕連線、DNS、連線逾時）時等這麼久重試一次
RESEND_WAITS = (30.0, 120.0, 300.0)  # 背景送出沒送到時，依序等這幾秒各補送一次
MAX_RESEND_WAIT = 600.0  # 對方要求的 retry_after 再長，補送也最多等這麼久
_TAG = re.compile(r"</?(?:b|i|u|s|pre|code)>", re.IGNORECASE)


def to_plain_text(text: str) -> str:
    """拿掉簡單的 HTML 標記並還原跳脫字元；HTML 解析失敗時改送這個。"""
    plain = _TAG.sub("", str(text))
    return plain.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def never_connected(exc: Exception) -> bool:
    """連線確定沒建立起來（連線逾時、拒絕連線、DNS 失敗）：請求沒送出去，馬上重送不會重複。

    其他 ConnectionError（例如對方收完請求才斷線）不能確定，回 False。discord_notify 也用這個。
    """
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return True
    cause = exc.args[0] if isinstance(exc, requests.ConnectionError) and exc.args else None
    return isinstance(cause, MaxRetryError) and isinstance(cause.reason, NewConnectionError)


def resend_wait(planned: float, retry_after: Optional[float]) -> float:
    """背景補送要等的秒數：原訂等待與對方要求的 retry_after 取較長的，後者以 MAX_RESEND_WAIT 為限。"""
    return max(planned, min(retry_after or 0.0, MAX_RESEND_WAIT))


def _retry_after(resp) -> Optional[float]:
    """429 回應要求等待的秒數；不是 429 或讀不到時回 None。"""
    if getattr(resp, "status_code", 0) != 429:
        return None
    try:
        return float(resp.json()["parameters"]["retry_after"])
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def _retry_wait(resp) -> Optional[float]:
    """這個回應值得在單次請求內重試時回傳要等的秒數，否則回 None。"""
    status = getattr(resp, "status_code", 0) or 0
    if status == 429:
        wait = _retry_after(resp)
        return wait if wait is not None and 0 <= wait <= MAX_RETRY_AFTER else None
    return SERVER_ERROR_WAIT if 500 <= status < 600 else None


class TelegramNotifier:
    """非同步 (背景執行緒) 發送 Telegram 訊息，避免阻塞主流程。"""

    SEND_URL = "https://api.telegram.org/bot{token}/sendMessage"

    def __init__(
        self,
        bot_token: str = "",
        chat_id: str = "",
        logger: Optional[logging.Logger] = None,
        sleep=time.sleep,
        resend_waits=RESEND_WAITS,
        extra_senders=(),
    ):
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.logger = logger or get_logger("notifier")
        self._sleep = sleep
        self._resend_waits = tuple(resend_waits or ())
        # send（含 notify_*）的同一段文字另外交給這些通道（例如 Discord 的 send）
        self._extra_senders = tuple(extra_senders or ())
        self._enabled = bool(bot_token and chat_id)

        if not self._enabled:
            self.logger.info("Telegram 通知未設定 (BOT_TOKEN 或 CHAT_ID 為空)，跳過")

    @property
    def enabled(self) -> bool:
        return self._enabled

    def send(self, text: str) -> None:
        """在背景執行緒發送訊息；暫時性失敗會在背景補送。不拋例外。

        有 extra_senders 時同一段文字也轉送過去（Telegram 未設定也照送），一個通道失敗不影響其他。
        """
        for sender in self._extra_senders:
            try:
                sender(text)
            except Exception as exc:  # noqa: BLE001 - 例外內容可能含憑證，只記類別
                self.logger.warning("轉送通知例外：%s", type(exc).__name__)
        if not self._enabled:
            return
        threading.Thread(
            target=self._do_send, args=(text,), daemon=True,
        ).start()

    def send_plain(self, text: str) -> bool:
        """同步發送純文字（不做 HTML 解析），回傳是否成功；未設定回 False。不拋例外。"""
        if not self._enabled:
            return False
        sent = self._post({"chat_id": self.chat_id, "text": text}) is True
        if sent:  # 成功也記一行：原本只有失敗才有日誌，事後無法確認排程觸發的通知有沒有送出
            self.logger.info("Telegram 已送出：%s", (text.strip().splitlines() or [""])[0][:60])
        return sent

    def _do_send(self, text: str) -> None:
        """背景送出用：先送一次；暫時性失敗依 resend_waits 補送。不拋例外。"""
        try:
            payload = {"chat_id": self.chat_id, "text": text, "parse_mode": "HTML"}
            due = now_tw()
            result, retry_after = self._request(payload)
            if result is not None:  # 送到了，或重送也不會好
                return
            # 通知有時效：補送的那一則要讓人看得出它是延遲的
            payload["text"] = f"（補送，原訂 {due:%H:%M}）\n{text}"
            for wait in self._resend_waits:
                self._sleep(resend_wait(wait, retry_after))
                result, retry_after = self._request(payload)
                if result is not None:
                    return
            self.logger.warning("Telegram 補送 %d 次後仍沒送到，放棄：%s",
                                len(self._resend_waits),
                                (str(text).strip().splitlines() or [""])[0][:60])
        except Exception as exc:  # noqa: BLE001 - 背景執行緒不能把例外丟出去；內容可能含 URL，只記類別
            self.logger.warning("Telegram 背景送出例外：%s", type(exc).__name__)

    def _post(self, payload: dict) -> Optional[bool]:
        """送出一則，只回傳結果（見 `_request`）；不拋例外。"""
        return self._request(payload)[0]

    def _request(self, payload: dict) -> tuple:
        """送出一則；不拋例外。回傳（結果, 被限流時對方要求等待的秒數或 None）。

        結果 True 表示送到；None 表示暫時性失敗（429、5xx、連線或逾時例外），之後重送可能成功；
        False 表示永久性失敗。
        過長的訊息先截到上限；HTML 解析失敗時改用純文字再送一次；
        被限流（等待時間短）、伺服器錯誤或確定沒連上時重試一次。
        """
        url = self.SEND_URL.format(token=self.bot_token)
        payload = dict(payload)
        text = str(payload.get("text", ""))
        if len(text) > MAX_TEXT:
            self.logger.warning("Telegram 訊息過長（%d 字），已截到 %d 字", len(text), MAX_TEXT)
            payload["text"] = text[: MAX_TEXT - 1] + "…"
        retried = reconnected = False
        try:
            for _ in range(4):  # 最多：原本一次＋改純文字一次＋重試一次＋重新連線一次
                try:
                    resp = requests.post(url, json=payload, timeout=10)
                except requests.ConnectionError as exc:
                    # 連上後才斷線時對方可能已經收到，不在這裡重試，交給背景補送
                    if reconnected or not never_connected(exc):
                        raise
                    reconnected = True
                    self._sleep(CONNECT_ERROR_WAIT)
                    continue
                if resp.ok:
                    return True, None
                if (payload.get("parse_mode") and getattr(resp, "status_code", 0) == 400
                        and "parse entities" in str(resp.text)):
                    # 內容含未跳脫的 < 或 &（例如錯誤訊息）：改純文字，不要整則丟掉
                    self.logger.warning("Telegram HTML 解析失敗，改用純文字重送")
                    payload = {"chat_id": payload.get("chat_id"),
                               "text": to_plain_text(payload["text"])}
                    continue
                wait = None if retried else _retry_wait(resp)
                if wait is not None:
                    retried = True
                    self._sleep(wait)
                    continue
                self.logger.warning("Telegram 發送失敗: %s", resp.text)
                status = getattr(resp, "status_code", 0) or 0
                return (None if status == 429 or 500 <= status < 600 else False), _retry_after(resp)
            return False, None
        except Exception as exc:
            # 例外訊息可能含 token 的 URL，不記內容，只記類別
            self.logger.warning("Telegram 發送例外：%s", type(exc).__name__)
            return (None if isinstance(exc, requests.RequestException) else False), None

    # ------------------------------------------------------------------
    # 便捷方法
    # ------------------------------------------------------------------

    def notify_start(
        self,
        symbols: list[str],
        simulation: bool,
        run_mode: str = "trade",
    ) -> None:
        if run_mode == "watch":
            mode = "看盤"
        elif run_mode == "report":
            mode = "報表"
        else:
            mode = "模擬" if simulation else "實單"
        self.send(f"🤖 <b>Stock Bot 啟動</b> [{mode}]\n監控: {', '.join(symbols)}")

    def notify_buy(self, symbol: str, price: float, qty: int) -> None:
        self.send(f"📈 <b>買進</b> {symbol}\n價格: {price:.2f} | 張數: {qty}")

    def notify_sell(self, symbol: str, price: float, qty: int, reason: str) -> None:
        label = {"sl": "停損", "tp": "停利", "trail": "移動停利", "close": "收盤出場"}.get(reason, reason)
        self.send(f"📉 <b>賣出 ({label})</b> {symbol}\n價格: {price:.2f} | 張數: {qty}")

    def notify_closure(self, summary: str) -> None:
        self.send(f"📋 <b>收盤結算</b>\n<pre>{summary}</pre>")

    def notify_error(self, error: str) -> None:
        self.send(f"⚠️ <b>異常</b>\n{error}")

    def notify_shutdown(self) -> None:
        self.send("🛑 <b>Stock Bot 已停止</b>")


def main(argv=None) -> int:
    """python -m bot.notifier --test "訊息"：送一則測試訊息，只印結果，不印 token。"""
    import argparse

    from bot.config import Settings
    from bot.utils import configure_utf8_stdio

    configure_utf8_stdio()
    p = argparse.ArgumentParser(description="Telegram 通知測試")
    p.add_argument("--test", metavar="訊息", required=True, help="送出的測試訊息")
    args = p.parse_args(argv)
    s = Settings()
    n = TelegramNotifier(s.telegram_bot_token, s.telegram_chat_id)
    if not n.enabled:
        print("Telegram 未設定（TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID 為空），未送出")
        return 1
    if n.send_plain(args.test):
        print("Telegram 已送出")
        return 0
    print("Telegram 送出失敗（檢查 token、chat id，或先對 bot 按 Start）")
    return 1


if __name__ == "__main__":
    import sys

    sys.exit(main())
