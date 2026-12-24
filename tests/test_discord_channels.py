"""Discord 頻道管理：只有擁有者能用、只動機器人自己建立的頻道、刪除要確認（全部用假連線）。"""
import json
import logging

import pytest

from bot import discord_channels as ch
from bot import discord_chat as chat
from bot.config import Settings

OWNER, GUEST, GUILD = "111", "222", "g"
LOG = logging.getLogger("test_discord_channels")
FULL = str(ch.MANAGE_CHANNELS | ch.PIN)


class Now:
    def submit(self, fn):
        fn()


class Discord:
    """記得頻道的假 Discord。"""

    def __init__(self):
        self.channels = [{"id": "old", "name": "機器人通知", "type": 0}]
        self.calls, self.broken = [], ""

    def call(self, method, path, body=None):
        return self.send(method, path, body) is not None

    def send(self, method, path, body=None):
        return self.request(method, path, body)[0]

    def request(self, method, path, body=None):
        found = self._answer(method, path, body)
        return found, (200 if found is not None else 403)

    def _answer(self, method, path, body):
        self.calls.append((method, path, body))
        if self.broken and self.broken in path:
            return None
        if path == f"/guilds/{GUILD}/channels":
            if method == "GET":
                return list(self.channels)
            made = {**body, "id": f"c{len(self.calls)}"}
            self.channels.append(made)
            return made
        channel = path.split("/")[2] if path.startswith("/channels/") else ""
        if method == "DELETE" and path.count("/") == 2:
            self.channels = [c for c in self.channels if c["id"] != channel]
        if method == "PATCH" and path.count("/") == 2:
            next(c for c in self.channels if c["id"] == channel).update(body)
        return {"id": f"m{len(self.calls)}"}

    def changes(self):
        return [c for c in self.calls if c[0] != "GET" and not c[1].startswith(("/interactions", "/webhooks"))]


@pytest.fixture
def bot(tmp_path):
    settings = Settings(_env_file=None, discord_bot_token="t", discord_user_id=OWNER)
    d = chat.Dispatcher(chat.Desk(tmp_path, settings, logger=LOG), Discord(), LOG, pool=Now(), ask_pool=Now())
    d.ready({"application": {"id": "app"}, "user": {"id": "999"}})
    return d


def click(bot, custom_id, user=OWNER, kind=3, guild=GUILD, **data):
    click.n = getattr(click, "n", 0) + 1
    event = {"id": f"i{click.n}", "token": "tok", "type": kind, "channel_id": "old", "member": {"user": {"id": user}},
             "app_permissions": FULL, "data": {"custom_id": custom_id, **data}}
    if guild:
        event["guild_id"] = guild
    bot.handle("INTERACTION_CREATE", event)
    return bot.rest.calls[-1][2]


def field(name, **value):
    return {"type": 18, "component": {"custom_id": name, **value}}


def test_setup_creates_the_category_and_channels_once_with_the_private_one_hidden(bot):
    assert "建議建立：股票查詢、ai問答（只有你看得到）" in click(bot, "cmd:頻道管理:")["content"]
    text = click(bot, "chan:setup")["content"]
    assert text.count("已建立") == 2 and "沒有" not in text
    category, query, ask = bot.rest.channels[1:]
    assert category["type"] == ch.CATEGORY and {query["parent_id"], ask["parent_id"]} == {category["id"]}
    assert "permission_overwrites" not in query
    rules = {o["id"]: o for o in ask["permission_overwrites"]}
    assert rules[GUILD]["deny"] == str(ch.VIEW) and set(rules) == {GUILD, OWNER, "999"}
    # 兩個新頻道各有自己的面板：查詢頻道是完整的，AI 問答頻道只有提問
    panels = json.loads((bot.desk.root / "data/discord_chat/panel.json").read_text(encoding="utf-8"))["panels"]
    assert {channel: record["kind"] for channel, record in panels.items()} == {query["id"]: "query", ask["id"]: "ask"}
    posted = {c[1].split("/")[2]: c[2] for c in bot.rest.calls if c[0] == "POST" and c[1].endswith("/messages")}
    assert posted[query["id"]]["embeds"][0]["title"] == "股票小幫手｜股票查詢"
    assert [b["label"] for r in posted[ask["id"]]["components"] for b in r["components"]] == ["問 AI", "使用說明"]
    assert bot.rooms() == {query["id"]: "query", ask["id"]: "ask"}
    before = len(bot.rest.changes())
    assert "都已經有了" in click(bot, "chan:setup")["content"] and len(bot.rest.changes()) == before
    bot.panel.refresh(bot.rooms())                                      # 重新啟動時不會再放一次
    assert len(bot.rest.changes()) == before


