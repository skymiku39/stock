"""把 Discord 上出現過的「找不到／查不到／出錯」整理成一份清單，給定期檢查用。

三個來源，都只讀、不連網、不呼叫模型：

- 聊天機器人的日誌：警告、錯誤，以及指令查不到東西時回給使用者的說明；
- `ask_runs`：AI 提問沒有給出答案的題目與缺少的資料；
- `data/notify_sent/`：已送出的通知裡提到失敗、取不到的那幾行，以及沒送到的目的地。

用法：python -m bot.discord_problems --root . [--hours 24]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Optional

from bot.discord_chat import NO_RESULT
from bot.problem_notes import FINE, MARK, TROUBLE, trouble_items
from bot.utils import configure_utf8_stdio, now_tw

_LOG_LINE = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (\w+)\] [^:]+: (.*)$")


def _days(since: dt.datetime, now: dt.datetime) -> List[str]:
    return [(since.date() + dt.timedelta(days=n)).isoformat() for n in range((now.date() - since.date()).days + 1)]


def chat_problems(root: Path, since: dt.datetime, now: dt.datetime) -> List[Dict[str, Any]]:
    out = []
    # 行程跨過午夜時會繼續寫啟動那天的檔，所以多看前一天的
    for day in _days(since - dt.timedelta(days=1), now):
        path = root / "log" / f"discord_chat_{day}.log"
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            found = _LOG_LINE.match(line)
            if not found:
                continue
            at, level, text = found.groups()
            when = dt.datetime.fromisoformat(at).replace(tzinfo=now.tzinfo)
            if since <= when <= now and (level in {"WARNING", "ERROR", "CRITICAL"} or NO_RESULT in text
                                         or "沒有答案" in text):
                out.append({"at": at, "level": level, "text": text[:400]})
    return sorted(out, key=lambda row: row["at"])


def unanswered(root: Path, since: dt.datetime, now: dt.datetime) -> List[Dict[str, Any]]:
    path = root / "data" / "stock.db"
    if not path.exists():
        return []
    with closing(sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=30)) as con:
        rows = con.execute("SELECT created_at, status, query, pending_resources FROM ask_runs "
                           "WHERE status != 'answered' AND created_at >= ? AND created_at <= ? ORDER BY created_at",
                           (since.isoformat(timespec="seconds"), now.isoformat(timespec="seconds"))).fetchall()
    return [{"at": at, "status": status, "question": query, "missing": json.loads(missing or "[]")}
            for at, status, query, missing in rows]


def notice_problems(root: Path, since: dt.datetime, now: dt.datetime) -> List[Dict[str, Any]]:
    out = []
    for day in _days(since, now):
        path = root / "data" / "notify_sent" / f"{day}.jsonl"
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(line)
                when = dt.datetime.fromisoformat(row["at"])
            except (ValueError, KeyError, TypeError):
                continue
            if not since <= when <= now:
                continue
            lines = str(row.get("text") or "").splitlines()
            fixed = {i - 1 for i, text in enumerate(lines) if text.startswith(MARK) and "。修正：" in text}
            items = set(trouble_items(lines))
            bad = [text.strip()[:300] for i, text in enumerate(lines) if i not in fixed and not text.startswith(MARK)
                   and (i in items or (TROUBLE.search(text) and not FINE.search(text)
                                       and not text.startswith("-") and not text.endswith("：")))]
            if bad or row.get("missed"):
                out.append({"at": row["at"], "title": lines[0][:80] if lines else "", "lines": bad,
                            "missed": row.get("missed") or []})
    return out


def collect(root: Path, *, hours: float = 24, now: Optional[dt.datetime] = None) -> Dict[str, Any]:
    now = now or now_tw()
    since = now - dt.timedelta(hours=hours)
    return {"since": since.isoformat(timespec="seconds"), "until": now.isoformat(timespec="seconds"),
            "chat": chat_problems(root, since, now), "unanswered": unanswered(root, since, now),
            "notices": notice_problems(root, since, now)}


def main(argv: Optional[List[str]] = None) -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="整理 Discord 上出現過的「找不到」與錯誤")
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--hours", type=float, default=24)
    args = parser.parse_args(argv)
    print(json.dumps(collect(args.root.resolve(), hours=args.hours), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
