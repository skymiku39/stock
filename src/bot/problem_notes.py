"""錯誤提示的白話說明：為什麼會這樣、程式會怎麼處理、最近修好了什麼。

使用者 2026-12-25 要求：Discord 通知裡的錯誤要寫出原因和做了什麼修正，不能只有「取不到」或一串英文錯誤。

- `explain`：一行錯誤 → (原因, 處理)。只寫確實知道的；認不出來就老實說還沒查出來。
- `annotate`：在整則通知裡每一項錯誤下面補一行說明。Discord 送出前統一套用（`bot.discord_notify`），
  各通知的產生程式不必各寫一份。重複套用結果不變。
- `config/problem_fixes.json`：已修好的問題（日期、問題、原因、修正），每晚工作總表會列出還沒講過的。
  每修好一個使用者看得到的錯誤就加一筆。
"""
from __future__ import annotations

import datetime as dt
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from bot.runtime_state import read_json

FIXES_REL = "config/problem_fixes.json"
FIX_DAYS = 7                    # 只講最近幾天的；更早的不再提
MARK = "　↳ "
MAX_CHARS = 1900                # Discord 單則上限 2000；說明放不下就不加，不能把原本的內容擠掉

TROUBLE = re.compile(r"找不到|查不到|取不到|抓不到|取得失敗|收集失敗|失敗|錯誤|異常|逾時|未完成|沒有收到|沒有送到|沒有送達")
# 說「一切正常」的句子也會有這些字
FINE = re.compile(r"沒有(抓取)?失敗|沒有錯誤|不是抓錯|已恢復|系統恢復|恢復正常|使用者 .*要求先停")
_BULLET = re.compile(r"^\s*[-•・]\s*(?!另有 |更早還有 )")
_BAD_HEADING = re.compile(r"^(抓不到|新異常|仍未解決|失敗，還沒恢復|沒有執行|有問題的工作)")

_RULES: Tuple[Tuple[re.Pattern, str, str], ...] = tuple((re.compile(pattern, re.IGNORECASE), why, action) for pattern, why, action in (
    (r"人工驗證|taifex\S*.*403|403.*taifex", "期交所網站要求人工驗證，擋下自動查詢",
     "不會繞過驗證；網站放行後，下次抓取就會恢復"),
    (r"fell back to an older cached", "這一輪沒有抓到新的行情，手上只有之前存的資料，可能是證交所或櫃買中心沒有回應",
     "每 5 分鐘會再抓一次"),
    (r"database is locked|資料庫.{0,6}(忙|鎖)", "同一時間有別的工作正在寫資料庫", "下一輪會再試"),
    (r"(HTTP|status|code|error)\D{0,10}429\b|\b429 (client|too)|too many requests|quota|用量已達上限|限流", "對方限制查詢次數，額度用完了", "等額度恢復後，下次排程會再抓"),
    (r"(HTTP|status|code|error)\D{0,10}40[13]\b|\b40[13] (client|forbidden|unauth)|forbidden|unauthorized|對方網站拒絕查詢|金鑰沒有被接受", "對方網站拒絕這次查詢", "不會硬闖，下次排程再試；一直被拒就需要換來源或檢查金鑰"),
    (r"\b5\d\d\b.{0,3}(server )?error|HTTP 5\d\d|暫時故障", "對方網站自己故障", "下次排程會再抓"),
    (r"電腦可能關機|睡眠", "那段時間電腦沒有在收資料", "電腦開著就會照排程繼續收；錯過的新聞不一定補得回來"),
    (r"^工作 .*(逾時|timed_out)|^.{0,20}逾時$", "工作超過時間上限，被排程器結束", "下一輪會重新執行"),
    (r"timeout|timed out|connection|nameresolution|sslerror|disconnected|連不上|連線", "當時連不上對方網站，可能是網路或對方忙線",
     "下次排程會再試"),
    (r"對方網站回應錯誤", "對方網站回應錯誤", "下次排程會再抓"),
    (r"串流沒有在跑", "收即時行情的程式沒有在執行，或和券商的連線斷了", "排程器每分鐘會檢查並重新啟動；中斷期間的成交資料補不回來"),
    (r"落後", "這份資料的最新日期比應有的舊，可能是當天的收集還沒完成", "收集會照排程繼續，補上後會通知恢復"),
    (r"太久沒|沒有成功過|沒有執行|沒動靜|小時沒有", "工作沒有在預定時間完成，可能是電腦關機、睡眠或排程器沒開", "電腦與排程器開著時會照排程再跑"),
    (r"沒有送達|沒送到|沒有送到", "送出時 Discord 連不上或沒有接受", "能補送的會自動補送"),
    (r"新聞來源 \d+ 個", "這幾個新聞網站沒有回應，或網頁格式改了", "每輪都會重試，其他新聞來源照常"),
    (r"未完成|還沒全部完成", "還有資料沒收完", "下一輪會接著補"),
))
UNKNOWN = ("還沒查出來", "完整錯誤已記在日誌，待查")


