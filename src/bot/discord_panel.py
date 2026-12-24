"""Discord 聊天室的快捷面板：按鈕、下拉選單、輸入框、各頻道釘選的面板，以及通知下面附的快捷按鈕。

這裡只組訊息內容與解析點擊；查資料與權限在 `bot.discord_chat`。按鈕的識別字串（custom_id）只含指令名稱與股票代號，
不存狀態，所以機器人重新啟動後舊訊息上的按鈕仍然可用，別的行程送出的通知也能直接附按鈕：

- ``cmd:<指令>:<參數>``：執行；需要參數而沒帶時跳出輸入框
- ``open:<指令>``：一定跳出輸入框
- ``pick:<指令>``：下拉選單，選到的值就是參數
- ``ask:<指令>``：輸入框送出

每個頻道的面板不一樣（`ROOMS`）：隔夜重點頻道放查股票的按鈕、資料抓取頻道放抓取結果的按鈕，依此類推。
哪個頻道是哪一種，由 `bot.discord_channels.rooms` 依設定決定。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from bot.runtime_state import atomic_json, read_json

STATE_REL = "data/discord_chat/panel.json"
STATUS_REL = "data/discord_chat/status.json"   # 聊天機器人的連線狀態：{"online", "beat_at", …}，bot.discord_chat 每分鐘更新
ALIVE_SECONDS = 600                  # 這麼久沒更新就當成機器人沒在線上，通知不附按鈕（點了沒人回應）
PLACED = "面板放好了，也釘選在這個頻道。"
BLUE, GREY, GREEN = 1, 2, 3          # Discord 的按鈕樣式
PANEL_TITLE = "股票小幫手"

# 指令名稱 → (按鈕文字, 圖示, 樣式)。🔒＝只有擁有者能用。
FACES = {
    "報價": ("查報價", "💹", BLUE), "個股": ("查個股", "🔎", BLUE), "研究": ("研究報告", "📄", BLUE),
    "問": ("問 AI", "💬", GREEN), "公告": ("最新公告", "📢", GREY), "隔夜重點": ("隔夜重點", "🌙", GREY),
    "抓取": ("今天抓取結果", "📥", GREY), "來源": ("抓不到的來源", "🧯", GREY), "說明": ("使用說明", "❓", GREY),
    "庫存": ("我的庫存", "🔒", GREY), "狀態": ("系統狀態", "🔒", GREY), "總表": ("今天工作總表", "🔒", GREY),
    "流程": ("今日流程", "🔒", GREY), "通知紀錄": ("通知紀錄", "🔒", GREY),
    "暫停通知": ("暫停提醒", "🔕", GREY), "恢復通知": ("恢復提醒", "🔔", GREY),
    "頻道管理": ("頻道管理", "🛠️", GREY), "新話題": ("新話題", "🧹", GREY),
}
PRIVATE_NOTE = "**結果只有點的人看得到**，不會洗版。"


@dataclass(frozen=True)
class Room:
    """一種頻道的面板。"""
    name: str
    intro: str
    rows: Tuple[Tuple[str, ...], ...]   # 每排的指令名稱


ROOMS: Dict[str, Room] = {
    "query": Room("股票查詢", "點按鈕就能查，不用記指令。需要股票時會跳出輸入框，填代號或名稱都可以。\n" + PRIVATE_NOTE + "\n\n"
                  "第一排：查股票與問 AI｜第二排：公告、隔夜重點、今天抓到的資料\n"
                  "第三、四排：庫存、盯盤提醒、系統狀態與流程，只有擁有者能用；問 AI 也只開放給擁有者允許的人",
                  (("報價", "個股", "研究", "問"), ("公告", "隔夜重點", "抓取", "來源", "說明"),
                   ("庫存", "暫停通知", "恢復通知"), ("狀態", "流程", "總表", "通知紀錄", "頻道管理"))),
    "main": Room("隔夜重點", "這個頻道每天早上收美股隔夜重點。看完想查哪一檔，點下面的按鈕。\n" + PRIVATE_NOTE
                 + "\n問 AI 只開放給擁有者允許的人。",
                 (("報價", "個股", "研究", "問", "公告"), ("隔夜重點", "說明"))),
    "intraday": Room("盤中與盯盤", "這個頻道收盤中的交易事件。點按鈕查現價與公告。\n" + PRIVATE_NOTE
                     + "\n🔒 庫存與盯盤提醒的開關只有擁有者能用。",
                     (("報價", "公告", "庫存", "暫停通知", "恢復通知"), ("說明",))),
    "analysis": Room("資料分析", "這個頻道收每日研究的結果。點按鈕看某一檔的研究報告或整理。\n" + PRIVATE_NOTE
                     + "\n問 AI 與 🔒 今日流程只開放給擁有者。",
                     (("研究", "個股", "隔夜重點", "問"), ("流程", "說明"))),
    "collection": Room("資料抓取", "這個頻道收每天資料抓取的結果。點按鈕看現在抓到哪裡、哪些來源抓不到。\n" + PRIVATE_NOTE
                       + "\n🔒 今日流程只有擁有者能用。",
                       (("抓取", "來源", "公告"), ("流程", "說明"))),
    "system": Room("系統狀態", "這個頻道收系統異常與每晚的工作總表。點按鈕看現在的狀態。\n" + PRIVATE_NOTE
                   + "\n🔒 的按鈕只有擁有者能用。",
                   (("狀態", "總表", "流程", "通知紀錄", "來源"), ("頻道管理", "說明"))),
    "ask": Room("AI 問答", "點「問 AI」輸入問題，我會開一個討論串回答。要接著問，在討論串裡按「繼續問」或 @我。\n"
                "回答只根據本機資料，會附來源；數字每次重新查，不沿用上一題的。\n只開放給擁有者允許的人。",
                (("問", "說明"),)),
}
DEFAULT_ROOM = "query"


def button(label: str, command: str, arg: str = "", *, style: int = GREY, emoji: str = "", ask: bool = False) -> dict:
    out: dict = {"type": 2, "style": style, "label": label,
                 "custom_id": f"open:{command}" if ask else f"cmd:{command}:{arg}"}
    if emoji:
        out["emoji"] = {"name": emoji}
    return out


def face(command: str, arg: str = "", *, label: str = "") -> dict:
    """指令的標準按鈕（文字、圖示、樣式來自 FACES）。"""
    text, emoji, style = FACES[command]
    return button(label or text, command, arg, style=style, emoji=emoji)


def row(*items: dict) -> dict:
    return {"type": 1, "components": list(items)}


def room(kind: str) -> Room:
    return ROOMS.get(kind) or ROOMS[DEFAULT_ROOM]


def panel_rows(kind: str = "") -> List[dict]:
    return [row(*(face(name) for name in names)) for names in room(kind).rows]


def panel_message(kind: str = "") -> dict:
    """釘選在頻道裡的那一則。"""
    here = room(kind)
    return {"content": "", "embeds": [{"title": f"{PANEL_TITLE}｜{here.name}", "description": here.intro,
                                       "color": 0x3B82F6}],
            "components": panel_rows(kind), "allowed_mentions": {"parse": []}}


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


# ---------------------------------------------------------------- 通知下面的快捷按鈕

# 通知第一行的開頭 → 附哪些指令的按鈕。只列看完那則通知最可能接著做的事。
QUICK = (
    ("系統異常｜", ("狀態", "總表", "來源")),
    ("系統恢復｜", ("狀態", "總表")),
    ("看門狗｜", ("狀態", "總表")),
    ("每日工作總表｜", ("流程", "通知紀錄", "來源", "狀態")),
    ("資料抓取｜", ("來源", "抓取", "流程")),
    ("每日研究｜", ("研究", "個股", "問", "流程")),
    ("美股隔夜重點｜", ("報價", "個股", "問", "公告")),
)
_STOCK_ALERT = re.compile(r"^(?:微笑盯盤|持股開盤跳空) (\d{4,6}[A-Za-z]?)：")


def quick_actions(text: str) -> List[dict]:
    """這則通知下面要附的按鈕（一排）；認不得的種類不附。text 是通知全文或卡片標題。"""
    from bot.notify_outbox import body_lines
    lines = body_lines(text)
    if not lines:
        return []
    alert = _STOCK_ALERT.match(lines[0])
    if alert:
        symbol = alert[1]
        return [row(button("更新報價", "報價", symbol, emoji="💹"), button("個股整理", "個股", symbol, emoji="🔎"),
                    button("這檔公告", "公告", symbol, emoji="📢"), face("暫停通知"))]
    for prefix, names in QUICK:
        if lines[0].startswith(prefix):
            return [row(*(face(name) for name in names))]
    return []


def chat_alive(root: Path, now: Optional[dt.datetime] = None) -> bool:
    """聊天機器人現在是不是在線上（按鈕點了有人回應）。讀不到狀態就當成沒有。"""
    from bot.utils import now_tw
    status = read_json(Path(root) / STATUS_REL, {})
    if not isinstance(status, dict) or not status.get("online"):
        return False
    try:
        beat = dt.datetime.fromisoformat(str(status.get("beat_at")))
    except ValueError:
        return False
    now = now or now_tw()
    if beat.tzinfo is None:
        beat = beat.replace(tzinfo=now.tzinfo)
    return abs((now - beat).total_seconds()) <= ALIVE_SECONDS


# ---------------------------------------------------------------- 釘選的面板

def _is_panel(message: dict, bot_id: str) -> bool:
    """這則釘選訊息是不是機器人自己放的面板（標題認得才算，使用者釘選的其他回答不能蓋掉）。"""
    title = str(((message.get("embeds") or [{}])[0]).get("title") or "")
    return (bool(bot_id) and str((message.get("author") or {}).get("id") or "") == bot_id
            and (title.startswith(PANEL_TITLE) or title == "問 AI"))


class PinnedPanel:
    """各頻道釘選的面板：一個頻道一則，內容依頻道的用途。

    第一次看到某個頻道時自動放一則並釘選；內容改版時就地更新；被人刪掉的不自動重放，要在那個頻道用 `/面板`。
    位置記在 `data/discord_chat/panel.json`：``{"panels": {頻道: {"message", "version", "kind", "removed"}}}``。
    """

    def __init__(self, root: Path, rest: Any, logger: Any):
        self.path, self.rest, self.logger = Path(root) / STATE_REL, rest, logger
        self.bot_id = ""
        self._lock = threading.RLock()   # 啟動時的更新和 /面板 不能同時改名單

    def _state(self) -> Dict[str, dict]:
        state = read_json(self.path, {})
        state = state if isinstance(state, dict) else {}
        panels = state.get("panels")
        if isinstance(panels, dict):
            return {str(channel): dict(item) for channel, item in panels.items() if isinstance(item, dict)}
        if state.get("channel") and state.get("message"):   # 舊格式：全伺服器只有一則
            return {str(state["channel"]): {"message": str(state["message"]), "version": str(state.get("version") or "")}}
        return {}

    def _save(self, panels: Dict[str, dict]) -> None:
        atomic_json(self.path, {"panels": panels})

    @staticmethod
    def _version(kind: str = "") -> str:
        return hashlib.sha256(json.dumps(panel_message(kind), sort_keys=True).encode()).hexdigest()[:12]

    def refresh(self, rooms: Dict[str, str]) -> None:
        """啟動時呼叫；rooms 是 {頻道: 面板種類}。只在有東西要改時才連 Discord。

        名單裡不在 rooms 的頻道（擁有者用 `/面板` 另外放的）照它原本的種類更新，內容才不會停在舊版。
        """
        with self._lock:
            panels = self._state()
            before = json.dumps(panels, sort_keys=True)
            wanted = {**{channel: str(record.get("kind") or "") for channel, record in panels.items()}, **rooms}
            for channel, kind in wanted.items():
                record = panels.get(channel)
                if record is None:
                    self._put(channel, kind, panels)
                elif not record.get("removed") and record.get("version") != self._version(kind):
                    _, status = self.rest.request("PATCH", f"/channels/{channel}/messages/{record['message']}",
                                                  panel_message(kind))
                    if 200 <= status < 300:
                        record.update(version=self._version(kind), kind=kind)
                        self.logger.info("面板已更新（頻道 %s）", channel)
                    elif status == 404:
                        record["removed"] = True
                        self.logger.info("頻道 %s 的面板被刪掉了，不自動重放；要放回去請在那裡用 /面板", channel)
            if json.dumps(panels, sort_keys=True) != before:
                self._save(panels)

    def _adopt(self, channel: str, kind: str) -> str:
        """頻道裡已經釘選著機器人的面板（狀態檔遺失、或舊版放的）：沿用那一則，不要再放第二則。"""
        found, _ = self.rest.request("GET", f"/channels/{channel}/messages/pins?limit=50")
        for item in (found.get("items") if isinstance(found, dict) else None) or []:
            message = item.get("message") if isinstance(item, dict) else None
            if isinstance(message, dict) and _is_panel(message, self.bot_id):
                _, status = self.rest.request("PATCH", f"/channels/{channel}/messages/{message['id']}",
                                              panel_message(kind))
                if 200 <= status < 300:
                    return str(message["id"])
        return ""

    def _put(self, channel: str, kind: str, panels: Dict[str, dict], *, adopt: bool = True) -> Optional[str]:
        """放一則（或沿用已釘選的那一則）並記下來。回傳要告訴使用者的話；沒放成回 None。"""
        adopted = self._adopt(channel, kind) if adopt else ""
        if adopted:
            panels[channel] = {"message": adopted, "version": self._version(kind), "kind": kind}
            self.logger.info("沿用頻道 %s 已釘選的面板", channel)
            return PLACED
        sent = self.rest.send("POST", f"/channels/{channel}/messages", panel_message(kind))
        if not (sent or {}).get("id"):
            return None
        old = panels.get(channel) or {}
        panels[channel] = {"message": str(sent["id"]), "version": self._version(kind), "kind": kind}
        if old.get("message") and not old.get("removed"):
            self.rest.call("DELETE", f"/channels/{channel}/messages/{old['message']}")
        self.logger.info("面板已放到頻道 %s（%s）", channel, room(kind).name)
        if self.rest.call("PUT", f"/channels/{channel}/messages/pins/{sent['id']}"):
            return PLACED
        return "面板放好了，但我沒有釘選權限；請在那一則訊息按右鍵選「釘選訊息」。"

    def place(self, channel: str, kind: str = "") -> Optional[str]:
        """在這個頻道放一則新面板並釘選，這個頻道原本那則刪掉；別的頻道的不動。"""
        with self._lock:
            panels = self._state()
            result = self._put(channel, kind, panels, adopt=False)
            if result is not None:
                self._save(panels)
            return result
