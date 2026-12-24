"""Discord 上 AI 問答的對話：哪些提問算同一段對話，以及怎麼把「那聯電呢」補成一句完整的問題。

一段對話＝一個討論串、一個私訊，或某人在某個頻道裡連續的提問；不同的討論串與頻道互不相干。
接續提問時，只把「前幾題的問題」交給模型改寫成一句不看上文也讀得懂的問題，再照平常的流程重新查資料回答。
上一題的回答、價格與數字都不會帶到下一題：有時效性的內容每次重查，也不會每問一次就把整串對話再送一遍。

紀錄在 `data/discord_chat/conversations/<對話>.json`，只存問題與時間，不存回答；超過 KEEP_DAYS 天沒動的會清掉。
"""
from __future__ import annotations

import datetime as dt
import json
import re
import threading
from pathlib import Path
from typing import Any, Callable, List, Optional, Sequence

from bot.runtime_state import atomic_json, read_json
from bot.utils import get_logger, now_tw

FOLDER_REL = "data/discord_chat/conversations"
MAX_TURNS = 3          # 接續時最多帶前幾題的問題
KEEP_TURNS = 10        # 一段對話最多留幾題
IDLE_MINUTES = 60      # 私訊與頻道裡，隔這麼久沒問就當成新話題；討論串本身就是一段對話，不看時間
KEEP_DAYS = 30
MAX_QUESTION = 300
PROMPT_ID = "chat_followup"

# 這些開頭或字眼代表「這一句要看上文才懂」。寧可多判（多一次便宜的改寫），不要漏判（答非所問）。
_FOLLOW_START = ("那", "這", "它", "他", "她", "其", "該", "同", "再", "還", "另", "也", "又", "而", "然後", "所以",
                 "為什麼", "為何", "怎麼", "繼續", "承上", "上面", "剛才", "剛剛", "前面", "一樣", "換", "改")
_FOLLOW_ANY = ("它", "這檔", "這家", "這間", "那檔", "那家", "那間", "該公司", "該股", "上面", "剛才", "剛剛", "前面",
               "上一題", "同樣", "一樣", "呢")
SHORT = 10             # 這麼短的一句多半省略了主詞或要問的項目


def dm_key(user: str) -> str:
    return f"dm:{user}"


def thread_key(thread: str) -> str:
    return f"thread:{thread}"


def channel_key(channel: str, user: str) -> str:
    return f"chan:{channel}:{user}"


def needs_context(question: str) -> bool:
    """這一句是不是要看前面的問題才懂。只是粗略判斷，用來省掉明顯不必要的改寫。"""
    text = "".join(str(question).split())
    return len(text) <= SHORT or text.startswith(_FOLLOW_START) or any(word in text for word in _FOLLOW_ANY)


def _json(raw: Any) -> dict:
    """模型輸出裡的那一個 JSON 物件；找不到回空字典。"""
    text = str(raw or "")
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        value = json.loads(text[start:end + 1])
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def standalone(history: Sequence[str], question: str, call: Callable[[str, str], Any]) -> str:
    """把接續提問補成完整的問題。不需要補、補不出來或模型的輸出不可信時，原樣回傳。

    call(前幾題的問題, 這一句) 回傳模型的原始輸出（`prompts/chat_followup.yaml`）。
    """
    if not history or not needs_context(question):
        return question
    try:
        payload = _json(call("\n".join(f"{i}. {q}" for i, q in enumerate(history, 1)), question))
    except Exception:  # noqa: BLE001 - 改寫只是輔助，失敗就照原句問
        return question
    text = " ".join(str(payload.get("question") or "").split())
    if not payload.get("changed") or not text or text == " ".join(question.split()) or len(text) > MAX_QUESTION:
        return question
    known = set(re.findall(r"\d+", " ".join([*history, question])))   # 整個數字比對：「23」不算出現在「2330」裡
    if any(number not in known for number in re.findall(r"\d+", text)):
        return question   # 多了對話裡沒有的數字（代號、日期、金額）：不採用，以免問成別的事
    return text


