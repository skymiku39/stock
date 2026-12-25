"""Discord 聊天室互動：指令解析、權限、費用上限、內容、各頻道的面板、AI 討論串與接續提問，以及 Gateway 協定（全部用假連線）。"""
from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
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
    seen: list = []        # [(實際拿去查的問題, scope_id)]
    answer = "月營收成長"

    def ask(self, query, **kw):
        Engine.calls += 1
        Engine.seen.append((query, kw.get("scope_id")))
        return SimpleNamespace(answer=Engine.answer, status="answered", verification=SimpleNamespace(errors=[]),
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
    Engine.calls, Engine.seen, Engine.answer = 0, [], "月營收成長"
    return chat.Desk(tmp_path, settings, quotes=Quotes(), engine=Engine, now=lambda: NOW, logger=LOG)


def run(desk, text, user=OWNER, private=True, where=chat.HERE):
    command, arg = chat.parse_text(text)
    return desk.run(command, arg, user, private=private, where=where)


def test_text_is_routed_to_commands_tickers_or_questions():
    parsed = {t: (chat.parse_text(t)[0].name, chat.parse_text(t)[1]) for t in (
        "2330", "2330 1101", "報價 台積電", "/公告", "", "台積電營收如何", "報價", "Help", "選單", "流程", "新話題")}
    assert parsed == {"2330": ("個股", "2330"), "2330 1101": ("報價", "2330 1101"), "報價 台積電": ("報價", "台積電"),
                      "/公告": ("公告", ""), "": ("說明", ""), "台積電營收如何": ("問", "台積電營收如何"),
                      "報價": ("報價", ""), "Help": ("說明", ""), "選單": ("說明", ""), "流程": ("流程", ""),
                      "新話題": ("新話題", "")}


def test_registered_commands_fit_discord_limits():
    assert len(chat.command_payload()) <= 100
    for row in chat.command_payload():
        assert 1 <= len(row["name"]) <= 32 and 1 <= len(row["description"]) <= 100
        assert all(len(o["description"]) <= 100 for o in row.get("options", []))
    assert all(hasattr(chat.Desk, c.handler) for c in chat.COMMANDS)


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
    financial, none = run(desk, "研究 國泰金"), run(desk, "研究 1101")
    assert financial.text == chat.FINANCIAL_NOTE and "沒有" in none.text
    assert names_on(financial.components) and names_on(none.components)      # 沒有報告也能接著看報價、公告


@pytest.mark.parametrize("errors, extra, expected", [
    (["尚未取得必要資源: fundamental, chips"], {"pending_resources": ["fundamental", "chips", "ticker_snapshot"]},
     "原因：缺少基本面、籌碼"),
    (["沒有可用且品質合格的 evidence"], {}, "電腦裡沒有這題用得上的資料"),
    (["answer 缺少 claims"], {"llm_info": {"answer": {"error": "Timeout: x"}}}, "模型這次沒有回應"),
    (["claim[0] citation 不存在"], {"llm_info": {"answer": {}}}, "對不上電腦裡的資料")])
def test_a_refused_answer_explains_itself_without_internal_words(desk, monkeypatch, errors, extra, expected):
    monkeypatch.setattr(Engine, "ask", lambda self, q, **_: SimpleNamespace(
        answer="目前無法確定。", status="insufficient_evidence", verification=SimpleNamespace(errors=errors), plan=None,
        citations=[], **extra))
    text = run(desk, "問 台積電最近月營收成長多少").text
    assert expected in text and not any(word in text for word in ("evidence", "claim", "fundamental", "Timeout"))


def test_an_unanswered_question_about_announcements_lists_the_local_ones(desk, monkeypatch):
    def refused(ticker):
        monkeypatch.setattr(Engine, "ask", lambda self, q, **_: SimpleNamespace(
            answer="目前無法確定。", status="insufficient_evidence", plan=SimpleNamespace(ticker=ticker), citations=[],
            verification=SimpleNamespace(errors=["尚未取得必要資源: news, mops"]), pending_resources=["news", "mops"]))
    refused("2330")
    text = run(desk, "問 台積電最新公告有哪些重點").text
    assert "本機收到的 2330 最近公告：\n・12-24 13:47 召開 法說會" in text
    assert "最近公告" not in run(desk, "問 台積電的籌碼狀況如何呢").text
    refused("1101")
    assert "最近公告" not in run(desk, "問 台泥最新公告有哪些重點").text


def test_status_uses_readable_names_and_says_when_research_is_paused(desk):
    data = desk.root / "data"
    day = data / "daily_research" / NOW.date().isoformat()
    day.mkdir(parents=True)
    (data / "scheduler_status.json").write_text(json.dumps({"heartbeat_at": NOW.isoformat(), "jobs": {
        "fundamentals": {"state": "timed_out", "finished_at": NOW.isoformat()}, "macro": {"state": "running"}}}))
    (day / "status.json").write_text(json.dumps({"requested": 451, "completed": 440, "collection_complete": True}))
    text = run(desk, "狀態").text
    assert "執行中：總經資料" in text and "・基本面：逾時" in text and "完成 440／451 檔" in text
    (data / "research_paused.json").write_text(json.dumps({"reason": "省費用"}), encoding="utf-8")
    assert "今天的研究：暫停中；資料收集完成" in run(desk, "狀態").text


def test_internal_errors_do_not_leak_details(desk):
    desk._quotes = SimpleNamespace(get=lambda *a, **k: 1 / 0)
    text = run(desk, "報價 2330").text
    assert "原因：" in text and "處理：" in text and "已記在日誌" in text


# ---------------------------------------------------------------- 事件

class Now:
    def submit(self, fn):
        fn()


class FakeRest:
    def __init__(self):
        self.calls, self.broken, self.status = [], "", 403
        self.answers = {}   # (方法, 路徑) → 回應內容；沒列的回一個有 id 的物件

    def call(self, method, path, body=None):
        return self.send(method, path, body) is not None

    def send(self, method, path, body=None):
        return self.request(method, path, body)[0]

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        if self.broken and self.broken in path:
            return None, self.status
        return self.answers.get((method, path), {"id": f"m{len(self.calls)}"}), 200

    def made(self, since=0):
        """改動 Discord 的呼叫（方法, 路徑），不含讀取。"""
        return [c[:2] for c in self.calls[since:] if c[0] != "GET"]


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


# ---------------------------------------------------------------- 按鈕面板

def click(custom_id, user, kind=3, id="b1", **data):
    return {"id": id, "token": "tok", "type": kind, "guild_id": "g", "channel_id": "c",
            "member": {"user": {"id": user}}, "data": {"custom_id": custom_id, **data}}


def buttons(rows):
    return [item for r in rows for item in r["components"]]


def names_on(rows):
    return {chat.discord_panel.parse_click({"custom_id": b["custom_id"]})[1] for b in buttons(rows)}


def test_every_room_panel_works_and_fits_discord_limits(desk):
    panel = chat.discord_panel
    assert set(panel.FACES) <= set(chat.BY_NAME)
    for kind in [*panel.ROOMS, "", "沒有這種"]:
        message = panel.panel_message(kind)
        rows = message["components"]
        ids = [b["custom_id"] for b in buttons(rows)]
        assert len(ids) == len(set(ids)) and all(1 <= len(i) <= 100 for i in ids)
        assert len(rows) <= 5 and all(1 <= len(r["components"]) <= 5 for r in rows)
        assert all(1 <= len(b["label"]) <= 80 for b in buttons(rows)) and names_on(rows) <= set(chat.BY_NAME)
        assert message["embeds"][0]["title"].startswith(panel.PANEL_TITLE) and len(message["embeds"][0]["description"]) <= 4096
        assert "說明" in names_on(rows)
    # 完整的面板什麼都有（面板自己、只出現在回答下面的「新話題」除外）；沒指定種類就是完整的
    assert names_on(panel.panel_rows("query")) == set(chat.BY_NAME) - {"面板", "新話題"}
    assert panel.panel_rows() == panel.panel_rows("query") == panel.panel_rows("沒有這種")
    assert names_on(panel.panel_rows("collection")) == {"抓取", "來源", "公告", "流程", "說明"}
    assert names_on(panel.panel_rows("ask")) == {"問", "說明"}
    for c in chat.COMMANDS:
        if c.option:
            form = panel.modal(c)
            assert 1 <= len(form["title"]) <= 45 and len(form["components"][0]["label"]) <= 45


def test_button_opens_a_form_and_the_answer_is_private(dispatcher):
    dispatcher.handle("INTERACTION_CREATE", click("cmd:個股:", GUEST))
    form = dispatcher.rest.calls.pop()[2]
    assert form["type"] == 9 and form["data"]["custom_id"] == "ask:個股" and dispatcher.rest.calls == []
    dispatcher.handle("INTERACTION_CREATE", click("ask:個股", GUEST, 5, "b2", components=[
        {"type": 18, "component": {"type": 4, "custom_id": "value", "value": " 台積電 "}}]))
    ack, fill = dispatcher.rest.calls
    assert ack[2] == {"type": 5, "data": {"flags": chat.EPHEMERAL}}
    assert "2330" in fill[2]["content"] and "cmd:研究:2330" in [b["custom_id"] for b in buttons(fill[2]["components"])]
    dispatcher.handle("INTERACTION_CREATE", click("cmd:報價:2330", GUEST, id="b3"))   # 接著點：不用再輸入
    assert "110" in dispatcher.rest.calls[-1][2]["content"]
    dispatcher.handle("INTERACTION_CREATE", click("cmd:公告:", GUEST, id="b4"))       # 可不填：直接列全市場
    assert "全市場最新" in dispatcher.rest.calls[-1][2]["content"]
    for i, stale in enumerate(("other:x", "cmd:已經拿掉的指令:")):   # 舊版留下的按鈕：說清楚，不是沒反應
        before = len(dispatcher.rest.calls)
        dispatcher.handle("INTERACTION_CREATE", click(stale, GUEST, id=f"s{i}"))
        assert dispatcher.rest.calls[before:] == [("POST", f"/interactions/s{i}/tok/callback", {
            "type": 4, "data": {"flags": chat.EPHEMERAL, "content": chat.STALE_BUTTON}})]


def test_owner_and_paid_buttons_refuse_guests_without_a_form(dispatcher):
    for i, name in enumerate(("庫存", "狀態", "暫停通知", "恢復通知", "問")):
        dispatcher.handle("INTERACTION_CREATE", click(f"cmd:{name}:", GUEST, id=f"g{i}"))
        ack, fill = dispatcher.rest.calls[-2:]
        assert ack[2]["type"] == 5 and ("只有擁有者" in fill[2]["content"] or "只開放給擁有者" in fill[2]["content"])
    dispatcher.handle("INTERACTION_CREATE", click("ask:暫停通知", GUEST, 5, "g9", components=[{"component": {"value": "5"}}]))
    from bot import watch_control
    assert watch_control.notify_paused_until(dispatcher.desk.root, NOW) is None and Engine.calls == 0
    dispatcher.handle("INTERACTION_CREATE", click("cmd:問:", OWNER, id="o1"))
    assert dispatcher.rest.calls[-1][2]["type"] == 9 and Engine.calls == 0


def test_ambiguous_name_offers_a_menu(dispatcher):
    reply = run(dispatcher.desk, "個股 台灣")
    menu = buttons(reply.components)[0]
    assert menu["custom_id"] == "pick:個股" and [o["value"] for o in menu["options"]] == ["1101", "2330"]
    dispatcher.handle("INTERACTION_CREATE", click("pick:個股", GUEST, values=["1101"]))
    assert "1101 台泥" in dispatcher.rest.calls[-1][2]["content"]


def test_command_without_a_stock_offers_input_instead_of_a_paid_question(desk):
    reply = run(desk, "報價")
    assert buttons(reply.components)[0]["custom_id"] == "open:報價" and Engine.calls == 0


def test_help_has_examples_and_hides_what_the_reader_cannot_use(desk):
    owner, guest = run(desk, "help"), run(desk, "", GUEST)
    assert "/庫存" in owner.text and "`2330` → 個股整理" in guest.text and len(owner.text) <= chat.MAX_TEXT
    assert "/流程" in owner.text and "/新話題" in owner.text and "按「繼續問」或 @我" in owner.text
    assert "/庫存" not in guest.text and "AI" not in guest.text and "/新話題" not in guest.text and guest.components
    assert "/抓取" in guest.text   # 抓取結果不是私人內容，大家都能看
    desk.reads_content = True
    assert "在討論串裡直接打字就能接著問" in run(desk, "help").text
    # 說明下面附的是「這個頻道」的按鈕；不知道是哪種頻道就附完整的
    assert names_on(run(desk, "help", where=chat.Where(room="system")).components) == names_on(
        chat.discord_panel.panel_rows("system"))
    assert names_on(owner.components) == names_on(chat.discord_panel.panel_rows())


PINS = "/messages/pins?limit=50"


def test_each_room_gets_its_own_panel_once_and_updates_in_place(dispatcher, monkeypatch):
    rest, panel = dispatcher.rest, dispatcher.panel
    panel.refresh({})
    assert rest.calls == []
    panel.refresh({"c1": "main", "c2": "system"})
    assert [c[:2] for c in rest.calls] == [
        ("GET", "/channels/c1" + PINS), ("POST", "/channels/c1/messages"), ("PUT", "/channels/c1/messages/pins/m2"),
        ("GET", "/channels/c2" + PINS), ("POST", "/channels/c2/messages"), ("PUT", "/channels/c2/messages/pins/m5")]
    assert rest.calls[1][2]["embeds"][0]["title"] == "股票小幫手｜隔夜重點"
    assert names_on(rest.calls[4][2]["components"]) == names_on(chat.discord_panel.panel_rows("system"))
    panel.refresh({"c1": "main", "c2": "system"})
    assert len(rest.calls) == 6                                   # 沒有變就不連 Discord
    panel.refresh({"c1": "collection", "c2": "system"})           # 頻道換了用途：就地改，不重貼
    assert [c[:2] for c in rest.calls[6:]] == [("PATCH", "/channels/c1/messages/m2")]
    monkeypatch.setattr(chat.discord_panel.PinnedPanel, "_version", staticmethod(lambda kind="": "new"))
    panel.refresh({"c1": "collection", "c2": "system"})           # 內容改版：每個頻道各改一次
    panel.refresh({"c1": "collection", "c2": "system"})
    assert [c[:2] for c in rest.calls[7:]] == [("PATCH", "/channels/c1/messages/m2"), ("PATCH", "/channels/c2/messages/m5")]


def test_a_panel_someone_deleted_is_not_posted_again_until_the_owner_asks(dispatcher, monkeypatch):
    rest, panel = dispatcher.rest, dispatcher.panel
    panel.refresh({"c1": "main"})
    monkeypatch.setattr(chat.discord_panel.PinnedPanel, "_version", staticmethod(lambda kind="": "new"))
    rest.broken, rest.status = "/channels/c1/messages/m2", 404    # 那一則被刪掉了
    panel.refresh({"c1": "main"})
    rest.broken, before = "", len(rest.calls)
    panel.refresh({"c1": "main"})
    assert len(rest.calls) == before                              # 不自動重貼
    dispatcher.handle("INTERACTION_CREATE", {**interaction("面板", OWNER), "channel_id": "c1"})
    assert ("POST", "/channels/c1/messages") in rest.made(before) and "面板放好了" in rest.calls[-1][2]["content"]
    assert ("DELETE", "/channels/c1/messages/m2") not in rest.made(before)   # 已經不在了，不必再刪
    record = json.loads((dispatcher.desk.root / "data/discord_chat/panel.json").read_text(encoding="utf-8"))["panels"]["c1"]
    assert "removed" not in record and record["message"] != "m2"   # 又歸它管了


def test_an_existing_pinned_panel_is_reused_instead_of_posting_a_second_one(dispatcher):
    rest, panel = dispatcher.rest, dispatcher.panel
    mine = {"id": "p1", "author": {"id": "999"}, "embeds": [{"title": "問 AI"}]}          # 舊版放在 AI 問答頻道的那一則
    rest.answers[("GET", "/channels/c1" + PINS)] = {"items": [
        {"message": {"id": "u1", "author": {"id": OWNER}, "embeds": [{"title": "股票小幫手"}]}},   # 別人釘的：不能動
        {"message": {"id": "r1", "author": {"id": "999"}, "embeds": [{"title": "研究報告｜2330"}]}},  # 機器人的回答：不是面板
        {"message": mine}]}
    panel.refresh({"c1": "ask"})
    assert rest.made() == [("PATCH", "/channels/c1/messages/p1")]
    assert rest.calls[-1][2]["embeds"][0]["title"] == "股票小幫手｜AI 問答"
    panel.refresh({"c1": "ask"})
    assert len(rest.made()) == 1


def test_the_old_single_panel_record_is_kept_and_updated(dispatcher):
    path = dispatcher.desk.root / "data/discord_chat/panel.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"channel": "c1", "message": "old", "version": "af7d72dd5718"}), encoding="utf-8")
    dispatcher.panel.refresh({"c1": "main", "c2": "system"})
    assert dispatcher.rest.made() == [("PATCH", "/channels/c1/messages/old"), ("POST", "/channels/c2/messages"),
                                      ("PUT", "/channels/c2/messages/pins/m3")]
    assert set(json.loads(path.read_text(encoding="utf-8"))["panels"]) == {"c1", "c2"}


def test_the_owner_can_place_a_panel_anywhere_and_guests_cannot(dispatcher):
    rest = dispatcher.rest
    dispatcher.handle("INTERACTION_CREATE", {**interaction("面板", GUEST), "channel_id": "c2"})
    assert not any("/channels/c2" in c[1] for c in rest.calls)
    dispatcher.handle("INTERACTION_CREATE", {**interaction("面板", OWNER, id="i2"), "channel_id": "c2"})
    first = next(c for c in rest.calls if c[:2] == ("POST", "/channels/c2/messages"))
    assert first[2]["embeds"][0]["title"] == "股票小幫手｜股票查詢" and "面板放好了" in rest.calls[-1][2]["content"]
    placed = json.loads((dispatcher.desk.root / "data/discord_chat/panel.json").read_text(encoding="utf-8"))["panels"]["c2"]
    rest.broken = "/pins/"
    dispatcher.handle("INTERACTION_CREATE", {**interaction("面板", OWNER, id="i3"), "channel_id": "c2"})
    assert ("DELETE", f"/channels/c2/messages/{placed['message']}", None) in rest.calls   # 同一個頻道只留一則
    assert "沒有釘選權限" in rest.calls[-1][2]["content"]
    rest.broken = "/channels/c3"
    dispatcher.handle("INTERACTION_CREATE", {**interaction("面板", OWNER, id="i4"), "channel_id": "c3"})
    assert "沒有傳送訊息的權限" in rest.calls[-1][2]["content"]


def test_channels_map_to_rooms_and_a_shared_channel_gets_the_full_panel(desk):
    from bot import discord_channels

    def rooms(**kw):
        return discord_channels.rooms(desk.root, desk.settings.model_copy(update=kw))
    assert rooms(discord_channel_ids="1, 2") == {"1": "query", "2": "query"}      # 只有主要頻道：放完整的
    assert rooms(discord_channel_ids="1", discord_channel_system="5", discord_channel_collection="5,6",
                 discord_channel_analysis="7", discord_trade_channel_ids="8", discord_channel_intraday="9",
                 discord_channel_dev="10") == {"1": "main", "5": "query", "6": "collection", "7": "analysis",
                                               "8": "intraday", "9": "intraday"}   # 開發紀錄頻道不放面板
    path = desk.root / discord_channels.STATE_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"channels": {"20": {"key": "query"}, "21": {"key": "ask"}, "22": {"key": ""},
                                             "23": {"key": "category"}}}), encoding="utf-8")
    assert rooms(discord_channel_ids="1") == {"20": "query", "21": "ask", "1": "main"}


