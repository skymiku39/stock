"""Discord 聊天室的快捷面板：按鈕、下拉選單、輸入框，以及釘選在頻道裡的那一則面板。

這裡只組訊息內容與解析點擊；查資料與權限在 `bot.discord_chat`。按鈕的識別字串（custom_id）只含指令名稱與股票代號，
不存狀態，所以機器人重新啟動後舊訊息上的按鈕仍然可用：

- ``cmd:<指令>:<參數>``：執行；需要參數而沒帶時跳出輸入框
- ``open:<指令>``：一定跳出輸入框
- ``pick:<指令>``：下拉選單，選到的值就是參數
- ``ask:<指令>``：輸入框送出
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, List, Optional, Sequence, Tuple

from bot.runtime_state import atomic_json, read_json

STATE_REL = "data/discord_chat/panel.json"
PLACED = "面板放好了，也釘選在這個頻道。"
BLUE, GREY, GREEN = 1, 2, 3          # Discord 的按鈕樣式


def button(label: str, command: str, arg: str = "", *, style: int = GREY, emoji: str = "", ask: bool = False) -> dict:
    out: dict = {"type": 2, "style": style, "label": label,
                 "custom_id": f"open:{command}" if ask else f"cmd:{command}:{arg}"}
    if emoji:
        out["emoji"] = {"name": emoji}
    return out


def row(*items: dict) -> dict:
    return {"type": 1, "components": list(items)}


def panel_rows() -> List[dict]:
    return [
        row(button("查報價", "報價", style=BLUE, emoji="💹"), button("查個股", "個股", style=BLUE, emoji="🔎"),
            button("研究報告", "研究", style=BLUE, emoji="📄"), button("問 AI", "問", style=GREEN, emoji="💬")),
        row(button("最新公告", "公告", emoji="📢"), button("隔夜重點", "隔夜重點", emoji="🌙"),
            button("使用說明", "說明", emoji="❓")),
        row(button("我的庫存", "庫存", emoji="🔒"), button("系統狀態", "狀態", emoji="🔒"),
            button("暫停提醒", "暫停通知", emoji="🔕"), button("恢復提醒", "恢復通知", emoji="🔔"),
            button("頻道管理", "頻道管理", emoji="🛠️")),
    ]


def panel_message() -> dict:
    """釘選在頻道裡的那一則。"""
    text = ("點按鈕就能查，不用記指令。需要股票時會跳出輸入框，填代號或名稱都可以。\n"
            "**結果只有點的人看得到**，不會洗版。\n\n"
            "第一排：查股票與提問｜第二排：公告、隔夜重點、說明\n"
            "第三排：🔒 庫存、狀態與盯盤提醒，只有擁有者能用；問 AI 也只開放給擁有者允許的人")
    return {"content": "", "embeds": [{"title": "股票小幫手", "description": text, "color": 0x3B82F6}],
            "components": panel_rows(), "allowed_mentions": {"parse": []}}


def follow_ups(command: str, symbol: str) -> List[dict]:
    """一檔股票的查詢結果下面接著能點的動作，不必再輸入代號。"""
    choices = (("個股", "個股整理", "🔎"), ("報價", "更新報價", "💹"), ("公告", "這檔公告", "📢"), ("研究", "研究報告", "📄"))
    items = [button(label, name, symbol, emoji=emoji) for name, label, emoji in choices
             if name != command or name == "報價"]
    return [row(*items, button("查別檔", command, style=BLUE, ask=True))]


def choose(command: str, stocks: Sequence[Tuple[str, str]]) -> List[dict]:
    """名稱對到多檔時的下拉選單。"""
    return [row({"type": 3, "custom_id": f"pick:{command}", "placeholder": "選一檔",
                 "options": [{"label": f"{symbol} {name}"[:100], "value": symbol} for symbol, name in stocks[:25]]})]


def modal(command: Any) -> dict:
    """輸入框；command 是 `bot.discord_chat.Command`。"""
    long = command.asks_model
    box: dict = {"type": 4, "custom_id": "value", "style": 2 if long else 1, "required": True, "max_length": 300,
                 "placeholder": command.option_help[:100]}
    if command.integer:
        box.update(max_length=4, value="60")
    return {"custom_id": f"ask:{command.name}", "title": command.title or command.name, "components": [
        {"type": 18, "label": {"股票": "股票代號或名稱", "分鐘": "暫停幾分鐘", "問題": "想問什麼"}.get(command.option, command.option),
         "component": box}]}


def parse_click(data: dict) -> Tuple[str, str, str]:
    """互動內容 → （動作 cmd／open／pick／ask, 指令名稱, 參數）；認不得回三個空字串。"""
    action, _, rest = str(data.get("custom_id") or "").partition(":")
    name, _, arg = rest.partition(":")
    if action == "pick":
        arg = str((data.get("values") or [""])[0])
    elif action == "ask":
        inner = (data.get("components") or [{}])[0]
        inner = inner.get("component") or (inner.get("components") or [{}])[0]
        arg = str(inner.get("value") or "").strip()
    elif action not in ("cmd", "open"):
        return "", "", ""
    return action, name, arg


class PinnedPanel:
    """頻道裡的那一則面板：第一次啟動自動放、內容改版時就地更新，`/面板` 可以換頻道或重放。"""

    def __init__(self, root: Path, rest: Any, logger: Any):
        self.path, self.rest, self.logger = Path(root) / STATE_REL, rest, logger

    def _state(self) -> dict:
        state = read_json(self.path, {})
        return state if isinstance(state, dict) else {}

    @staticmethod
    def _version() -> str:
        return hashlib.sha256(json.dumps(panel_message(), sort_keys=True).encode()).hexdigest()[:12]

    def refresh(self, default_channel: str) -> None:
        """啟動時呼叫。放過之後被人刪掉就不自動重放，要用 /面板。"""
        state = self._state()
        if not state.get("message"):
            if default_channel:
                self.place(default_channel)
        elif state.get("version") != self._version() and self.rest.call(
                "PATCH", f"/channels/{state['channel']}/messages/{state['message']}", panel_message()):
            atomic_json(self.path, {**state, "version": self._version()})
            self.logger.info("面板已更新")

    def place(self, channel: str) -> Optional[str]:
        """放一則新面板並釘選，舊的刪掉。回傳要告訴使用者的話；沒放成回 None。"""
        old = self._state()
        sent = self.rest.send("POST", f"/channels/{channel}/messages", panel_message())
        if not (sent or {}).get("id"):
            return None
        atomic_json(self.path, {"channel": channel, "message": sent["id"], "version": self._version()})
        if old.get("message"):
            self.rest.call("DELETE", f"/channels/{old['channel']}/messages/{old['message']}")
        self.logger.info("面板已放到頻道 %s", channel)
        if self.rest.call("PUT", f"/channels/{channel}/messages/pins/{sent['id']}"):
            return PLACED
        return "面板放好了，但我沒有釘選權限；請在那一則訊息按右鍵選「釘選訊息」。"
