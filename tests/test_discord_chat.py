"""Discord 聊天室互動：指令解析、權限、費用上限、內容，以及 Gateway 協定（全部用假連線）。"""
from __future__ import annotations

import datetime as dt
import json
import logging
from types import SimpleNamespace

import pytest
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from bot import discord_chat as chat
from bot.config import Settings
from bot.stock_db import StockDB
from bot.utils import TW_TZ

OWNER, GUEST = "111", "222"
NOW = dt.datetime(2026, 12, 24, 14, 0, tzinfo=TW_TZ)
LOG = logging.getLogger("test_discord_chat")


class Quotes:
    def get(self, symbols, tier="watch"):
        return {s: {"price": 110.0, "prev_close": 100.0, "volume": 1234, "quality": "close",
                    "quote_date": "2026-12-24", "quote_time": "13:30:00"} for s in symbols}


class Engine:
    calls = 0

    def ask(self, query, **_):
        Engine.calls += 1
        return SimpleNamespace(answer="月營收成長", status="answered", verification=SimpleNamespace(errors=[]),
                               plan=SimpleNamespace(ticker="2330"),
                               citations=[{"title": "月營收", "url": "https://example.com", "as_of": "2026-11"}])

    def close(self):
        pass


@pytest.fixture
def desk(tmp_path):
    db = StockDB.open(root=tmp_path)
    with db.transaction() as c:
        c.executemany("INSERT INTO stock_info (symbol, name, short_name, industry) VALUES (?,?,?,?)", [
            ("2330", "台灣積體電路", "台積電", "半導體業"), ("2882", "國泰金融控股", "國泰金", "金融保險業"),
            ("1101", "台灣水泥", "台泥", "水泥工業")])
        c.executemany("INSERT INTO price_history (symbol, date, close) VALUES (?,?,?)",
                      [("2330", "2026-12-23", 100), ("2330", "2026-12-22", 0)])
        c.execute("INSERT INTO monthly_revenue (symbol, year_month, revenue, yoy_pct, quality_status) "
                  "VALUES ('2330', '2026-11', 561906541, 63.53, 'ok')")
        c.execute("INSERT INTO valuation_daily (symbol, as_of, pe_ratio, pb_ratio, quality_status) "
                  "VALUES ('2330', '2026-12-23', 0, 7.95, 'ok')")
        c.execute("INSERT INTO material_news (ticker, announced_at, subject_key, announced_date, company, subject, "
                  "retrieved_at) VALUES ('2330', '2026-12-24T13:47:23', 'k', '2026-12-24', '台積電', '召開\r\n法說會', "
                  "'2026-12-24T13:49:02+08:00')")
    db.close()
    settings = Settings(_env_file=None, discord_bot_token="t", discord_user_id=f"{OWNER},333",
                        discord_ask_daily_limit=2, llm_provider="claude", anthropic_api_key="k")
    Engine.calls = 0
    return chat.Desk(tmp_path, settings, quotes=Quotes(), engine=Engine, now=lambda: NOW, logger=LOG)


def run(desk, text, user=OWNER, private=True):
    command, arg = chat.parse_text(text)
    return desk.run(command, arg, user, private=private)


def test_text_is_routed_to_commands_tickers_or_questions():
    parsed = {t: (chat.parse_text(t)[0].name, chat.parse_text(t)[1]) for t in (
        "2330", "2330 1101", "報價 台積電", "/公告", "", "台積電營收如何", "報價")}
    assert parsed == {"2330": ("個股", "2330"), "2330 1101": ("報價", "2330 1101"), "報價 台積電": ("報價", "台積電"),
                      "/公告": ("公告", ""), "": ("說明", ""), "台積電營收如何": ("問", "台積電營收如何"),
                      "報價": ("問", "報價")}


def test_registered_commands_fit_discord_limits():
    for row in chat.command_payload():
        assert 1 <= len(row["name"]) <= 32 and 1 <= len(row["description"]) <= 100
        assert all(len(o["description"]) <= 100 for o in row.get("options", []))


def test_quote_and_stock_show_missing_numbers_as_missing(desk):
    assert "110 +10.00（+10.00%） 量 1,234 張" in run(desk, "報價 台積電").text
    text = run(desk, "2330", GUEST, private=False).text
    assert "本益比 無、股價淨值比 7.95" in text
    assert "12-23 100" in text and "12-22" not in text  # 收盤 0＝沒有成交，不是價格
    assert "5,619.07 億元" in text and "月增 無、年增 +63.5%" in text and "召開 法說會" in text