# ---------------------------------------------------------------- 流程查詢

def test_flow_commands_are_split_between_everyone_and_the_owner(dispatcher):
    for i, (name, user, word) in enumerate((("抓取", GUEST, "沒有資料抓取的紀錄"), ("來源", GUEST, "沒有資料抓取的紀錄"),
                                            ("流程", OWNER, "今日流程｜2026-12-24"), ("總表", OWNER, "每日工作總表｜2026-12-24"),
                                            ("通知紀錄", OWNER, "今天還沒有送出任何通知"))):
        dispatcher.handle("INTERACTION_CREATE", click(f"cmd:{name}:", user, id=f"f{i}"))
        ack, fill = dispatcher.rest.calls[-2:]
        assert ack[2] == {"type": 5, "data": {"flags": chat.EPHEMERAL}} and word in fill[2]["content"]
        assert names_on(fill[2]["components"]) <= set(chat.BY_NAME) and fill[2]["components"]
    for i, name in enumerate(("流程", "總表", "通知紀錄")):
        dispatcher.handle("INTERACTION_CREATE", click(f"cmd:{name}:", GUEST, id=f"x{i}"))
        assert "只有擁有者" in dispatcher.rest.calls[-1][2]["content"]


# ---------------------------------------------------------------- AI 對話與討論串

