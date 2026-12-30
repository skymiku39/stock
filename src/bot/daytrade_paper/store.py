"""當沖模擬盤的存檔：每天一個資料夾，事件只增不改，重啟後不重複記帳。

    <base>/state.json                 跨日狀態：留倉部位、各帳本累計已實現損益、最後結算的日期
    <base>/ledger/trades.jsonl        每一筆當沖交易（平倉或留倉），跨日累計，評估時點用這個數
    <base>/ledger/smile.jsonl         留倉部位的賣出
    <base>/<日期>/context.json        當日背景（第一次算出來就存，重啟沿用同一份）
    <base>/<日期>/carry_in.json       當天開始時的留倉部位與帳本累計（重啟、重算同一天都從這裡出發）
    <base>/<日期>/events.jsonl        事件，一行一筆，id 不重複
    <base>/<日期>/discrepancies.jsonl 重啟重建時，同一個 id 算出來的內容和已記的不同（不覆蓋，另外記）
    <base>/<日期>/records.json        收盤後的完整紀錄（規則文件三的欄位）
    <base>/<日期>/replay_check.json   每日對帳：拿整天的 tick 存檔重算一次，和當天記的比
    <base>/<日期>/report.md           每日對帳報告

``base`` 正式是 ``data/daytrade_paper``；重播預設寫到別的資料夾，不混進前瞻紀錄。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

from bot.runtime_state import atomic_json, read_json

BASE_REL = "data/daytrade_paper"
REPLAY_REL = "work/daytrade-paper-replay"
_VOLATILE = ("recorded_at",)


def _canonical(event: dict) -> str:
    return json.dumps({k: v for k, v in event.items() if k not in _VOLATILE}, ensure_ascii=False, sort_keys=True)


class EventLog:
    """只增不改的 jsonl。同一個 id 寫第二次時不寫；內容不同就記到 discrepancies。"""

    def __init__(self, path: Path, discrepancies: Optional[Path] = None):
        self.path, self.discrepancies = Path(path), discrepancies
        self.known: Dict[str, str] = {}
        self.added = 0
        self.conflicts = 0
        self._conflicted: set = set()
        if self.path.exists():
            with self.path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue                         # 行程被強制結束時的最後半行
                    if isinstance(row, dict) and row.get("id"):
                        self.known[str(row["id"])] = _canonical(row)
        if discrepancies is not None and Path(discrepancies).exists():
            with Path(discrepancies).open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        self._conflicted.add(json.loads(line)["id"])
                    except (ValueError, KeyError, TypeError):
                        continue
            self.conflicts = len(self._conflicted)

    def write(self, events: Iterable[dict], recorded_at: str = "") -> List[dict]:
        """回傳這次真的新寫進去的事件。"""
        fresh, clashes = [], []
        for event in events:
            key, text = str(event["id"]), _canonical(event)
            old = self.known.get(key)
            if old is None:
                self.known[key] = text
                fresh.append(event)
            elif old != text and key not in self._conflicted:
                self._conflicted.add(key)
                clashes.append({"id": key, "recorded": json.loads(old), "recomputed": json.loads(text),
                                "found_at": recorded_at})
        if fresh:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                for event in fresh:
                    row = dict(event, recorded_at=recorded_at) if recorded_at else event
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            self.added += len(fresh)
        if clashes and self.discrepancies is not None:
            Path(self.discrepancies).parent.mkdir(parents=True, exist_ok=True)
            with Path(self.discrepancies).open("a", encoding="utf-8") as handle:
                for row in clashes:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            self.conflicts += len(clashes)
        return fresh


class DayStore:
    def __init__(self, base: Path, date: str):
        self.base, self.date = Path(base), date
        self.folder = self.base / date
        self.context_path = self.folder / "context.json"
        self.carry_path = self.folder / "carry_in.json"
        self.events_path = self.folder / "events.jsonl"
        self.discrepancies_path = self.folder / "discrepancies.jsonl"
        self.records_path = self.folder / "records.json"
        self.check_path = self.folder / "replay_check.json"
        self.report_path = self.folder / "report.md"
        self.summaries_path = self.folder / "reason_summaries.json"
        self.state_path = self.base / "state.json"

    def context(self, build: Callable[[], dict]) -> dict:
        saved = read_json(self.context_path, {})
        if isinstance(saved, dict) and saved.get("date") == self.date and saved.get("symbols"):
            return saved
        context = build()
        atomic_json(self.context_path, context)
        return context

    def state(self) -> dict:
        state = read_json(self.state_path, {})
        return state if isinstance(state, dict) else {}

    def carry_in(self) -> dict:
        """當天的起點。已經有就沿用（重啟、重算同一天）；沒有就從跨日狀態建立。"""
        saved = read_json(self.carry_path, {})
        state = self.state()
        last = state.get("last_finished")
        if isinstance(saved, dict) and saved.get("date") == self.date:
            if last and str(last) > self.date and self.date not in (state.get("days") or []):
                raise RuntimeError(f"{self.date} 當時沒有結算，但 {self.base} 已經結算到 {last}："
                                   "現在補算，損益與留倉也接不回跨日狀態。請用重播模式寫到別的資料夾（--out）。")
            return saved
        if last and str(last) >= self.date:
            raise RuntimeError(
                f"{self.base} 已經結算到 {last}，{self.date} 沒有起點檔（carry_in.json）。"
                "要重算過去的日子請用重播模式寫到別的資料夾（--out）。")
        pending = self.unsettled()
        if pending:
            raise RuntimeError(f"{'、'.join(pending)} 有事件但沒有結算，不能開始 {self.date}："
                               "那天的損益與留倉會漏掉。請先照日期順序重播補算（replay --date <日期>，正式紀錄加 --ledger）。")
        carry = {"date": self.date, "from": last, "carries": list(state.get("carries") or []),
                 "book_realized": dict(state.get("book_realized") or {})}
        atomic_json(self.carry_path, carry)
        return carry

    def unsettled(self) -> List[str]:
        """這一天之前，記過事件卻沒有結算的日子（行程中途死掉、當天沒有再被重派）。"""
        settled = set(self.state().get("days") or [])
        return sorted(p.parent.name for p in self.base.glob("????-??-??/events.jsonl")
                      if p.parent.name < self.date and p.parent.name not in settled)

    def events(self) -> EventLog:
        return EventLog(self.events_path, self.discrepancies_path)

    def save_final(self, records: dict, carries: List[dict], book_realized: Dict[str, float]) -> dict:
        """收盤結算：寫當天紀錄、累計帳、跨日狀態。重複呼叫結果相同。"""
        atomic_json(self.records_path, records)
        clashes = self.base / "ledger" / "discrepancies.jsonl"
        trades = EventLog(self.base / "ledger" / "trades.jsonl", clashes)
        smile_log = EventLog(self.base / "ledger" / "smile.jsonl", clashes)
        rows = []
        for trigger in records["triggers"]:
            for name, track in trigger["stability"].items():
                for trade in track["trades"]:
                    if trade["status"] in ("closed", "carried"):
                        rows.append(dict(trade, triggered_at=trigger["triggered_at"],
                                         conditions=trigger["conditions"],
                                         support_period=trigger["support_period"],
                                         support_within_20=trigger["support_within_20"],
                                         reason_category=trigger["reason"]["category"],
                                         rules_version=records.get("rules_version")))
        trades.write(rows)
        smile_log.write(records.get("smile_exits") or [])
        state = self.state()
        last = state.get("last_finished")
        if not last or str(last) <= self.date:
            days = [d for d in state.get("days") or [] if d != self.date] + [self.date]
            version, earlier = records.get("rules_version"), list(state.get("earlier_versions") or [])
            first = state.get("first_date") or self.date
            if state.get("rules_version") and state.get("rules_version") != version:
                # 規則改版：評估的起算日從這一天重新開始，舊版本的期間另外留著（規則文件：改動前後的紀錄分開）
                earlier.append({"rules_version": state.get("rules_version"), "first_date": state.get("first_date"),
                                "last_finished": last})
                first = self.date
            state = {"last_finished": self.date, "first_date": first,
                     "days": days, "carries": carries, "book_realized": book_realized,
                     "rules_version": version, "earlier_versions": earlier}
            atomic_json(self.state_path, state)
        return state


def current_rows(rows: List[dict]) -> List[dict]:
    """只留現行規則版本的帳列（沒有標版本的是改版前的舊帳）。"""
    from bot.daytrade_paper import rules
    return [r for r in rows if (r.get("rules_version") or rules.PREVIOUS_RULES_VERSION) == rules.RULES_VERSION]


def ledger_rows(base: Path, name: str = "trades") -> List[dict]:
    path = Path(base) / "ledger" / f"{name}.jsonl"
    rows = []
    if path.exists():
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    return rows