def explain(text: str) -> Tuple[str, str]:
    """一行錯誤的（原因, 處理）。"""
    for pattern, why, action in _RULES:
        if pattern.search(text):
            return why, action
    return UNKNOWN


def note(text: str) -> str:
    why, action = explain(text)
    if why in text:     # 那一行已經把原因講完了
        return f"處理：{action}。"
    return f"原因：{why}。處理：{action}。"


def trouble_items(lines: List[str]) -> List[int]:
    """通知裡哪幾行是一項錯誤（項目符號開頭，在異常段落下或含錯誤字樣；已恢復、說一切正常的不算）。"""
    out: List[int] = []
    bad_section = recovered = False
    for index, line in enumerate(lines):
        if line.startswith(MARK):
            continue
        if not _BULLET.match(line):
            heading = line.strip("* ")
            recovered = heading.startswith(("已恢復", "系統恢復"))
            bad_section = bool(_BAD_HEADING.match(heading))
        elif not recovered and not FINE.search(line) and (bad_section or TROUBLE.search(line)):
            out.append(index)
    return out


def annotate(text: str, *, limit: int = MAX_CHARS) -> str:
    """每一項錯誤下面補一行原因與處理；同一則通知裡同樣的說明只寫一次。沒有錯誤時原樣傳回。"""
    lines = str(text or "").split("\n")
    out: List[str] = []
    used, said = len(str(text or "")), {line for line in lines if line.startswith(MARK)}
    items = set(trouble_items(lines))
    for index, line in enumerate(lines):
        out.append(line)
        if index not in items:
            continue
        if "原因：" in line or (index + 1 < len(lines) and lines[index + 1].startswith(MARK)):
            continue
        extra = MARK + note(_BULLET.sub("", line))
        if extra in said or used + len(extra) + 1 > limit:
            continue
        said.add(extra)
        used += len(extra) + 1
        out.append(extra)
    return "\n".join(out)


def _fixes(root: Path) -> List[Dict[str, Any]]:
    data = read_json(Path(root) / FIXES_REL, {})
    rows = data.get("fixes") if isinstance(data, dict) else None
    return [row for row in rows if isinstance(row, dict) and row.get("id")] if isinstance(rows, list) else []


def new_fixes(root: Path, day: dt.date, told: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    """最近幾天修好、還沒在總表講過的問題。"""
    seen, oldest = set(told or ()), (day - dt.timedelta(days=FIX_DAYS)).isoformat()
    return [row for row in _fixes(root)
            if row["id"] not in seen and oldest < str(row.get("date") or "") <= day.isoformat()]


def fix_lines(rows: Iterable[Dict[str, Any]]) -> List[str]:
    return [f"- {row.get('problem', '')}\n{MARK}原因：{row.get('why', '')}。修正：{row.get('fix', '')}。" for row in rows]