THREADS = str(chat.PUBLIC_THREADS | chat.PRIVATE_THREADS | chat.THREAD_SEND)


def asked(text, user=OWNER, channel="c", id="q1", kind=0, perms=THREADS, guild="g"):
    """輸入框送出的 AI 提問。"""
    event = click("ask:問", user, 5, id, components=[
        {"type": 18, "component": {"type": 4, "custom_id": "value", "value": text}}])
    event.update(channel_id=channel, channel={"id": channel, "type": kind}, app_permissions=perms)
    if not guild:
        del event["guild_id"]
        event["user"] = event.pop("member")["user"]
    return event


def rewriter(desk, answer="聯電最近月營收成長多少", changed=True):
    """換掉「把接續的問題改寫成完整問題」的模型呼叫；順便拿掉每日上限（使用者的實際設定就是不設上限）。"""
    desk.settings = desk.settings.model_copy(update={"discord_ask_daily_limit": 0})
    calls = []

    def call(history, question):
        calls.append((history, question))
        return json.dumps({"question": answer, "changed": changed}, ensure_ascii=False)
    desk._rewriter = call
    return calls


def test_a_question_in_a_channel_opens_a_private_thread_and_follow_ups_stay_in_it(dispatcher):
    rest, calls = dispatcher.rest, rewriter(dispatcher.desk)
    dispatcher.handle("INTERACTION_CREATE", asked("台積電最近月營收成長多少"))
    ack, thread, member, pointer, typing, answer = rest.calls
    assert ack[2] == {"type": 5, "data": {"flags": chat.EPHEMERAL}}
    assert thread[:2] == ("POST", "/channels/c/threads") and thread[2] == {
        "name": "💬 台積電最近月營收成長多少", "type": 12, "auto_archive_duration": 1440, "invitable": False}
    assert member[:2] == ("PUT", f"/channels/m2/thread-members/{OWNER}")
    assert pointer[:2] == ("PATCH", "/webhooks/app/tok/messages/@original") and "<#m2>" in pointer[2]["content"]
    assert typing[:2] == ("POST", "/channels/m2/typing") and answer[:2] == ("POST", "/channels/m2/messages")
    assert answer[2]["content"].startswith("> 台積電最近月營收成長多少\n月營收成長")
    labels = [b["label"] for b in buttons(answer[2]["components"])]
    assert labels == ["繼續問", "個股整理", "更新報價", "這檔公告"]          # 討論串裡沒有「新話題」
    assert Engine.seen == [("台積電最近月營收成長多少", "discord:thread:m2")] and calls == []   # 第一題不必改寫

    # 在討論串裡按「繼續問」：回答留在討論串裡（大家看得到的那種），而且接得上前一題
    dispatcher.handle("INTERACTION_CREATE", asked("那聯電呢", channel="m2", id="q2", kind=12))
    ack, fill = rest.calls[-2:]
    assert ack[2] == {"type": 5, "data": {}} and fill[0] == "PATCH"
    assert "> 那聯電呢\n（接續前面的問題，我理解成：聯電最近月營收成長多少）" in fill[2]["content"]
    assert calls == [("1. 台積電最近月營收成長多少", "那聯電呢")]              # 只帶前面的問題，不帶回答
    assert Engine.seen[-1] == ("聯電最近月營收成長多少", "discord:thread:m2")
    assert not any(c[1].endswith("/threads") for c in rest.calls[6:])      # 不會在討論串裡再開一個

    # 別的頻道是另一段對話：不帶這裡問過的
    dispatcher.handle("INTERACTION_CREATE", asked("那鴻海呢", channel="c9", id="q3"))
    assert len(calls) == 1 and Engine.seen[-1][0] == "那鴻海呢"


