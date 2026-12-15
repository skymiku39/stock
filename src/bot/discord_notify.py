"""DiscordNotifier -- 透過 Discord bot 私訊推播通知（介面與 TelegramNotifier 的 enabled／send／send_plain 相同）。

做法：先用 `POST /users/@me/channels` 取得與使用者的私訊頻道（同一個程序內快取），
再 `POST /channels/{id}/messages` 送出。bot 必須和使用者在同一個伺服器裡，
而且使用者在那個伺服器允許「來自伺服器成員的私人訊息」，否則 Discord 回 403（代碼 50007）。

    python -m bot.discord_notify --test "測試訊息"   # 送一則測試私訊，不印 token

不新增套件：只用既有的 requests。token 只放在 Authorization 標頭，日誌不記 token 與回應全文。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Optional

import requests

from bot.utils import get_logger

API_BASE = "https://discord.com/api/v10"
MAX_CONTENT = 2000  # Discord 單則訊息上限
MAX_RETRY_AFTER = 5.0  # 被限流時最多等幾秒重試一次；更久就放棄這則
SERVER_ERROR_WAIT = 1.0  # 5xx（Discord 端暫時性錯誤）時等這麼久重試一次
_TAG = re.compile(r"</?(?:b|i|u|s|pre|code)>", re.IGNORECASE)


def to_discord_text(text: str) -> str:
    """把 Telegram 用的 HTML 標記拿掉，並截到 Discord 的長度上限。"""
    plain = _TAG.sub("", str(text))
    plain = plain.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    if len(plain) > MAX_CONTENT:
        plain = plain[: MAX_CONTENT - 1] + "…"
    return plain


class DiscordNotifier:
    def __init__(self, bot_token: str = "", user_id: str = "",
                 logger: Optional[logging.Logger] = None, session=None,
                 sleep=time.sleep):
        self.bot_token = (bot_token or "").strip()
        self.user_id = (user_id or "").strip()
        self.logger = logger or get_logger("notifier")
        self._session = session or requests.Session()
        self._sleep = sleep
        self._channel_id = ""
        self._lock = threading.Lock()
        self._enabled = bool(self.bot_token and self.user_id)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def send(self, text: str) -> None:
        """在背景執行緒送出，不阻塞盯盤；不拋例外。"""
        if not self._enabled:
            return
        threading.Thread(target=self.send_plain, args=(text,), daemon=True).start()

    def send_plain(self, text: str) -> bool:
        """同步送出，回傳是否成功；未設定回 False。不拋例外。"""
        if not self._enabled:
            return False
        try:
            with self._lock:
                channel = self._dm_channel()
                if not channel:
                    return False
                sent = self._post(f"{API_BASE}/channels/{channel}/messages",
                                  {"content": to_discord_text(text),
                                   "allowed_mentions": {"parse": []}}) is not None
            if sent:
                # 成功也記一行：原本只有失敗才有日誌，事後無法確認排程觸發的通知有沒有送出。
                self.logger.info("Discord 已送出：%s", (text.strip().splitlines() or [""])[0][:60])
            return sent
        except Exception as exc:  # noqa: BLE001 - 例外內容可能含標頭，不記內容，只記類別
            self.logger.warning("Discord 發送例外：%s", type(exc).__name__)
            return False

    def send_embed(self, embed: dict, *, image: Optional[bytes] = None,
                   image_name: str = "chart.png", content: str = "") -> bool:
        """同步送出一張嵌入卡片，可附一張圖（卡片用 attachment://<image_name> 引用）。

        回傳是否成功；未設定回 False。不拋例外。
        """
        if not self._enabled:
            return False
        payload = {"embeds": [embed], "allowed_mentions": {"parse": []}}
        if content:
            payload["content"] = to_discord_text(content)
        try:
            with self._lock:
                channel = self._dm_channel()
                if not channel:
                    return False
                url = f"{API_BASE}/channels/{channel}/messages"
                if image:
                    payload["attachments"] = [{"id": 0, "filename": image_name}]
                    sent = self._post(url, payload, files={
                        "files[0]": (image_name, image, "image/png")}) is not None
                else:
                    sent = self._post(url, payload) is not None
            if sent:
                # 卡片成功也記一行：原本只有純文字有紀錄，改送卡片後日誌裡就看不出有沒有送出。
                self.logger.info("Discord 已送出（卡片%s）：%s", "＋圖" if image else "",
                                 str(embed.get("title") or "")[:60])
            return sent
        except Exception as exc:  # noqa: BLE001 - 例外內容可能含標頭，不記內容，只記類別
            self.logger.warning("Discord 發送例外：%s", type(exc).__name__)
            return False

    # ------------------------------------------------------------------

    def _headers(self, *, json_body: bool = True) -> dict:
        headers = {"Authorization": f"Bot {self.bot_token}",
                   "User-Agent": "DiscordBot (stock-bot, 1.0)"}
        if json_body:  # 附檔時由 requests 自己產生 multipart 的 Content-Type
            headers["Content-Type"] = "application/json"
        return headers

    def _dm_channel(self) -> str:
        if not self._channel_id:
            data = self._post(f"{API_BASE}/users/@me/channels", {"recipient_id": self.user_id})
            self._channel_id = str((data or {}).get("id") or "")
            if data is not None and not self._channel_id:  # 失敗時 _post 已記過原因
                self.logger.warning("Discord 沒有回傳私訊頻道的 id，無法送出")
        return self._channel_id

    def _post(self, url: str, payload: dict, files: Optional[dict] = None) -> Optional[dict]:
        for attempt in range(2):
            if files:
                resp = self._session.post(url, data={"payload_json": json.dumps(payload)},
                                          files=files, headers=self._headers(json_body=False),
                                          timeout=30)
            else:
                resp = self._session.post(url, json=payload, headers=self._headers(), timeout=10)
            if resp.status_code == 429 and attempt == 0:
                wait = _retry_after(resp)
                if wait is not None and wait <= MAX_RETRY_AFTER:
                    self._sleep(wait)
                    continue
            if 500 <= resp.status_code < 600 and attempt == 0:
                self._sleep(SERVER_ERROR_WAIT)
                continue
            if not resp.ok:
                self.logger.warning("Discord 發送失敗：HTTP %s%s", resp.status_code, _error_hint(resp))
                return None
            try:
                return resp.json() or {}
            except ValueError:
                return {}
        return None


def _retry_after(resp) -> Optional[float]:
    try:
        return float(resp.json().get("retry_after"))
    except (ValueError, TypeError, AttributeError):
        return None


def _error_hint(resp) -> str:
    try:
        code = resp.json().get("code")
    except (ValueError, AttributeError):
        code = None
    hints = {50007: "（無法私訊：bot 要和你在同一個伺服器，並允許伺服器成員私訊）",
             10013: "（找不到這個使用者 ID）", 0: ""}
    if resp.status_code == 401:
        return "（token 無效）"
    return f"，代碼 {code}{hints.get(code, '')}" if code else ""


def main(argv=None) -> int:
    import argparse

    from bot.config import Settings
    from bot.utils import configure_utf8_stdio

    configure_utf8_stdio()
    p = argparse.ArgumentParser(description="Discord 私訊通知測試")
    p.add_argument("--test", metavar="訊息", required=True, help="送出的測試訊息")
    args = p.parse_args(argv)
    s = Settings()
    n = DiscordNotifier(s.discord_bot_token, s.discord_user_id)
    if not n.enabled:
        print("Discord 未設定（DISCORD_BOT_TOKEN 或 DISCORD_USER_ID 為空），未送出")
        return 1
    if n.send_plain(args.test):
        print("Discord 已送出")
        return 0
    print("Discord 送出失敗（看 log/notifier_*.log 的原因；常見是 bot 沒和你在同一個伺服器）")
    return 1


if __name__ == "__main__":
    import sys

    sys.exit(main())
