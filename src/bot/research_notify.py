"""每日研究跑完後，送一則精簡摘要到 Telegram 與 Discord（#83）。

只報進度與缺口，不含買賣建議。同一天的通知分三級：模型被擋（完全沒有新產出）、部分完成、全部完成；
只在比上一則「更好」時才送：升級一定送；同一級只有完成檔數比上一則多出名單的 10% 以上才補送一則進度。
一天最多 MAX_PER_DAY 則，最後一則保留給升級，所以重跑不會洗版。
「不研究」的標的（沒有財報來源、同公司重複代號）不算待完成；今天抓不到資料的排除會重試，仍算待完成。
各頻道的結果寫在 data/daily_research/<日期>/notify.json；兩個頻道都沒送出時不記錄，下次再試。
只有一個頻道失敗時，之後同一級的執行只對失敗的那個頻道補送，最多 MAX_RETRIES 次。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from bot.runtime_state import read_json
from bot.verified_research_batch import write_json
from bot.utils import get_logger, now_tw

RANK = {"blocked": 0, "partial": 1, "complete": 2}
CHANNELS = ("telegram", "discord")
MAX_PER_DAY = 3   # 一天最多幾則（不含對失敗頻道的補送）
PROGRESS_SHARE = 0.10  # 同一級要多完成名單的幾成才補送進度
COLLECTION_FILE = "collection_notify.json"  # 資料抓取頻道今天送過哪幾種狀態
PAUSED_FILE = "paused_notify.json"          # 資料分析頻道今天有沒有說過暫停
MAX_RETRIES = 3  # 單一頻道失敗後最多補送幾次（每日研究一天會跑很多輪）
_LABEL = {"blocked": "模型無法使用，今天還沒有研究產出", "partial": "部分完成", "complete": "全部完成"}


def kind_of(state: dict) -> str:
    if state.get("complete"):
        return "complete"
    if state.get("model_blocked") and not state.get("completed"):
        return "blocked"
    return "partial"


def summary_text(state: dict) -> str:
    kind = kind_of(state)
    requested = int(state.get("requested") or 0)
    pending = state.get("pending") or []
    skipped = state.get("excluded_permanent")
    skipped = skipped if isinstance(skipped, list) else (state.get("excluded") or [])
    lines = [f"每日研究｜{state.get('date', '')}｜{_LABEL[kind]}",
             f"完成 {int(state.get('completed') or 0)} / {requested} 檔；"
             f"研究條件齊備 {int(state.get('research_completed') or 0)} 檔；"
             f"不研究 {len(skipped)} 檔；待完成 {len(pending)} 檔。"]
    breakdown = state.get("excluded_breakdown") or {}
    if breakdown:
        lines.append("不研究（重跑也不會變）：" + "、".join(f"{label} {count}" for label, count in breakdown.items()))
    if pending and kind != "blocked":
        lines.append("待完成（會再重試）：" + "、".join(str(t) for t in pending[:8]) + ("…" if len(pending) > 8 else ""))
    capped = state.get("rejected_capped") or []
    if capped:
        lines.append(f"其中 {len(capped)} 檔當天拒收已達上限，停到隔天：" + "、".join(str(t) for t in capped[:8])
                     + ("…" if len(capped) > 8 else ""))
    failed_capped = state.get("failed_capped") or []
    if failed_capped:
        lines.append(f"其中 {len(failed_capped)} 檔當天失敗（拒答、截斷或執行例外）已達上限，停到隔天："
                     + "、".join(str(t) for t in failed_capped[:8]) + ("…" if len(failed_capped) > 8 else ""))
    if state.get("error"):
        lines.append("原因：" + str(state["error"])[:200])
    gaps = [name for name, ok in (("資料收集", state.get("collection_complete")),
                                  ("官方財務", state.get("official_complete")),
                                  ("當日輸入", (state.get("daily_inputs") or {}).get("complete")))
            if ok is False]
    if gaps:
        lines.append("資料缺口：" + "、".join(gaps))
    usage = state.get("llm_usage") if isinstance(state.get("llm_usage"), dict) else {}
    if usage.get("estimated_cost_usd") is not None:
        # 只有設定了價格才有這個欄位；沒設定時通知不提用量。
        from bot.llm_log import format_cost
        cost = format_cost(usage["estimated_cost_usd"])
        if cost:
            lines.append(f"模型用量：當天 {int(usage.get('calls') or 0)} 次呼叫，{cost}（實際帳單以供應商為準）。")
    lines.append("明細在儀表板與 data/daily_research/" + str(state.get("date", "")) + "/summary.txt。這是進度通知，不是買賣建議。")
    return "\n".join(lines)


def collection_text(state: dict) -> str:
    """資料抓取頻道用的一則：當天資料收集與官方財務有沒有完成、錯誤與警告各幾則。"""
    def mark(value):
        return "完成" if value else ("未完成" if value is False else "尚未執行")
    errors = [str(e) for e in (state.get("collection_errors") or [])]
    warnings = [str(w) for w in (state.get("collection_warnings") or [])]
    lines = [f"資料抓取｜{state.get('date', '')}",
             f"資料收集：{mark(state.get('collection_complete'))}；官方財務：{mark(state.get('official_complete'))}；"
             f"當日輸入：{mark((state.get('daily_inputs') or {}).get('complete'))}。",
             f"錯誤 {len(errors)} 則、警告 {len(warnings)} 則。"]
    lines += ["錯誤：" + e[:150] for e in errors[:5]]
    lines += ["警告：" + w[:150] for w in warnings[:5]]
    return "\n".join(lines)


def _send_once(root: Path, date: str, filename: str, status: str, channel: Any, text: str) -> bool:
    """同一天同一種狀態只送一次；送出成功才記錄，失敗時下一輪再試。"""
    path = Path(root) / "data/daily_research" / date / filename
    sent = read_json(path, {})
    sent = sent if isinstance(sent, dict) else {}
    if status in sent or not channel.enabled:
        return False
    if not channel.send_plain(text):
        get_logger("research_notify", log_dir=Path(root) / "log").warning("%s 沒送出，下一輪再試", filename)
        return False
    write_json(path, {**sent, status: now_tw().isoformat()})
    return True


def notify_collection(root: Path, state: dict, settings: Any) -> bool:
    """資料收集結果送到資料抓取頻道（只送頻道；沒設定就不送）。不拋例外。

    和研究摘要分開：研究暫停、模型被擋或整天沒有研究產出時，資料收集的結果一樣要看得到。
    一天最多兩則：第一次沒收完整時一則、收完整時一則；收完整之後不再送「未完成」。
    """
    try:
        if not state.get("date") or "collection_complete" not in state:  # 這一天還沒收集過
            return False
        from bot.discord_notify import category_notifier
        done = bool(state.get("collection_complete") and state.get("official_complete"))
        path = Path(root) / "data/daily_research" / str(state["date"]) / COLLECTION_FILE
        if not done and "complete" in (read_json(path, {}) or {}):
            return False
        return _send_once(root, str(state["date"]), COLLECTION_FILE, "complete" if done else "incomplete",
                          category_notifier(settings, "collection", owner=False), collection_text(state))
    except Exception:  # noqa: BLE001 - 通知失敗不能讓收集工作失敗
        get_logger("research_notify", log_dir=Path(root) / "log").exception("資料抓取頻道通知失敗")
        return False


def paused_text(state: dict, reason: str) -> str:
    lines = [f"每日研究｜{state.get('date', '')}｜暫停中", f"原因：{reason[:200]}"]
    completed = int(state.get("completed") or 0)
    if completed:
        lines.append(f"暫停前今天已完成 {completed} / {int(state.get('requested') or 0)} 檔。")
    lines.append("暫停期間不呼叫模型、沒有新的分析；資料收集照常進行，結果在資料抓取頻道。")
    return "\n".join(lines)


def notify_paused(root: Path, state: dict, reason: str, settings: Any) -> bool:
    """研究暫停時，每天在資料分析頻道說明一次（只送頻道），才分得出是暫停還是壞掉。不拋例外。"""
    try:
        if not state.get("date"):
            return False
        from bot.discord_notify import category_notifier
        return _send_once(root, str(state["date"]), PAUSED_FILE, "paused",
                          category_notifier(settings, "analysis", owner=False), paused_text(state, reason))
    except Exception:  # noqa: BLE001
        get_logger("research_notify", log_dir=Path(root) / "log").exception("研究暫停通知失敗")
        return False


def should_send(previous: dict, state: dict) -> bool:
    if previous.get("date") != state.get("date") or previous.get("kind") not in RANK:
        return True
    kind = kind_of(state)
    if RANK[kind] != RANK[previous["kind"]]:
        return RANK[kind] > RANK[previous["kind"]]
    # 同一級：完成檔數明顯增加才補送一則，並留最後一則給升級（例如 12-12 的 296 → 427）。
    if kind == "blocked" or int(previous.get("sent") or 1) >= MAX_PER_DAY - 1:
        return False
    gain = int(state.get("completed") or 0) - int(previous.get("completed") or 0)
    return gain >= max(1, PROGRESS_SHARE * int(state.get("requested") or 0))


def notify(root: Path, state: dict, *, telegram: Any = None, discord: Any = None,
           settings: Any = None) -> Optional[dict]:
    """回傳這次的通知紀錄；不需要送時回 None。不拋例外。"""
    try:
        if not state.get("date"):
            return None
        path = Path(root) / "data/daily_research" / str(state["date"]) / "notify.json"
        previous = read_json(path, {})
        previous = previous if isinstance(previous, dict) else {}
        earlier = previous.get("results") if isinstance(previous.get("results"), dict) else {}
        retry: list = []
        if not should_send(previous, state):
            # 同一級已送過，但當時有頻道失敗：只對那些頻道補送
            if previous.get("kind") == kind_of(state) and int(previous.get("retries") or 0) < MAX_RETRIES:
                retry = [n for n in CHANNELS if earlier.get(n) == "failed"]
            if not retry:
                return None
        if telegram is None or discord is None:
            if settings is None:
                from bot.config import Settings
                settings = Settings()
            if telegram is None:
                from bot.notifier import TelegramNotifier
                telegram = TelegramNotifier(settings.telegram_bot_token, settings.telegram_chat_id)
            if discord is None:
                from bot.discord_notify import category_notifier
                discord = category_notifier(settings, "analysis")
        text = summary_text(state)
        results = {}
        for name, channel in zip(CHANNELS, (telegram, discord)):
            if retry and name not in retry:
                results[name] = earlier.get(name, "skipped")
                continue
            try:
                if not getattr(channel, "enabled", False):
                    results[name] = "skipped"
                else:
                    results[name] = "ok" if channel.send_plain(text) else "failed"
            except Exception:  # noqa: BLE001 - 一個頻道失敗不影響另一個
                results[name] = "failed"
        record = {"date": state["date"], "kind": kind_of(state), "completed": int(state.get("completed") or 0),
                  "results": results, "sent_at": now_tw().isoformat()}
        record["sent"] = int(previous.get("sent") or 1) if previous.get("date") == state["date"] and previous.get("kind") in RANK else 0
        if retry:
            record.update(completed=int(previous.get("completed") or 0), sent_at=previous.get("sent_at", record["sent_at"]),
                          retries=int(previous.get("retries") or 0) + 1, retried_at=now_tw().isoformat())
        else:
            record["sent"] += 1
        failed = [n for n in CHANNELS if results[n] == "failed"]
        if failed:
            get_logger("research_notify", log_dir=Path(root) / "log").warning(
                "每日研究摘要沒送出的頻道：%s", "、".join(failed))
        if "ok" in results.values():
            write_json(path, record)
        return record
    except Exception:  # noqa: BLE001 - 通知失敗不能讓研究工作失敗
        get_logger("research_notify", log_dir=Path(root) / "log").exception("每日研究摘要通知失敗")
        return None
