"""TelegramNotifier -- 透過 Telegram Bot API 推播通知。"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Optional

import requests

from bot.utils import get_logger

MAX_TEXT = 4096  # Telegram 單則訊息上限；超過會整則被拒絕（400 message is too long）
MAX_RETRY_AFTER = 5.0  # 被限流時最多等幾秒重試一次；更久就放棄這則
SERVER_ERROR_WAIT = 1.0  # 5xx 時等這麼久重試一次
_TAG = re.compile(r"</?(?:b|i|u|s|pre|code)>", re.IGNORECASE)


def to_plain_text(text: str) -> str:
    """拿掉簡單的 HTML 標記並還原跳脫字元；HTML 解析失敗時改送這個。"""
    plain = _TAG.sub("", str(text))
    return plain.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def _retry_wait(resp) -> Optional[float]:
    """這個回應值得重試時回傳要等的秒數，否則回 None。"""
    status = getattr(resp, "status_code", 0) or 0
    if status == 429:
        try:
            wait = float(resp.json()["parameters"]["retry_after"])
        except (ValueError, TypeError, KeyError, AttributeError):
            return None
        return wait if 0 <= wait <= MAX_RETRY_AFTER else None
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
    ):
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.logger = logger or get_logger("notifier")
        self._sleep = sleep
        self._enabled = bool(bot_token and chat_id)

        if not self._enabled:
            self.logger.info("Telegram 通知未設定 (BOT_TOKEN 或 CHAT_ID 為空)，跳過")

    @property
    def enabled(self) -> bool:
        return self._enabled

    def send(self, text: str) -> None:
        """在背景執行緒發送訊息。"""
        if not self._enabled:
            return
        threading.Thread(
            target=self._do_send, args=(text,), daemon=True,
        ).start()

    def send_plain(self, text: str) -> bool:
        """同步發送純文字（不做 HTML 解析），回傳是否成功；未設定回 False。不拋例外。"""
        if not self._enabled:
            return False
        sent = self._post({"chat_id": self.chat_id, "text": text})
        if sent:  # 成功也記一行：原本只有失敗才有日誌，事後無法確認排程觸發的通知有沒有送出
            self.logger.info("Telegram 已送出：%s", (text.strip().splitlines() or [""])[0][:60])
        return sent

    def _do_send(self, text: str) -> None:
        self._post({"chat_id": self.chat_id, "text": text, "parse_mode": "HTML"})

    def _post(self, payload: dict) -> bool:
        """送出一則；不拋例外。

        過長的訊息先截到上限；HTML 解析失敗時改用純文字再送一次；
        被限流（等待時間短）或伺服器錯誤時重試一次。
        """
        url = self.SEND_URL.format(token=self.bot_token)
        payload = dict(payload)
        text = str(payload.get("text", ""))
        if len(text) > MAX_TEXT:
            self.logger.warning("Telegram 訊息過長（%d 字），已截到 %d 字", len(text), MAX_TEXT)
            payload["text"] = text[: MAX_TEXT - 1] + "…"
        retried = False
        try:
            for _ in range(3):  # 最多：原本一次＋改純文字一次＋重試一次
                resp = requests.post(url, json=payload, timeout=10)
                if resp.ok:
                    return True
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
                return False
            return False
        except Exception as exc:
            # 例外訊息可能含 token 的 URL，不記內容，只記類別
            self.logger.warning("Telegram 發送例外：%s", type(exc).__name__)
            return False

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