def test_partial_setup_continues_and_a_same_named_channel_is_left_alone(bot):
    bot.rest.channels.append({"id": "theirs", "name": "ai問答", "type": 0})
    assert "不是我建立的" in click(bot, "chan:setup")["content"]
    assert [c["name"] for c in bot.rest.channels].count("ai問答") == 1
    bot.rest.channels = [c for c in bot.rest.channels if c["name"] != "股票查詢"]      # 被人刪掉：補回來，不重建分類
    click(bot, "chan:setup")
    names = [c["name"] for c in bot.rest.channels]
    assert names.count("股票查詢") == 1 and names.count(ch.CATEGORY_NAME) == 1


def test_guests_and_direct_messages_cannot_change_anything(bot):
    click(bot, "chan:setup")
    mine, before = bot.rest.channels[-1]["id"], len(bot.rest.changes())
    for custom_id, kind in (("cmd:頻道管理:", 3), ("chan:setup", 3), ("chan:new", 3), (f"chan:drop:{mine}", 3),
                            ("chan:create", 5), (f"chan:rename-to:{mine}", 5)):
        reply = click(bot, custom_id, GUEST, kind, components=[field("name", value="x")])
        assert "只有擁有者" in reply["content"]
    assert "要在伺服器" in click(bot, "chan:setup", guild="")["content"]
    assert len(bot.rest.changes()) == before


def test_only_channels_the_bot_made_can_be_renamed_or_deleted(bot):
    for custom_id, kind in (("chan:drop:old", 3), ("chan:rename-to:old", 5)):
        assert "只能管自己建立的" in click(bot, custom_id, kind=kind, components=[field("name", value="x")])["content"]
    assert "只能管自己建立的" in click(bot, "chan:delete-pick", values=["old"])["content"]
    assert bot.rest.changes() == []


def test_new_rename_and_delete_with_confirmation(bot):
    form = click(bot, "chan:new")
    assert form["type"] == 9 and form["data"]["custom_id"] == "chan:create"
    click(bot, "chan:create", kind=5, components=[field("name", value=" 我的 筆記 "), field("who", values=["private"])])
    made = bot.rest.channels[-1]
    assert made["name"] == "我的 筆記" and made["permission_overwrites"]
    menu = click(bot, "chan:rename")["components"][0]["components"][0]
    assert [o["value"] for o in menu["options"]] == [made["id"]]
    form = click(bot, menu["custom_id"], values=[made["id"]])["data"]
    click(bot, form["custom_id"], kind=5, components=[field("name", value="筆記")])
    assert bot.rest.channels[-1]["name"] == "筆記"
    click(bot, "chan:delete")
    confirm = click(bot, "chan:delete-pick", values=[made["id"]])
    assert "救不回來" in confirm["content"] and made["id"] in [c["id"] for c in bot.rest.channels]   # 還沒刪
    click(bot, confirm["components"][0]["components"][0]["custom_id"])
    assert made["id"] not in [c["id"] for c in bot.rest.channels]
    assert "只能管自己建立的" in click(bot, f"chan:drop:{made['id']}")["content"]


def test_missing_permissions_and_failures_are_explained(bot):
    assert ch.missing_permissions("0") == ["管理頻道", "釘選訊息"] and ch.missing_permissions(FULL) == []
    assert ch.missing_permissions(str(ch.ADMIN)) == [] and ch.missing_permissions(None)
    assert "還缺「釘選訊息」" in bot.channels.menu(GUILD, str(ch.MANAGE_CHANNELS))["content"]
    bot.rest.broken = "/pins/"
    assert "沒有釘選權限" in click(bot, "chan:setup")["content"]
    bot.rest.broken = "/guilds/"
    assert "讀不到" in click(bot, "chan:setup")["content"]
