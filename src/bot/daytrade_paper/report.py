"""每日對帳報告（markdown）：進出、持倉、損益，各帳本分開；另列評估時點的進度。"""
from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import List, Optional

from bot.daytrade_paper import rules
from bot.daytrade_paper.store import current_rows, ledger_rows

CATEGORY = {"market": "全市場", "industry": "產業", "stock_news": "個股、有消息", "stock_unknown": "個股、查不到原因",
            "stock_news_unavailable": "個股（重大訊息資料不可用，分不出有沒有消息）"}
EXIT = {"stop": "停損", "time": "13:15 全出"}
CANCEL = {"limit_touch": "碰跌停不進場", "no_fill_before_entry_end": "12:30 前沒有成交可用",
          "cannot_afford_one_lot": "3 萬買不起一張", "no_later_tick": "之後沒有成交"}
REJECT = {"daily_loss_limit": "單日損失上限", "entries_per_symbol": "每檔進場次數", "max_positions": "同時持有上限",
          "carried_symbol": "這本帳還留著這一檔"}


def _clock(text: Optional[str]) -> str:
    return str(text)[11:19] if text else "—"


def _flag(value) -> str:
    return "不可用" if value is None else ("是" if value else "否")


def _money(value) -> str:
    return "—" if value is None else f"{value:+,.0f}"


def _pct(value) -> str:
    return "—" if value is None else f"{value * 100:.1f}%"


def _months_between(first: str, last: str) -> float:
    a, b = dt.date.fromisoformat(first), dt.date.fromisoformat(last)
    return (b.year - a.year) * 12 + (b.month - a.month) + (b.day - a.day) / 30.0


def _eligibility(info: Optional[dict]) -> str:
    if not info or not info.get("listed_on"):
        return "不可用（沒有篩掉不能當沖的股票）"
    unknown = f"；{info['unknown']} 檔查不到，照常保留" if info.get("unknown") else ""
    return f"用 {info['listed_on']} 的名單，排除 {info['excluded']} 檔{unknown}"


def _quality_lines(triggers: List[dict]) -> List[str]:
    rows = [(t["symbol"], t["data_quality"]) for t in triggers
            if (t.get("data_quality") or {}).get("gaps") or (t.get("data_quality") or {}).get("late_ticks")]
    if not triggers:
        return []
    if not rows:
        return ["", "觸發的股票今天沒有發現缺漏或晚到的成交。"]
    return ["", "**觸發的股票有缺漏或晚到的成交**（缺漏可能讓當日最低、止穩與停損算錯；整天的數字）：", ""] + [
        f"- {symbol}：漏 {q['lost_volume']:,.0f} 張（{len(q['gaps'])} 段），晚到 {q['late_ticks']} 筆、"
        f"最多晚 {q['max_delay_seconds']} 秒。" for symbol, q in rows]


def evaluation_progress(base: Path, state: dict) -> List[str]:
    """第一次評估：60 筆平倉且至少 3 個月，兩個都到才評估（規則文件一）。這裡只數進度，不算績效。"""
    rows = current_rows(ledger_rows(base))
    first, last = state.get("first_date"), state.get("last_finished")
    months = _months_between(first, last) if first and last else 0.0
    lines = ["| 帳本 | 平倉筆數 | 留倉筆數 | 60 筆 | 3 個月 |", "|---|---:|---:|---|---|"]
    for s in rules.STABILITY:
        mine = [r for r in rows if r.get("stability") == s and rules.MAIN_RISK in (r.get("books") or [])]
        closed = sum(1 for r in mine if r.get("status") == "closed")
        carried = sum(1 for r in mine if r.get("status") == "carried")
        lines.append(f"| {s}{rules.MAIN_RISK}（主帳） | {closed} | {carried} | "
                     f"{'到了' if closed >= rules.EVALUATION_MIN_CLOSED else '還沒'} | "
                     f"{'到了' if months >= rules.EVALUATION_MIN_MONTHS else '還沒'}（{months:.1f} 個月） |")
    since = [d for d in state.get("days") or [] if not first or d >= first]
    lines += ["", f"規則版本 `{rules.RULES_VERSION}` 的紀錄起始日 {first or '—'}，已結算 {len(since)} 個交易日。"
              "兩個條件都到之前不看績效、不下結論。"]
    for old in state.get("earlier_versions") or []:
        lines.append(f"改版前 `{old.get('rules_version')}`：{old.get('first_date')}～{old.get('last_finished')}，不計入上表。")
    lines += [
              "評估時，留倉那幾筆用 `trades.jsonl` 的 `mark_net` 計入期望值，回撤用 `records.json` 的 `equity_marked`。"]
    return lines