def test_ambiguous_name_is_not_guessed(desk):
    text = run(desk, "報價 台灣").text
    assert "不只一檔" in text and "1101" in text and "2330" in text
    assert "找不到" in run(desk, "報價 沒這家").text


def test_private_commands_are_owner_only_and_never_public(desk):
    path = desk.root / "data" / "smile_watch" / "holdings.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"asof": "2026-12-24T13:00:00+08:00", "holdings": [
        {"symbol": "2330", "shares": 1000, "avg_price": 90, "last_price": 110, "pnl_twd": 20000}]}), encoding="utf-8")
    assert "1,000 股" in run(desk, "庫存").text
    for user, private in ((GUEST, True), ("333", True), ("", True), (OWNER, False)):
        assert "1,000 股" not in run(desk, "庫存", user, private).text


def test_pause_and_resume_change_the_shared_switch(desk):
    from bot import watch_control
    run(desk, "暫停通知 30", GUEST)
    assert watch_control.notify_paused_until(desk.root, NOW) is None
    run(desk, "暫停通知 30")
    assert watch_control.notify_paused_until(desk.root, NOW) == NOW + dt.timedelta(minutes=30)
    run(desk, "恢復通知")
    assert watch_control.notify_paused_until(desk.root, NOW) is None


def test_paid_questions_are_limited_to_allowed_users_and_a_daily_cap(desk):
    assert "只開放給擁有者" in run(desk, "營收如何呢", GUEST).text
    assert Engine.calls == 0
    first = run(desk, "營收如何呢").text
    assert "月營收成長" in first and "還能問 1 次" in first and "https://example.com" in first
    run(desk, "營收如何呢")
    assert "已達上限" in run(desk, "營收如何呢").text
    assert Engine.calls == 2
    desk.now = lambda: NOW + dt.timedelta(days=1)
    assert "月營收成長" in run(desk, "營收如何呢").text


def test_no_daily_cap_by_default(desk):
    assert Settings(_env_file=None).discord_ask_daily_limit == 0
    desk.settings = desk.settings.model_copy(update={"discord_ask_daily_limit": 0})
    replies = [run(desk, "營收如何呢").text for _ in range(25)]
    assert Engine.calls == 25 and all("月營收成長" in r and "還能問" not in r for r in replies)


def test_question_uses_the_cheaper_model_setting(desk, monkeypatch):
    seen = {}
    monkeypatch.setattr("bot.llm_analyzer.GeminiClient", lambda **k: seen.update(k) or SimpleNamespace(enabled=False))
    desk._build_engine().close()
    assert seen["settings"].claude_api_model == "claude-haiku-5-5"


def test_research_reports_date_and_hides_broken_financials(desk):
    path = desk.root / "data" / "daily_research" / "2026-12-22" / "verified" / "reports" / "2330.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"summary": "摘要", "limitations": ["限制"],
                                "generated_at": "2026-12-22T01:00:00+08:00"}), encoding="utf-8")
    embed = run(desk, "研究 2330", GUEST).embeds[0]
    assert embed["description"] == "摘要" and "2026-12-22 01:00" in embed["footer"]["text"]
    assert run(desk, "研究 國泰金").text == chat.FINANCIAL_NOTE
    assert "沒有" in run(desk, "研究 1101").text


def test_internal_errors_do_not_leak_details(desk):
    desk._quotes = SimpleNamespace(get=lambda *a, **k: 1 / 0)
    assert run(desk, "報價 2330").text == "查詢時出錯了，細節已記在日誌。"


# ---------------------------------------------------------------- 事件

class Now:
    def submit(self, fn):
        fn()


class FakeRest:
    def __init__(self):
        self.calls = []

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        return True


@pytest.fixture
def dispatcher(desk):
    d = chat.Dispatcher(desk, FakeRest(), LOG, pool=Now(), ask_pool=Now())
    d.ready({"application": {"id": "app"}, "user": {"id": "999"}})
    return d


def interaction(name, user, value=None, id="i1"):
    return {"id": id, "token": "tok", "type": 2, "guild_id": "g", "member": {"user": {"id": user}},
            "data": {"name": name, "options": [{"value": value}] if value is not None else []}}


def test_slash_command_is_acknowledged_then_filled_in_once(dispatcher):
    for _ in range(2):  # 續傳重播同一個事件
        dispatcher.handle("INTERACTION_CREATE", interaction("報價", GUEST, "2330"))
    ack, fill = dispatcher.rest.calls
    assert ack == ("POST", "/interactions/i1/tok/callback", {"type": 5, "data": {}})
    assert fill[:2] == ("PATCH", "/webhooks/app/tok/messages/@original") and "台積電" in fill[2]["content"]
    assert dispatcher.idle


