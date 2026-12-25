"""Discord 聊天室互動：按鈕面板（`bot.discord_panel`）、斜線指令、@機器人提問、私訊提問。通知（單向）在 `bot.discord_notify`。

常駐行程，由排程器的 `discord_chat` 工作托管（有 `DISCORD_BOT_TOKEN` 才排）：

    python -m bot.discord_chat                      # 連上 Discord 開始回應
    python -m bot.discord_chat --preview "報價 2330"   # 不連 Discord，只在本機印出回答（以擁有者身分）

誰能用什麼：
- 查詢指令（報價、個股、公告、研究、隔夜重點、抓取、來源）：頻道裡的人都能用，只讀本機已有的資料，不呼叫付費模型。
- AI 提問（`/問`、@機器人、私訊）：會呼叫付費模型，只開放擁有者（`DISCORD_USER_ID` 的第一個人）與
  `DISCORD_ASK_USER_IDS` 裡的人，全部合計每天最多 `DISCORD_ASK_DAILY_LIMIT` 次（預設 0＝不限）。
- 私人內容（庫存、系統狀態、今日流程、工作總表、通知紀錄、暫停通知）：只有擁有者，而且在頻道裡只能用按鈕或
  斜線指令，回覆只有本人看得到。

每個頻道有自己的面板（`bot.discord_panel.ROOMS`、`bot.discord_channels.rooms`），啟動時自動放好並釘選。
AI 問答是一段一段的對話（`bot.discord_conversation`）：在頻道裡問，機器人開一個討論串回答，之後在討論串裡
接著問；私訊是另一段；不同的討論串與頻道互不相干。接續時只帶前幾題的「問題」，回答與數字每次重新查。

只讀資料與控制檔，不登入券商、不下單。按鈕、斜線指令、私訊與有 @機器人的訊息，Discord 本來就會把內容給機器人，
不需要特權。在開發者後台開了 Message Content Intent 的話（啟動時自己查，不用改設定），討論串裡直接打字也算接著問；
沒開就用「繼續問」按鈕或 @機器人。其他頻道的訊息不論有沒有開都不看、不記錄。

行程自己會在程式檔或 `.env` 改變後（閒置時）正常結束，排程器一分鐘內用新的重新啟動。
連線狀態每分鐘寫到 `data/discord_chat/status.json`：通知要不要附按鈕、系統檢查要不要報「機器人沒回應」都看它。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import random
import re
import sqlite3
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

import requests

from bot import discord_channels, discord_conversation, discord_ops, discord_panel, notify_audit, watch_control
from bot.discord_notify import API_BASE, parse_ids
from bot.problem_notes import annotate
from bot.process_lock import ProcessLock, busy_message
from bot.runtime_state import atomic_json, read_json
from bot.utils import configure_utf8_stdio, get_logger, log_root, now_tw

GATEWAY_URL = "wss://gateway.discord.gg"
GATEWAY_QUERY = "/?v=10&encoding=json"
INTENTS = (1 << 0) | (1 << 9) | (1 << 12)  # GUILDS、GUILD_MESSAGES、DIRECT_MESSAGES；都不是特權
MESSAGE_CONTENT = 1 << 15          # 特權：開發者後台有開才要求（見 reads_content）
CONTENT_FLAGS = (1 << 18) | (1 << 19)  # 應用程式旗標：後台開了 Message Content Intent（大型／一般機器人各一個）
CONTENT_DENIED = 4014              # 要求了沒開放的特權 intents
FATAL_CLOSE = {4004: "token 無效", 4010: "shard 設定錯誤", 4011: "需要分 shard", 4012: "API 版本錯誤",
               4013: "intents 錯誤", CONTENT_DENIED: "要求了沒開放的特權 intents"}
NEW_SESSION_CLOSE = {4007, 4009}  # 不能續傳，要重新登入
MAX_TEXT = 1900                    # Discord 單則 2000 字，留一點給截斷符號
MAX_EMBED = 4000                   # 卡片內文上限 4096
EPHEMERAL = 64                     # 只有下指令的人看得到
TEXT_CHANNEL = 0                   # 只有一般文字頻道能開討論串
ADMIN, PUBLIC_THREADS, PRIVATE_THREADS, THREAD_SEND = 1 << 3, 1 << 35, 1 << 36, 1 << 38
THREAD_NAME = 60                   # 討論串名稱取問題的前幾個字（上限 100）
THREAD_IDLE_MINUTES = 1440         # 討論串一天沒動就收起來；再問一句會自己打開
STATUS_SECONDS = 60                # 連線狀態最多多久寫一次
CONTENT_CHECK_SECONDS = 600        # 多久查一次後台的 Message Content 開關有沒有變
STALE_BUTTON = "這個按鈕或指令是舊版留下來的，已經不能用了。請用頻道裡釘選的面板，或打 /說明。"
NO_THREAD = ("\n（我在這個頻道沒有開討論串的權限，所以直接回在這裡。要用討論串，請在伺服器設定把"
             "「建立公開討論串」「建立私人討論串」「在討論串中傳送訊息」開給我的身分組。）")
SYMBOL = re.compile(r"^\d{4,6}[A-Za-z]?$")
RESEARCH_LOOKBACK_DAYS = 45        # 研究報告最多往回找幾天
DISCLAIMER = "資料整理，不是買賣建議。"
RESOURCES = {"fundamental": "基本面", "technical": "技術面", "chips": "籌碼", "etf": "ETF 持股", "taifex": "期貨與選擇權",
             "macro": "總經", "news": "新聞", "mops": "重大訊息", "web_search": "網路搜尋", "memory": "過去的研究"}
TYPING_SECONDS = 8   # 「正在輸入」多久補送一次（Discord 顯示十秒）
NO_RESULT = "查詢沒有結果"      # 日誌用；bot.discord_problems 靠這幾個字找出來
JOB_STATES = {"failed": "失敗", "timed_out": "逾時", "blocked": "被擋下", "partial": "部分完成"}
FINANCIAL_NOTE = "金融保險業的季報欄位正在修正（官方欄位錯位），修好之前不顯示研究內容，以免給錯數字。"


class ChatError(Exception):
    """要直接講給使用者聽的錯誤。choices 是可以改選的股票 [(代號, 名稱)]。"""

    def __init__(self, message: str, choices: Sequence[tuple] = ()):
        super().__init__(message)
        self.choices = list(choices)


# ---------------------------------------------------------------- 指令定義

@dataclass(frozen=True)
class Command:
    name: str
    description: str
    handler: str                    # Desk 的方法名稱
    option: str = ""                # 唯一的參數名稱；空字串＝沒有參數
    option_help: str = ""
    required: bool = True
    owner_only: bool = False
    asks_model: bool = False
    integer: bool = False
    title: str = ""                 # 輸入框的標題
    example: str = ""               # 說明裡的例子
    placed: bool = False            # 內容和「在哪裡用」有關（哪個頻道、哪一段對話）


COMMANDS = (
    Command("報價", "查現價（代號或名稱，可一次多檔）", "quote", "股票", "例如 2330，或 2330 2317",
            title="查報價", example="2330 2317"),
    Command("個股", "一檔的現價、近五日、月營收、估值與公告", "stock", "股票", "代號或名稱，例如 2330",
            title="查個股", example="台積電"),
    Command("公告", "重大訊息；不填股票就列全市場最新的", "news", "股票", "代號或名稱，可不填", required=False,
            title="查一檔的公告", example="2330"),
    Command("研究", "最近一份每日研究報告", "research", "股票", "代號或名稱，例如 2330",
            title="看研究報告", example="2330"),
    Command("隔夜重點", "最近一份美股隔夜重點", "overnight"),
    Command("問", "用本機資料回答問題（會用到付費模型）", "ask", "問題", "例如 台積電最近月營收成長多少",
            asks_model=True, title="問 AI", example="台積電最近月營收成長多少", placed=True),
    Command("新話題", "忘掉這裡前面問過的問題，從新的話題開始", "new_topic", placed=True),
    Command("抓取", "今天資料抓取的結果：各來源抓到多少、哪些抓不到", "collection"),
    Command("來源", "目前抓不到的資料來源", "sources"),
    Command("庫存", "券商庫存快照（只有你看得到）", "holdings", owner_only=True),
    Command("狀態", "排程與資料狀態（只有你看得到）", "status", owner_only=True),
    Command("流程", "今天蒐集、檢核、AI 分析到通知各段的狀況（只有你看得到）", "pipeline", owner_only=True),
    Command("總表", "今天每個工作與通知的總表（只有你看得到）", "report", owner_only=True),
    Command("通知紀錄", "今天送出了哪些通知、有沒有送到（只有你看得到）", "sent", owner_only=True),
    Command("暫停通知", "暫停盯盤提醒（只有你能用）", "pause", "分鐘", "1 到 1440", owner_only=True, integer=True,
            title="暫停盯盤提醒", example="60"),
    Command("恢復通知", "恢復盯盤提醒（只有你能用）", "resume", owner_only=True),
    Command("面板", "把按鈕面板放到這個頻道並釘選（只有你能用）", "panel", owner_only=True),
    Command("頻道管理", "建立、改名、刪除機器人自己的頻道（只有你能用）", "channels", owner_only=True),
    Command("說明", "可以做什麼、怎麼用，附按鈕", "help", placed=True),
)
BY_NAME = {c.name: c for c in COMMANDS}
HELP_WORDS = {"help", "?", "？", "幫助", "選單", "功能", "指令", "menu"}


def command_payload() -> List[dict]:
    """註冊到 Discord 的指令清單（伺服器與機器人私訊都能用）。"""
    out = []
    for c in COMMANDS:
        row: Dict[str, Any] = {"name": c.name, "description": c.description, "type": 1, "contexts": [0, 1],
                               "integration_types": [0]}
        if c.option:
            option: Dict[str, Any] = {"name": c.option, "description": c.option_help or c.option,
                                      "type": 4 if c.integer else 3, "required": c.required}
            option.update({"min_value": 1, "max_value": 1440} if c.integer else {"max_length": 300})
            row["options"] = [option]
        out.append(row)
    return out


def parse_text(text: str) -> tuple:
    """把聊天文字（@機器人或私訊）解析成（指令, 參數）。不是指令、也不是單純的代號就當成提問。"""
    text = " ".join(str(text or "").replace("\u3000", " ").split())
    if text.lstrip("/／").lower() in {"", *HELP_WORDS}:
        return BY_NAME["說明"], ""
    head, _, rest = text.lstrip("/／").partition(" ")
    command = BY_NAME.get(head)
    if command:  # 只打「報價」沒帶股票時，回覆會附輸入按鈕，不當成付費提問
        return command, rest.strip()
    if all(SYMBOL.match(part) for part in text.split()):
        return (BY_NAME["個股"] if " " not in text else BY_NAME["報價"]), text
    return BY_NAME["問"], text


# ---------------------------------------------------------------- 查資料

@dataclass(frozen=True)
class Where:
    """這次互動發生在哪裡。"""
    talk: str = ""         # 哪一段對話（`bot.discord_conversation` 的 key）；空字串＝不接續
    room: str = ""         # 這個頻道的面板種類；空字串＝完整的面板
    thread: bool = False   # 在機器人開的 AI 討論串裡
    direct: bool = False   # 私訊


HERE = Where()


@dataclass
class Reply:
    text: str = ""
    embeds: List[dict] = field(default_factory=list)
    components: List[dict] = field(default_factory=list)

    def body(self) -> dict:
        text = self.text if len(self.text) <= MAX_TEXT else self.text[:MAX_TEXT - 1] + "…"
        return {"content": text, "embeds": self.embeds, "components": self.components,
                "allowed_mentions": {"parse": []}}


def _num(value: Any, digits: int = 2) -> str:
    return f"{float(value):,.{digits}f}".rstrip("0").rstrip(".") if digits else f"{float(value):,.0f}"


def _positive(value: Any, suffix: str = "", digits: int = 2) -> str:
    """0、負數或空值代表來源沒有這個數字，不能當成 0 顯示。"""
    try:
        return _num(value, digits) + suffix if float(value) > 0 else "無"
    except (TypeError, ValueError):
        return "無"


def _line(text: Any, limit: int) -> str:
    """公告主旨常有換行；併成一行再截短。"""
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _percent(value: Any) -> str:
    """增減率；來源沒有給時是空值，不能顯示成 0。"""
    return "無" if value is None else f"{float(value):+.1f}%"


def _when(value: Any) -> str:
    """時間統一換成台灣時間、到分鐘；沒有時區的當成台灣時間。"""
    try:
        at = dt.datetime.fromisoformat(str(value))
    except ValueError:
        return str(value or "時間不明")
    if at.tzinfo is not None:
        at = at.astimezone(now_tw().tzinfo)
    return at.strftime("%Y-%m-%d %H:%M")


QUALITY = {"live": "盤中", "indicative": "試撮或參考價，不是成交價", "delayed": "延遲", "close": "收盤", "none": "沒有價格"}


def quote_line(symbol: str, name: str, quote: dict) -> str:
    title = f"**{symbol} {name or quote.get('name') or ''}**".replace(" **", "**")
    price = quote.get("price")
    if price is None:
        return f"{title}：目前查不到價格"
    parts = [f"{title}：{_num(price)}"]
    previous = quote.get("prev_close")
    if isinstance(previous, (int, float)) and previous > 0:
        change = float(price) - float(previous)
        parts.append(f"{change:+.2f}（{change / previous * 100:+.2f}%）")
    if quote.get("at_limit"):
        parts.append("漲停" if quote["at_limit"] == "up" else "跌停")
    if isinstance(quote.get("volume"), (int, float)) and quote["volume"] > 0:
        parts.append(f"量 {_num(quote['volume'], 0)} 張")
    stamp = f"{quote.get('quote_date') or ''} {str(quote.get('quote_time') or '')[:5]}".strip()
    return f"{' '.join(parts)}\n　{QUALITY.get(str(quote.get('quality')), '狀態不明')}｜{stamp or '時間不明'}"


class Desk:
    """每個指令的內容。資料庫一律唯讀開啟；所有來源都可以在測試裡換掉。"""

    def __init__(self, root: Path, settings: Any, *, quotes: Any = None, engine: Optional[Callable] = None,
                 rewriter: Optional[Callable[[str, str], Any]] = None,
                 now: Callable[[], dt.datetime] = now_tw, logger=None):
        self.root = Path(root)
        self.settings = settings
        self._quotes = quotes
        self._engine = engine or self._build_engine
        self._rewriter = rewriter or self._rewrite     # (前幾題的問題, 這一句) → 模型的原始輸出
        self.now = now
        self.logger = logger or get_logger("discord_chat")
        self._quote_lock = threading.Lock()
        self.talks = discord_conversation.Conversations(self.root, lambda: self.now())
        self.reads_content = False   # 討論串裡直接打字收不收得到（Message Content）；連線時才知道

    # ---- 共用 ----
    def rows(self, sql: str, args: Sequence = ()) -> List[sqlite3.Row]:
        path = self.root / "data" / "stock.db"
        if not path.exists():
            raise ChatError("現在查不到資料。原因：找不到本機資料庫檔案，可能正在搬移或磁碟沒接上。處理：檔案回來後就能查，不必重啟機器人。")
        con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=10)
        con.row_factory = sqlite3.Row
        try:
            return con.execute(sql, tuple(args)).fetchall()
        finally:
            con.close()

    def resolve(self, text: str) -> tuple:
        """代號或名稱 → (代號, 簡稱, 產業)。名稱對到多檔時列出來請使用者選，不猜。"""
        text = str(text or "").strip()
        if not text:
            raise ChatError("請告訴我股票代號或名稱，例如 2330。")
        if SYMBOL.match(text):
            symbol = text.upper()
            found = self.rows("SELECT symbol, name, short_name, industry FROM stock_info WHERE symbol = ?", (symbol,))
            if not found:
                return symbol, "", ""
        else:
            found = self.rows("SELECT symbol, name, short_name, industry FROM stock_info "
                              "WHERE short_name = ? OR name = ?", (text, text))
            if not found:
                like = "%" + re.sub(r"([\\%_])", r"\\\1", text) + "%"
                found = self.rows("SELECT symbol, name, short_name, industry FROM stock_info WHERE short_name LIKE ? "
                                  "ESCAPE '\\' OR name LIKE ? ESCAPE '\\' ORDER BY symbol LIMIT 9", (like, like))
            if not found:
                raise ChatError(f"找不到「{text[:40]}」。原因：公司名冊裡沒有名稱含這幾個字的股票（可能是簡稱不同、打錯字或已下市）。處理：請改用股票代號，例如 2330。")
            if len(found) > 1:
                names = "、".join(f"{r['symbol']} {r['short_name'] or r['name']}" for r in found[:8])
                raise ChatError(f"「{text[:40]}」符合不只一檔，請改用代號：{names}{'…' if len(found) > 8 else ''}",
                                [(r["symbol"], r["short_name"] or r["name"]) for r in found[:8]])
        row = found[0]
        return row["symbol"], row["short_name"] or row["name"], row["industry"]

    def fetch_quotes(self, symbols: List[str]) -> Dict[str, dict]:
        with self._quote_lock:
            if self._quotes is None:
                from bot.quotes import build_service
                self._quotes = build_service(self.root)
            return self._quotes.get(symbols, tier="watch")

    # ---- 公開查詢 ----
    def quote(self, text: str, user_id: str = "") -> Reply:
        parts = [p for p in re.split(r"[\s,，、]+", text.strip()) if p]
        if len(parts) > 10:
            raise ChatError("一次最多查 10 檔。")
        found = list(dict.fromkeys(self.resolve(p)[:2] for p in (parts or [""])))
        quotes = self.fetch_quotes([s for s, _ in found])
        return Reply("\n".join(quote_line(s, name, quotes.get(s, {})) for s, name in found),
                     components=discord_panel.follow_ups("報價", found[0][0]) if len(found) == 1 else [])

    def stock(self, text: str, user_id: str = "") -> Reply:
        symbol, name, industry = self.resolve(text)
        today = self.now().date().isoformat()
        lines = [quote_line(symbol, name, self.fetch_quotes([symbol]).get(symbol, {}))]
        if industry:
            lines.append(f"產業：{industry}")
        # close > 0：無成交日的價格在資料庫是 0，不是真的收在 0
        bars = self.rows("SELECT date, close FROM price_history WHERE symbol = ? AND close > 0 "
                         "ORDER BY date DESC LIMIT 5", (symbol,))
        if bars:
            lines.append("近日收盤：" + "、".join(f"{b['date'][5:]} {_num(b['close'])}" for b in bars))
        revenue = self.rows("SELECT year_month, revenue, yoy_pct, mom_pct, cum_yoy_pct FROM monthly_revenue "
                            "WHERE symbol = ? AND quality_status IN ('ok', 'partial') AND revenue > 0 "
                            "ORDER BY year_month DESC LIMIT 1", (symbol,))
        if revenue:
            r = revenue[0]
            lines.append(f"月營收 {r['year_month']}：{_num(r['revenue'] / 100000)} 億元，月增 {_percent(r['mom_pct'])}、"
                         f"年增 {_percent(r['yoy_pct'])}、累計年增 {_percent(r['cum_yoy_pct'])}")
        value = self.rows("SELECT as_of, pe_ratio, pb_ratio, dividend_yield FROM valuation_daily WHERE symbol = ? "
                          "AND quality_status IN ('ok', 'partial') ORDER BY as_of DESC LIMIT 1", (symbol,))
        if value:
            v = value[0]
            lines.append(f"估值 {v['as_of']}：本益比 {_positive(v['pe_ratio'])}、股價淨值比 {_positive(v['pb_ratio'])}、"
                         f"殖利率 {_positive(v['dividend_yield'], '%')}")
        disposal = self.rows("SELECT start_date, end_date, measure FROM trading_disposal WHERE symbol = ? "
                             "AND start_date <= ? AND end_date >= ? ORDER BY end_date DESC LIMIT 1",
                             (symbol, today, today))
        if disposal:
            d = disposal[0]
            lines.append(f"⚠️ 處置中：{d['start_date']}～{d['end_date']}{('，' + d['measure']) if d['measure'] else ''}")
        news = self._news_rows(symbol, 3)
        if news:
            lines.append("最近公告：")
            lines += [f"・{_when(n['announced_at'])[5:]} {_line(n['subject'], 80)}" for n in news]
        lines.append(DISCLAIMER)
        return Reply("\n".join(lines), components=discord_panel.follow_ups("個股", symbol))

    def _news_rows(self, symbol: str, limit: int) -> List[sqlite3.Row]:
        where, args = ("WHERE ticker = ? ", [symbol]) if symbol else ("", [])
        return self.rows("SELECT ticker, company, announced_at, subject FROM material_news "
                         f"{where}ORDER BY announced_at DESC LIMIT ?", [*args, limit])

    def news(self, text: str = "", user_id: str = "") -> Reply:
        symbol, name = self.resolve(text)[:2] if text.strip() else ("", "")
        found = self._news_rows(symbol, 8)
        collected = self.rows("SELECT MAX(retrieved_at) AS at FROM material_news")[0]["at"]
        title = f"**重大訊息｜{symbol} {name}**".replace(" **", "**") if symbol else "**重大訊息｜全市場最新**"
        lines = [title]
        lines += [f"・{_when(n['announced_at'])[5:]} " + ("" if symbol else f"{n['ticker']} {n['company']}：")
                  + _line(n["subject"], 120) for n in found]
        if not found:
            lines.append("資料庫裡沒有這檔的重大訊息。")
        lines.append(f"最近一次收到新公告：{_when(collected) if collected else '從來沒有'}")
        more = (discord_panel.follow_ups("公告", symbol) if symbol else
                [discord_panel.row(discord_panel.button("查某一檔的公告", "公告", style=discord_panel.BLUE, ask=True))])
        return Reply("\n".join(lines), components=more)

    def research(self, text: str, user_id: str = "") -> Reply:
        symbol, name, industry = self.resolve(text)
        others = discord_panel.follow_ups("研究", symbol)   # 沒有報告時，也能直接看這檔的其他資料
        if "金融" in industry or "保險" in industry:
            return Reply(FINANCIAL_NOTE, components=others)
        base = self.root / "data" / "daily_research"
        today = self.now().date()
        for back in range(RESEARCH_LOOKBACK_DAYS):
            day = (today - dt.timedelta(days=back)).isoformat()
            report = read_json(base / day / "verified" / "reports" / f"{symbol}.json", {})
            if isinstance(report, dict) and report.get("summary"):
                break
        else:
            return Reply(f"最近 {RESEARCH_LOOKBACK_DAYS} 天沒有 {symbol} {name} 的研究報告。", components=others)
        embed = {"title": f"研究報告｜{symbol} {name}".strip(), "description": str(report["summary"])[:3500],
                 "footer": {"text": f"產生於 {_when(report.get('generated_at'))}（台灣時間）｜"
                                    f"數字來自官方資料，文字由模型整理｜{DISCLAIMER}"}}
        limits = [str(x) for x in report.get("limitations") or []]
        if limits:
            embed["fields"] = [{"name": "資料限制", "value": "\n".join(f"・{x[:180]}" for x in limits[:5])[:1000]}]
        return Reply(embeds=[embed], components=others)

    def overnight(self, text: str = "", user_id: str = "") -> Reply:
        brief = read_json(self.root / "data" / "overnight_brief" / "latest.json", {})
        if not isinstance(brief, dict) or not brief.get("date"):
            raise ChatError("還沒有隔夜重點。原因：每個平日 08:00 才產生，現在還沒有任何一份。處理：到時間會自動產生並發到通知頻道。")
        from bot.overnight_brief_rich import build_embed
        old = brief["date"] != self.now().date().isoformat()
        return Reply(f"今天還沒有新的隔夜重點，這是 {brief['date']} 的。" if old else "", [build_embed(brief)],
                     self._links("報價", "個股", "公告"))

    def help(self, text: str = "", user_id: str = "", where: Where = HERE) -> Reply:
        owner, asker = user_id == self.owner, self.may_ask(user_id)
        lines = ["**最快的方法：點下面的按鈕**，需要股票時會跳出輸入框，填代號或名稱都可以。", "",
                 "**或是私訊我、在頻道 @我**，像聊天一樣打字：",
                 "・`2330` → 個股整理", "・`報價 2330 2317` → 一次看多檔現價"]
        if asker:
            how = "直接打字" if self.reads_content else "按「繼續問」或 @我"
            lines += [f"・`{BY_NAME['問'].example}` → AI 用本機資料回答（會用到付費模型）{self._left_note()}", "",
                      f"**AI 問答可以接著問**：在頻道問，我會開一個討論串回答；在討論串裡{how}就能接著問，"
                      "例如「那聯電呢」。私訊裡直接打字就可以。",
                      "每個討論串、每個頻道各是一段對話，互不相干；數字每次重新查，不沿用上一題的。"]
        lines += ["", "**也有斜線指令**：打 / 就會列出來，附說明，不用記。"]   # Discord 自己會列說明，這裡只給名稱
        usable = [c for c in COMMANDS if c.handler != "help" and (
            asker or not (c.asks_model or c.handler == "new_topic"))]
        lines.append("・查詢：" + " ".join(f"/{c.name}" for c in usable if not c.owner_only))
        if owner:
            lines.append("・只有你能用：" + " ".join(f"/{c.name}" for c in usable if c.owner_only))
        return Reply("\n".join(lines), components=discord_panel.panel_rows(where.room))

    # ---- 流程（只讀狀態檔，見 bot.discord_ops）----
    @staticmethod
    def _links(*names: str) -> List[dict]:
        return [discord_panel.row(*(discord_panel.face(name) for name in names))]

    def collection(self, text: str = "", user_id: str = "") -> Reply:
        return Reply(annotate(discord_ops.collection(self.root, self.now())), components=self._links("來源", "公告"))

    def sources(self, text: str = "", user_id: str = "") -> Reply:
        return Reply(annotate(discord_ops.sources(self.root, self.now())), components=self._links("抓取"))

    def pipeline(self, text: str = "", user_id: str = "") -> Reply:
        return Reply(discord_ops.pipeline(self.root, self.settings, self.now(), asked=self._asked_today()),
                     components=self._links("抓取", "來源", "總表", "通知紀錄", "狀態"))

    def report(self, text: str = "", user_id: str = "") -> Reply:
        return Reply(annotate(discord_ops.report(self.root, self.settings, self.now())),
                     components=self._links("流程", "通知紀錄", "狀態"))

    def sent(self, text: str = "", user_id: str = "") -> Reply:
        return Reply(discord_ops.sent_log(self.root, self.now()), components=self._links("總表", "流程"))

    # ---- AI 提問 ----
    @property
    def owner(self) -> str:
        return (parse_ids(self.settings.discord_user_id) or [""])[0]

    def may_ask(self, user_id: str) -> bool:
        return bool(user_id) and user_id in {self.owner, *parse_ids(self.settings.discord_ask_user_ids)}

    @property
    def _usage_path(self) -> Path:
        return self.root / "data" / "discord_chat" / "usage.json"

    def _asked_today(self) -> int:
        usage = read_json(self._usage_path, {})
        usage = usage if isinstance(usage, dict) else {}
        return int(usage.get("asks") or 0) if usage.get("date") == self.now().date().isoformat() else 0

    def _left_note(self) -> str:
        limit = self.settings.discord_ask_daily_limit
        return f"今天還能問 {max(0, limit - self._asked_today())} 次。" if limit else ""

    def _spend_ask(self) -> None:
        """先記次數再呼叫模型：中途失敗也算一次，設了上限才擋得住費用。"""
        limit = self.settings.discord_ask_daily_limit
        if limit and self._asked_today() >= limit:
            raise ChatError(f"今天的 AI 提問已達上限 {limit} 次，明天再問；"
                            "查詢指令不受影響。")
        try:
            atomic_json(self._usage_path, {"date": self.now().date().isoformat(), "asks": self._asked_today() + 1})
        except OSError:
            if limit:       # 有上限時記不了次數就不能問；沒設上限時只是少記一次
                raise
            self.logger.warning("AI 提問次數寫不進去", exc_info=True)

    def _client(self):
        """AI 提問用的模型（`DISCORD_ASK_CLAUDE_MODEL`）；模型沒設定回 None。"""
        from bot.llm_analyzer import DEFAULT_MODEL, GeminiClient
        settings = self.settings
        if not settings.llm_enabled:
            return None
        if settings.discord_ask_claude_model.strip():
            settings = settings.model_copy(update={"claude_api_model": settings.discord_ask_claude_model.strip()})
        return GeminiClient(api_key=settings.gemini_api_key, model=settings.gemini_model or DEFAULT_MODEL,
                            settings=settings, root=self.root)

    def _build_engine(self):
        from bot.ask import AskEngine
        return AskEngine(root=self.root, client=self._client())

    def _rewrite(self, history: str, question: str) -> str:
        """把接續提問補成完整問題的那一次模型呼叫（輸入只有前幾題的問題與這一句，很短）。"""
        from bot.llm_analyzer import gemini_call
        client = self._client()
        if client is None:
            return ""
        raw, _ = gemini_call(discord_conversation.PROMPT_ID, client=client, root=self.root,
                             metadata={"task": discord_conversation.PROMPT_ID}, history=history, question=question)
        return raw or ""

    def ask_blocked(self) -> str:
        """現在不能提問的原因（模型沒設定、今天的次數用完）；可以問回空字串。不扣次數。"""
        if not self.settings.llm_enabled:
            return "模型沒有設定，現在不能提問；查詢指令仍可使用。"
        limit = self.settings.discord_ask_daily_limit
        if limit and self._asked_today() >= limit:
            return f"今天的 AI 提問已達上限 {limit} 次，明天再問；查詢指令不受影響。"
        return ""

    def ask(self, text: str, user_id: str = "", where: Where = HERE) -> Reply:
        asked = text.strip()[:discord_conversation.MAX_QUESTION]
        if not asked:
            raise ChatError("請在指令後面寫下問題。")
        blocked = self.ask_blocked()
        if blocked:
            raise ChatError(blocked)
        self._spend_ask()
        # 接續提問：只拿這段對話前幾題的「問題」把這一句補完整；回答與數字不帶過來，下面照平常重新查
        question = discord_conversation.standalone(self.talks.history(where.talk), asked, self._rewriter)
        engine, outcome = self._engine(), "error"
        try:
            result = engine.ask(question, scope_type="user", scope_id=f"discord:{where.talk or user_id}")
            outcome = str(result.status)
        finally:
            engine.close()
            self.talks.add(where.talk, asked, question, outcome)   # 出錯也記：接著問「那聯電呢」才接得上
        head = [f"> {asked}"]
        if question != asked:
            head.append(f"（接續前面的問題，我理解成：{question}）")
        # 問題自己指定了單位（千元、完整金額）就照原文
        lines = [result.answer if any(w in question for w in ("千元", "完整")) else readable_numbers(result.answer)]
        if result.status != "answered":
            self.logger.info("AI 提問沒有答案：%s", "；".join(str(e) for e in result.verification.errors)[:500])
            lines.append(f"（{self._why_no_answer(result)}）")
        ticker = str(getattr(result.plan, "ticker", "") or "")
        if result.status != "answered" and ticker and any(w in question for w in ("公告", "重大訊息")):
            # 問答引擎的即時公告來源沒開；本機每天收的重大訊息就有，直接列出來，不讓人空手而回
            found = self._news_rows(ticker, 5)
            if found:
                lines += [f"本機收到的 {ticker} 最近公告："] + [
                    f"・{_when(n['announced_at'])[5:]} {_line(n['subject'], 120)}" for n in found]
        if ticker:
            known = self.rows("SELECT industry FROM stock_info WHERE symbol = ?", (ticker,))
            if known and ("金融" in known[0]["industry"] or "保險" in known[0]["industry"]):
                lines.append("⚠️ 金融保險業的季報欄位正在修正，上面若有季報數字請先不要採用。")
        for c in result.citations[:4]:
            when = f"（{c['as_of']}）" if c.get("as_of") else ""
            lines.append(f"來源：{c['title'][:80]}{when}" + (f" <{c['url']}>" if c.get("url") else ""))
        lines.append(f"{self._left_note()}{DISCLAIMER}")
        buttons = self._ask_buttons(where, ticker)
        whole = "\n".join(head + lines)
        if len(whole) <= MAX_TEXT:
            return Reply(whole, components=buttons)
        # 放不進一則訊息：問題留在上面，回答放進卡片（上限比較大），不要截掉後半段的來源
        body = "\n".join(lines)
        return Reply("\n".join(head), [{"description": body if len(body) <= MAX_EMBED else body[:MAX_EMBED - 1] + "…"}],
                     buttons)

    @staticmethod
    def _why_no_answer(result: Any) -> str:
        """把核對程式的內部訊息換成看得懂的一句話；原文記在日誌。"""
        errors = " ".join(str(e) for e in result.verification.errors)
        runs = getattr(result, "llm_info", None) or {}
        if "尚未取得必要資源" in errors:
            pending = [r for r in getattr(result, "pending_resources", None) or [] if r in RESOURCES]
            missing = "、".join(RESOURCES[r] for r in pending)
            items = getattr(getattr(result, "evidence", None), "items", None) or []
            old = max((str(i.get("as_of") or i.get("published_at") or "")[:10] for i in items
                       if i.get("quality_status") == "stale"), default="")
            why = f"原因：缺少{missing or '這題需要的資料'}"
            if "web_search" in pending:
                why += "，而上網搜尋沒有開啟"
            elif old:
                why += f"，電腦裡最新的一筆是 {old}，不夠新"
            return why + "，所以沒有問模型。處理：已記下這一題，每晚會檢查缺資料的原因"
        if "沒有可用" in errors:
            return "原因：電腦裡沒有這題用得上的資料，所以沒有問模型。處理：已記下這一題，每晚會檢查；也可以加上股票代號或日期再問一次"
        if (runs.get("answer") or {}).get("error"):
            return "原因：模型這次沒有回應。處理：稍後再問一次"
        return "原因：模型寫的內容有地方對不上電腦裡的資料，所以不給答案。處理：換個說法或問得更具體再試一次"

    @staticmethod
    def _ask_buttons(where: Where, ticker: str) -> List[dict]:
        """回答下面的按鈕：接著問、換話題，問的是某一檔時再加上那一檔的查詢。"""
        first = [discord_panel.button("繼續問", "問", style=discord_panel.GREEN, emoji="💬", ask=True)]
        if not where.thread:
            first.append(discord_panel.face("新話題"))
        rows = [discord_panel.row(*first)]
        if SYMBOL.match(ticker):
            rows.append(discord_panel.row(discord_panel.button("個股整理", "個股", ticker, emoji="🔎"),
                                          discord_panel.button("更新報價", "報價", ticker, emoji="💹"),
                                          discord_panel.button("這檔公告", "公告", ticker, emoji="📢")))
        return rows

    def new_topic(self, text: str = "", user_id: str = "", where: Where = HERE) -> Reply:
        if not self.may_ask(user_id):
            raise ChatError("AI 提問目前只開放給擁有者，所以這裡沒有對話可以重來。")
        if where.thread:
            return Reply("討論串本身就是一段對話。要換話題，回到頻道按面板上的「問 AI」，我會另外開一個討論串。")
        had = self.talks.reset(where.talk)
        return Reply("好，前面問過的不算了，從新的話題開始。" if had else "這裡目前沒有進行中的對話，直接問就可以。",
                     components=[discord_panel.row(discord_panel.button(
                         "問 AI", "問", style=discord_panel.GREEN, emoji="💬", ask=True))])

    # ---- 只有擁有者 ----
    def holdings(self, text: str = "", user_id: str = "") -> Reply:
        snapshot = read_json(self.root / "data" / "smile_watch" / "holdings.json", {})
        if not isinstance(snapshot, dict) or "holdings" not in snapshot:
            raise ChatError("還沒有庫存快照。原因：盯盤在盤中執行過才會存。處理：下個交易日盤中執行後就查得到。")
        lines = [f"**庫存快照**（{_when(snapshot.get('asof'))}，不是即時）"]
        for h in snapshot["holdings"]:
            name = self.resolve(str(h["symbol"]))[1]
            lines.append(f"・{h['symbol']} {name}：{_num(h['shares'], 0)} 股，均價 {_positive(h.get('avg_price'))}，"
                         f"當時價 {_positive(h.get('last_price'))}，損益 {float(h.get('pnl_twd') or 0):+,.0f} 元")
        if not snapshot["holdings"]:
            lines.append("沒有庫存。")
        return Reply("\n".join(lines))

    def status(self, text: str = "", user_id: str = "") -> Reply:
        status = read_json(self.root / "data" / "scheduler_status.json", {})
        if not isinstance(status, dict) or not status:
            raise ChatError("讀不到排程器狀態。原因：排程器可能沒有在執行，狀態檔不存在或寫到一半。處理：過一分鐘再試；一直這樣就看電腦上的排程器有沒有開。")
        beat = _when(status.get("heartbeat_at"))
        try:
            age = (self.now() - dt.datetime.fromisoformat(status["heartbeat_at"])).total_seconds()
        except (KeyError, TypeError, ValueError):
            age = float("inf")
        lines = [f"**系統狀態**\n排程器：{'正常' if age <= 600 else '⚠️ 可能停了'}（最後心跳 {beat}）"]
        jobs = {k: v for k, v in (status.get("jobs") or {}).items() if isinstance(v, dict)}
        running = [k for k, v in jobs.items() if v.get("state") == "running" and k != "discord_chat"]
        lines.append("執行中：" + ("、".join(map(notify_audit.label, running)) or "沒有"))
        recent = (self.now() - dt.timedelta(days=14)).isoformat()
        bad = [f"・{notify_audit.label(k)}：{JOB_STATES[v['state']]}（{_when(v.get('finished_at'))}）"
               f"{str(v.get('error') or '')[:100]}"
               for k, v in jobs.items() if v.get("state") in JOB_STATES
               and str(v.get("finished_at") or "") >= recent]
        lines += (["有問題的工作："] + bad[:8]) if bad else ["沒有失敗的工作。"]
        daily = read_json(self.root / "data" / "daily_research" / self.now().date().isoformat() / "status.json", {})
        if isinstance(daily, dict) and daily.get("requested"):
            from bot.daily_research import research_pause
            done = f"完成 {daily.get('completed') or 0}／{daily['requested']} 檔"
            lines.append(f"今天的研究：{'暫停中' if research_pause(self.root, self.now()) else done}；資料收集"
                         f"{'完成' if daily.get('collection_complete') else '未完成'}")
        paused = watch_control.notify_paused_until(self.root, self.now())
        lines.append(f"盯盤提醒：{f'暫停到 {_when(paused.isoformat())}' if paused else '開啟'}")
        lines.append("討論串裡直接打字接著問：" + ("已開啟" if self.reads_content else
                                           "未開啟（用「繼續問」按鈕或 @我；要開啟見 docs/operations.md 4.4.1a）"))
        return Reply(annotate("\n".join(lines)), components=self._links("流程", "總表", "通知紀錄", "來源"))

    def pause(self, text: str, user_id: str = "") -> Reply:
        if not str(text).strip().isdigit() or not 1 <= int(text) <= 1440:
            raise ChatError("請給 1 到 1440 之間的分鐘數。")
        until = self.now() + dt.timedelta(minutes=int(text))
        watch_control.set_notify_pause(self.root, until)
        return Reply(f"盯盤提醒暫停到 {_when(until.isoformat())}。期間的訊號只留紀錄，恢復後不會補發。")

    def resume(self, text: str = "", user_id: str = "") -> Reply:
        watch_control.set_notify_pause(self.root, None)
        return Reply("盯盤提醒已恢復。")

    def panel(self, text: str = "", user_id: str = "") -> Reply:
        """在頻道裡放面板由 Dispatcher 處理（要知道是哪個頻道）；其他地方直接附上完整的按鈕。"""
        return Reply("點按鈕就能查：", components=discord_panel.panel_rows())

    def channels(self, text: str = "", user_id: str = "") -> Reply:
        """實際操作由 Dispatcher 處理（要知道是哪個伺服器）。"""
        raise ChatError("頻道管理要在伺服器的頻道裡用按鈕或 /頻道管理。")

    # ---- 入口 ----
    def run(self, command: Command, text: str, user_id: str, *, private: bool, where: Where = HERE) -> Reply:
        """檢查權限後執行。private＝回覆只有本人看得到（私訊，或只有本人可見的斜線回覆）。不拋例外。"""
        try:
            if command.owner_only and (not user_id or user_id != self.owner):
                raise ChatError("這個指令只有擁有者能用。")
            if command.owner_only and not private:
                raise ChatError(f"這是私人內容，請改用斜線指令 /{command.name} 或私訊我。")
            if command.asks_model and not self.may_ask(user_id):
                raise ChatError("AI 提問會產生費用，目前只開放給擁有者。查資料可以用 /報價、/個股、/公告、/研究、/隔夜重點。")
            if command.required and command.option and not str(text).strip():
                return Reply(f"要{command.title}嗎？點下面的按鈕輸入，或直接打「{command.name} {command.example}」。",
                             components=[discord_panel.row(discord_panel.button(
                                 command.title, command.name, style=discord_panel.BLUE, ask=True))])
            handler = getattr(self, command.handler)
            return handler(text, user_id=user_id, where=where) if command.placed else handler(text, user_id=user_id)
        except ChatError as exc:
            self.logger.info("%s（%s）：%s", NO_RESULT, command.name, str(exc)[:300])   # discord_problems 會整理
            return Reply(str(exc), components=discord_panel.choose(command.name, exc.choices) if exc.choices else [])
        except Exception as exc:  # noqa: BLE001 - 一則訊息出錯不能讓整個機器人停掉；細節只進日誌
            self.logger.exception("指令 %s 執行失敗", command.name)
            busy = isinstance(exc, sqlite3.OperationalError) and "lock" in str(exc).lower()
            return Reply("現在查不到。原因：別的工作正在寫資料庫。處理：請過一分鐘再試。" if busy
                         else "查詢時出錯了。原因：程式遇到沒處理過的狀況，還沒查出來。處理：完整錯誤已記在日誌，待查。")


# ---------------------------------------------------------------- Discord REST

class Rest:
    def __init__(self, token: str, logger, session=None, sleep=time.sleep):
        self._headers = {"Authorization": f"Bot {token}", "User-Agent": "DiscordBot (stock-bot, 1.0)"}
        self._session = session or requests.Session()
        self._sleep = sleep
        self.logger = logger

    def call(self, method: str, path: str, body: Any = None) -> bool:
        return self.send(method, path, body) is not None

    def send(self, method: str, path: str, body: Any = None) -> Any:
        """成功回傳回應內容（沒有內容是空字典），失敗回 None。"""
        return self.request(method, path, body)[0]

    def request(self, method: str, path: str, body: Any = None) -> tuple:
        """回傳（內容或 None, HTTP 狀態碼；沒連上是 0）。要分辨「訊息已經不在」（404）和其他失敗時用這個。

        不拋例外、日誌不記網址（互動網址裡有一次性 token）。限流與 5xx 重試一次。
        """
        for attempt in range(2):
            try:
                resp = self._session.request(method, API_BASE + path, json=body, headers=self._headers, timeout=10)
            except requests.RequestException as exc:
                self.logger.warning("Discord 連線失敗：%s", type(exc).__name__)
                return None, 0
            if resp.ok:
                try:
                    data = resp.json()
                except ValueError:
                    data = {}
                return (data if isinstance(data, (dict, list)) else {}), resp.status_code
            if attempt == 0 and (resp.status_code == 429 or resp.status_code >= 500):
                try:
                    wait = float(resp.json().get("retry_after") or 1)
                except (ValueError, TypeError, AttributeError):
                    wait = 1.0
                if wait <= 10:
                    self._sleep(wait)
                    continue
            break
        try:
            code = resp.json().get("code")
        except (ValueError, AttributeError):
            code = None
        self.logger.warning("Discord 回應 HTTP %s（代碼 %s）", resp.status_code, code)
        return None, resp.status_code


_THOUSANDS = re.compile(r"(?<![\d.,])(-?\d{5,}(?:\.\d+)?)\s*(?:新台幣)?(千元|元)")
_LONG_PERCENT = re.compile(r"(?<![\d.,])(-?\d+\.\d{3,})\s*%")


def readable_numbers(text: str) -> str:
    """回答裡的大金額換成億元（不到一億用萬元）、百分比留兩位小數。

    模型必須照抄資料原文才通得過核對，所以在核對之後、顯示之前才由程式換算，數字不會經過模型。
    """
    def money(match: "re.Match") -> str:
        yuan = float(match[1]) * (1000 if match[2] == "千元" else 1)
        if abs(yuan) < 10_000:
            return match[0]
        size, unit = (1e8, "億元") if abs(yuan) >= 1e8 else (1e4, "萬元")
        return f"{yuan / size:,.2f}".rstrip("0").rstrip(".") + f" {unit}"
    return _LONG_PERCENT.sub(lambda m: f"{float(m[1]):.2f}%", _THOUSANDS.sub(money, str(text)))


def reads_content(rest: Any) -> Optional[bool]:
    """開發者後台有沒有開 Message Content Intent（開了，討論串裡直接打字機器人才收得到內容）；問不到回 None。"""
    app = rest.send("GET", "/applications/@me")
    try:
        return bool(int(app["flags"]) & CONTENT_FLAGS)
    except (KeyError, TypeError, ValueError):
        return None


# ---------------------------------------------------------------- 收到的事件

class Dispatcher:
    """把 Discord 事件交給 Desk。查詢與 AI 提問用不同的執行緒池，慢的提問不會卡住查詢。"""

    def __init__(self, desk: Desk, rest: Rest, logger, *, pool=None, ask_pool=None):
        self.desk, self.rest, self.logger = desk, rest, logger
        self._pool = pool or ThreadPoolExecutor(4, thread_name_prefix="chat")
        self._ask_pool = ask_pool or ThreadPoolExecutor(1, thread_name_prefix="chat-ask")
        self._seen: deque = deque(maxlen=500)  # 續傳會重播事件，同一則不能回兩次
        self._busy = 0
        self._lock = threading.Lock()
        self.app_id = self.bot_id = ""
        self.talks = desk.talks
        self.panel = discord_panel.PinnedPanel(desk.root, rest, logger)
        self.channels = discord_channels.ChannelAdmin(desk.root, rest, logger, owner=desk.owner, pinned=self.panel)

    @property
    def idle(self) -> bool:
        return self._busy == 0

    def ready(self, data: dict) -> None:
        self.app_id = str((data.get("application") or {}).get("id") or "")
        self.bot_id = self.channels.bot_id = self.panel.bot_id = str((data.get("user") or {}).get("id") or "")

    def rooms(self) -> Dict[str, str]:
        """哪個頻道放哪一種面板。每次現讀：頻道管理剛建立的頻道馬上算數。"""
        return discord_channels.rooms(self.desk.root, self.desk.settings)

    def _where(self, guild: Any, channel: str, user: str) -> Where:
        if not guild:
            return Where(talk=discord_conversation.dm_key(user), direct=True)
        if self.talks.is_thread(channel):
            return Where(talk=discord_conversation.thread_key(channel), room="ask", thread=True)
        return Where(talk=discord_conversation.channel_key(channel, user), room=self.rooms().get(channel, ""))

    def _open_thread(self, data: dict, user: str, question: str, room: str) -> tuple:
        """替這一題開一個討論串，回傳（討論串 ID, 開不成時要告訴擁有者的話）；開不成時 ID 是空字串。

        AI 問答頻道本來就只有擁有者看得到，開公開討論串：頻道裡會留一行「開始了討論串」，之後好找。
        其他頻道開私人討論串：只有問的人（和伺服器管理員）看得到。
        """
        if (data.get("channel") or {}).get("type") != TEXT_CHANNEL:   # 討論串裡、語音頻道的聊天室等等：不能再開
            return "", ""
        public = room == "ask"
        needed = (PUBLIC_THREADS if public else PRIVATE_THREADS) | THREAD_SEND
        try:
            have = int(data["app_permissions"])
        except (KeyError, TypeError, ValueError):
            have = ADMIN   # Discord 沒給權限數字：直接試，被拒絕再說
        if not have & ADMIN and have & needed != needed:
            return "", NO_THREAD
        channel = str(data["channel_id"])
        body = {"name": ("💬 " + " ".join(question.split()))[:THREAD_NAME], "type": 11 if public else 12,
                "auto_archive_duration": THREAD_IDLE_MINUTES}
        if not public:
            body["invitable"] = False
        made, status = self.rest.request("POST", f"/channels/{channel}/threads", body)
        if not isinstance(made, dict) or not made.get("id"):
            return "", NO_THREAD if status == 403 else ""
        thread = str(made["id"])
        self._join(thread, user, channel)
        return thread, ""

    def _join(self, thread: str, user: str, channel: str) -> None:
        self.rest.call("PUT", f"/channels/{thread}/thread-members/{user}")   # 加進去，討論串才會出現在他的側邊欄
        self.talks.open_thread(thread, user, channel)
        self.logger.info("已開討論串 %s（頻道 %s，使用者 %s）", thread, channel, user)

    def _thread_on(self, message: dict, user: str, question: str) -> str:
        """在頻道裡 @機器人 提問：從那一則訊息開討論串。問題本來就公開，所以是公開討論串。開不成回空字串。"""
        channel = str(message["channel_id"])
        made = self.rest.send("POST", f"/channels/{channel}/messages/{message['id']}/threads", {
            "name": ("💬 " + " ".join(question.split()))[:THREAD_NAME], "auto_archive_duration": THREAD_IDLE_MINUTES})
        if not isinstance(made, dict) or not made.get("id"):
            return ""
        self._join(str(made["id"]), user, channel)
        return str(made["id"])

    def handle(self, kind: str, data: dict) -> None:
        if kind not in ("INTERACTION_CREATE", "MESSAGE_CREATE") or data.get("id") in self._seen:
            return
        self._seen.append(data.get("id"))
        (self._interaction if kind == "INTERACTION_CREATE" else self._message)(data)

    def _submit(self, command: Optional[Command], work: Callable[[], None]) -> None:
        """排進背景執行緒；command 是 None＝不是回覆誰的工作（啟動時註冊指令、整理面板）。"""
        def run():
            try:
                work()
            except Exception:  # noqa: BLE001
                self.logger.exception("回覆 Discord 失敗" if command else "背景工作失敗")
            finally:
                with self._lock:
                    self._busy -= 1
        with self._lock:
            self._busy += 1
        (self._ask_pool if command and command.asks_model else self._pool).submit(run)

    def run_soon(self, work: Callable[[], None]) -> None:
        """不在收訊執行緒上做的雜事：那條線卡住會漏掉心跳。做完之前行程不會因為要重新啟動而結束。"""
        self._submit(None, work)

    def _interaction(self, data: dict) -> None:
        body, kind = data.get("data") or {}, data.get("type")  # 2 斜線指令、3 按鈕與選單、5 輸入框送出
        if kind == 2:
            action, name = "", str(body.get("name"))
            text = str(((body.get("options") or [{}])[0]).get("value") or "")
        elif kind in (3, 5) and str(body.get("custom_id") or "").startswith(discord_channels.PREFIX + ":"):
            action, name, text = "chan", "頻道管理", ""
        elif kind in (3, 5):
            action, name, text = discord_panel.parse_click(body)
        else:
            return
        callback = f"/interactions/{data['id']}/{data['token']}/callback"
        command = BY_NAME.get(name)
        if command is None:  # 舊版面板留下的按鈕、已經拿掉的指令：講清楚，不要讓 Discord 顯示「互動失敗」
            self.rest.call("POST", callback, {"type": 4, "data": {"flags": EPHEMERAL, "content": STALE_BUTTON}})
            return
        user = str(((data.get("member") or {}).get("user") or data.get("user") or {}).get("id") or "")
        channel = str(data.get("channel_id") or "")
        allowed = (not command.owner_only or user == self.desk.owner) and (
            not command.asks_model or self.desk.may_ask(user))
        managing = command.handler == "channels" and allowed and bool(data.get("guild_id"))
        form = self.channels.form(data) if managing else None
        if form:
            self.rest.call("POST", callback, {"type": 9, "data": form})
            return
        if allowed and command.option and (action == "open" or action == "cmd" and command.required and not text):
            self.rest.call("POST", callback, {"type": 9, "data": discord_panel.modal(command)})
            return
        where = self._where(data.get("guild_id"), channel, user)
        asking = command.asks_model and allowed and bool(text.strip())
        # 從按鈕來的一律只有點的人看得到，釘選面板的頻道才不會被結果洗掉。
        # AI 問答在私訊和討論串裡要留在畫面上才接得下去；在頻道裡先只給本人看，答案放進討論串。
        hidden = not (where.direct or where.thread) if asking else (
            bool(action) or command.owner_only or command.handler == "help" or command.asks_model)
        # Discord 要求 3 秒內回應，所以先說「處理中」（在收訊執行緒直接送，不排隊），內容算好再補上
        if not self.rest.call("POST", callback, {"type": 5, "data": {"flags": EPHEMERAL} if hidden else {}}):
            return
        self.logger.info("%s %s（使用者 %s）", "面板" if action else "指令", command.name, user)
        original = f"/webhooks/{self.app_id}/{data['token']}/messages/@original"

        def work():
            if managing:
                self.rest.call("PATCH", original, self.channels.respond(data))
                return
            if command.handler == "panel" and allowed and data.get("guild_id"):
                reply = Reply(self.panel.place(channel, self.rooms().get(channel, ""))
                              or "放不上去：我在這個頻道沒有傳送訊息的權限。")
            elif asking and hidden and not self.desk.ask_blocked():
                reply = self._ask_in_thread(data, command, text, user, where, original)
                if reply is None:
                    return
            else:
                reply = self.desk.run(command, text, user, private=hidden, where=where)
            self.rest.call("PATCH", original, reply.body())
        self._submit(command, work)

    @contextmanager
    def _typing(self, channel: str):
        """回答算好之前，讓對話一直顯示「正在輸入」：Discord 的這個提示十秒就會消失。"""
        done = threading.Event()

        def keep() -> None:
            while not done.wait(TYPING_SECONDS):
                self.rest.call("POST", f"/channels/{channel}/typing")
        self.rest.call("POST", f"/channels/{channel}/typing")
        threading.Thread(target=keep, daemon=True).start()
        try:
            yield
        finally:
            done.set()

    def _ask_in_thread(self, data: dict, command: Command, text: str, user: str, where: Where,
                       original: str) -> Optional[Reply]:
        """在頻道裡提問：開討論串、把回答貼進去，原地只留一行指路。回傳 None＝已經處理完。

        開不了討論串、或貼不進去時，回傳要留在原地的回答（只有本人看得到）。
        """
        thread, note = self._open_thread(data, user, text, where.room)
        if not thread:
            reply = self.desk.run(command, text, user, private=True, where=where)
            if note and user == self.desk.owner:
                reply.text += note
            return reply
        self.rest.call("PATCH", original, {"content": f"已開討論串 <#{thread}>，回答會出現在裡面。",
                                           "allowed_mentions": {"parse": []}})
        inside = Where(talk=discord_conversation.thread_key(thread), room="ask", thread=True)
        with self._typing(thread):
            reply = self.desk.run(command, text, user, private=True, where=inside)
        return None if self.rest.call("POST", f"/channels/{thread}/messages", reply.body()) else reply

    def _message(self, data: dict) -> None:
        author = data.get("author") or {}
        if author.get("bot") or data.get("webhook_id") or data.get("type") not in (None, 0, 19):  # 一般訊息與回覆
            return
        direct = not data.get("guild_id")
        user, channel = str(author.get("id") or ""), str(data["channel_id"])
        # 只看內文有沒有真的寫 @機器人：回覆機器人的訊息會自動帶提及，不能每則都當成提問
        mention = re.compile(rf"<@!?{re.escape(self.bot_id)}>") if self.bot_id else None
        content = str(data.get("content") or "")
        mentioned = bool(mention and mention.search(content))
        # 沒有 @ 的伺服器訊息只看一種：機器人自己開的 AI 討論串裡、有提問權限的人打的字（後台開了 Message Content
        # 才收得到內容）。其他頻道的訊息一律不看、不記錄。
        typed = (not direct and not mentioned and bool(content.strip()) and self.talks.is_thread(channel)
                 and self.desk.may_ask(user))
        if not (direct or mentioned or typed):
            return
        command, text = parse_text(mention.sub(" ", content) if mention else content)
        where = self._where(data.get("guild_id"), channel, user)
        self.logger.info("%s → %s（使用者 %s）", "私訊" if direct else "討論串" if typed else "提及", command.name, user)

        asking = (command.asks_model and bool(text.strip()) and not direct and not where.thread
                  and self.desk.may_ask(user))

        def work():
            thread = self._thread_on(data, user, text) if asking and not self.desk.ask_blocked() else ""
            if thread:
                inside = Where(talk=discord_conversation.thread_key(thread), room="ask", thread=True)
                with self._typing(thread):
                    answer = self.desk.run(command, text, user, private=False, where=inside).body()
                if self.rest.call("POST", f"/channels/{thread}/messages", answer):
                    return
                answer["message_reference"] = {"message_id": data["id"], "fail_if_not_exists": False}
                self.rest.call("POST", f"/channels/{channel}/messages", answer)   # 貼不進討論串：不能丟掉已付費的回答
                return
            with self._typing(channel):
                body = self.desk.run(command, text, user, private=direct, where=where).body()
            body["message_reference"] = {"message_id": data["id"], "fail_if_not_exists": False}
            self.rest.call("POST", f"/channels/{channel}/messages", body)
        self._submit(command, work)


# ---------------------------------------------------------------- Gateway 連線

class FatalGatewayError(RuntimeError):
    """重連也不會好的錯誤（token 無效之類）。"""


class Gateway:
    """Discord Gateway v10：心跳、斷線續傳、重新登入。連線物件可以在測試裡換掉。"""

    def __init__(self, token: str, on_event: Callable[[str, dict], None], logger, *,
                 connect: Optional[Callable[[str], Any]] = None, clock=time.monotonic, sleep=time.sleep,
                 intents: int = INTENTS, on_beat: Optional[Callable[[], None]] = None):
        self._token, self._on_event, self.logger = token, on_event, logger
        self._connect = connect or self._open
        self._clock, self._sleep = clock, sleep
        self.intents = intents
        self._on_beat = on_beat          # 每次心跳有回音時呼叫：連線真的還活著
        self.session_id = self.resume_url = ""
        self.seq: Optional[int] = None

    @staticmethod
    def _open(url: str):
        from websockets.sync.client import connect
        return connect(url, open_timeout=20, close_timeout=5, max_size=None)

    def _forget(self) -> None:
        self.session_id, self.resume_url, self.seq = "", "", None

    def run(self, should_stop: Callable[[], bool]) -> None:
        failures = 0
        while not should_stop():
            started = self._clock()
            try:
                self._session(should_stop)
            except FatalGatewayError:
                raise
            except Exception as exc:  # noqa: BLE001 - 網路問題：退避後重連
                self.logger.warning("Discord 連線中斷：%s", type(exc).__name__)
            if should_stop():
                return
            failures = 0 if self._clock() - started > 60 else failures + 1
            # 上限約 4 分鐘：Discord 一天只准登入 1,000 次，超過會重設 token
            self._sleep(2 ** min(failures, 8) + random.random())

    def _session(self, should_stop: Callable[[], bool]) -> None:
        from websockets.exceptions import ConnectionClosed
        ws = self._connect((self.resume_url or GATEWAY_URL) + GATEWAY_QUERY)
        try:
            hello = json.loads(ws.recv(timeout=20))
            interval = float(hello["d"]["heartbeat_interval"]) / 1000
            if self.session_id:
                self._send(ws, 6, {"token": self._token, "session_id": self.session_id, "seq": self.seq})
            else:
                self._send(ws, 2, {"token": self._token, "intents": self.intents, "properties": {
                    "os": "windows", "browser": "stock-bot", "device": "stock-bot"}})
            next_beat, acked = self._clock() + interval * random.random(), True
            while not should_stop():
                now = self._clock()
                if now >= next_beat:
                    if not acked:  # 上一次心跳沒有回音：連線其實已經死了
                        self.logger.warning("Discord 心跳沒有回應，重新連線")
                        return
                    self._send(ws, 1, self.seq)
                    next_beat, acked = now + interval, False
                try:
                    raw = ws.recv(timeout=max(0.05, min(5.0, next_beat - self._clock())))
                except TimeoutError:
                    continue
                event = json.loads(raw)
                op, data = event.get("op"), event.get("d")
                if event.get("s") is not None:
                    self.seq = event["s"]
                if op == 11:
                    acked = True
                    if self._on_beat:
                        self._on_beat()
                elif op == 1:
                    self._send(ws, 1, self.seq)
                elif op == 7:
                    return
                elif op == 9:
                    if not data:
                        self._forget()
                    self._sleep(1 + 4 * random.random())
                    return
                elif op == 0:
                    if event.get("t") == "READY":
                        self.session_id = data["session_id"]
                        self.resume_url = data.get("resume_gateway_url") or ""
                    self._on_event(event.get("t") or "", data or {})
        except ConnectionClosed as exc:
            code = exc.rcvd.code if exc.rcvd else None
            if code == CONTENT_DENIED and self.intents & MESSAGE_CONTENT:
                # 後台把 Message Content 關掉了（或旗標和實際不一致）：少了它只是討論串不能直接打字，不該整個停掉
                self.intents &= ~MESSAGE_CONTENT
                self._forget()
                self.logger.warning("Discord 不允許讀取訊息內容，改用不需要這項權限的方式連線")
                self._on_event("CONTENT_DENIED", {})
                return
            if code in FATAL_CLOSE:
                raise FatalGatewayError(f"Discord 拒絕連線（{code}）：{FATAL_CLOSE[code]}") from None
            if code in NEW_SESSION_CLOSE:
                self._forget()
            self.logger.info("Discord 關閉連線（代碼 %s），重新連線", code)
        finally:
            try:
                ws.close(4000)  # 1000／1001 會讓 session 失效，不能續傳
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _send(ws, op: int, data: Any) -> None:
        ws.send(json.dumps({"op": op, "d": data}))


# ---------------------------------------------------------------- 執行

def code_stamp(root: Path) -> tuple:
    """程式檔與 .env 的指紋（只看修改時間，不讀內容）；變了就該用新的重新啟動。"""
    files = [*Path(__file__).resolve().parent.glob("*.py"), Path(root) / ".env"]
    out = []
    for path in sorted(files):
        try:
            out.append((path.name, path.stat().st_mtime_ns))
        except OSError:
            continue
    return tuple(out)


def serve(root: Path, settings: Any, *, max_hours: float, logger) -> int:
    lock = ProcessLock(root / "data" / "discord_chat" / ".lock")
    if not lock.acquire():
        print(busy_message("discord_chat", lock))
        return 0
    status_path = root / discord_panel.STATUS_REL
    status: Dict[str, Any] = {"online": False, "pid": os.getpid(),
                              "started_at": now_tw().isoformat(timespec="seconds")}
    written = [0.0]

    def beat(force: bool = False) -> None:
        """把連線狀態寫進檔案（最多每分鐘一次）。別的行程靠它知道機器人在不在線上。"""
        now = time.monotonic()
        if not force and now - written[0] < STATUS_SECONDS:
            return
        written[0] = now
        try:
            atomic_json(status_path, {**status, "beat_at": now_tw().isoformat(timespec="seconds")})
        except OSError:
            logger.warning("連線狀態寫不進去", exc_info=True)

    beat(force=True)   # 還沒連上也先寫：一直連不上時，系統檢查才看得出來（見 bot.notify_audit.chat_problem）
    try:
        rest = Rest(settings.discord_bot_token.strip(), logger)
        desk = Desk(root, settings, logger=logger)
        dispatcher = Dispatcher(desk, rest, logger)
        removed = desk.talks.prune()
        if removed:
            logger.info("清掉 %d 段超過 %d 天沒動的對話紀錄", removed, discord_conversation.KEEP_DAYS)
        desk.reads_content = bool(reads_content(rest))
        status["reads_messages"] = desk.reads_content
        logger.info("討論串裡直接打字：%s", "收得到（後台已開 Message Content Intent）" if desk.reads_content
                    else "收不到（後台沒開 Message Content Intent），改用「繼續問」按鈕或 @機器人")
        stamp, deadline = code_stamp(root), time.monotonic() + max_hours * 3600
        checked = [time.monotonic(), False]
        content = [time.monotonic(), False, False]   # [上次查後台開關的時間, 開關變了要重新啟動, 連線時被 Discord 拒絕過]

        def check_content() -> None:
            current = reads_content(rest)
            # 被拒絕過就不再因為「後台說有開」而重新啟動：不然會每十分鐘重啟一次，每次都被拒絕
            if current is None or current == desk.reads_content or content[1] or content[2]:
                return
            content[1] = True
            logger.info("後台的 Message Content 開關變了，手上的回覆做完就重新啟動")

        def should_stop() -> bool:
            now = time.monotonic()
            if now - checked[0] >= 30:
                changed = code_stamp(root) != stamp
                if changed and not checked[1]:
                    logger.info("程式或 .env 有變更，手上的回覆做完就重新啟動")
                checked[:] = [now, changed]
            if now - content[0] >= CONTENT_CHECK_SECONDS:
                content[0] = now   # 另開執行緒問：收訊這條線卡住會漏掉心跳
                threading.Thread(target=check_content, daemon=True).start()
            return dispatcher.idle and (checked[1] or content[1] or now >= deadline)

        def on_event(kind: str, data: dict) -> None:
            if kind == "READY":
                dispatcher.ready(data)
                logger.info("Discord 已連線（伺服器 %d 個）", len(data.get("guilds") or []))
                status.update(online=True, guilds=len(data.get("guilds") or []))
                beat(force=True)

                def furnish() -> None:
                    if rest.call("PUT", f"/applications/{dispatcher.app_id}/commands", command_payload()):
                        logger.info("斜線指令已註冊 %d 個", len(COMMANDS))
                    dispatcher.panel.refresh(dispatcher.rooms())
                dispatcher.run_soon(furnish)
            elif kind == "RESUMED":
                logger.info("Discord 已續傳")
                beat(force=True)
            elif kind == "CONTENT_DENIED":
                desk.reads_content = status["reads_messages"] = False
                content[2] = True
            else:
                dispatcher.handle(kind, data)

        intents = INTENTS | (MESSAGE_CONTENT if desk.reads_content else 0)
        try:
            Gateway(settings.discord_bot_token.strip(), on_event, logger, intents=intents, on_beat=beat).run(should_stop)
        except FatalGatewayError as exc:
            logger.error("%s", exc)
            print(exc)
            return 1
        return 0
    finally:
        status["online"] = False   # 正常結束：通知先不要附按鈕，等新的行程連上
        beat(force=True)
        lock.release()


def main(argv: Optional[Sequence[str]] = None) -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(prog="python -m bot.discord_chat", description="Discord 聊天室互動")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--max-hours", type=float, default=12.0, help="跑這麼久後正常結束，由排程器重新啟動")
    parser.add_argument("--preview", metavar="訊息", help="不連 Discord，只印出這則訊息會得到的回答（以擁有者身分）")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    from bot.config import Settings
    settings = Settings(_env_file=str(root / ".env"))  # type: ignore[call-arg]
    with log_root(root):
        logger = get_logger("discord_chat")
        if args.preview is not None:
            desk = Desk(root, settings, logger=logger)
            command, text = parse_text(args.preview)
            body = desk.run(command, text, desk.owner, private=True).body()
            print(body["content"])
            labels = [item.get("label") or item.get("placeholder") for r in body["components"] for item in r["components"]]
            if labels:
                print("按鈕：" + "、".join(labels))
            if body["embeds"]:
                print(json.dumps(body["embeds"], ensure_ascii=False, indent=1))
            return 0
        if not settings.discord_bot_token.strip():
            print("Discord 未設定（DISCORD_BOT_TOKEN 為空），不啟動")
            return 0
        return serve(root, settings, max_hours=args.max_hours, logger=logger)


if __name__ == "__main__":
    raise SystemExit(main())