def render(records: dict, state: dict, base: Path, *, check: Optional[dict] = None) -> str:
    market, universe = records.get("market") or {}, records.get("universe") or {}
    breadth = records.get("open_breadth") or {}
    lines = [f"# 當沖模擬盤每日對帳 {records['date']}", "",
             f"規則版本 `{records.get('rules_version')}`（`docs/daytrade-rule-design.md`）。純內部記帳，送出的委託 0 筆。", "",
             "## 當日背景", "",
             f"- 名單 {universe.get('size')} 檔，其中有訂 tick 的 {universe.get('tick_covered')} 檔、"
             f"今天實際有成交的 {universe.get('with_ticks')} 檔。**止穩規則只在有 tick 的股票上檢驗，不代表整份名單。**",
             f"- 處理成交 {records.get('ticks'):,} 筆；略過：其他日期 {records['ignored']['other_date']}、"
             f"開盤前 {records['ignored']['before_open']}、沒有前一日收盤的代號 {records['ignored']['unknown_symbol']}。",
             f"- 開盤廣度（09:05 前開盤的 {breadth.get('symbols')} 檔中 {breadth.get('down')} 檔跌 3% 以上，"
             f"{_pct(breadth.get('share'))}）：{_flag(breadth.get('met'))}",
             f"- 前一日指數 {_pct(market.get('prev_index_ret'))}（{market.get('index_basis')}）：{_flag(market.get('prev_index_met'))}",
             f"- 國安基金進場期間：{_flag(market.get('support_period'))}；進場後 20 個交易日內：{_flag(market.get('support_within_20'))}",
             f"- W2（往前 20 個交易日內指數 3 日累計 ≤ −5%；最低 {_pct(market.get('cum3_min_20'))}）：{_flag(market.get('w2_met'))}",
             f"- 可現股當沖名單：{_eligibility(market.get('daytrade_list'))}",
             "", "## 觸發", ""]
    triggers = records["triggers"]
    if not triggers:
        lines.append("今天沒有股票跌到觸發價（前一日收盤 −7%）。")
    else:
        lines += ["| 代號 | 觸發時間 | 跳空 | 當日最低 | 碰跌停 | 個股前 5 日 ≤ −10% | 下跌原因 | 模型摘要 |",
                  "|---|---|---|---:|---|---|---|---|"]
        for t in triggers:
            model = t["reason"].get("model") or {}
            text = model.get("reason") if model.get("status") == "ok" else {
                "disabled": "未開啟", "not_queried": "未查", "no_material": "沒有素材", "error": "失敗",
                "pending": "未完成"}.get(model.get("status"), "—")
            lines.append(f"| {t['symbol']} | {_clock(t['triggered_at'])} | {'是' if t['gap'] else '否'} | {t['day_low']} | "
                         f"{_clock(t['touched_limit_at']) if t['touched_limit_at'] else '否'} | "
                         f"{_flag(t['conditions']['run5'])} | {CATEGORY.get(t['reason']['category'], t['reason']['category'])} | {text} |")
        lines += ["", "## 進出（每個止穩定義各自、不受部位上限限制）", "",
                  "| 代號 | 定義 | 次 | 止穩成立 | 進場時間 | 進場價 | 張 | 停損價 | 出場時間 | 出場原因 | 出場價 | 淨損益 | 收的帳 |",
                  "|---|---|---:|---|---|---:|---:|---:|---|---|---:|---:|---|"]
        any_row = False
        for t in triggers:
            for name in rules.STABILITY:
                track = t["stability"][name]
                for trade in track["trades"]:
                    any_row = True
                    reason = "賣不掉、留倉" if trade["status"] == "carried" else EXIT.get(trade["exit_reason"], "—")
                    if trade.get("data_gap"):
                        reason += "（資料有缺漏）"
                    if trade.get("data_late"):
                        reason += "（資料曾晚到）"
                    if trade["status"] == "closed" and trade["exit_basis"] == "last_price":
                        reason += "（以最後成交價）"
                    lines.append(
                        f"| {t['symbol']} | {name} | {trade['seq']} | {_clock(trade['signal_at'])} | {_clock(trade['entry_at'])} | "
                        f"{trade['entry_price']} | {trade['shares'] // rules.LOT} | {trade['stop_price']} | "
                        f"{_clock(trade['exit_at'])} | {reason} | {trade['exit_price'] if trade['exit_price'] is not None else '—'} | "
                        f"{_money(trade['net'])} | {'、'.join(trade['books']) or '都沒收'} |")
                for row in track["cancelled"]:
                    any_row = True
                    lines.append(f"| {t['symbol']} | {name} | {row['seq']} | {_clock(row['signal_at'])} | — | — | — | — | — | "
                                 f"沒進場：{CANCEL.get(row['reason'], row['reason'])} | — | — | — |")
        if not any_row:
            lines.append("| — | — | — | 沒有任何止穩訊號成立 | | | | | | | | | |")
    lines += _quality_lines(triggers)
    lines += ["", "## 各帳本（S × R，R1 為主帳）", "",
              "| 帳本 | 期初權益 | 進場 | 平倉 | 沒收（原因） | 當沖已實現 | 留倉賣出已實現 | 盤中最低 | 停止新進場 | 留倉佔用 | 留倉未實現 | 含留倉的權益 |",
              "|---|---:|---:|---:|---|---:|---:|---:|---|---:|---:|---:|"]
    for key, book in records["books"].items():
        rejected = "、".join(f"{REJECT.get(k, k)} {v}" for k, v in book["rejected"].items()) or "—"
        lines.append(f"| {key}{'（主）' if book['main'] else ''} | {book['equity_start']:,.0f} | {book['accepted']} | {book['closed']} | "
                     f"{rejected} | {_money(book['realized'])} | {_money(book['smile_realized'])} | {_money(book['worst_day_pnl'])} | "
                     f"{_clock(book['halted_at']) if book['halted_at'] else '否'} | {book['carried_slots']} | "
                     f"{_money(book['carry_unrealized'])} | {book['equity_marked']:,.0f} |")
    lines += ["", "## 留倉部位（賣不掉轉微笑；A 不加碼、B 照階梯加碼，兩本都記）", ""]
    if not records["carries"]:
        lines.append("沒有留倉部位。")
    else:
        lines += ["| 部位 | 留倉日 | 已過交易日 | W1／W2／W3 | A 狀態 | A 股數 | A 損益 | B 狀態 | B 股數 | B 成本 | B 損益 | 持有的帳 |",
                  "|---|---|---:|---|---|---:|---:|---|---:|---:|---:|---|"]
        for c in records["carries"]:
            sw = c["switch"]
            def pnl(row):
                return _money(row["net"] if row["status"] == "closed" else row.get("unrealized"))
            lines.append(f"| {c['id']} | {c['carried_on']} | {c['sessions']} | "
                         f"{_flag(sw.get('W1'))}／{_flag(sw.get('W2'))}／{_flag(sw.get('W3'))} | "
                         f"{'已賣' if c['A']['status'] == 'closed' else '持有'} | {c['A']['shares']:,} | {pnl(c['A'])} | "
                         f"{'已賣' if c['B']['status'] == 'closed' else '持有'} | {c['B']['shares']:,} | {c['B']['cost']:,.0f} | {pnl(c['B'])} | "
                         f"{'、'.join(c['stability'] + r for r in c['books']) if 'stability' in c else '、'.join(c['books'])} |")
        lines += ["", "持有中的損益是以最後一次成交價、扣手續費與 0.3% 證交稅計的未實現；今天沒有成交的沿用之前的價格。"]
    lines += ["", "## 對帳", "",
              f"- 事件：" + "、".join(f"{k} {v}" for k, v in sorted(records["event_counts"].items())) + "。",
              f"- 重啟重建時與已記事件不同的筆數：{records['discrepancies']}（明細在 `discrepancies.jsonl`，已記的不覆蓋）。",
              f"- 模型摘要呼叫 {records['model_calls']} 次（每天上限 {rules.MODEL_DAILY_CALLS}）。"]
    if check is not None:
        lines.append(f"- 整天 tick 存檔重算一次：比對 {check['compared']} 項，"
                     + ("全部相同。" if check["match"] else f"**{check['difference_count']} 項不同**（明細在 `replay_check.json`）。")
                     + f"即時處理 {check['ticks_live']:,} 筆、重算 {check['ticks_replayed']:,} 筆"
                     + (f"，即時時有 {check['late_ticks']} 筆晚到。" if check.get("late_ticks") is not None else "。"))
    lines += ["", "## 評估時點的進度", ""] + evaluation_progress(base, state) + [""]
    return "\n".join(lines)
