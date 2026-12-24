"""當沖模擬盤的執行：重播（讀已存的 tick 檔）、即時（追著當天的 tick 存檔）、收盤結算與每日對帳。

純內部記帳：這裡不登入券商、不訂閱行情、不送任何委託；行情只來自 #103 串流行程寫的 tick 存檔。
"""
from __future__ import annotations

import datetime as dt
import os
import queue
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from bot.daytrade_paper import context as context_module
from bot.daytrade_paper import feed, quality, report, rules
from bot.daytrade_paper.engine import Engine
from bot.daytrade_paper.reasons import LocalNews, ReasonSummarizer, material_news_lookup
from bot.daytrade_paper.store import BASE_REL, DayStore
from bot.runtime_state import atomic_json, read_json

CONFIG_REL = "config/daytrade_paper.json"
LOCK_REL = BASE_REL + "/live.lock"
STATUS_REL = BASE_REL + "/status.json"
DEFAULTS = {"model_summary": False, "poll_seconds": 1.0, "lag_seconds": 3.0, "until": "13:40"}


def load_config(root: Path) -> dict:
    config = read_json(Path(root) / CONFIG_REL, {})
    return {**DEFAULTS, **(config if isinstance(config, dict) else {})}


def model_client(root: Path) -> Any:
    """模型摘要用的 Claude 用戶端（沿用專案既有的 ``bot.claude_client``）。只在設定打開時才建立。"""
    from bot.claude_client import ClaudeClient
    from bot.config import Settings
    settings = Settings(_env_file=str(Path(root) / ".env"), simulation=True, run_mode="watch")
    return ClaudeClient(api_key=settings.anthropic_api_key, model=settings.claude_api_model, effort="low",
                        max_tokens=4000, timeout=120, fallbacks=settings.claude_api_refusal_fallback)


class Session:
    """一天的引擎、事件檔與模型摘要。重播與即時共用。"""

    def __init__(self, root: Path, date: str, base: Path, *, tick_symbols: Optional[Sequence[str]] = None,
                 context: Optional[dict] = None, client: Any = None, model_summary: bool = False,
                 news: Optional[Callable] = None, stamp: Callable[[], str] = lambda: ""):
        self.root, self.date = Path(root), date
        self.store = DayStore(base, date)
        self.context = self.store.context(
            (lambda: context) if context is not None else
            (lambda: context_module.build(self.root, date, tick_symbols=tick_symbols)))
        self.carry = self.store.carry_in()
        self.news = news if news is not None else LocalNews(
            self.root, self.context["market"]["prev_session"],
            material=material_news_lookup(self.root, self.context["market"]["prev_session"]))
        self.engine = Engine(self.context, carry_in=self.carry["carries"],
                             book_realized=self.carry["book_realized"], news_lookup=self.news)
        self.log = self.store.events()
        self.summarizer = ReasonSummarizer(self.store.summaries_path, date, client=client, enabled=model_summary,
                                           news=self.news if isinstance(self.news, LocalNews) else None)
        self.stamp = stamp
        self.events: List[dict] = []
        self.ticks = 0
        self.on_trigger: Callable[[dict], None] = lambda trigger: self.summarizer.summarize(trigger)

    def _take(self, events: List[dict]) -> List[dict]:
        self.events.extend(events)
        fresh = self.log.write(events, self.stamp())
        for event in events:
            if event["kind"] == "trigger":
                record = self.engine.symbols[event["symbol"]].trigger_record
                if record is not None:
                    self.on_trigger(dict(record))
        return fresh

    def feed(self, tick: feed.Tick) -> List[dict]:
        self.ticks += 1
        return self._take(self.engine.on_tick(tick.symbol, tick.at, tick.price, tick.volume, tick.reference))

    def finalize(self, *, check: Optional[dict] = None) -> dict:
        self._take(self.engine.finish())
        records = self.engine.records()
        for trigger in records["triggers"]:
            trigger["reason"]["model"] = self.summarizer.get(trigger) or (
                {"status": "disabled"} if not self.summarizer.enabled else {"status": "not_queried"})
        quality.mark(self.root, self.date, records["triggers"])
        records["model_calls"] = self.summarizer.calls
        records["smile_exits"] = [e for e in self.events if e["kind"] == "smile_exit"]
        records["ticks"] = self.ticks
        records["event_counts"] = _count(self.events)
        records["discrepancies"] = self.log.conflicts
        records["universe"] = {"size": self.context.get("universe_size"),
                               "tick_covered": self.context.get("universe_covered"),
                               "with_ticks": records["tradable_with_ticks"]}
        state = self.store.save_final(records, self.engine.carry_out(), self.engine.book_realized_out())
        if check is not None:
            atomic_json(self.store.check_path, check)
        self.store.report_path.write_text(
            report.render(records, state, self.store.base, check=check), encoding="utf-8")
        return records


