"""Discord 聊天室互動：按鈕面板（`bot.discord_panel`）、斜線指令、@機器人提問、私訊提問。通知（單向）在 `bot.discord_notify`。

常駐行程，由排程器的 `discord_chat` 工作托管（有 `DISCORD_BOT_TOKEN` 才排）：

    python -m bot.discord_chat                      # 連上 Discord 開始回應
    python -m bot.discord_chat --preview "報價 2330"   # 不連 Discord，只在本機印出回答（以擁有者身分）

誰能用什麼：
- 查詢指令（報價、個股、公告、研究、隔夜重點）：頻道裡的人都能用，只讀本機已有的資料，不呼叫付費模型。
- AI 提問（`/問`、@機器人、私訊）：會呼叫付費模型，只開放擁有者（`DISCORD_USER_ID` 的第一個人）與
  `DISCORD_ASK_USER_IDS` 裡的人，全部合計每天最多 `DISCORD_ASK_DAILY_LIMIT` 次（預設 0＝不限）。
- 私人內容（庫存、系統狀態、暫停通知）：只有擁有者，而且在頻道裡只能用斜線指令，回覆只有本人看得到。

只讀資料與控制檔，不登入券商、不下單。不需要 Discord 的 Message Content 特權：
按鈕、斜線指令、私訊與有 @機器人的訊息，Discord 本來就會把內容給機器人。

行程自己會在程式檔或 `.env` 改變後（閒置時）正常結束，排程器一分鐘內用新的重新啟動。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import random
import re
import sqlite3
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

import requests

from bot import discord_channels, discord_panel, watch_control
from bot.discord_notify import API_BASE, parse_ids
from bot.process_lock import ProcessLock, busy_message
from bot.runtime_state import atomic_json, read_json
from bot.utils import configure_utf8_stdio, get_logger, log_root, now_tw

GATEWAY_URL = "wss://gateway.discord.gg"
GATEWAY_QUERY = "/?v=10&encoding=json"
INTENTS = (1 << 0) | (1 << 9) | (1 << 12)  # GUILDS、GUILD_MESSAGES、DIRECT_MESSAGES；都不是特權
FATAL_CLOSE = {4004: "token 無效", 4010: "shard 設定錯誤", 4011: "需要分 shard", 4012: "API 版本錯誤",
               4013: "intents 錯誤", 4014: "要求了沒開放的特權 intents"}
NEW_SESSION_CLOSE = {4007, 4009}  # 不能續傳，要重新登入
MAX_TEXT = 1900                    # Discord 單則 2000 字，留一點給截斷符號
EPHEMERAL = 64                     # 只有下指令的人看得到
SYMBOL = re.compile(r"^\d{4,6}[A-Za-z]?$")
RESEARCH_LOOKBACK_DAYS = 45        # 研究報告最多往回找幾天
DISCLAIMER = "資料整理，不是買賣建議。"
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
            asks_model=True, title="問 AI", example="台積電最近月營收成長多少"),
    Command("庫存", "券商庫存快照（只有你看得到）", "holdings", owner_only=True),
    Command("狀態", "排程與資料狀態（只有你看得到）", "status", owner_only=True),
    Command("暫停通知", "暫停盯盤提醒（只有你能用）", "pause", "分鐘", "1 到 1440", owner_only=True, integer=True,
            title="暫停盯盤提醒", example="60"),
    Command("恢復通知", "恢復盯盤提醒（只有你能用）", "resume", owner_only=True),
    Command("面板", "把按鈕面板放到這個頻道並釘選（只有你能用）", "panel", owner_only=True),
    Command("頻道管理", "建立、改名、刪除機器人自己的頻道（只有你能用）", "channels", owner_only=True),
    Command("說明", "可以做什麼、怎麼用，附按鈕", "help"),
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
                 now: Callable[[], dt.datetime] = now_tw, logger=None):
        self.root = Path(root)
        self.settings = settings
        self._quotes = quotes
        self._engine = engine or self._build_engine
        self.now = now
        self.logger = logger or get_logger("discord_chat")
        self._quote_lock = threading.Lock()

    # ---- 共用 ----
    def rows(self, sql: str, args: Sequence = ()) -> List[sqlite3.Row]:
        path = self.root / "data" / "stock.db"
        if not path.exists():
            raise ChatError("找不到本機資料庫，現在查不到資料。")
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
                raise ChatError(f"找不到「{text[:40]}」，請改用股票代號。")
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
        if "金融" in industry or "保險" in industry:
            raise ChatError(FINANCIAL_NOTE)
        base = self.root / "data" / "daily_research"
        today = self.now().date()
        for back in range(RESEARCH_LOOKBACK_DAYS):
            day = (today - dt.timedelta(days=back)).isoformat()
            report = read_json(base / day / "verified" / "reports" / f"{symbol}.json", {})
            if isinstance(report, dict) and report.get("summary"):
                break
        else:
            raise ChatError(f"最近 {RESEARCH_LOOKBACK_DAYS} 天沒有 {symbol} {name} 的研究報告。")
        embed = {"title": f"研究報告｜{symbol} {name}".strip(), "description": str(report["summary"])[:3500],
                 "footer": {"text": f"產生於 {_when(report.get('generated_at'))}（台灣時間）｜"
                                    f"數字來自官方資料，文字由模型整理｜{DISCLAIMER}"}}
        limits = [str(x) for x in report.get("limitations") or []]
        if limits:
            embed["fields"] = [{"name": "資料限制", "value": "\n".join(f"・{x[:180]}" for x in limits[:5])[:1000]}]
        return Reply(embeds=[embed], components=discord_panel.follow_ups("研究", symbol))

    def overnight(self, text: str = "", user_id: str = "") -> Reply:
        brief = read_json(self.root / "data" / "overnight_brief" / "latest.json", {})
        if not isinstance(brief, dict) or not brief.get("date"):
            raise ChatError("還沒有隔夜重點。")
        from bot.overnight_brief_rich import build_embed
        old = brief["date"] != self.now().date().isoformat()
        return Reply(f"今天還沒有新的隔夜重點，這是 {brief['date']} 的。" if old else "", [build_embed(brief)])

    def help(self, text: str = "", user_id: str = "") -> Reply:
        owner = user_id == self.owner
        lines = ["**最快的方法：點下面的按鈕**，需要股票時會跳出輸入框，填代號或名稱都可以。", "",
                 "**或是私訊我、在頻道 @我**，像聊天一樣打字：",
                 "・`2330` → 個股整理", "・`報價 2330 2317` → 一次看多檔現價"]
        if self.may_ask(user_id):
            lines.append(f"・`{BY_NAME['問'].example}` → AI 用本機資料回答（會用到付費模型）{self._left_note()}")
        lines += ["", "**也有斜線指令**（打 / 就會列出來）："]
        for c in COMMANDS:
            if c.handler == "help" or c.owner_only and not owner or c.asks_model and not self.may_ask(user_id):
                continue
            lines.append(f"・/{c.name}{f' {c.example}' if c.example else ''}：{c.description}")
        return Reply("\n".join(lines), components=discord_panel.panel_rows())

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
        atomic_json(self._usage_path, {"date": self.now().date().isoformat(), "asks": self._asked_today() + 1})

    def _build_engine(self):
        from bot.ask import AskEngine
        from bot.llm_analyzer import DEFAULT_MODEL, GeminiClient
        settings = self.settings
        if settings.discord_ask_claude_model.strip():
            settings = settings.model_copy(update={"claude_api_model": settings.discord_ask_claude_model.strip()})
        client = GeminiClient(api_key=settings.gemini_api_key, model=settings.gemini_model or DEFAULT_MODEL,
                              settings=settings, root=self.root) if settings.llm_enabled else None
        return AskEngine(root=self.root, client=client)

    def ask(self, text: str, user_id: str = "") -> Reply:
        question = text.strip()[:300]
        if not question:
            raise ChatError("請在指令後面寫下問題。")
        if not self.settings.llm_enabled:
            raise ChatError("模型沒有設定，現在不能提問；查詢指令仍可使用。")
        self._spend_ask()
        engine = self._engine()
        try:
            result = engine.ask(question, scope_type="user", scope_id=f"discord:{user_id}")
        finally:
            engine.close()
        lines = [f"> {question}", result.answer]
        if result.status != "answered":
            reasons = "；".join(str(e) for e in result.verification.errors)[:300]
            lines.append(f"（沒有通過資料核對，所以不給答案{('：' + reasons) if reasons else ''}）")
        ticker = str(getattr(result.plan, "ticker", "") or "")
        if ticker:
            known = self.rows("SELECT industry FROM stock_info WHERE symbol = ?", (ticker,))
            if known and ("金融" in known[0]["industry"] or "保險" in known[0]["industry"]):
                lines.append("⚠️ 金融保險業的季報欄位正在修正，上面若有季報數字請先不要採用。")
        for c in result.citations[:4]:
            when = f"（{c['as_of']}）" if c.get("as_of") else ""
            lines.append(f"來源：{c['title'][:80]}{when}" + (f" <{c['url']}>" if c.get("url") else ""))
        lines.append(f"{self._left_note()}{DISCLAIMER}")
        return Reply("\n".join(lines))

    # ---- 只有擁有者 ----
    def holdings(self, text: str = "", user_id: str = "") -> Reply:
        snapshot = read_json(self.root / "data" / "smile_watch" / "holdings.json", {})
        if not isinstance(snapshot, dict) or "holdings" not in snapshot:
            raise ChatError("還沒有庫存快照（盯盤執行過才會有）。")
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
            raise ChatError("讀不到排程器狀態。")
        beat = _when(status.get("heartbeat_at"))
        try:
            age = (self.now() - dt.datetime.fromisoformat(status["heartbeat_at"])).total_seconds()
        except (KeyError, TypeError, ValueError):
            age = float("inf")
        lines = [f"**系統狀態**\n排程器：{'正常' if age <= 600 else '⚠️ 可能停了'}（最後心跳 {beat}）"]
        jobs = {k: v for k, v in (status.get("jobs") or {}).items() if isinstance(v, dict)}
        running = [k for k, v in jobs.items() if v.get("state") == "running" and k != "discord_chat"]
        lines.append("執行中：" + ("、".join(running) or "沒有"))
        recent = (self.now() - dt.timedelta(days=14)).isoformat()
        bad = [f"・{k}：{v['state']}（{_when(v.get('finished_at'))}）{str(v.get('error') or '')[:100]}"
               for k, v in jobs.items() if v.get("state") in {"failed", "timed_out", "blocked", "partial"}
               and str(v.get("finished_at") or "") >= recent]
        lines += (["有問題的工作："] + bad[:8]) if bad else ["沒有失敗的工作。"]
        daily = read_json(self.root / "data" / "daily_research" / self.now().date().isoformat() / "status.json", {})
        if isinstance(daily, dict) and daily.get("requested"):
            lines.append(f"今天的研究：完成 {daily.get('completed') or 0}／{daily['requested']} 檔；資料收集"
                         f"{'完成' if daily.get('collection_complete') else '未完成'}")
        paused = watch_control.notify_paused_until(self.root, self.now())
        lines.append(f"盯盤提醒：{f'暫停到 {_when(paused.isoformat())}' if paused else '開啟'}")
        return Reply("\n".join(lines))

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
        """在頻道裡放面板由 Dispatcher 處理（要知道是哪個頻道）；其他地方直接附上同樣的按鈕。"""
        return Reply("點按鈕就能查：", components=discord_panel.panel_rows())

    def channels(self, text: str = "", user_id: str = "") -> Reply:
        """實際操作由 Dispatcher 處理（要知道是哪個伺服器）。"""
        raise ChatError("頻道管理要在伺服器的頻道裡用按鈕或 /頻道管理。")

    # ---- 入口 ----
    def run(self, command: Command, text: str, user_id: str, *, private: bool) -> Reply:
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
            return getattr(self, command.handler)(text, user_id=user_id)
        except ChatError as exc:
            return Reply(str(exc), components=discord_panel.choose(command.name, exc.choices) if exc.choices else [])
        except Exception as exc:  # noqa: BLE001 - 一則訊息出錯不能讓整個機器人停掉；細節只進日誌
            self.logger.exception("指令 %s 執行失敗", command.name)
            busy = isinstance(exc, sqlite3.OperationalError) and "lock" in str(exc).lower()
            return Reply("資料庫正在忙，請過一分鐘再試。" if busy else "查詢時出錯了，細節已記在日誌。")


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
        """成功回傳回應內容（沒有內容是空字典），失敗回 None。不拋例外、日誌不記網址（互動網址裡有一次性 token）。限流與 5xx 重試一次。"""
        for attempt in range(2):
            try:
                resp = self._session.request(method, API_BASE + path, json=body, headers=self._headers, timeout=10)
            except requests.RequestException as exc:
                self.logger.warning("Discord 連線失敗：%s", type(exc).__name__)
                return None
            if resp.ok:
                try:
                    data = resp.json()
                except ValueError:
                    data = {}
                return data if isinstance(data, (dict, list)) else {}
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
        self.panel = discord_panel.PinnedPanel(desk.root, rest, logger)
        self.channels = discord_channels.ChannelAdmin(desk.root, rest, logger, owner=desk.owner, pinned=self.panel)

    @property
    def idle(self) -> bool:
        return self._busy == 0

    def ready(self, data: dict) -> None:
        self.app_id = str((data.get("application") or {}).get("id") or "")
        self.bot_id = self.channels.bot_id = str((data.get("user") or {}).get("id") or "")

    def handle(self, kind: str, data: dict) -> None:
        if kind not in ("INTERACTION_CREATE", "MESSAGE_CREATE") or data.get("id") in self._seen:
            return
        self._seen.append(data.get("id"))
        (self._interaction if kind == "INTERACTION_CREATE" else self._message)(data)

    def _submit(self, command: Command, work: Callable[[], None]) -> None:
        def run():
            try:
                work()
            except Exception:  # noqa: BLE001
                self.logger.exception("回覆 Discord 失敗")
            finally:
                with self._lock:
                    self._busy -= 1
        with self._lock:
            self._busy += 1
        (self._ask_pool if command.asks_model else self._pool).submit(run)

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
        command = BY_NAME.get(name)
        if command is None:
            return
        user = str(((data.get("member") or {}).get("user") or data.get("user") or {}).get("id") or "")
        allowed = (not command.owner_only or user == self.desk.owner) and (
            not command.asks_model or self.desk.may_ask(user))
        managing = command.handler == "channels" and allowed and bool(data.get("guild_id"))
        form = self.channels.form(data) if managing else None
        if form:
            self.rest.call("POST", f"/interactions/{data['id']}/{data['token']}/callback", {"type": 9, "data": form})
            return
        if allowed and command.option and (action == "open" or action == "cmd" and command.required and not text):
            self.rest.call("POST", f"/interactions/{data['id']}/{data['token']}/callback",
                           {"type": 9, "data": discord_panel.modal(command)})
            return
        # 從按鈕來的一律只有點的人看得到，釘選面板的頻道才不會被結果洗掉
        hidden = bool(action) or command.owner_only or command.handler == "help" or (
            command.asks_model and not self.desk.may_ask(user))
        # Discord 要求 3 秒內回應，所以先說「處理中」（在收訊執行緒直接送，不排隊），內容算好再補上
        if not self.rest.call("POST", f"/interactions/{data['id']}/{data['token']}/callback",
                              {"type": 5, "data": {"flags": EPHEMERAL} if hidden else {}}):
            return
        self.logger.info("%s %s（使用者 %s）", "面板" if action else "指令", command.name, user)

        def work():
            if managing:
                self.rest.call("PATCH", f"/webhooks/{self.app_id}/{data['token']}/messages/@original",
                               self.channels.respond(data))
                return
            if command.handler == "panel" and allowed and data.get("guild_id"):
                reply = Reply(self.panel.place(str(data["channel_id"]))
                              or "放不上去：我在這個頻道沒有傳送訊息的權限。")
            else:
                reply = self.desk.run(command, text, user, private=hidden)
            self.rest.call("PATCH", f"/webhooks/{self.app_id}/{data['token']}/messages/@original", reply.body())
        self._submit(command, work)

    def _message(self, data: dict) -> None:
        author = data.get("author") or {}
        if author.get("bot") or data.get("webhook_id"):
            return
        direct = not data.get("guild_id")
        # 只看內文有沒有真的寫 @機器人：回覆機器人的訊息會自動帶提及，不能每則都當成提問
        mention = re.compile(rf"<@!?{re.escape(self.bot_id)}>") if self.bot_id else None
        content = str(data.get("content") or "")
        if not direct and not (mention and mention.search(content)):
            return
        command, text = parse_text(mention.sub(" ", content) if mention else content)
        user, channel = str(author.get("id") or ""), data["channel_id"]
        self.logger.info("%s → %s（使用者 %s）", "私訊" if direct else "提及", command.name, user)

        def work():
            self.rest.call("POST", f"/channels/{channel}/typing")
            body = self.desk.run(command, text, user, private=direct).body()
            body["message_reference"] = {"message_id": data["id"], "fail_if_not_exists": False}
            self.rest.call("POST", f"/channels/{channel}/messages", body)
        self._submit(command, work)


# ---------------------------------------------------------------- Gateway 連線

class FatalGatewayError(RuntimeError):
    """重連也不會好的錯誤（token 無效之類）。"""


class Gateway:
    """Discord Gateway v10：心跳、斷線續傳、重新登入。連線物件可以在測試裡換掉。"""

    def __init__(self, token: str, on_event: Callable[[str, dict], None], logger, *,
                 connect: Optional[Callable[[str], Any]] = None, clock=time.monotonic, sleep=time.sleep):
        self._token, self._on_event, self.logger = token, on_event, logger
        self._connect = connect or self._open
        self._clock, self._sleep = clock, sleep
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
                self._send(ws, 2, {"token": self._token, "intents": INTENTS, "properties": {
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
    try:
        rest = Rest(settings.discord_bot_token.strip(), logger)
        dispatcher = Dispatcher(Desk(root, settings, logger=logger), rest, logger)
        stamp, deadline = code_stamp(root), time.monotonic() + max_hours * 3600
        checked = [time.monotonic(), False]

        def should_stop() -> bool:
            now = time.monotonic()
            if now - checked[0] >= 30:
                changed = code_stamp(root) != stamp
                if changed and not checked[1]:
                    logger.info("程式或 .env 有變更，手上的回覆做完就重新啟動")
                checked[:] = [now, changed]
            return dispatcher.idle and (checked[1] or now >= deadline)

        def on_event(kind: str, data: dict) -> None:
            if kind == "READY":
                dispatcher.ready(data)
                logger.info("Discord 已連線（伺服器 %d 個）", len(data.get("guilds") or []))
                if rest.call("PUT", f"/applications/{dispatcher.app_id}/commands", command_payload()):
                    logger.info("斜線指令已註冊 %d 個", len(COMMANDS))
                dispatcher.panel.refresh((parse_ids(settings.discord_channel_ids) or [""])[0])
            elif kind == "RESUMED":
                logger.info("Discord 已續傳")
            else:
                dispatcher.handle(kind, data)

        try:
            Gateway(settings.discord_bot_token.strip(), on_event, logger).run(should_stop)
        except FatalGatewayError as exc:
            logger.error("%s", exc)
            print(exc)
            return 1
        return 0
    finally:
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
