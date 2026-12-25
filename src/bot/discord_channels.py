"""Discord 頻道管理：機器人建立、改名、刪除「自己建立的」頻道。只有擁有者能下令。

從 Discord 用（`/頻道管理` 或面板上的「頻道管理」按鈕），或在本機：

    python -m bot.discord_channels --check          # 只看權限與會建立什麼，不改動
    python -m bot.discord_channels --setup          # 建立 PLAN 裡缺少的分類與頻道
    python -m bot.discord_channels --setup --only query

安全規則：
- 建立時把頻道 ID 記在 `data/discord_chat/channels.json`；改名與刪除只接受名單裡的 ID，其他頻道一律不動。
- 刪除要先選、再按一次確認。頻道刪掉後訊息救不回來。
- 需要「管理頻道」權限；沒有「釘選訊息」時照樣放面板，只是不釘選。不需要「管理員」。

`rooms` 另外回答「哪個頻道放哪一種面板」：機器人自己建立的頻道看名單，通知用的頻道看 `.env` 的頻道設定。
"""
from __future__ import annotations

import argparse
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from bot import discord_panel as panel
from bot.runtime_state import atomic_json, read_json

STATE_REL = "data/discord_chat/channels.json"
TEXT, CATEGORY = 0, 4
ADMIN, MANAGE_CHANNELS, PIN = 1 << 3, 1 << 4, 1 << 51
VIEW_SEND_HISTORY = (1 << 10) | (1 << 11) | (1 << 16)
VIEW = 1 << 10
CATEGORY_NAME = "股票小幫手"
RED = 4
PREFIX = "chan"


@dataclass(frozen=True)
class Planned:
    key: str
    name: str
    topic: str
    private: bool = False


PLAN = (
    Planned("query", "股票查詢", "點按鈕查報價、個股、公告與研究報告"),
    Planned("ask", "ai問答", "問 AI：用本機資料回答，會用到付費模型", private=True),
)


class ChannelError(Exception):
    """要直接講給使用者聽的錯誤。"""


def missing_permissions(bits: Any) -> List[str]:
    """機器人缺少的權限名稱；bits 是 Discord 給的權限數字（字串）。"""
    try:
        value = int(bits or 0)
    except (TypeError, ValueError):
        value = 0
    if value & ADMIN:
        return []
    return [name for bit, name in ((MANAGE_CHANNELS, "管理頻道"), (PIN, "釘選訊息")) if not value & bit]


def _button(label: str, action: str, *, style: int = panel.GREY) -> dict:
    return {"type": 2, "style": style, "label": label, "custom_id": f"{PREFIX}:{action}"}


# 通知用的頻道 → 面板種類（`bot.discord_panel.ROOMS`）。開發紀錄頻道不放面板。
ROOM_SETTINGS = (("main", "discord_channel_ids"), ("intraday", "discord_trade_channel_ids"),
                 ("intraday", "discord_channel_intraday"), ("analysis", "discord_channel_analysis"),
                 ("collection", "discord_channel_collection"), ("system", "discord_channel_system"))


def rooms(root: Path, settings: Any) -> Dict[str, str]:
    """哪個頻道放哪一種面板：{頻道 ID: 種類}。

    一個頻道身兼好幾種用途（例如系統異常和資料抓取都送同一個頻道），或整個伺服器只設定了主要頻道時，
    放完整的面板：不然有些按鈕會沒有地方可以點。
    """
    from bot.discord_notify import parse_ids
    found: Dict[str, List[str]] = {}

    def add(channel: str, kind: str) -> None:
        kinds = found.setdefault(str(channel), [])
        if kind not in kinds:
            kinds.append(kind)

    state = read_json(Path(root) / STATE_REL, {})
    mine = state.get("channels") if isinstance(state, dict) else None
    for channel, item in (mine if isinstance(mine, dict) else {}).items():
        if isinstance(item, dict) and item.get("key") in ("query", "ask"):
            add(channel, item["key"])
    for kind, field in ROOM_SETTINGS:
        value = getattr(settings, field, "")
        for channel in parse_ids(value if isinstance(value, str) else ""):
            add(channel, kind)
    only_main = all(kinds == ["main"] for kinds in found.values())
    return {channel: kinds[0] if len(kinds) == 1 and not only_main else panel.DEFAULT_ROOM
            for channel, kinds in found.items()}