def _count(events: Sequence[dict]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for event in events:
        out[event["kind"]] = out.get(event["kind"], 0) + 1
    return out


def _projection(records: dict) -> dict:
    """對帳比的內容：觸發、每一筆交易的進出、各帳本的當日結果。"""
    out: Dict[str, Any] = {}
    for trigger in records["triggers"]:
        out[trigger["id"]] = [trigger["triggered_at"], trigger["reason"]["category"]]
        for name, track in trigger["stability"].items():
            for trade in track["trades"]:
                out[trade["id"]] = [trade["entry_at"], trade["entry_price"], trade["shares"], trade["stop_price"],
                                    trade["status"], trade["exit_reason"], trade["exit_at"], trade["exit_price"],
                                    trade["net"], sorted(trade["books"])]
            for n, row in enumerate(track["cancelled"]):
                out[f"{trigger['id']}|{name}|cancel{n}"] = [row["signal_at"], row["reason"]]
    for key, book in records["books"].items():
        out["book|" + key] = [book["accepted"], book["closed"], book["realized"], book["smile_realized"],
                              book["halted_at"]]
    for row in records.get("smile_exits") or []:
        out[row["id"]] = [row["at"], row["price"], row["net"]]
    return out


def replay_check(session: Session, records: dict) -> dict:
    """每日對帳：用同一份起點與背景，把整天的 tick 存檔照時間排序重算一次，和當天記的比。

    即時模式是邊收邊算，跨檔的先後可能和「整天排好序」差一點（只影響部位上限與廣度）；有差異就列出來，
    當天記的帳不改。
    """
    engine = Engine(session.context, carry_in=session.carry["carries"],
                    book_realized=session.carry["book_realized"], news_lookup=session.news)
    ticks = feed.read_day(session.root, session.date)
    for tick in ticks:
        engine.on_tick(tick.symbol, tick.at, tick.price, tick.volume, tick.reference)
    engine.finish()
    again = engine.records()
    again["smile_exits"] = []
    live, redo = _projection(dict(records, smile_exits=[])), _projection(again)
    differences = [{"id": key, "recorded": live.get(key), "replayed": redo.get(key)}
                   for key in sorted(set(live) | set(redo)) if live.get(key) != redo.get(key)]
    return {"date": session.date, "ticks_replayed": len(ticks), "ticks_live": session.ticks,
            "compared": len(set(live) | set(redo)), "match": not differences, "differences": differences[:200],
            "difference_count": len(differences)}


def run_replay(root: Path, date: str, base: Path, *, symbols: Optional[Sequence[str]] = None,
               context: Optional[dict] = None, client: Any = None, model_summary: bool = False,
               news: Optional[Callable] = None) -> dict:
    """重播一天。base 是輸出資料夾（預設不是正式的前瞻紀錄）。"""
    root = Path(root)
    covered = list(symbols) if symbols is not None else feed.day_symbols(root, date)
    session = Session(root, date, Path(base), tick_symbols=covered, context=context, client=client,
                      model_summary=model_summary, news=news)
    ticks = feed.read_day(root, date, covered)
    if not ticks:
        return {"date": date, "skipped": "這一天沒有 tick 存檔，沒有結算", "orders_sent": 0}
    for tick in ticks:
        session.feed(tick)
    records = session.finalize()
    return summary(records, session)


def summary(records: dict, session: Session) -> dict:
    per = {s: {"established": 0, "trades": 0, "closed": 0, "carried": 0, "cancelled": 0, "net": 0.0}
           for s in rules.STABILITY}
    for trigger in records["triggers"]:
        for name, track in trigger["stability"].items():
            row = per[name]
            row["established"] += 1 if track["established_at"] else 0
            row["trades"] += len(track["trades"])
            row["cancelled"] += len(track["cancelled"])
            for trade in track["trades"]:
                row["closed"] += trade["status"] == "closed"
                row["carried"] += trade["status"] == "carried"
                row["net"] = round(row["net"] + (trade["net"] or 0.0), 2)
    return {"date": records["date"], "ticks": records["ticks"], "symbols_with_ticks": records["symbols_with_ticks"],
            "universe": records["universe"], "triggers": len(records["triggers"]), "stability": per,
            "books": {k: {"accepted": b["accepted"], "closed": b["closed"], "realized": b["realized"],
                          "halted_at": b["halted_at"]} for k, b in records["books"].items()},
            "carries": len(records["carries"]), "events": records["event_counts"],
            "discrepancies": records["discrepancies"], "model_calls": records["model_calls"],
            "ignored": records["ignored"], "report": str(session.store.report_path), "orders_sent": 0}


def run_live(root: Path, *, until: Optional[dt.datetime] = None, now: Callable[[], dt.datetime],
             sleep: Callable[[float], None] = time.sleep, poll_seconds: float = 1.0, lag_seconds: float = 3.0,
             client: Any = None, model_summary: bool = False, base: Optional[Path] = None,
             context: Optional[dict] = None, news: Optional[Callable] = None, logger: Any = None) -> dict:
    """即時模式：追著今天的 tick 存檔，跑到 until（預設 13:40）後結算與對帳。

    中途重啟：從今天的存檔開頭重讀、重建狀態；已經記過的事件（同一個 id）不會再寫一次。
    """
    from bot.process_lock import ProcessLock, busy_message
    root = Path(root)
    base = Path(base) if base is not None else root / BASE_REL
    started = now()
    date = started.date().isoformat()
    until = until or dt.datetime.combine(started.date(), dt.time(13, 40), tzinfo=started.tzinfo)
    lock = ProcessLock(base / "live.lock")
    if not lock.acquire():
        return {"skipped": busy_message("當沖模擬盤", lock)}
    try:
        done = DayStore(base, date)
        if now() >= until and done.state().get("last_finished") == date and done.records_path.exists():
            # 排程器在視窗內每分鐘重派：今天已經結算過就不必整天重算一次
            return {"skipped": "今天已經結算過", "date": date, "report": str(done.report_path), "orders_sent": 0}
        settled = []
        for missed in done.unsettled():
            # 之前某天記到一半就死掉：先用那天的 tick 存檔補結算，損益與留倉才接得上。補不起來時下面會停在 carry_in
            if logger is not None:
                logger.warning("%s 沒有結算，先用 tick 存檔補算", missed)
            if "skipped" not in run_replay(root, missed, base, news=news):
                settled.append(missed)
        try:
            from bot.quote_stream import load_symbols
            subscribed = load_symbols(root, today=started.date())[0]
        except Exception:  # noqa: BLE001 - 名單讀不到只影響「覆蓋幾檔」這個標示
            subscribed = None
        session = Session(root, date, base, tick_symbols=subscribed, context=context, client=client,
                          model_summary=model_summary, news=news,
                          stamp=lambda: now().isoformat(timespec="seconds"))
        work: "queue.Queue[Optional[dict]]" = queue.Queue()

        def worker() -> None:
            while True:
                trigger = work.get()
                if trigger is None:
                    return
                try:
                    session.summarizer.summarize(trigger)
                except Exception as exc:  # noqa: BLE001 - 摘要失敗不影響記帳
                    if logger is not None:
                        logger.warning("下跌原因摘要失敗：%s", type(exc).__name__)

        thread = threading.Thread(target=worker, name="daytrade-reason", daemon=True)
        thread.start()
        session.on_trigger = work.put                    # 模型要幾十秒，不能擋住記帳
        tailer = feed.Tailer(root, date)
        pending: List[feed.Tick] = []
        late = 0
        last_at: Optional[dt.datetime] = None

        def drain(cutoff: Optional[dt.datetime]) -> None:
            nonlocal pending, late, last_at
            pending.extend(tailer.poll())
            if cutoff is None:
                ready, pending = sorted(pending), []
            else:
                ready = sorted(t for t in pending if t.at <= cutoff)
                pending = [t for t in pending if t.at > cutoff]
            for tick in ready:
                if last_at is not None and tick.at < last_at:
                    late += 1                            # 比已經處理過的還早：存檔寫得慢，跨檔順序會和重播不同
                last_at = tick.at if last_at is None else max(last_at, tick.at)
                session.feed(tick)

        def publish(note: str = "") -> None:
            clock = session.engine.clock
            atomic_json(base / "status.json", {
                "heartbeat": now().isoformat(timespec="seconds"), "pid": os.getpid(), "date": date,
                "until": until.isoformat(timespec="seconds"), "note": note, "ticks": session.ticks,
                "events": session.log.added, "pending": len(pending), "late_ticks": late,
                "clock": clock.isoformat() if clock else None, "discrepancies": session.log.conflicts,
                "model_calls": session.summarizer.calls, "orders_sent": 0})

        try:
            while now() < until:
                drain(now().replace(tzinfo=None) - dt.timedelta(seconds=lag_seconds))
                publish()
                sleep(poll_seconds)
        except KeyboardInterrupt:
            publish("中斷：沒有結算，下次啟動會從今天的存檔重建")
            return {"interrupted": True, "date": date, "ticks": session.ticks, "orders_sent": 0}
        drain(None)
        work.put(None)
        thread.join(180)
        if session.ticks == 0:
            # 休市日或串流沒有存檔：不結算，跨日狀態（留倉天數、最後結算日）維持原樣
            publish("今天沒有任何 tick 存檔，沒有結算")
            return {"skipped": "今天沒有任何 tick 存檔（休市或串流沒有在跑），沒有結算", "date": date,
                    "orders_sent": 0}
        records = session.finalize()
        check = replay_check(session, records)
        check["late_ticks"] = late
        atomic_json(session.store.check_path, check)
        state = session.store.state()
        session.store.report_path.write_text(report.render(records, state, base, check=check), encoding="utf-8")
        publish("已結算")
        return dict(summary(records, session), settled_late=settled, replay_check={k: check[k] for k in (
            "match", "difference_count", "ticks_replayed", "ticks_live", "late_ticks")})
    finally:
        lock.release()