def test_the_ask_room_uses_a_public_thread_and_missing_permission_falls_back_in_place(dispatcher):
    rest, _ = dispatcher.rest, rewriter(dispatcher.desk)
    path = dispatcher.desk.root / "data/discord_chat/channels.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"channels": {"ai": {"key": "ask"}}}), encoding="utf-8")
    dispatcher.handle("INTERACTION_CREATE", asked("台積電最近月營收成長多少", channel="ai"))
    assert rest.calls[1][2]["type"] == 11 and "invitable" not in rest.calls[1][2]

    for i, (perms, kind) in enumerate(((str(chat.PRIVATE_THREADS), 0), (THREADS, 2))):   # 缺權限、不是文字頻道
        before = len(rest.calls)
        dispatcher.handle("INTERACTION_CREATE", asked("台積電本益比多少倍", id=f"n{i}", perms=perms, kind=kind))
        ack, fill = rest.calls[before:]
        assert ack[2]["data"] == {"flags": chat.EPHEMERAL} and fill[0] == "PATCH" and "月營收成長" in fill[2]["content"]
        assert ("沒有開討論串的權限" in fill[2]["content"]) == (kind == 0)
        assert [b["label"] for b in buttons(fill[2]["components"])][:2] == ["繼續問", "新話題"]
    before = len(rest.calls)
    rest.broken = "/threads"                                               # Discord 拒絕：照樣回答
    dispatcher.handle("INTERACTION_CREATE", asked("台積電殖利率多少", id="n9"))
    assert "月營收成長" in rest.calls[-1][2]["content"] and "沒有開討論串的權限" in rest.calls[-1][2]["content"]
    rest.broken, rest.status = "/channels/m", 500                          # 討論串開了卻貼不進去：答案留在原地
    rest.broken = "/messages"
    before = len(rest.calls)
    dispatcher.handle("INTERACTION_CREATE", asked("台積電股價淨值比多少", id="n10"))
    assert rest.calls[-1][0] == "PATCH" and "月營收成長" in rest.calls[-1][2]["content"]


