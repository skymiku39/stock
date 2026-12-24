"""Discord 上的流程查詢：抓取結果、來源、總表、流程、通知紀錄。狀態檔的形狀取自實際資料。"""
import datetime as dt
import json
from types import SimpleNamespace

import pytest

from bot import discord_ops as ops, notify_outbox

TZ = dt.timezone(dt.timedelta(hours=8))
NOW = dt.datetime(2026, 12, 24, 19, 0, tzinfo=TZ)
DAY = "2026-12-24"
SETTINGS = SimpleNamespace(notify_daily_report_time=dt.time(21, 30))

STATE = {"date": DAY, "collection_complete": True, "official_complete": True, "attempted_at": "2026-12-24T18:53:51+08:00",
         "collection_warnings": ["chips: 2 檔沒有資料", "提醒甲"], "collection_advisory_warnings": ["提醒甲"],
         "completed": 440, "requested": 451, "pending": ["1101", "1102"],
         "llm_usage": {"calls": 12, "estimated_cost_usd": 1.5}}
INPUTS = {"complete": True, "finished_at": "2026-12-24T10:50:00+00:00",
          "news": {"status": "ok", "today_count": 321, "latest_published_at": "2026-12-24T18:40:00+08:00"},
          "extended": {"target_date": DAY, "requested": 353, "current": 351, "behind": {}, "failed": {},
                       "retired": {"2448": "2020-12-23", "2456": "2021-12-28"}},
          "crosscheck": {"date": DAY, "status": "ok", "db_rows": 451, "matched": 451, "price_mismatch_count": 0,
                         "missing_in_db_count": 0},
          "rss": {"feeds_total": 89, "feeds_ok": 88, "feeds_failed": ["politico_eu"],
                  "failing_since": {"politico_eu": "2026-12-23"}, "today_items": 2345},
          "shareholding": {"status": "ok", "data_date": "2026-12-18"}}


def write(root, rel, value):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def root(tmp_path):
    day(tmp_path, DAY)
    write(tmp_path, "data/scheduler_status.json", {"heartbeat_at": NOW.isoformat(), "jobs": {}})
    return tmp_path


def day(root, name, state=STATE, inputs=INPUTS):
    write(root, f"data/daily_research/{name}/status.json", state)
    write(root, f"data/daily_research/{name}/daily-inputs.json", inputs)


def test_collection_shows_what_arrived_in_taiwan_time(root):
    text = ops.collection(root, NOW)
    assert text.startswith(f"**資料抓取｜{DAY}**（最後更新 18:53）") and "資料收集：完成" in text
    for part in ("351／353 檔已更新到 12-24（2 檔已下市）", "資料庫 451 檔中 451 檔與交易所全市場日報一致，價格不符 0 檔",
                 "今天 321 則，最新一則 18:40", "88／89 個來源正常，今天 2,345 則", "集保股權 12-18", "politico_eu（12-23 起）"):
        assert part in text
    assert len(text) <= ops.MAX_TEXT


def test_an_older_day_is_labelled_and_no_record_is_said_plainly(tmp_path):
    for view in (ops.collection, ops.sources):
        assert "都沒有資料抓取的紀錄" in view(tmp_path, NOW)
    assert "都沒有紀錄" in ops.pipeline(tmp_path, SETTINGS, NOW)
    day(tmp_path, "2026-12-23")
    write(tmp_path, f"data/daily_research/{DAY}/status.json", {"date": DAY})       # 今天剛建檔、還沒收集
    for view in (ops.collection, ops.sources):
        assert view(tmp_path, NOW).startswith("今天（12-24）還沒有抓取結果，以下是 12-23 的。")
    assert "今天還沒開始，這是 12-23 的" in ops.pipeline(tmp_path, SETTINGS, NOW)


def test_sources_separates_failures_from_reminders(root):
    text = ops.sources(root, NOW)
    assert "目前 1 項抓不到" in text and "要留意：\n・chips: 2 檔沒有資料" in text and "提醒（不是抓錯，資料可用）：\n・提醒甲" in text
    assert text.count("提醒甲") == 1
    day(root, DAY, {**STATE, "collection_errors": [f"來源{i}" + "長" * 200 for i in range(40)]}, {**INPUTS, "rss": {}})
    text = ops.sources(root, NOW)
    assert "目前 40 項" in text and len(text) <= ops.MAX_TEXT


