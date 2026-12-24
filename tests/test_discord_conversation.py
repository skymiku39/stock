"""AI 問答的對話紀錄與接續提問的改寫（不連網、不呼叫模型）。"""
import datetime as dt
import json
import os

import pytest

from bot import discord_conversation as conv
from bot.prompt_registry import PromptRegistry

NOW = dt.datetime(2026, 12, 24, 20, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))


@pytest.mark.parametrize("question, expected", [
    ("那聯電呢", True), ("它的本益比是多少倍，和同業相比算高嗎", True), ("為什麼毛利率會在第三季突然下降這麼多", True),
    ("本益比多少", True), ("台積電最近月營收成長多少", False), ("聯電第三季毛利率和去年同期相比如何變化", False)])
def test_only_questions_that_lean_on_earlier_ones_need_context(question, expected):
    assert conv.needs_context(question) is expected


def test_the_rewrite_is_used_only_when_it_is_trustworthy():
    history = ["台積電最近月營收成長多少"]

    def ask(raw, question="那聯電呢", past=history):
        return conv.standalone(past, question, lambda h, q: raw)
    good = '{"question": "聯電最近月營收成長多少", "changed": true}'
    assert ask(good) == ask(f"```json\n{good}\n```") == "聯電最近月營收成長多少"
    assert ask(good, past=[]) == "那聯電呢"                                       # 沒有前文就不問模型
    assert ask(good, "台積電最近月營收成長多少倍呀") == "台積電最近月營收成長多少倍呀"
    assert ask('{"question": "聯電 23 倍", "changed": true}', past=["2330 的本益比"]) == "那聯電呢"   # 23 不算出現過
    for bad in ("", None, "不是 JSON", "{壞", "[1]", '{"question": "", "changed": true}',
                '{"question": "聯電 2303 月營收", "changed": true}', '{"question": "別的", "changed": false}',
                json.dumps({"question": "長" * 301, "changed": True})):
        assert ask(bad) == "那聯電呢"


def test_each_conversation_is_separate_and_stores_questions_only(tmp_path):
    clock = [NOW]
    talks = conv.Conversations(tmp_path, lambda: clock[0])
    dm, chan, thread = conv.dm_key("1"), conv.channel_key("c", "1"), conv.thread_key("9")
    talks.open_thread("9", "1", "c")
    for i in range(12):
        talks.add(thread, f"原句{i}", f"完整{i}", "answered")
    talks.add(dm, "a", "a")
    talks.add("", "x", "x")
    assert talks.history(thread) == ["完整9", "完整10", "完整11"] and talks.history(dm) == ["a"]
    assert talks.history(chan) == talks.history("") == []
    saved = json.loads((tmp_path / conv.FOLDER_REL / "thread_9.json").read_text(encoding="utf-8"))
    assert len(saved["turns"]) == conv.KEEP_TURNS and set(saved["turns"][0]) == {"at", "asked", "question", "status"}
    clock[0] = NOW + dt.timedelta(minutes=61)
    assert talks.history(dm) == [] and len(talks.history(thread)) == 3
    assert talks.reset(thread) and not talks.reset(thread) and talks.history(thread) == []
    assert conv.Conversations(tmp_path).is_thread("9") and not talks.is_thread("c")


def test_old_conversations_are_removed_and_odd_files_do_not_break_anything(tmp_path):
    talks = conv.Conversations(tmp_path, lambda: NOW)
    talks.open_thread("9", "1", "c")
    talks.add(conv.dm_key("1"), "a", "a")
    old = tmp_path / conv.FOLDER_REL / "thread_9.json"
    for path, days in ((old, 31), (tmp_path / conv.FOLDER_REL / "dm_1.json", 1)):
        stamp = NOW.timestamp() - days * 86400
        os.utime(path, (stamp, stamp))
    assert talks.prune() == 1 and not old.exists() and not talks.is_thread("9") and talks.history("dm:1") == ["a"]
    (tmp_path / conv.FOLDER_REL / "dm_1.json").write_text("{壞", encoding="utf-8")
    assert talks.history("dm:1") == []


def test_the_prompt_renders_with_what_the_code_passes():
    prompt = PromptRegistry().get(conv.PROMPT_ID)
    text = prompt.render(history="1. 台積電最近月營收成長多少", question="那聯電呢")
    assert "那聯電呢" in text and '"changed"' in text and "{history}" not in text