def test_no_thread_is_opened_for_a_question_that_cannot_be_asked(dispatcher):
    dispatcher.desk.settings = dispatcher.desk.settings.model_copy(update={"discord_ask_daily_limit": 1})
    dispatcher.handle("INTERACTION_CREATE", asked("台積電最近月營收成長多少"))
    before = len(dispatcher.rest.calls)
    dispatcher.handle("INTERACTION_CREATE", asked("台積電本益比多少倍", id="q2"))
    assert dispatcher.rest.made(before) == [("POST", "/interactions/q2/tok/callback"),
                                            ("PATCH", "/webhooks/app/tok/messages/@original")]
    assert "已達上限" in dispatcher.rest.calls[-1][2]["content"] and Engine.calls == 1
    dispatcher.handle("INTERACTION_CREATE", asked("台積電本益比多少倍", GUEST, id="q3"))
    assert "只開放給擁有者" in dispatcher.rest.calls[-1][2]["content"] and Engine.calls == 1


def test_direct_messages_are_one_conversation_and_a_new_topic_forgets_it(dispatcher):
    rest, calls = dispatcher.rest, rewriter(dispatcher.desk)
    dispatcher.handle("INTERACTION_CREATE", asked("台積電最近月營收成長多少", guild=""))
    ack, fill = rest.calls
    assert ack[2] == {"type": 5, "data": {}}                               # 私訊裡要留在畫面上，才接得下去
    assert [b["label"] for b in buttons(fill[2]["components"])][:2] == ["繼續問", "新話題"]
    dispatcher.handle("MESSAGE_CREATE", {"id": "d1", "channel_id": "dm", "author": {"id": OWNER}, "content": "那聯電呢"})
    assert calls == [("1. 台積電最近月營收成長多少", "那聯電呢")]
    assert "我理解成：聯電最近月營收成長多少" in rest.calls[-1][2]["content"]
    assert [scope for _, scope in Engine.seen] == [f"discord:dm:{OWNER}"] * 2

    dispatcher.handle("INTERACTION_CREATE", {**click("cmd:新話題:", OWNER, id="t1"), "guild_id": None})
    assert "從新的話題開始" in rest.calls[-1][2]["content"]
    dispatcher.handle("MESSAGE_CREATE", {"id": "d2", "channel_id": "dm", "author": {"id": OWNER}, "content": "那鴻海呢"})
    assert len(calls) == 1 and Engine.seen[-1][0] == "那鴻海呢"             # 忘掉了，照原句問
    dispatcher.handle("INTERACTION_CREATE", {**click("cmd:新話題:", GUEST, id="t2"), "guild_id": None})
    assert "只開放給擁有者" in rest.calls[-1][2]["content"]