class Conversations:
    """各段對話問過的問題。key 用 dm_key／thread_key／channel_key 產生。"""

    def __init__(self, root: Path, now: Callable[[], dt.datetime] = now_tw):
        self.folder, self.now = Path(root) / FOLDER_REL, now
        self._lock = threading.Lock()
        self._threads: Optional[set] = None   # 機器人開過的討論串 ID；第一次用到才掃資料夾

    def _path(self, key: str) -> Path:
        return self.folder / (re.sub(r"[^0-9A-Za-z_-]", "_", key) + ".json")

    def _load(self, key: str) -> dict:
        record = read_json(self._path(key), {})
        record = record if isinstance(record, dict) else {}
        record["turns"] = [t for t in record.get("turns") or [] if isinstance(t, dict) and t.get("question")]
        return record

    def history(self, key: str) -> List[str]:
        """這段對話前幾題的問題（已補成完整的），由舊到新。"""
        if not key:
            return []
        turns = self._load(key)["turns"]
        if not key.startswith("thread:"):
            limit = self.now() - dt.timedelta(minutes=IDLE_MINUTES)
            turns = [t for t in turns if _after(t.get("at"), limit)]
        return [str(t["question"]) for t in turns[-MAX_TURNS:]]

    def add(self, key: str, asked: str, question: str, status: str = "") -> None:
        """記下一題。asked 是使用者原本打的，question 是補完整之後實際拿去查的。"""
        if not key:
            return
        with self._lock:
            record = self._load(key)
            record["turns"] = [*record["turns"], {"at": self.now().isoformat(timespec="seconds"), "asked": asked,
                                                  "question": question, "status": status}][-KEEP_TURNS:]
            self._save(key, record)

    def reset(self, key: str) -> bool:
        """忘掉這段對話問過的問題；原本就沒有回 False。"""
        with self._lock:
            record = self._load(key) if key else {"turns": []}
            if not record["turns"]:
                return False
            self._save(key, {**record, "turns": []})
            return True

    def open_thread(self, thread: str, user: str, parent: str) -> None:
        """記下機器人開的討論串，之後在裡面的提問都算同一段對話。"""
        with self._lock:
            self._save(thread_key(thread), {
                "thread": {"user": user, "parent": parent, "opened_at": self.now().isoformat(timespec="seconds")},
                "turns": []})
            self._known().add(str(thread))

    def _save(self, key: str, record: dict) -> None:
        """寫不進去（磁碟滿、檔案被占用）只記日誌：最多是下一題接不上，不能讓已經付費的回答送不出去。"""
        try:
            atomic_json(self._path(key), record)
        except OSError:
            get_logger("discord_chat").warning("對話紀錄寫不進去", exc_info=True)

    def _known(self) -> set:
        if self._threads is None:
            self._threads = {path.stem[len("thread_"):] for path in self.folder.glob("thread_*.json")}
        return self._threads

    def is_thread(self, channel: str) -> bool:
        """這個頻道 ID 是不是機器人開的 AI 討論串。"""
        return str(channel) in self._known()

    def prune(self) -> int:
        """清掉太久沒動的對話紀錄，回傳清掉幾個。"""
        limit, removed = self.now().timestamp() - KEEP_DAYS * 86400, 0
        with self._lock:
            for path in self.folder.glob("*.json"):
                try:
                    if path.stat().st_mtime < limit:
                        path.unlink()
                        removed += 1
                except OSError:
                    continue
            self._threads = None
        return removed


def _after(value: Any, limit: dt.datetime) -> bool:
    try:
        at = dt.datetime.fromisoformat(str(value))
    except ValueError:
        return False
    return (at if at.tzinfo else at.replace(tzinfo=limit.tzinfo)) >= limit
