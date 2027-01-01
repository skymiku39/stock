import datetime as dt
import json
from pathlib import Path

import pytest

from bot import discord_problems, problem_notes as pn

DAY = dt.date(2026, 12, 25)


@pytest.mark.parametrize("line, why", [
    ("台指期夜盤取不到：期交所網站要求人工驗證，擋下自動查詢", "人工驗證"),
    ("工作 每日研究：失敗（database is locked）", "正在寫資料庫"),
    ("Yahoo 抓不到：HTTP 429", "限制查詢次數"),
    ("行情抓不到：403 Client Error", "拒絕這次查詢"),
    ("行情抓不到：ReadTimeout", "連不上"),
    ("工作 當日輸入：失敗（exit_code=2：沒收完：0050: price fetch fell back to an older cached response）", "沒有抓到新的行情"),
    ("研究失敗 403 檔", "還沒查出來"),           # 數量不是 HTTP 代碼
    ("奇怪的失敗", "還沒查出來")])
def test_explain(line, why):
    assert why in pn.explain(line)[0]


def test_annotate_explains_errors_once_and_leaves_the_rest_alone():
    text = ("系統異常｜15:23\n新異常：\n- 甲（database is locked）\n- 乙（database is locked）\n- 日 K 落後\n"
            "已恢復：\n- 工作 總經資料：失敗\n一般說明：\n- 台積電漲 1%")
    out = pn.annotate(text)
    lines = out.split("\n")
    assert [x for x in lines if not x.startswith(pn.MARK)] == text.split("\n")
    assert [i for i, x in enumerate(lines) if x.startswith(pn.MARK)] == [3, 6]
    assert pn.annotate(out) == out
    assert pn.annotate("盤中\n- 台積電漲 1%") == "盤中\n- 台積電漲 1%" and pn.annotate("") == ""


def test_annotate_never_pushes_the_message_over_the_limit():
    text = "新異常：\n- 甲失敗\n" + "x" * 100
    assert pn.annotate(text, limit=len(text) + 5) == text


def test_the_reason_is_not_said_twice():
    out = pn.annotate("• 台指期夜盤取不到：期交所網站要求人工驗證，擋下自動查詢")
    assert out.count("人工驗證") == 1 and "處理：不會繞過驗證" in out


def test_fixes_are_told_once_in_the_nightly_report_and_are_not_new_problems(tmp_path):
    from types import SimpleNamespace

    from bot import notify_audit
    from bot.runtime_state import read_json
    from bot.utils import TW_TZ
    rows = [{"id": "a", "date": "2026-12-25", "problem": "問收盤價會說找不到", "why": "只認 24 小時內", "fix": "改用最近交易日"},
            {"id": "old", "date": "2026-12-01", "problem": "舊", "why": "舊", "fix": "舊"}]
    (tmp_path / "config").mkdir()
    (tmp_path / pn.FIXES_REL).write_text(json.dumps({"fixes": rows}), encoding="utf-8")
    assert [r["id"] for r in pn.new_fixes(tmp_path, DAY)] == ["a"]
    settings = SimpleNamespace(notify_daily_report_time=dt.time(21, 30))
    channel = SimpleNamespace(enabled=True, send_plain=lambda text: True)
    now = dt.datetime(2026, 12, 25, 21, 31, tzinfo=TW_TZ)
    text = notify_audit.send_daily_report(tmp_path, settings, now, channel)
    assert "最近處理好的錯誤：\n- 問收盤價會說找不到\n　↳ 原因：只認 24 小時內。修正：改用最近交易日。" in text
    assert read_json(tmp_path / notify_audit.STATE_REL, {})["fixes_told"] == ["a"]
    assert "問收盤價" not in notify_audit.send_daily_report(tmp_path, settings, now + dt.timedelta(days=1), channel)

    sent = tmp_path / "data" / "notify_sent"
    sent.mkdir(parents=True, exist_ok=True)
    row = {"at": now.isoformat(), "missed": [], "text": "總表\n" + "\n".join(pn.fix_lines(rows[:1]))}
    (sent / "2026-12-25.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    assert discord_problems.collect(tmp_path, now=now)["notices"] == []


def test_the_committed_fix_list_is_complete():
    data = json.loads((Path(__file__).parents[1] / pn.FIXES_REL).read_text(encoding="utf-8"))["fixes"]
    assert len({r["id"] for r in data}) == len(data)
    assert all(r[k] and not r[k].endswith("。") for r in data for k in ("id", "date", "problem", "why", "fix"))