def test_follow_ups_expire_outside_threads_and_a_bad_rewrite_is_ignored(desk):
    here = chat.Where(talk="chan:c:111")
    calls = rewriter(desk, "聯電 2303 最近月營收成長多少")                    # 多了對話裡沒有的數字：不採用
    run(desk, "台積電最近月營收成長多少", where=here)
    assert "我理解成" not in run(desk, "那聯電呢", where=here).text and Engine.seen[-1][0] == "那聯電呢"
    calls = rewriter(desk, "那聯電呢", changed=False)                         # 模型說不必改
    assert "我理解成" not in run(desk, "那聯電呢", where=here).text
    desk._rewriter = lambda history, question: 1 / 0                         # 改寫出錯：照原句問，不影響回答
    assert "月營收成長" in run(desk, "那聯電呢", where=here).text
    calls = rewriter(desk)
    run(desk, "台積電第三季毛利率是多少，和去年同期相比如何變化", where=here)   # 本身完整的問題不必改寫
    assert calls == []
    desk.now = lambda: NOW + dt.timedelta(minutes=61)                         # 頻道裡隔了一小時：算新話題
    run(desk, "那聯電呢", where=here)
    assert calls == []
    thread = chat.Where(talk="thread:9", thread=True)
    desk.now = lambda: NOW
    run(desk, "台積電最近月營收成長多少", where=thread)
    desk.now = lambda: NOW + dt.timedelta(days=3)                             # 討論串本身就是一段對話，不看時間
    run(desk, "那聯電呢", where=thread)
    assert calls == [("1. 台積電最近月營收成長多少", "那聯電呢")]
    assert "討論串本身就是一段對話" in run(desk, "新話題", where=thread).text


def test_a_long_answer_moves_into_a_card_instead_of_being_cut(desk):
    Engine.answer = "營收說明。" * 500
    reply = run(desk, "營收如何呢")
    body = reply.body()
    assert body["content"] == "> 營收如何呢" and len(body["embeds"][0]["description"]) > chat.MAX_TEXT
    assert "https://example.com" in body["embeds"][0]["description"] and len(body["embeds"][0]["description"]) <= 4096
    Engine.answer = "營收說明。" * 2000
    assert len(run(desk, "營收如何呢").embeds[0]["description"]) == chat.MAX_EMBED