class ChannelAdmin:
    def __init__(self, root: Path, rest: Any, logger: Any, *, owner: str, pinned: Optional[panel.PinnedPanel] = None):
        self.path, self.rest, self.logger, self.owner = Path(root) / STATE_REL, rest, logger, owner
        self.pinned = pinned or panel.PinnedPanel(root, rest, logger)
        self.bot_id = ""
        self._lock = threading.RLock()  # 操作一次一個：連點兩次不會建兩份，名單也不會互相蓋掉

    # ---- 名單 ----
    def _state(self) -> Dict[str, dict]:
        state = read_json(self.path, {})
        channels = state.get("channels") if isinstance(state, dict) else None
        return channels if isinstance(channels, dict) else {}

    def _live(self, guild: str) -> List[dict]:
        found = self.rest.send("GET", f"/guilds/{guild}/channels")
        if not isinstance(found, list):
            raise ChannelError("讀不到伺服器的頻道清單，請稍後再試。")
        return found

    def owned(self, guild: str, live: Optional[List[dict]] = None) -> List[dict]:
        """機器人建立、現在還在的頻道（名稱用伺服器上現在的）。"""
        state = self._state()
        return [{**c, "key": state[c["id"]].get("key") or ""}
                for c in (self._live(guild) if live is None else live) if c["id"] in state]

    def _one(self, guild: str, channel: str) -> dict:
        for item in self.owned(guild):
            if item["id"] == channel:
                return item
        raise ChannelError("我只能管自己建立的頻道；這個不是，或已經被刪掉了。")

    # ---- 動作 ----
    def create(self, guild: str, name: str, *, kind: int = TEXT, key: str = "", parent: str = "", topic: str = "",
               private: bool = False) -> dict:
        name = " ".join(name.split())[:100]
        if not name:
            raise ChannelError("請給頻道名稱。")
        body: Dict[str, Any] = {"name": name, "type": kind}
        if topic:
            body["topic"] = topic
        if parent:
            body["parent_id"] = parent
        if private:
            if not (self.owner and self.bot_id):
                raise ChannelError("還不知道你或機器人的帳號，不能建立私人頻道。")
            # 建立時就設好，中間不會有一段時間大家都看得到；@everyone 的 ID 就是伺服器 ID
            body["permission_overwrites"] = [
                {"id": guild, "type": 0, "deny": str(VIEW)},
                {"id": self.owner, "type": 1, "allow": str(VIEW_SEND_HISTORY)},
                {"id": self.bot_id, "type": 1, "allow": str(VIEW_SEND_HISTORY)}]
        made = self.rest.send("POST", f"/guilds/{guild}/channels", body)
        if not isinstance(made, dict) or not made.get("id"):
            raise ChannelError(f"「{name}」建立失敗，請確認機器人的身分組有「管理頻道」權限。")
        atomic_json(self.path, {"channels": {**self._state(), made["id"]: {"guild": guild, "key": key, "name": name}}})
        self.logger.info("已建立頻道 %s（%s）", name, made["id"])
        return made

    def setup(self, guild: str, keys: Optional[Sequence[str]] = None) -> str:
        """建立 PLAN 裡缺少的分類與頻道；已經有的不動。中途失敗時，再執行一次會從缺的地方接著做。"""
        with self._lock:
            live = self._live(guild)
            mine = {c["key"]: c for c in self.owned(guild, live) if c["key"]}
            taken = {c["name"] for c in live}
            wanted = [p for p in PLAN if keys is None or p.key in keys]
            todo = [p for p in wanted if p.key not in mine]
            blocked = [p for p in todo if p.name in taken]
            todo = [p for p in todo if p not in blocked]
            lines = []
            if todo:
                parent = mine.get("category") or self.create(guild, CATEGORY_NAME, kind=CATEGORY, key="category")
                for item in todo:
                    made = self.create(guild, item.name, key=item.key, parent=parent["id"], topic=item.topic,
                                       private=item.private)
                    note = self._furnish(item.key, made["id"])
                    lines.append(f"・已建立 <#{made['id']}>{'（只有你看得到）' if item.private else ''}{note}")
            lines += [f"・已經有同名的「{p.name}」，不是我建立的，所以沒有動它" for p in blocked]
            return "\n".join(lines) or "建議的頻道都已經有了。"

    def _furnish(self, key: str, channel: str) -> str:
        """新頻道放上這種頻道的面板；回傳要附註的話。"""
        result = self.pinned.place(channel, key)
        return "" if result == panel.PLACED else f"：{result or '面板沒有放成功，請在那裡用 /面板'}"

    def rename(self, guild: str, channel: str, name: str) -> str:
        old, name = self._one(guild, channel), " ".join(name.split())[:100]
        if not name:
            raise ChannelError("請給新的名稱。")
        if not self.rest.call("PATCH", f"/channels/{channel}", {"name": name}):
            raise ChannelError("改名失敗，請確認機器人有「管理頻道」權限；Discord 也限制 10 分鐘內最多改兩次。")
        self.logger.info("頻道 %s 改名為 %s", channel, name)
        return f"「{old['name']}」已改名為「{name}」。"

    def delete(self, guild: str, channel: str) -> str:
        item = self._one(guild, channel)
        if not self.rest.call("DELETE", f"/channels/{channel}"):
            raise ChannelError("刪除失敗，請確認機器人有「管理頻道」權限。")
        state = self._state()
        state.pop(channel, None)
        atomic_json(self.path, {"channels": state})
        self.logger.info("已刪除頻道 %s（%s）", item["name"], channel)
        return f"已刪除「{item['name']}」。"

    # ---- Discord 上的操作 ----
    def menu(self, guild: str, permissions: Any) -> dict:
        lacking = missing_permissions(permissions)
        mine = self.owned(guild)
        have = {c["key"] for c in mine}
        lines = ["**頻道管理**（只有你能用，我只管自己建立的頻道）"]
        if lacking:
            lines.append(f"⚠️ 我還缺「{'」「'.join(lacking)}」權限：伺服器設定 → 身分組 → 機器人的身分組，開啟後按儲存。")
        lines.append("我建立的：" + ("、".join(c["name"] if c["type"] == CATEGORY else f"<#{c['id']}>" for c in mine) or "還沒有"))
        todo = [p for p in PLAN if p.key not in have]
        buttons = []
        if todo:
            lines.append("建議建立：" + "、".join(f"{p.name}{'（只有你看得到）' if p.private else ''}" for p in todo))
            buttons.append(_button("建立建議的頻道", "setup", style=panel.GREEN))
        buttons.append(_button("新增頻道", "new", style=panel.BLUE))
        if mine:
            buttons += [_button("改名", "rename"), _button("刪除", "delete", style=RED)]
        return {"content": "\n".join(lines), "components": [panel.row(*buttons)]}

    @staticmethod
    def _form(action: str, title: str, *, visibility: bool) -> dict:
        parts = [{"type": 18, "label": "頻道名稱", "component": {
            "type": 4, "custom_id": "name", "style": 1, "required": True, "max_length": 100}}]
        if visibility:
            parts.append({"type": 18, "label": "誰看得到", "component": {
                "type": 3, "custom_id": "who", "options": [
                    {"label": "伺服器裡的人", "value": "public", "default": True},
                    {"label": "只有我", "value": "private"}]}})
        return {"custom_id": f"{PREFIX}:{action}", "title": title, "components": parts}

    def form(self, data: dict) -> Optional[dict]:
        """這個點擊要不要跳出輸入框（必須立刻回，不能先說處理中）。"""
        if data.get("type") != 3:
            return None
        body = data.get("data") or {}
        action = str(body.get("custom_id") or "").partition(":")[2]
        if action == "new":
            return self._form("create", "新增頻道", visibility=True)
        if action == "rename-pick":
            return self._form(f"rename-to:{(body.get('values') or [''])[0]}", "頻道改名", visibility=False)
        return None

    def handle(self, data: dict) -> dict:
        """執行一次操作，回傳訊息內容。呼叫前已確認是擁有者、在伺服器裡。"""
        guild, body = str(data["guild_id"]), data.get("data") or {}
        action, _, target = str(body.get("custom_id") or "").partition(":")[2].partition(":")
        picked = (body.get("values") or [""])[0]
        fields = {}
        for part in body.get("components") or []:
            item = part.get("component") or {}
            fields[item.get("custom_id")] = item.get("value") or (item.get("values") or [""])[0]
        if action == "setup":
            return {"content": self.setup(guild)}
        if action == "create":
            parent = next((c["id"] for c in self.owned(guild) if c["key"] == "category"), "")
            made = self.create(guild, str(fields.get("name") or ""), parent=parent, private=fields.get("who") == "private")
            return {"content": f"已建立 <#{made['id']}>。"}
        if action == "rename-to":
            return {"content": self.rename(guild, target, str(fields.get("name") or ""))}
        if action in ("rename", "delete"):
            mine = self.owned(guild)
            if not mine:
                raise ChannelError("沒有我建立的頻道。")
            return {"content": "要改名的是哪一個？" if action == "rename" else "要刪除的是哪一個？選了之後會再請你確認。",
                    "components": [panel.row({
                        "type": 3, "custom_id": f"{PREFIX}:{action}-pick", "placeholder": "選一個頻道",
                        "options": [{"label": c["name"][:100], "value": c["id"],
                                     "description": "分類" if c["type"] == CATEGORY else "頻道"} for c in mine[:25]]})]}
        if action == "delete-pick":
            item = self._one(guild, picked)
            what = "分類（裡面的頻道會留著，移到分類外）" if item["type"] == CATEGORY else "頻道，裡面的訊息全部會消失，救不回來"
            return {"content": f"⚠️ 確定要刪除「{item['name']}」嗎？這是{what}。",
                    "components": [panel.row(_button(f"確定刪除 {item['name']}"[:80], f"drop:{picked}", style=RED),
                                             _button("不要刪", "menu"))]}
        if action == "drop":
            return {"content": self.delete(guild, target)}
        return self.menu(guild, data.get("app_permissions"))

    def respond(self, data: dict) -> dict:
        """handle 加上錯誤處理；不拋例外。"""
        try:
            with self._lock:
                reply = self.handle(data)
        except ChannelError as exc:
            reply = {"content": str(exc)}
        except Exception:  # noqa: BLE001 - 細節只進日誌
            self.logger.exception("頻道管理失敗")
            reply = {"content": "操作時出錯了。原因：程式遇到沒處理過的狀況，還沒查出來。處理：完整錯誤已記在日誌，待查。"}
        return {"embeds": [], "components": [], "allowed_mentions": {"parse": []}, **reply}