def test_pipeline_covers_every_stage_and_current_trouble(root):
    text = ops.pipeline(root, SETTINGS, NOW, asked=3)
    lines = text.splitlines()
    assert [line[0] for line in lines[1:6]] == list("①②③④⑤") and "抓不到 1 項" in lines[1]
    assert "部分完成，完成 440／451 檔，待完成 2 檔；當天模型呼叫 12 次，估計約 US$1.50" in lines[3]
    assert "AI 提問 3 次" in lines[5] and lines[-1].startswith("系統異常：沒有")
    write(root, "data/research_paused.json", {"reason": "省費用"})
    write(root, "data/health_notify/state.json", {"checked_at": NOW.isoformat(), "problems": {
        "a": {"text": "日 K 落後", "notified_at": NOW.isoformat()}, "b": {"text": "剛看到，還沒發", "notified_at": ""}}})
    write(root, "data/scheduler_status.json", {"heartbeat_at": "2026-12-24T18:00:00+08:00"})
    text = ops.pipeline(root, SETTINGS, NOW)
    assert "暫停中（省費用），不呼叫模型；暫停前完成 440／451 檔" in text and "排程器可能停了（最後心跳 18:00）" in text
    assert "系統異常 1 項（19:00 檢查）：\n・日 K 落後" in text and "剛看到" not in text


@pytest.mark.parametrize("check, expected", [
    ({"date": DAY, "status": "pending", "error": "交易所還沒公布"}, "還沒完成：交易所還沒公布"),
    ({"date": DAY, "db_rows": 10, "matched": 8, "price_mismatch_count": 2, "missing_in_db_count": 1},
     "**價格不符 2 檔**，名單內還沒入庫 1 檔"), ({}, "資料抓取")])
def test_price_check_states(root, check, expected):
    day(root, DAY, inputs={**INPUTS, "crosscheck": check})
    assert expected in ops.collection(root, NOW)


def test_pipeline_says_when_the_market_is_closed(root):
    write(root, "config/market_holidays.json", {"closed": [DAY]})
    write(root, f"data/daily_research/{DAY}/status.json", {**STATE, "completed": 0})
    write(root, "data/research_paused.json", {"reason": "省費用"})
    text = ops.pipeline(root, SETTINGS, NOW)
    assert "今天休市" in text.splitlines()[0] and "暫停前完成" not in text


def test_sent_log_lists_titles_misses_and_what_is_waiting(root):
    assert "今天還沒有送出任何通知" in ops.sent_log(root, NOW)
    rows = [{"at": f"{DAY}T{h:02d}:00:00+08:00", "missed": [], "text": f"通知{h}\n內文"} for h in range(17)]
    rows.append({"at": f"{DAY}T18:00:00+08:00", "missed": [["channel", "5"]], "text": "（補送，原訂 08:00）\n美股隔夜重點｜x"})
    path = root / notify_outbox.SENT_REL / f"{DAY}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("壞掉的行\n" + "\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    notify_outbox.put(root, [("channel", "5")], "系統異常｜x\n內文", NOW)
    text = ops.sent_log(root, NOW)
    assert "今天送出 18 則，其中 1 則有目的地沒送到。最近 15 則" in text and "通知2" not in text.split("最近 15 則")[1]
    assert "・18:00 美股隔夜重點｜x（補送）（1 個目的地沒送到）" in text and "・等待補送：系統異常｜x" in text
    assert "內文" not in text


def test_report_is_computed_now_and_views_never_touch_the_database(root, monkeypatch):
    import sqlite3

    def refuse(*_, **__):
        raise AssertionError("不該開資料庫")
    monkeypatch.setattr(sqlite3, "connect", refuse)
    from bot.config import Settings
    settings = Settings(_env_file=None, notify_daily_report_time="21:30")
    text = ops.report(root, settings, NOW)
    assert text.startswith("這是現在（19:00）算出來的；每晚 21:30 會自動送一次。\n每日工作總表｜2026-12-24") and len(text) <= 1900
    ops.collection(root, NOW), ops.sources(root, NOW), ops.pipeline(root, settings, NOW), ops.sent_log(root, NOW)


def test_broken_state_files_still_give_an_answer(root):
    for rel in (f"data/daily_research/{DAY}/daily-inputs.json", "data/health_notify/state.json", "data/scheduler_status.json"):
        write(root, rel, [1])
    assert "①" in ops.pipeline(root, SETTINGS, NOW) and "資料抓取" in ops.collection(root, NOW)
