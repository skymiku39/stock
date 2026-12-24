"""Discord 依工作類別加送頻道（DISCORD_CHANNEL_*）。"""
from types import SimpleNamespace

from bot import discord_notify, research_notify
from bot.discord_notify import CATEGORIES, category_notifier


def settings(**kw):
    base = {field: "" for field in CATEGORIES.values()}
    return SimpleNamespace(discord_bot_token="token", discord_user_id="1,2", **{**base, **kw})


def test_category_notifier_messages_the_owner_and_only_that_categorys_channels():
    s = settings(discord_channel_system="10, 11", discord_channel_dev="20")
    n = category_notifier(s, "system")
    assert n.user_ids == ["1"] and n.channel_ids == ["10", "11"] and n.enabled
    assert category_notifier(s, "dev").channel_ids == ["20"]
    blank = category_notifier(s, "analysis")              # 沒填：只私訊擁有者
    assert blank.user_ids == ["1"] and blank.channel_ids == [] and blank.enabled


def test_channel_only_notifier_is_disabled_without_a_channel():
    assert not category_notifier(settings(), "collection", owner=False).enabled
    n = category_notifier(settings(discord_channel_collection="30"), "collection", owner=False)
    assert n.enabled and n.user_ids == [] and n.channel_ids == ["30"]


def test_cli_category_sends_to_the_owner_and_the_dev_channel(monkeypatch, capsys):
    sent = []
    monkeypatch.setattr("bot.config.Settings", lambda **kw: settings(discord_channel_dev="20", discord_channel_ids="99"))
    monkeypatch.setattr(discord_notify.DiscordNotifier, "send_plain",
                        lambda self, text: sent.append((self.user_ids, self.channel_ids, text)) or True)
    assert discord_notify.main(["--test", "hello", "--category", "dev"]) == 0
    assert sent == [(["1"], ["20"], "hello")]
    assert discord_notify.main(["--test", "all"]) == 0          # 不給類別：照舊送所有私訊對象與 DISCORD_CHANNEL_IDS
    assert sent[-1] == (["1", "2"], ["99"], "all")


def test_collection_text_and_channel_only_delivery(tmp_path, monkeypatch):
    state = {"date": "2026-12-24", "collection_complete": False, "official_complete": True,
             "collection_errors": ["twse timeout"], "collection_warnings": []}
    text = research_notify.collection_text(state)
    assert "資料收集：未完成；官方財務：完成；當日輸入：尚未執行" in text and "- twse timeout" in text
    sent = []
    monkeypatch.setattr(discord_notify.DiscordNotifier, "send_plain",
                        lambda self, t: sent.append((self.user_ids, self.channel_ids)) or True)
    research_notify.notify_collection(tmp_path, state, settings())                      # 沒設定：不送
    research_notify.notify_collection(tmp_path, state, settings(discord_channel_collection="30"))
    assert sent == [([], ["30"])]


def test_collection_text_separates_reminders_from_failed_sources():
    """2026-12-24 的通知：0 個錯誤、5 行 ADR 日期提醒，被看成「抓取一堆錯」。"""
    adr = [f"macro: ADR {s} 來源日期未對齊: {s}:adr=2026-12-23, {s}:tw=2026-12-22, {s}:fx=2026-12-23" for s in ("TSM", "UMC")]
    notes = adr + ["macro: macro 來源日期混合；請依 source_dates 判斷是否可直接比較", "macro: source_date_status=mixed"]
    state = {"date": "2026-12-24", "collection_complete": True, "official_complete": True, "collection_errors": [],
             "collection_warnings": notes + ["籌碼少一天"], "collection_advisory_warnings": notes}
    inputs = {"complete": True, "rss": {"status": "ok", "feeds_failed": ["politico_eu"],
                                        "failing_since": {"politico_eu": "2026-12-23"}},
              "extended": {"failed": {"2330": "timeout"}}}
    text = research_notify.collection_text(state, inputs)
    assert "新聞來源 1 個：politico_eu（12-23 起）" in text and "股價 1 檔：2330" in text and "當日輸入：完成" in text
    assert "要留意：\n- 籌碼少一天" in text and "source_date" not in text
    assert "提醒（不是抓錯，資料可用）：\n- TSM、UMC 的 ADR 與台股收盤日不同天：ADR 12-23、台股 12-22" in text
    assert "沒有抓取失敗的來源" in research_notify.collection_text(state)


def test_collection_result_is_sent_once_per_state_and_retried_after_failure(tmp_path, monkeypatch):
    sent, works = [], [False]
    monkeypatch.setattr(discord_notify.DiscordNotifier, "send_plain",
                        lambda self, t: sent.append(t.splitlines()[1]) or works[0])
    s = settings(discord_channel_collection="30")
    partial = {"date": "2026-12-24", "collection_complete": False, "official_complete": True}
    done = {**partial, "collection_complete": True}
    assert not research_notify.notify_collection(tmp_path, {"date": "2026-12-24"}, s)   # 還沒收集過
    assert not research_notify.notify_collection(tmp_path, partial, s)                  # 送失敗：不記錄
    works[0] = True
    results = [research_notify.notify_collection(tmp_path, state, s) for state in (partial, partial, done, done, partial)]
    assert results == [True, False, True, False, False] and len(sent) == 3


def test_paused_research_still_reports_collection_and_says_it_is_paused(tmp_path, monkeypatch):
    import json

    from bot import daily_research as daily
    from bot.utils import now_tw
    date = now_tw().date().isoformat()
    day = tmp_path / "data/daily_research" / date
    day.mkdir(parents=True)
    (day / "status.json").write_text(json.dumps({
        "date": date, "phase": "collected", "collection_complete": True, "official_complete": True,
        "requested": 470, "completed": 436}), encoding="utf-8")
    (tmp_path / "data/research_paused.json").write_text('{"reason": "省費用"}', encoding="utf-8")
    monkeypatch.setattr(daily, "run_daily", lambda *a, **k: 0)
    monkeypatch.setattr(daily, "Settings", lambda **k: settings(
        discord_channel_collection="30", discord_channel_analysis="40"))
    sent = []
    monkeypatch.setattr(discord_notify.DiscordNotifier, "send_plain",
                        lambda self, t: sent.append((self.user_ids, self.channel_ids, t)) or True)
    for extra in (["--no-notify"], ["--collect-only"], [], ["--collect-only"]):
        assert daily.main(["--root", str(tmp_path), *extra]) == 0
    assert [(users, channels) for users, channels, _ in sent] == [([], ["30"]), ([], ["40"])]
    assert "暫停中" in sent[1][2] and "省費用" in sent[1][2] and "436 / 470" in sent[1][2]
