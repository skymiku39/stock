import datetime as dt
import json

from bot import discord_problems as dp
from bot.stock_db import StockDB
from bot.utils import TW_TZ

NOW = dt.datetime(2026, 12, 25, 21, 50, tzinfo=TW_TZ)


def test_collects_every_kind_of_failure_and_skips_all_clear_lines(tmp_path):
    (tmp_path / "log").mkdir()
    (tmp_path / "log" / "discord_chat_2026-12-24.log").write_text(
        "[2026-12-24 12:00:00 WARNING] discord_chat: 太舊\n"
        "[2026-12-25 08:00:00 INFO] discord_chat: Discord 已續傳\n"
        "[2026-12-25 09:00:00 INFO] discord_chat: 查詢沒有結果（個股）：找不到「台機電」，請改用股票代號。\n"
        "[2026-12-25 10:00:00 WARNING] discord_chat: Discord 回應 HTTP 403（代碼 50013）\nTraceback\n", encoding="utf-8")
    sent = tmp_path / "data" / "notify_sent"
    sent.mkdir(parents=True)
    rows = [{"at": "2026-12-25T01:50:24+08:00", "missed": [], "text": "資料抓取\n沒有抓取失敗的來源。\n提醒（不是抓錯，資料可用）：\n原因：使用者 2026-12-24 要求先停每日研究，修正資料錯誤"},
            {"at": "2026-12-25T08:01:24+08:00", "missed": [], "text": "美股隔夜重點\n• 台指期夜盤取不到：HTTPError"},
            {"at": "2026-12-25T08:30:24+08:00", "missed": [], "text": "系統異常｜08:30\n新異常：\n- 串流行情：沒有在跑\n　↳ 原因：甲。處理：乙。\n已恢復：\n- 工作 甲：失敗"},
            {"at": "2026-12-25T08:40:24+08:00", "missed": [], "text": "每日工作總表｜全部正常\n最近處理好的錯誤：\n- 問甲會說找不到\n　↳ 原因：甲。修正：乙。"},
            {"at": "2026-12-25T09:01:24+08:00", "missed": ["discord"], "text": "盤中"}]
    (sent / "2026-12-25.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n壞掉",
                                          encoding="utf-8")
    db = StockDB.open(root=tmp_path)
    db.upsert_ask_run("t1", query="0050 最新收盤價", pending_resources='["ticker_snapshot"]', status="partial", plan_json="{}", evidence_json="{}")
    db.upsert_ask_run("t2", query="好的", status="answered", plan_json="{}", evidence_json="{}")
    db.conn.execute("UPDATE ask_runs SET created_at = '2026-12-25T07:00:00+08:00'")
    db.conn.commit()
    db.close()

    found = dp.collect(tmp_path, now=NOW)
    assert [row["at"][11:16] for row in found["chat"]] == ["09:00", "10:00"]
    assert [(r["question"], r["missing"]) for r in found["unanswered"]] == [("0050 最新收盤價", ["ticker_snapshot"])]
    assert [(r["title"], len(r["lines"]), r["missed"]) for r in found["notices"]] == [
        ("美股隔夜重點", 1, []), ("系統異常｜08:30", 2, []), ("盤中", 0, ["discord"])]


def test_nothing_recorded_yet(tmp_path):
    assert dp.collect(tmp_path, now=NOW)["chat"] == []