def test_typing_in_an_ai_thread_counts_only_there_and_only_for_askers(dispatcher):
    rest = dispatcher.rest
    dispatcher.handle("INTERACTION_CREATE", asked("台積電最近月營收成長多少"))
    before, base = len(rest.calls), {"guild_id": "g", "type": 0}
    dispatcher.handle("MESSAGE_CREATE", {**base, "id": "1", "channel_id": "m2", "author": {"id": GUEST}, "content": "那聯電呢"})
    dispatcher.handle("MESSAGE_CREATE", {**base, "id": "2", "channel_id": "c", "author": {"id": OWNER}, "content": "那聯電呢"})
    dispatcher.handle("MESSAGE_CREATE", {**base, "id": "3", "channel_id": "m2", "author": {"id": OWNER}, "content": ""})
    dispatcher.handle("MESSAGE_CREATE", {**base, "id": "4", "channel_id": "m2", "author": {"id": OWNER}, "content": "x",
                                         "type": 7})
    assert len(rest.calls) == before and Engine.calls == 1
    dispatcher.handle("MESSAGE_CREATE", {**base, "id": "5", "channel_id": "m2", "author": {"id": OWNER}, "content": "本益比呢"})
    assert rest.calls[-1][1] == "/channels/m2/messages" and Engine.seen[-1][1] == "discord:thread:m2"
    dispatcher.handle("MESSAGE_CREATE", {**base, "id": "6", "channel_id": "m2", "author": {"id": OWNER}, "content": "2330"})
    assert "台積電" in rest.calls[-1][2]["content"] and Engine.calls == 2      # 只打代號是查個股，不花錢


def mention(text, user=OWNER, id="n1"):
    return {"id": id, "guild_id": "g", "channel_id": "c", "type": 0, "author": {"id": user}, "content": f"<@999> {text}"}


def test_a_question_that_mentions_the_bot_gets_its_own_thread(dispatcher):
    rest = dispatcher.rest
    dispatcher.handle("MESSAGE_CREATE", mention("台積電最近月營收成長多少"))
    opened = [c for c in rest.calls if c[1] == "/channels/c/messages/n1/threads"]
    assert len(opened) == 1 and opened[0][2]["name"].startswith("💬 台積電")
    assert rest.calls[-1][1].startswith("/channels/m") and "月營收成長" in rest.calls[-1][2]["content"]
    start = len(rest.calls)
    dispatcher.handle("MESSAGE_CREATE", mention("2330", id="n2"))                            # 查詢直接回，不開討論串
    dispatcher.handle("MESSAGE_CREATE", mention("台積電最近月營收成長多少", user=GUEST, id="n3"))   # 沒有權限也不開
    assert not [c for c in rest.calls[start:] if c[1].endswith("/threads")]


def test_a_mention_is_answered_in_place_when_the_thread_fails(dispatcher):
    rest = dispatcher.rest
    rest.broken = "/threads"
    dispatcher.handle("MESSAGE_CREATE", mention("台積電最近月營收成長多少"))
    assert rest.calls[-1][1] == "/channels/c/messages" and "月營收成長" in rest.calls[-1][2]["content"]
    rest.broken = ""
    post = rest.request                                                                     # 開得成、貼不進去
    rest.request = lambda m, p, b=None: (None, 403) if p.startswith("/channels/m") and p.endswith("/messages") else post(m, p, b)
    dispatcher.handle("MESSAGE_CREATE", mention("聯電最近月營收成長多少", id="n2"))
    assert rest.calls[-1][1] == "/channels/c/messages" and "月營收成長" in rest.calls[-1][2]["content"]


@pytest.mark.parametrize("limit, answered", [(0, True), (2, False)])
def test_a_usage_file_that_cannot_be_written_only_blocks_when_there_is_a_cap(desk, monkeypatch, limit, answered):
    def locked(*_, **__):
        raise PermissionError("檔案被占用")
    monkeypatch.setattr(chat, "atomic_json", locked)
    desk.settings.discord_ask_daily_limit = limit
    assert ("月營收成長" in run(desk, "問 台積電最近月營收成長多少").text) is answered
    assert Engine.calls == int(answered)


@pytest.mark.parametrize("raw, shown", [
    ("月營收 561906541 新台幣千元，營收年增率 63.528513%，月增率 -4.256976%",
     "月營收 5,619.07 億元，營收年增率 63.53%，月增率 -4.26%"),
    ("營收 85000 千元", "營收 8,500 萬元"), ("淨損 -300000000 元", "淨損 -3 億元"),
    ("2330 收 2120 元，EPS 78.75 元，2026-11 年增 5.1%", "2330 收 2120 元，EPS 78.75 元，2026-11 年增 5.1%")])
def test_answers_show_amounts_people_can_read(raw, shown):
    assert chat.readable_numbers(raw) == shown


def test_the_answer_keeps_the_unit_the_question_asked_for(desk):
    Engine.answer = "月營收 561906541 新台幣千元"
    assert "5,619.07 億元" in run(desk, "問 台積電最近月營收是多少").text
    assert "561906541 新台幣千元" in run(desk, "問 台積電最近月營收是多少千元").text


def test_typing_keeps_showing_until_the_answer_is_ready(dispatcher, monkeypatch):
    monkeypatch.setattr(chat, "TYPING_SECONDS", 0.01)
    rest, before = dispatcher.rest, threading.active_count()

    def typed():
        return [c for c in rest.calls if c[1].endswith("/typing")]
    with dispatcher._typing("c"):
        deadline = time.monotonic() + 5
        while len(typed()) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
    assert len(typed()) >= 3
    deadline = time.monotonic() + 5
    while threading.active_count() > before and time.monotonic() < deadline:
        time.sleep(0.01)
    count = len(typed())
    time.sleep(0.05)
    assert len(typed()) == count


def test_a_question_that_crashed_is_still_remembered(desk, monkeypatch):
    def boom(self, *_, **__):
        raise RuntimeError("x")
    monkeypatch.setattr(Engine, "ask", boom)
    where = chat.Where(talk="dm:1", direct=True)
    assert "出錯" in run(desk, "問 台積電最近月營收成長多少", where=where).text
    assert desk.talks.history("dm:1") == ["台積電最近月營收成長多少"]