def test_owner_slash_command_is_visible_only_to_the_caller(dispatcher):
    dispatcher.handle("INTERACTION_CREATE", interaction("狀態", OWNER))
    assert dispatcher.rest.calls[0][2]["data"] == {"flags": chat.EPHEMERAL}


def test_only_direct_messages_and_real_mentions_get_a_reply(dispatcher):
    base = {"channel_id": "c", "author": {"id": GUEST}}
    dispatcher.handle("MESSAGE_CREATE", {**base, "id": "1", "guild_id": "g", "content": "2330"})
    dispatcher.handle("MESSAGE_CREATE", {**base, "id": "2", "guild_id": "g", "content": "謝謝",
                                         "mentions": [{"id": "999"}]})
    dispatcher.handle("MESSAGE_CREATE", {**base, "id": "3", "content": "2330", "author": {"id": "999", "bot": True}})
    assert dispatcher.rest.calls == []
    dispatcher.handle("MESSAGE_CREATE", {**base, "id": "4", "guild_id": "g", "content": "<@999> 2330"})
    sent = dispatcher.rest.calls[-1]
    assert sent[1] == "/channels/c/messages" and sent[2]["message_reference"]["message_id"] == "4"
    assert sent[2]["allowed_mentions"] == {"parse": []} and "台積電" in sent[2]["content"]


# ---------------------------------------------------------------- Gateway

class Socket:
    def __init__(self, events, close=None):
        self.events, self.sent, self.close_code, self.end = list(events), [], None, close

    def recv(self, timeout=None):
        if self.events:
            return json.dumps(self.events.pop(0))
        raise self.end or ConnectionClosedError(Close(1006, ""), None)

    def send(self, text):
        self.sent.append(json.loads(text))

    def close(self, code=1000):
        self.close_code = code


HELLO = {"op": 10, "d": {"heartbeat_interval": 41250}}
READY = {"op": 0, "t": "READY", "s": 1, "d": {"session_id": "s", "resume_gateway_url": "wss://resume"}}


def test_gateway_identifies_then_resumes_and_logs_in_again_when_told():
    sockets = [Socket([HELLO, READY, {"op": 7, "d": None}]), Socket([HELLO, {"op": 9, "d": False}]), Socket([HELLO])]
    urls, used, events = [], [], []

    def connect(url):
        urls.append(url)
        used.append(sockets[len(used)])
        return used[-1]
    gateway = chat.Gateway("tok", lambda k, d: events.append(k), LOG, connect=connect, sleep=lambda s: None)
    gateway.run(lambda: len(used) == 3 and not sockets[2].events)
    assert [s.sent[0]["op"] for s in sockets] == [2, 6, 2]
    assert sockets[1].sent[0]["d"] == {"token": "tok", "session_id": "s", "seq": 1}
    assert [u.split("/?")[0] for u in urls] == ["wss://gateway.discord.gg", "wss://resume", "wss://gateway.discord.gg"]
    assert events == ["READY"] and all(s.close_code == 4000 for s in sockets)


def test_gateway_reconnects_when_heartbeats_are_not_acknowledged():
    clock = iter(range(0, 10_000, 30))
    socket = Socket([HELLO], close=TimeoutError())
    gateway = chat.Gateway("tok", lambda k, d: None, LOG, connect=lambda u: socket, clock=lambda: next(clock))
    gateway._session(lambda: False)
    assert [m["op"] for m in socket.sent] == [2, 1]


def test_invalid_token_stops_instead_of_retrying():
    socket = Socket([HELLO], close=ConnectionClosedError(Close(4004, ""), None))
    with pytest.raises(chat.FatalGatewayError, match="token 無效"):
        chat.Gateway("tok", lambda k, d: None, LOG, connect=lambda u: socket).run(lambda: False)


# ---------------------------------------------------------------- 排程

def test_scheduler_hosts_the_chat_only_with_a_token(tmp_path):
    from bot.scheduler import Scheduler

    def names(**kw):
        return {j.name for j in Scheduler(Settings(_env_file=None, **kw), project_root=tmp_path, dry_run=True).jobs}
    assert "discord_chat" in names(discord_bot_token="t")
    assert "discord_chat" not in names(discord_bot_token="")
    assert "discord_chat" not in names(discord_bot_token="t", scheduler_discord_chat_enabled=False)


def test_running_chat_does_not_block_a_scheduler_restart(tmp_path):
    from bot.tray import control
    path = tmp_path / "data" / "scheduler_status.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"state": "running", "jobs": {"discord_chat": {"state": "running"}}}), encoding="utf-8")
    assert control.blocking_jobs(tmp_path) == []
