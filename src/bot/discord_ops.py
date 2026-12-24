"""Discord 上看「流程」的幾個查詢：今天抓取結果、抓不到的來源、今天工作總表、今日流程、通知紀錄。

對應 蒐集 → 檢核 → AI 分析 → Discord 通知 這條線：每一段現在做到哪裡、卡在哪裡。
只讀本機的狀態檔（排程器狀態、每日研究的 status.json 與 daily-inputs.json、通知紀錄、待補送匣），
不開資料庫、不連網、不呼叫模型：每日研究在跑的時候點，也不會去搶資料庫鎖。

每個函式回傳要貼到 Discord 的文字，不拋「沒有資料」這類例外：沒有就直接說沒有、說是哪一天的。
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any, List, Optional, Tuple

from bot.runtime_state import read_json

LOOKBACK_DAYS = 7      # 今天還沒有抓取結果時，最多往回找幾天
MAX_TEXT = 1900        # Discord 單則 2000 字
HEARTBEAT_SECONDS = 600
SENT_SHOWN = 15        # 通知紀錄一次列幾則
RESEARCH_WORDS = {"blocked": "模型無法使用，還沒有研究產出", "partial": "部分完成", "complete": "全部完成"}


def _fit(text: str) -> str:
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT - 1] + "…"


def _at(value: Any, now: dt.datetime) -> str:
    """ISO 時間 → 台灣時間；今天的只寫時分，其他天帶日期。讀不出來回空字串。"""
    try:
        at = dt.datetime.fromisoformat(str(value))
    except ValueError:
        return ""
    at = at.astimezone(now.tzinfo) if at.tzinfo else at.replace(tzinfo=now.tzinfo)
    return f"{at:%H:%M}" if at.date() == now.date() else f"{at:%m-%d %H:%M}"


def _size(value: Any) -> int:
    return len(value) if isinstance(value, (dict, list)) else 0


def _part(source: dict, key: str) -> dict:
    value = source.get(key)
    return value if isinstance(value, dict) else {}


def _day(root: Path, now: dt.datetime) -> Tuple[Optional[dt.date], dict, dict]:
    """最近一天有抓取結果的 (日期, status.json, daily-inputs.json)；都沒有回 (None, {}, {})。"""
    base = Path(root) / "data/daily_research"
    for back in range(LOOKBACK_DAYS + 1):
        day = now.date() - dt.timedelta(days=back)
        state = read_json(base / day.isoformat() / "status.json", {})
        if isinstance(state, dict) and "collection_complete" in state:   # 沒有這一欄＝這一天還沒收集過
            inputs = read_json(base / day.isoformat() / "daily-inputs.json", {})
            return day, state, inputs if isinstance(inputs, dict) else {}
    return None, {}, {}


def _updated(state: dict, inputs: dict, now: dt.datetime) -> str:
    stamps = [str(v) for v in (inputs.get("finished_at"), state.get("attempted_at")) if v]
    return _at(max(stamps), now) if stamps else ""


def _head(title: str, day: dt.date, now: dt.datetime, updated: str) -> str:
    stale = "" if day == now.date() else f"今天（{now:%m-%d}）還沒有抓取結果，以下是 {day:%m-%d} 的。\n"
    return f"{stale}**{title}｜{day.isoformat()}**" + (f"（最後更新 {updated}）" if updated else "")


def _check_line(inputs: dict) -> str:
    """股價核對那一句；還沒做回空字串。"""
    check = _part(inputs, "crosscheck")
    if not check.get("date"):
        return ""
    when = str(check["date"])[5:]
    if "matched" not in check:
        return f"股價核對（{when}）還沒完成：{str(check.get('error') or check.get('status') or '原因不明')[:80]}"
    wrong, missing = int(check.get("price_mismatch_count") or 0), int(check.get("missing_in_db_count") or 0)
    return (f"股價核對（{when}）：資料庫 {int(check.get('db_rows') or 0)} 檔中 {int(check.get('matched') or 0)} 檔"
            f"與交易所全市場日報一致，" + (f"**價格不符 {wrong} 檔**" if wrong else "價格不符 0 檔")
            + (f"，名單內還沒入庫 {missing} 檔" if missing else ""))


def _price_line(inputs: dict) -> str:
    """回測名單日 K 更新到哪裡；沒有回空字串。"""
    extended = _part(inputs, "extended")
    if not extended.get("requested"):
        return ""
    notes = [f"{count} 檔{word}" for word, count in (("已下市", _size(extended.get("retired"))),
                                                   ("落後", _size(extended.get("behind"))),
                                                   ("抓不到", _size(extended.get("failed")))) if count]
    return (f"股價（回測名單）：{int(extended.get('current') or 0)}／{int(extended['requested'])} 檔已更新到 "
            f"{str(extended.get('target_date') or '')[5:] or '日期不明'}" + (f"（{'、'.join(notes)}）" if notes else ""))


def _details(inputs: dict, now: dt.datetime) -> List[str]:
    """各來源抓到多少；只列有紀錄的。"""
    out = [line for line in (_price_line(inputs), _check_line(inputs)) if line]
    news, rss = _part(inputs, "news"), _part(inputs, "rss")
    if news.get("status"):
        latest = _at(news.get("latest_published_at"), now)
        out.append(f"新聞：今天 {int(news.get('today_count') or 0)} 則" + (f"，最新一則 {latest}" if latest else ""))
    if rss.get("feeds_total"):
        out.append(f"RSS：{int(rss.get('feeds_ok') or 0)}／{int(rss['feeds_total'])} 個來源正常，"
                   f"今天 {int(rss.get('today_items') or 0):,} 則")
    others = []
    for key, name, field in (("ex_rights", "除權息", "latest_ex_date"), ("shareholding", "集保股權", "data_date"),
                             ("trading_alerts", "注意與處置股", "end"), ("balance_sheet", "資產負債表", "period")):
        part = _part(inputs, key)
        if part.get("status") == "ok" and part.get(field):
            value = str(part[field])
            others.append(f"{name} {value[5:] if value[:2] == '20' and len(value) == 10 else value}")
    if others:
        out.append("其他到：" + "、".join(others))
    return [f"・{line}" for line in out]


def collection(root: Path, now: dt.datetime) -> str:
    """今天抓取結果：有沒有完成、各來源抓到多少、哪些抓不到、哪些只是提醒。"""
    from bot import research_notify
    day, state, inputs = _day(root, now)
    if day is None:
        return f"最近 {LOOKBACK_DAYS} 天都沒有資料抓取的紀錄。"
    body = research_notify.collection_text(state, inputs).split("\n")[1:]   # 第一行是通知用的標題
    lines = [_head("資料抓取", day, now, _updated(state, inputs, now)), *body[:1], *_details(inputs, now), *body[1:]]
    return _fit("\n".join(lines))


def sources(root: Path, now: dt.datetime) -> str:
    """抓不到的來源：一項一行，另外列要留意的與只是提醒的。"""
    from bot import research_notify
    day, state, inputs = _day(root, now)
    if day is None:
        return f"最近 {LOOKBACK_DAYS} 天都沒有資料抓取的紀錄。"
    problems = research_notify.source_problems(state, inputs)
    advisory = set(state.get("collection_advisory_warnings") or [])
    warnings = [str(w) for w in (state.get("collection_warnings") or []) if w not in advisory]
    reminders = research_notify.reminder_text(state.get("collection_advisory_warnings") or [])
    lines = [_head("抓不到的來源", day, now, _updated(state, inputs, now))]
    if problems:
        lines.append(f"目前 {len(problems)} 項抓不到，排程會自己再試：")
        lines += [f"・{p}" for p in problems[:15]]
        if len(problems) > 15:
            lines.append(f"・另有 {len(problems) - 15} 項")
    else:
        lines.append("沒有抓不到的來源。")
    if warnings:
        lines += ["要留意："] + [f"・{w[:150]}" for w in warnings[:8]]
        if len(warnings) > 8:
            lines.append(f"・另有 {len(warnings) - 8} 項")
    if reminders:
        lines += ["提醒（不是抓錯，資料可用）："] + [f"・{r}" for r in reminders[:5]]
    return _fit("\n".join(lines))


def report(root: Path, settings: Any, now: dt.datetime) -> str:
    """今天工作總表：和每晚自動送的那一則同一份內容，只是現在就算。"""
    from bot import notify_audit
    due = getattr(settings, "notify_daily_report_time", None)
    note = f"這是現在（{now:%H:%M}）算出來的" + (f"；每晚 {due:%H:%M} 會自動送一次。" if due else "。")
    return _fit(f"{note}\n{notify_audit.report_text(root, settings, notify_audit.audit_day(now), now)}")


def _title(text: str) -> str:
    """通知的標題；補送的標出來。"""
    from bot import notify_outbox
    title = (notify_outbox.body_lines(text) or [""])[0][:60]
    return f"{title}（補送）" if str(text).lstrip().startswith("（補送") else title


def sent_log(root: Path, now: dt.datetime) -> str:
    """通知紀錄：今天送出了哪些通知、哪些有目的地沒送到、還有幾則在等補送。"""
    from bot import notify_outbox
    day = now.date()
    rows = notify_outbox.sent(root, day)
    lines = [f"**通知紀錄｜{day.isoformat()}**"]
    if rows:
        missed = sum(1 for row in rows if row.get("missed"))
        lines.append(f"今天送出 {len(rows)} 則" + (f"，其中 {missed} 則有目的地沒送到" if missed else "，全部送達")
                     + (f"。最近 {SENT_SHOWN} 則：" if len(rows) > SENT_SHOWN else "："))
        for row in rows[-SENT_SHOWN:]:
            lost = _size(row.get("missed"))
            lines.append(f"・{_at(row.get('at'), now) or '時間不明'} {_title(row['text'])}"
                         + (f"（{lost} 個目的地沒送到）" if lost else ""))
    else:
        lines.append("今天還沒有送出任何通知。")
    pending, dropped = notify_outbox.pending(root), notify_outbox.given_up(root, day)
    if pending or dropped:
        lines.append(f"等待補送 {len(pending)} 則（每 15 分鐘補一次）、已放棄 {len(dropped)} 則")
        lines += [f"・等待補送：{_title(item['text'])}" for item in pending[:5]]
        lines += [f"・已放棄：{_title(item['text'])}" for item in dropped[:5]]
    else:
        lines.append("沒有等待補送的通知。")
    lines.append(f"全文在 data/notify_sent/{day.isoformat()}.jsonl")
    return _fit("\n".join(lines))


def _research_line(root: Path, state: dict, now: dt.datetime) -> str:
    from bot import research_notify
    from bot.daily_research import research_pause
    done, asked = int(state.get("completed") or 0), int(state.get("requested") or 0)
    waiting = _size(state.get("pending"))
    paused = research_pause(root, now)
    if paused:
        text = f"暫停中（{' '.join(paused.split())[:60]}），不呼叫模型" + (
            f"；暫停前完成 {done}／{asked} 檔" if done else "")
    elif not asked:
        text = "還沒有研究紀錄"
    else:
        text = f"{RESEARCH_WORDS[research_notify.kind_of(state)]}，完成 {done}／{asked} 檔" + (
            f"，待完成 {waiting} 檔" if waiting else "")
    usage = _part(state, "llm_usage")
    if usage.get("calls"):
        text += f"；當天模型呼叫 {int(usage['calls'])} 次"
        if usage.get("estimated_cost_usd") is not None:
            from bot.llm_log import format_cost
            cost = format_cost(usage["estimated_cost_usd"])
            text += f"，{cost}" if cost else ""
    return text


def _notice_line(root: Path, settings: Any, now: dt.datetime) -> str:
    from bot import notify_audit, notify_outbox
    day = notify_audit.audit_day(now)
    parts = []
    for notice in notify_audit.notices(root, settings, day):
        due = dt.datetime.combine(day, notice["due"], now.tzinfo)
        parts.append(f"{notice['name']} {notice['sent'] or (f'還沒送（{due:%H:%M} 前）' if now < due else '**沒有送達**')}")
    sent = len(notify_outbox.sent(root, now.date()))
    pending = len(notify_outbox.pending(root))
    return ("、".join(parts) or "今天沒有固定要送的通知") + f"；今天共送出 {sent} 則，等待補送 {pending} 則"


def _trouble_lines(root: Path, now: dt.datetime) -> List[str]:
    """排程器與系統異常；沒事時一行。"""
    out = []
    status = read_json(Path(root) / "data/scheduler_status.json", {})
    beat = status.get("heartbeat_at") if isinstance(status, dict) else None
    try:
        age = (now - dt.datetime.fromisoformat(str(beat))).total_seconds()
    except (TypeError, ValueError):
        age = float("inf")
    if age > HEARTBEAT_SECONDS:
        out.append(f"⚠️ 排程器可能停了（最後心跳 {_at(beat, now) or '沒有紀錄'}），上面的狀態不會再更新。")
    health = read_json(Path(root) / "data/health_notify/state.json", {})
    problems = health.get("problems") if isinstance(health, dict) else None
    known = [str(item.get("text") or key) for key, item in (problems if isinstance(problems, dict) else {}).items()
             if isinstance(item, dict) and item.get("notified_at")]
    checked = _at(health.get("checked_at"), now) if isinstance(health, dict) else ""
    if known:
        out.append(f"系統異常 {len(known)} 項" + (f"（{checked} 檢查）" if checked else "") + "：")
        out += [f"・{' '.join(text.split())[:110]}" for text in known[:5]]
        if len(known) > 5:
            out.append(f"・另有 {len(known) - 5} 項")
    else:
        out.append("系統異常：沒有" + (f"（{checked} 檢查）" if checked else ""))
    return out


def pipeline(root: Path, settings: Any, now: dt.datetime, *, asked: int = 0) -> str:
    """今日流程：蒐集、檢核、AI 分析、通知四段各自的狀況，加上目前的系統異常。asked 是今天的 AI 提問次數。"""
    from bot import research_notify
    from bot.trading_calendar import is_market_closed
    day, state, inputs = _day(root, now)
    lines = [f"**今日流程｜{now:%Y-%m-%d}**（{now:%H:%M} 的狀況{'，今天休市' if is_market_closed(root, now.date()) else ''}）"]
    if day is None:
        lines += [f"① 蒐集：最近 {LOOKBACK_DAYS} 天都沒有紀錄", "② 檢核：沒有可以核對的資料", "③ AI 分析：沒有紀錄"]
    else:
        tag = "" if day == now.date() else f"（今天還沒開始，這是 {day:%m-%d} 的）"
        problems = research_notify.source_problems(state, inputs)
        complete = bool(state.get("collection_complete") and state.get("official_complete") and inputs.get("complete"))
        updated = _updated(state, inputs, now)
        lines.append(f"① 蒐集{tag}：{'完成' if complete else '還沒完成'}" + (f"，最後更新 {updated}" if updated else "")
                     + (f"；**抓不到 {len(problems)} 項**" if problems else "；沒有抓不到的來源"))
        checks = [line for line in (_check_line(inputs), _price_line(inputs)) if line]
        lines.append("② 檢核：" + ("；".join(checks) if checks else "還沒有核對紀錄"))
        lines.append(f"③ AI 分析{tag}：{_research_line(root, state, now)}")
    lines.append(f"④ Discord 通知：{_notice_line(root, settings, now)}")
    lines.append(f"⑤ 聊天室：今天 AI 提問 {asked} 次")
    lines += _trouble_lines(root, now)
    return _fit("\n".join(lines))