def test_a_paid_answer_still_arrives_when_the_conversation_cannot_be_saved(dispatcher, monkeypatch):
    from bot import discord_conversation

    def full(*_, **__):
        raise PermissionError("檔案被占用")
    monkeypatch.setattr(discord_conversation, "atomic_json", full)
    dispatcher.handle("INTERACTION_CREATE", asked("台積電最近月營收成長多少"))
    assert "月營收成長" in dispatcher.rest.calls[-1][2]["content"] and dispatcher.rest.calls[-1][1] == "/channels/m2/messages"


def test_message_content_switch_is_read_from_the_application_flags():
    rest = FakeRest()
    for flags, expected in ((0, False), (1 << 19, True), (1 << 18, True), (1 << 23, False)):
        rest.answers[("GET", "/applications/@me")] = {"flags": flags}
        assert chat.reads_content(rest) is expected
    rest.answers[("GET", "/applications/@me")] = {}
    assert chat.reads_content(rest) is None
    rest.broken = "/applications"
    assert chat.reads_content(rest) is None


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
    socket = Socket([HELLO], close=ConnectionClosedError(Close(4014, ""), None))   # 沒要求特權卻被拒：重試也不會好
    with pytest.raises(chat.FatalGatewayError, match="特權"):
        chat.Gateway("tok", lambda k, d: None, LOG, connect=lambda u: socket).run(lambda: False)


def test_refused_message_content_is_dropped_instead_of_stopping_the_bot():
    sockets = [Socket([HELLO], close=ConnectionClosedError(Close(4014, ""), None)), Socket([HELLO, READY])]
    used, events = [], []

    def connect(url):
        used.append(sockets[len(used)])
        return used[-1]
    gateway = chat.Gateway("tok", lambda k, d: events.append(k), LOG, connect=connect, sleep=lambda s: None,
                           intents=chat.INTENTS | chat.MESSAGE_CONTENT)
    gateway.run(lambda: len(used) == 2 and not sockets[1].events)
    assert [s.sent[0]["d"]["intents"] for s in sockets] == [chat.INTENTS | chat.MESSAGE_CONTENT, chat.INTENTS]
    assert events == ["CONTENT_DENIED", "READY"]


def test_every_acknowledged_heartbeat_is_reported():
    beats = []
    socket = Socket([HELLO, {"op": 11}, {"op": 11}])
    chat.Gateway("tok", lambda k, d: None, LOG, connect=lambda u: socket, on_beat=lambda: beats.append(1))._session(
        lambda: False)
    assert len(beats) == 2


# ---------------------------------------------------------------- 整個行程

def test_serve_reports_its_connection_registers_commands_and_furnishes_every_room(desk, monkeypatch):
    rest, seen = FakeRest(), {}
    rest.answers[("GET", "/applications/@me")] = {"flags": 1 << 19}
    settings = desk.settings.model_copy(update={"discord_channel_ids": "c1", "discord_channel_system": "c2"})
    status_path = desk.root / "data/discord_chat/status.json"

    class OneSession:
        def __init__(self, token, on_event, logger, *, intents, on_beat):
            seen.update(intents=intents, before=json.loads(status_path.read_text(encoding="utf-8")))
            self.on_event, self.on_beat = on_event, on_beat

        def run(self, should_stop):
            self.on_event("READY", {"application": {"id": "app"}, "user": {"id": "999"}, "guilds": [{}, {}]})
            self.on_beat()
            seen["during"] = json.loads(status_path.read_text(encoding="utf-8"))

    monkeypatch.setattr(chat, "Rest", lambda token, logger: rest)
    monkeypatch.setattr(chat, "Gateway", OneSession)
    monkeypatch.setattr(chat, "ThreadPoolExecutor", lambda *a, **k: Now())
    monkeypatch.setattr(chat, "now_tw", lambda: NOW)
    assert chat.serve(desk.root, settings, max_hours=1, logger=LOG) == 0
    assert seen["intents"] == chat.INTENTS | chat.MESSAGE_CONTENT
    assert seen["before"]["online"] is False and seen["before"]["beat_at"]      # 還沒連上就先寫：連不上時看得出來
    assert seen["during"]["online"] is True and seen["during"]["guilds"] == 2 and seen["during"]["reads_messages"]
    assert json.loads(status_path.read_text(encoding="utf-8"))["online"] is False   # 結束時交代清楚
    made = rest.made()
    assert made[0] == ("PUT", "/applications/app/commands") and len(rest.calls[1][2]) == len(chat.COMMANDS)
    assert {path for method, path in made if method == "POST"} == {"/channels/c1/messages", "/channels/c2/messages"}
    assert chat.discord_panel.chat_alive(desk.root, NOW) is False


def test_notifications_only_get_buttons_while_the_chat_is_online(desk):
    panel, path = chat.discord_panel, desk.root / "data/discord_chat/status.json"
    assert panel.chat_alive(desk.root, NOW) is False                       # 沒有狀態檔
    path.parent.mkdir(parents=True, exist_ok=True)
    for status, expected in (({"online": True, "beat_at": NOW.isoformat()}, True),
                             ({"online": False, "beat_at": NOW.isoformat()}, False),
                             ({"online": True, "beat_at": (NOW - dt.timedelta(minutes=11)).isoformat()}, False),
                             ({"online": True, "beat_at": "壞掉"}, False), ([], False)):
        path.write_text(json.dumps(status), encoding="utf-8")
        assert panel.chat_alive(desk.root, NOW) is expected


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
