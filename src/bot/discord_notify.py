"""DiscordNotifier -- 透過 Discord bot 推播通知（介面與 TelegramNotifier 的 enabled／send／send_plain 相同）。

目的地有兩種，可以同時有多個（`DISCORD_USER_ID`、`DISCORD_CHANNEL_IDS` 都能用逗號分隔填多個）：

- 私訊：先用 `POST /users/@me/channels` 取得與使用者的私訊頻道（同一個程序內快取），
  再 `POST /channels/{id}/messages` 送出。bot 必須和使用者在同一個伺服器裡，
  而且使用者在那個伺服器允許「來自伺服器成員的私人訊息」，否則 Discord 回 403（代碼 50007）。
- 伺服器頻道：直接 `POST /channels/{id}/messages`。bot 要在那個伺服器裡，而且在該頻道有
  「檢視頻道、傳送訊息、嵌入連結、附加檔案」權限，否則回 403（代碼 50001 或 50013）。

同一則訊息每個目的地各送一次，互不影響；只要有一個送到就回 True（呼叫端因此不會整批重送、
已經收到的人不會收到第二則），沒送到的目的地記一行警告。

哪些內容送哪裡（頻道裡的其他人看得到，私人內容不能進頻道）：
- 只私訊擁有者（`DISCORD_USER_ID` 的第一個人，用 `owner_notifier`）：盯盤提醒（券商實際庫存）、
  每日研究摘要、系統異常、看門狗通知。
- 私訊擁有者，另外加送 `DISCORD_TRADE_CHANNEL_IDS`：模擬盤的交易事件（`SIMULATION=true` 時；
  真實委託只私訊擁有者）。
- 依工作類別加送的頻道（`category_notifier`；設定留空就只私訊擁有者）：`DISCORD_CHANNEL_INTRADAY`
  模擬盤交易事件、`DISCORD_CHANNEL_COLLECTION` 每日資料收集結果（只送頻道）、`DISCORD_CHANNEL_ANALYSIS`
  每日研究摘要、`DISCORD_CHANNEL_SYSTEM` 系統異常與看門狗、`DISCORD_CHANNEL_DEV` 開發與測試結果。
  盯盤提醒（券商實際庫存）不屬於任何類別，一律只私訊。
- 送所有目的地（直接用 `DiscordNotifier` 帶 `channel_ids`）：美股隔夜重點，以及測試訊息
  （`--test`、儀表板）。`DISCORD_CHANNEL_IDS` 的頻道只會收到這兩類。

失敗時的處理（#134）：
- 單次請求：被限流（等待 ≤ 5 秒）、5xx、確定沒連上各重試一次。讀取逾時、連上後才斷線不在這一層
  重試（對方可能已經收到，馬上再送會重複）。
- `send`（背景送出，盯盤提醒用）：暫時性失敗（限流、5xx、連線問題）而沒送到的目的地，在背景
  依 `RESEND_WAITS` 的間隔補送，只補沒送到的；對方要求等更久（429 的 retry_after）
  就照對方的，最多 600 秒；補送的訊息開頭標明原訂時間。權限不足、token 無效
  這類重送也不會好的失敗不在這裡補送。
- `send_plain`、`send_embed`（同步）全部沒送到時由呼叫端自己決定（隔夜重點、每日研究摘要各有補送）。
- 建立時有給 `root`：每則全文與結果記在 `data/notify_sent/`；沒送到的目的地放進 `data/notify_outbox/`，
  由 `bot.health_notify` 每 15 分鐘補送（見 `bot.notify_outbox`），行程結束也不會遺失。

通知下面的快捷按鈕：建立時有給 `root`、而且聊天機器人（`bot.discord_chat`）在線上時，認得的通知下面會附一排按鈕
（例如系統異常附「系統狀態」「今天工作總表」，盯盤提醒附那一檔的報價與公告；對照表在 `bot.discord_panel.QUICK`）。
按鈕由聊天機器人回應，結果只有點的人看得到。按鈕只是附加的：機器人不在線上就不附，Discord 不接受時（HTTP 400）
拿掉按鈕重送，通知本身不會因此送不到。

    python -m bot.discord_notify --test "測試訊息"   # 送一則測試私訊，不印 token

不新增套件：只用既有的 requests。token 只放在 Authorization 標頭，日誌不記 token 與回應全文。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import requests

from bot import notify_outbox, problem_notes
from bot.notifier import never_connected, resend_wait
from bot.utils import get_logger, now_tw

API_BASE = "https://discord.com/api/v10"
MAX_CONTENT = 2000  # Discord 單則訊息上限
MAX_RETRY_AFTER = 5.0  # 被限流時最多等幾秒重試一次；更久就放棄這則
SERVER_ERROR_WAIT = 1.0  # 5xx（Discord 端暫時性錯誤）時等這麼久重試一次
CONNECT_ERROR_WAIT = 1.0  # 確定沒連上（拒絕連線、DNS、連線逾時）時等這麼久重試一次
RESEND_WAITS = (30.0, 120.0, 300.0)  # 背景送出沒送到時，依序等這幾秒各補送一次
_TAG = re.compile(r"</?(?:b|i|u|s|pre|code)>", re.IGNORECASE)


def parse_ids(value) -> list:
    """把「1, 2；3」這種字串（或清單）整理成不重複的 ID 清單，順序不變。"""
    if not value:
        return []
    parts = re.split(r"[\s,;，；]+", value) if isinstance(value, str) else [str(v) for v in value]
    return list(dict.fromkeys(p.strip() for p in parts if p and p.strip()))


def to_discord_text(text: str) -> str:
    """把 Telegram 用的 HTML 標記拿掉，並截到 Discord 的長度上限。"""
    plain = _TAG.sub("", str(text))
    plain = plain.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    if len(plain) > MAX_CONTENT:
        plain = plain[: MAX_CONTENT - 1] + "…"
    return plain


def _delivered_to(targets: list, missed: list) -> str:
    """成功日誌用：targets 中實際送到的目的地數量（私訊、頻道分開算）。"""
    kinds = [kind for kind, target in targets if (kind, target) not in missed]
    return f"（送到：私訊 {kinds.count('user')} 個、頻道 {kinds.count('channel')} 個）"


class DiscordNotifier:
    def __init__(self, bot_token: str = "", user_id: str = "",
                 logger: Optional[logging.Logger] = None, session=None,
                 sleep=time.sleep, channel_ids="", resend_waits=RESEND_WAITS,
                 root: Optional[Path] = None) -> None:
        self.root = Path(root) if root else None  # 有給才寫發送紀錄與待補送匣
        self.bot_token = (bot_token or "").strip()
        self.user_ids = parse_ids(user_id)
        self.channel_ids = parse_ids(channel_ids)
        self.user_id = self.user_ids[0] if self.user_ids else ""
        self.logger = logger or get_logger("notifier")
        self._session = session or requests.Session()
        self._sleep = sleep
        self._resend_waits = tuple(resend_waits or ())
        self._transient = False  # 最近一次送出失敗是不是暫時性的（只在 _lock 內讀寫）
        self._retry_after: Optional[float] = None  # 最近一次 429 要求等待的秒數（只在 _lock 內讀寫）
        self._status = 0  # 最近一次送出失敗的 HTTP 狀態碼（只在 _lock 內讀寫）
        self._dm_channels: dict = {}  # 使用者 ID -> 私訊頻道 ID
        self._lock = threading.Lock()
        # 私訊在前、頻道在後：頻道出問題不會拖慢本人收到的那一則
        self._targets = ([("user", u) for u in self.user_ids]
                         + [("channel", c) for c in self.channel_ids])
        self._enabled = bool(self.bot_token and self._targets)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def send(self, text: str) -> None:
        """在背景執行緒送出，不阻塞盯盤；暫時性失敗會在背景補送。不拋例外。"""
        if not self._enabled:
            return
        threading.Thread(target=self._send_with_resend, args=(text, now_tw()), daemon=True).start()

    def send_plain(self, text: str) -> bool:
        """同步送出，回傳是否成功；未設定回 False。不拋例外。"""
        if not self._enabled:
            return False
        try:
            text = problem_notes.annotate(text)
        except Exception:  # noqa: BLE001 - 說明只是附加的，不能讓通知送不出去
            self.logger.warning("錯誤說明產生失敗，照原文送出", exc_info=True)
        missed, _, _ = self._send_text(text, self._targets)
        if len(missed) == len(self._targets):
            return False
        self._queue(missed, text)  # 只送到一部分：呼叫端會當成已送出，沒送到的由待補送匣補
        return True

    def _queue(self, targets: list, text: str) -> None:
        if self.root is not None and targets:
            notify_outbox.put(self.root, targets, text, now_tw())

    def queue_all(self, text: str) -> None:
        """整則都沒送到、但呼叫端已從別的管道（Telegram）送出而不會再試時，放進待補送匣。"""
        if self._enabled:
            self._queue(self._targets, text)

    def resend(self, text: str, targets: list) -> list:
        """只送給 targets，回傳仍沒送到的（補送用，不會再放進待補送匣）。不拋例外。"""
        return self._send_text(text, targets)[0] if self.bot_token else list(targets)

    def _buttons(self, title: str) -> list:
        """這則通知下面要附的快捷按鈕；不認得的通知、沒給 root、聊天機器人不在線上（點了沒人回應）都不附。"""
        if self.root is None:
            return []
        try:
            from bot import discord_panel
            rows = discord_panel.quick_actions(title)
            return rows if rows and discord_panel.chat_alive(self.root) else []
        except Exception:  # noqa: BLE001 - 按鈕只是附加的，算不出來不能影響通知
            return []

    def _post_message(self, url: str, payload: dict, files=None) -> bool:
        """送一則訊息；files 是「產生附檔」的函式（每次送出各建一份：requests 送過一次後不能重用）。

        附了快捷按鈕而 Discord 說格式不對（HTTP 400）時，拿掉按鈕再送一次：通知不能因為按鈕而送不到。
        """
        if self._post(url, payload, files=files() if files else None) is not None:
            return True
        if not payload.get("components") or self._status != 400:
            return False
        self.logger.warning("Discord 不接受通知上的按鈕，改送沒有按鈕的版本")
        bare = {key: value for key, value in payload.items() if key != "components"}
        return self._post(url, bare, files=files() if files else None) is not None

    def _send_text(self, text: str, targets: list) -> tuple:
        """把純文字送到 targets；回傳值同 `_deliver`。"""
        payload = {"content": to_discord_text(text), "allowed_mentions": {"parse": []}}
        buttons = self._buttons(text)
        if buttons:
            payload["components"] = buttons
        missed, retryable, retry_after = self._deliver(lambda url: self._post_message(url, payload), targets)
        if len(missed) < len(targets):
            # 成功也記一行：原本只有失敗才有日誌，事後無法確認排程觸發的通知有沒有送出。
            self.logger.info("Discord 已送出：%s%s", (text.strip().splitlines() or [""])[0][:60],
                             _delivered_to(targets, missed))
        if self.root is not None:
            notify_outbox.record(self.root, text, len(targets), missed)
        return missed, retryable, retry_after

    def _send_with_resend(self, text: str, due: datetime) -> None:
        """背景送出用：先送一次；暫時性失敗而沒送到的目的地依 RESEND_WAITS 補送。不拋例外。

        due 是呼叫 send 的時間：第一次送出可能等鎖或逾時，之後才取時間會偏晚。
        """
        try:
            missed, pending, retry_after = self._send_text(text, self._targets)
            held = [target for target in missed if target not in pending]  # 這裡不補送的（權限等）
            item = ""
            if self.root is not None and missed:
                # 先存檔再等：行程在等待期間結束也不會遺失。這裡還在補送時，別的行程先不要動它。
                wait = sum(resend_wait(w, retry_after) for w in self._resend_waits) + 120
                item = notify_outbox.put(self.root, missed, text, due, not_before=now_tw() + timedelta(seconds=wait))
            if not pending:
                return
            # 盯盤提醒有時效：補送的那一則要讓人看得出它是延遲的
            late = f"（補送，原訂 {due:%H:%M}）\n{text}"
            for wait in self._resend_waits:
                self._sleep(resend_wait(wait, retry_after))
                _, pending, retry_after = self._send_text(late, pending)
                if item:
                    notify_outbox.put(self.root, held + pending, text, due, item_id=item,
                                      not_before=now_tw() + timedelta(minutes=20) if pending else None)
                if not pending:
                    return
            self.logger.warning("Discord 補送 %d 次後仍有 %d 個目的地沒送到，%s：%s",
                                len(self._resend_waits), len(pending),
                                "留給待補送匣" if item else "放棄",
                                (text.strip().splitlines() or [""])[0][:60])
        except Exception as exc:  # noqa: BLE001 - 背景執行緒不能把例外丟出去；內容可能含標頭，只記類別
            self.logger.warning("Discord 背景送出例外：%s", type(exc).__name__)

    def send_embed(self, embed: dict, *, image: Optional[bytes] = None,
                   image_name: str = "chart.png", content: str = "", fallback_text: str = "") -> bool:
        """同步送出一張嵌入卡片，可附一張圖（卡片用 attachment://<image_name> 引用）。

        只送到一部分時，沒送到的目的地之後補送 fallback_text（純文字）。
        回傳是否成功；未設定回 False。不拋例外。
        """
        if not self._enabled:
            return False
        payload = {"embeds": [embed], "allowed_mentions": {"parse": []}}
        if content:
            payload["content"] = to_discord_text(content)
        if image:
            payload["attachments"] = [{"id": 0, "filename": image_name}]
        buttons = self._buttons(str(embed.get("title") or ""))
        if buttons:
            payload["components"] = buttons

        def post(url: str) -> bool:
            return self._post_message(url, payload, (lambda: {"files[0]": (image_name, image, "image/png")})
                                      if image else None)

        missed, _, _ = self._deliver(post, self._targets)
        sent = len(missed) < len(self._targets)
        if sent:
            # 卡片成功也記一行：原本只有純文字有紀錄，改送卡片後日誌裡就看不出有沒有送出。
            self.logger.info("Discord 已送出（卡片%s）：%s%s", "＋圖" if image else "",
                             str(embed.get("title") or "")[:60], _delivered_to(self._targets, missed))
            title = fallback_text or str(embed.get("title") or "")
            if self.root is not None:
                notify_outbox.record(self.root, title, len(self._targets), missed)
            self._queue(missed, title)
        return sent

    # ------------------------------------------------------------------

    def _deliver(self, post, targets: list) -> tuple:
        """targets 裡每個目的地各送一次（互不影響）。不拋例外。

        回傳（沒送到的目的地, 其中屬於暫時性失敗、之後重送可能會成功的,
        那些目的地被限流時要求等待的最長秒數或 None）。
        """
        missed, retryable, retry_after = [], [], None
        with self._lock:
            for kind, target in targets:
                self._transient, self._retry_after, self._status = False, None, 0
                try:
                    channel = self._dm_channel(target) if kind == "user" else target
                    if channel and post(f"{API_BASE}/channels/{channel}/messages"):
                        continue
                except Exception as exc:  # noqa: BLE001 - 例外內容可能含標頭，不記內容，只記類別
                    self.logger.warning("Discord 發送例外：%s", type(exc).__name__)
                    # 連線、逾時這類 requests 的例外是暫時性的；其他例外重送也不會好
                    self._transient = isinstance(exc, requests.RequestException)
                missed.append((kind, target))
                if self._transient:
                    retryable.append((kind, target))
                    if self._retry_after is not None:
                        retry_after = max(retry_after or 0.0, self._retry_after)
        if missed and len(targets) > 1:  # 只有一個目的地時，上面的失敗原因已經夠清楚
            self.logger.warning(
                "Discord 沒送到的目的地（共 %d 個，送到 %d 個）：%s", len(targets),
                len(targets) - len(missed),
                "、".join(f"{'私訊' if kind == 'user' else '頻道'} {target}" for kind, target in missed))
        return missed, retryable, retry_after

    def _headers(self, *, json_body: bool = True) -> dict:
        headers = {"Authorization": f"Bot {self.bot_token}",
                   "User-Agent": "DiscordBot (stock-bot, 1.0)"}
        if json_body:  # 附檔時由 requests 自己產生 multipart 的 Content-Type
            headers["Content-Type"] = "application/json"
        return headers

    def _dm_channel(self, user_id: str) -> str:
        if not self._dm_channels.get(user_id):
            data = self._post(f"{API_BASE}/users/@me/channels", {"recipient_id": user_id})
            self._dm_channels[user_id] = str((data or {}).get("id") or "")
            if data is not None and not self._dm_channels[user_id]:  # 失敗時 _post 已記過原因
                self.logger.warning("Discord 沒有回傳私訊頻道的 id，無法送出")
        return self._dm_channels[user_id]

    def _post(self, url: str, payload: dict, files: Optional[dict] = None) -> Optional[dict]:
        for attempt in range(2):
            try:
                if files:
                    resp = self._session.post(url, data={"payload_json": json.dumps(payload)},
                                              files=files, headers=self._headers(json_body=False),
                                              timeout=30)
                else:
                    resp = self._session.post(url, json=payload, headers=self._headers(), timeout=10)
            except requests.ConnectionError as exc:
                # 確定沒連上才在這裡重試；連上後才斷線時對方可能已經收到，和讀取逾時一樣
                # 交給上層記錄（背景送出會補送）。
                if attempt == 0 and never_connected(exc):
                    self._sleep(CONNECT_ERROR_WAIT)
                    continue
                raise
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
                self._status = resp.status_code
                self._transient = resp.status_code == 429 or resp.status_code >= 500
                self._retry_after = _retry_after(resp) if resp.status_code == 429 else None
                return None
            try:
                return resp.json() or {}
            except ValueError:
                return {}
        return None


def owner_notifier(bot_token: str = "", user_id="", logger=None, **kwargs) -> DiscordNotifier:
    """私人內容用：只私訊 DISCORD_USER_ID 的第一個人（擁有者），不送其他私訊對象。

    預設不送伺服器頻道；呼叫端明確傳 channel_ids 時才加送（模擬盤交易事件用）。
    """
    return DiscordNotifier(bot_token, (parse_ids(user_id) or [""])[0], logger, **kwargs)


# 工作類別 -> Settings 欄位（頻道 ID，可多個）。頻道由使用者自己填，沒填的類別只私訊擁有者。
CATEGORIES = {"intraday": "discord_channel_intraday", "collection": "discord_channel_collection",
              "analysis": "discord_channel_analysis", "system": "discord_channel_system",
              "dev": "discord_channel_dev"}


def category_channels(settings, category: str) -> str:
    value = getattr(settings, CATEGORIES[category], "")
    return value if isinstance(value, str) else ""


def category_notifier(settings, category: str, logger=None, *, owner: bool = True, **kwargs) -> DiscordNotifier:
    """私訊擁有者，另外加送這個類別的頻道；owner=False 時只送頻道（頻道沒設定就是停用）。"""
    channels = category_channels(settings, category)
    if not owner:
        return DiscordNotifier(settings.discord_bot_token, "", logger, channel_ids=channels, **kwargs)
    return owner_notifier(settings.discord_bot_token, settings.discord_user_id, logger,
                          channel_ids=channels, **kwargs)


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
             50278: "（無法私訊：bot 和你沒有共同的伺服器，先用邀請連結把 bot 加進你的伺服器）",
             10013: "（找不到這個使用者 ID）", 10003: "（找不到這個頻道 ID）",
             50001: "（看不到這個頻道：bot 要先加進那個伺服器，並有該頻道的「檢視頻道」權限）",
             50013: "（權限不足：給 bot 該頻道的傳送訊息、嵌入連結、附加檔案權限）", 0: ""}
    if resp.status_code == 401:
        return "（token 無效）"
    return f"，代碼 {code}{hints.get(code, '')}" if code else ""


def main(argv=None) -> int:
    import argparse

    from bot.config import Settings
    from bot.utils import configure_utf8_stdio

    configure_utf8_stdio()
    p = argparse.ArgumentParser(description="Discord 通知測試（私訊與頻道每個目的地都送一則）")
    p.add_argument("--test", metavar="訊息", required=True, help="送出的測試訊息")
    p.add_argument("--category", choices=sorted(CATEGORIES), default=None,
                   help="只私訊擁有者並加送這個類別的頻道（例如 dev＝開發紀錄）；不給就送所有私訊對象與 DISCORD_CHANNEL_IDS")
    args = p.parse_args(argv)
    s = Settings()
    if args.category:
        n = category_notifier(s, args.category)
    else:
        n = DiscordNotifier(s.discord_bot_token, s.discord_user_id,
                            channel_ids=s.discord_channel_ids)
    if not n.enabled:
        print("Discord 未設定（DISCORD_BOT_TOKEN 為空，或 DISCORD_USER_ID、DISCORD_CHANNEL_IDS 都沒填），未送出")
        return 1
    if n.send_plain(args.test):
        print(f"Discord 已送出（目的地：私訊 {len(n.user_ids)} 個、頻道 {len(n.channel_ids)} 個；"
              "有沒送到的會記在 log/notifier_*.log）")
        return 0
    print("Discord 送出失敗（看 log/notifier_*.log 的原因；常見是 bot 沒和你在同一個伺服器，"
          "或沒有那個頻道的權限）")
    return 1


if __name__ == "__main__":
    import sys

    sys.exit(main())
