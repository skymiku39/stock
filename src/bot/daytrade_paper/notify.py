"""當沖模擬盤每日結果通知（Discord「盤中提醒」頻道＋私訊擁有者）。

結算後送一則：觸發、成交、主帳損益、留倉、行情品質、對帳、評估進度。只讀已經寫好的
records.json／replay_check.json，不影響記帳；同一天只送一次，沒送出時下一次啟動再試。
送過的時間記在 data/daytrade_paper/<日期>/notify.json。
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any, Optional

from bot.daytrade_paper import rules
from bot.daytrade_paper.report import CANCEL, _money
from bot.daytrade_paper.store import BASE_REL, DayStore, current_rows, ledger_rows
from bot.runtime_state import atomic_json, read_json
from bot.utils import get_logger, now_tw

NOTIFY_FILE = "notify.json"
MAX_CHARS = 1900                                 # Discord 單則上限 2000


def _per_stability(records: dict) -> dict:
    out = {s: {"signals": 0, "trades": 0, "cancelled": Counter(), "gap": 0, "late": 0} for s in rules.STABILITY}
    for trigger in records.get("triggers") or []:
        for name, track in (trigger.get("stability") or {}).items():
            row = out.get(name)
            if row is None:
                continue
            trades, cancelled = track.get("trades") or [], track.get("cancelled") or []
            row["signals"] += len(trades) + len(cancelled)
            row["trades"] += len(trades)
            row["cancelled"].update(c.get("reason") for c in cancelled)
            row["gap"] += sum(1 for t in trades if t.get("data_gap"))
            row["late"] += sum(1 for t in trades if t.get("data_late"))
    return out


def _book_lines(books: dict) -> list:
    """每個止穩定義一行；三本帳（R1～R3）數字相同時只寫一次。"""
    lines = []
    for s in rules.STABILITY:
        mine = {k: b for k, b in books.items() if k.startswith(s)}
        if not mine:
            continue
        def cell(book):
            text = f"當沖 {_money(book.get('realized'))}"
            if book.get("smile_realized"):
                text += f"、留倉賣出 {_money(book.get('smile_realized'))}"
            if book.get("carried_slots"):
                text += f"、留倉未實現 {_money(book.get('carry_unrealized'))}"
            if book.get("halted_at"):
                text += f"（{str(book['halted_at'])[11:16]} 起停止新進場）"
            return text + f"，權益 {book.get('equity_marked', 0):,.0f}"
        cells = {k: cell(b) for k, b in mine.items()}
        if len(set(cells.values())) == 1:
            lines.append(f"- {s}（三本帳相同）：{next(iter(cells.values()))}")
        else:
            lines += [f"- {k}{'（主）' if mine[k].get('main') else ''}：{v}" for k, v in cells.items()]
    return lines


def result_text(records: dict, check: Optional[dict] = None, base: Optional[Path] = None) -> str:
    triggers = records.get("triggers") or []
    universe = records.get("universe") or {}
    lines = [f"當沖模擬盤｜{records.get('date')}（只在內部記帳，送出的委託 0 筆）"]
    if not triggers:
        lines.append(f"今天沒有股票跌到觸發價（前一日收盤 −7%），沒有交易。有即時成交的 {universe.get('with_ticks')} 檔。")
    else:
        per = _per_stability(records)
        lines.append(f"觸發 {len(triggers)} 檔（有即時成交的 {universe.get('with_ticks')} 檔中）。")
        for s, row in per.items():
            text = f"- {s}：止穩訊號 {row['signals']}，成交 {row['trades']} 筆"
            if row["cancelled"]:
                text += "，沒進場 " + "、".join(f"{CANCEL.get(k, k)} {v}" for k, v in row["cancelled"].most_common())
            flagged = [f"{n} 筆{label}" for n, label in ((row["gap"], "資料有缺漏"), (row["late"], "資料曾晚到")) if n]
            lines.append(text + ("；" + "、".join(flagged) if flagged else ""))
    lines.append("各帳本（期初 50 萬）：")
    lines += _book_lines(records.get("books") or {})
    carries = records.get("carries") or []
    lines.append(f"留倉部位 {len(carries)} 筆。" if carries else "沒有留倉部位。")
    if check is None:
        lines.append("對帳：今天沒有對帳結果。")
    elif check.get("match"):
        lines.append(f"對帳：即時與收盤後重算相同（{check.get('ticks_live', 0):,} 筆成交，比對 {check.get('compared')} 項）。")
    else:
        lines.append(f"對帳：**即時與重算有 {check.get('difference_count')} 項不同**，明細在 replay_check.json，要查。")
    if records.get("discrepancies"):
        lines.append(f"重啟重建時有 {records['discrepancies']} 筆事件與已記的不同（已記的不覆蓋）。")
    if base is not None:
        rows = current_rows(ledger_rows(base))
        closed = {s: sum(1 for r in rows if r.get("stability") == s and r.get("status") == "closed"
                         and rules.MAIN_RISK in (r.get("books") or [])) for s in rules.STABILITY}
        lines.append("主帳累計平倉：" + "、".join(f"{s} {n}" for s, n in closed.items())
                     + f" 筆（滿 {rules.EVALUATION_MIN_CLOSED} 筆且 {rules.EVALUATION_MIN_MONTHS} 個月才評估，之前不下結論）。")
    return "\n".join(lines)[:MAX_CHARS]


def notify_result(root: Path, date: str, settings: Any, *, channel: Any = None, base: Optional[Path] = None) -> bool:
    """把已結算那一天的結果送到 Discord；送出成功才記錄。不拋例外，回傳這次有沒有送出。"""
    root = Path(root)
    log = get_logger("daytrade_paper", log_dir=root / "log")
    try:
        store = DayStore(Path(base) if base is not None else root / BASE_REL, date)
        records = read_json(store.records_path, {})
        if not isinstance(records, dict) or records.get("date") != date:
            return False                             # 還沒結算
        path = store.folder / NOTIFY_FILE
        sent = read_json(path, {})
        sent = sent if isinstance(sent, dict) else {}
        if "result" in sent:
            return False
        if channel is None:
            from bot.discord_notify import category_notifier
            channel = category_notifier(settings, "intraday", root=root)
        if not channel.enabled:
            return False
        check = read_json(store.check_path, None)
        text = result_text(records, check if isinstance(check, dict) and "match" in check else None, store.base)
        if not channel.send_plain(text):
            log.warning("當沖模擬盤每日結果沒送出，下一次啟動再試")
            return False
        atomic_json(path, {**sent, "result": now_tw().isoformat(timespec="seconds")})
        return True
    except Exception:  # noqa: BLE001 - 通知失敗不能影響記帳
        log.exception("當沖模擬盤每日結果通知失敗")
        return False