def main(argv: Optional[Sequence[str]] = None) -> int:
    from bot.config import Settings
    from bot.discord_chat import Rest
    from bot.discord_notify import parse_ids
    from bot.utils import configure_utf8_stdio, get_logger, log_root
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(prog="python -m bot.discord_channels", description="Discord 頻道管理")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="只看權限與會建立什麼，不改動")
    group.add_argument("--setup", action="store_true", help="建立缺少的分類與頻道")
    parser.add_argument("--only", nargs="+", choices=[p.key for p in PLAN], help="只建立這幾個")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    settings = Settings(_env_file=str(root / ".env"))  # type: ignore[call-arg]
    with log_root(root):
        logger = get_logger("discord_channels")
        rest = Rest(settings.discord_bot_token.strip(), logger)
        main_channel = (parse_ids(settings.discord_channel_ids) or [""])[0]
        guild = str(((rest.send("GET", f"/channels/{main_channel}") if main_channel else None) or {}).get("guild_id") or "")
        me = rest.send("GET", "/users/@me") or {}
        servers = rest.send("GET", "/users/@me/guilds")
        server = next((g for g in servers or [] if g["id"] == guild), None)
        if not server:
            print("找不到伺服器：DISCORD_CHANNEL_IDS 沒有設定，或機器人不在那個伺服器裡。")
            return 1
        admin = ChannelAdmin(root, rest, logger, owner=(parse_ids(settings.discord_user_id) or [""])[0])
        admin.bot_id = str(me.get("id") or "")
        lacking = missing_permissions(server.get("permissions"))
        print(f"伺服器：{server['name']}；缺少的權限：{'、'.join(lacking) or '沒有'}")
        try:
            if args.check:
                have = {c["key"] for c in admin.owned(guild)}
                print("會建立：" + ("、".join(p.name for p in PLAN if p.key not in have) or "沒有，都已經有了"))
                return 0
            if "管理頻道" in lacking:
                print("沒有「管理頻道」權限，沒有建立任何東西。")
                return 1
            print(admin.setup(guild, args.only))
        except ChannelError as exc:
            print(exc)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
