"""下跌原因（規則文件二之 4）：消息查詢介面與模型摘要。結果只記錄，不影響進不進場。

- 消息查詢介面 ``NewsLookup``：``lookup(symbol, at) -> {"status", "items", "sources"}``。
  ``status``：``available``（每個來源都查得到）、``partial``（有來源不可用）、``unavailable``。
  重大訊息（MOPS）由 #133 的 ``bot.material_news`` 收進資料庫，這裡只查不抓（``material_news_lookup``）；
  資料表不存在、從沒收過、或查詢失敗時 ``material_news`` 是「資料不可用」，不會讓模擬盤中斷。
  本機 RSS 存檔（``data/news/rss_<日期>.json``）可以先用：只看當下已經收到的（``first_seen_at`` ≤ 查詢時間），
  重播過去的日子不會偷看後來才出現的新聞。
- 模型摘要 ``ReasonSummarizer``：一檔一天一次、全市場類一天一次、每天最多 30 次呼叫、結果快取在檔案；
  預設關閉。測試一律用假的用戶端。
"""
from __future__ import annotations

import datetime as dt
import json
import re
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from bot.daytrade_paper import rules
from bot.runtime_state import atomic_json, read_json

BEARISH_TYPES = ("財報／營收", "公司治理或違規", "產業或政策", "籌碼或處置", "沒有找到")
MARKET_KEY = "_market"
MaterialLookup = Callable[[str, dt.datetime], dict]


def material_news_unavailable(symbol: str, at: dt.datetime) -> dict:
    """重大訊息的預設實作：資料不可用。"""
    return {"status": "unavailable", "items": []}


def _naive(text: str) -> Optional[dt.datetime]:
    """ISO 時間字串轉成沒有時區的台灣時間；看不懂回 None。"""
    try:
        value = dt.datetime.fromisoformat(str(text).strip())
    except ValueError:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(dt.timezone(dt.timedelta(hours=8)))
    return value.replace(tzinfo=None)


def material_news_lookup(root: Path, prev_session: str, *, db_path: Optional[Path] = None) -> MaterialLookup:
    """把 #133 的 ``material_news_since_prev_close`` 包成重大訊息查詢（只讀資料庫、不連網）。

    - 起算點要和模擬盤的前一個交易日一致：#133 的函式只會跳過週末，所以把 ``prev_session`` 與查詢日
      之間的日子都當成休市日傳進去。
    - 只回查詢當下已經收到的（``first_seen_at`` ≤ 查詢時間）；之後才回補進來的不算，重播時不會偷看。
    - ``unavailable``：這段期間沒有任何公告，而且即時來源從沒收過、或上一次成功收集早於起算點
      （分不出「沒有公告」與「沒有在收」）。查詢丟例外時由 ``LocalNews`` 記成 ``error``。
    """
    root = Path(root)
    prev_day = dt.date.fromisoformat(prev_session)

    def lookup(symbol: str, at: dt.datetime) -> dict:
        from bot.material_news import material_news_since_prev_close

        moment = at.replace(tzinfo=None) if at.tzinfo is None else _naive(at.isoformat())
        holidays = [prev_day + dt.timedelta(days=n) for n in range(1, max((moment.date() - prev_day).days, 1))]
        check = material_news_since_prev_close(symbol, moment, root=root, db_path=db_path, holidays=holidays)
        items, late = [], 0
        for row in check.items:
            seen = _naive(row.get("first_seen_at") or "")
            if seen is not None and seen > moment:
                late += 1
                continue
            items.append({"title": str(row.get("subject") or ""), "url": "",
                          "seen": str(row.get("first_seen_at") or "")[:19],
                          "announced_at": str(row.get("announced_at") or ""),
                          "clause": str(row.get("clause") or "")})
        collected, start = _naive(check.last_collected_at or ""), _naive(check.window_start)
        covered = collected is not None and start is not None and collected >= start
        return {"status": "available" if items or covered else "unavailable", "items": items,
                "last_collected_at": check.last_collected_at, "late_items": late}

    return lookup


class LocalNews:
    """當天或前一個交易日收盤後的消息：本機 RSS 存檔 + 重大訊息介面（沒給就是不可用）。"""

    def __init__(self, root: Path, prev_session: str, *, material: MaterialLookup = material_news_unavailable,
                 reload_seconds: float = 60.0):
        self.root, self.prev_session = Path(root), prev_session
        self.material = material
        self.reload_seconds = reload_seconds
        self._cache: Dict[str, tuple] = {}

    def _day_items(self, day: str) -> Optional[List[dict]]:
        path = self.root / "data" / "news" / f"rss_{day}.json"
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return None
        cached = self._cache.get(day)
        if cached and cached[0] == mtime:
            return cached[1]
        data = read_json(path, {})
        items = data.get("items") if isinstance(data, dict) else None
        rows = []
        for item in items if isinstance(items, list) else []:
            tickers = item.get("related_tickers")
            if isinstance(tickers, str):
                try:
                    tickers = json.loads(tickers)
                except ValueError:
                    tickers = []
            rows.append({"title": str(item.get("title") or ""), "url": str(item.get("url") or ""),
                         "feed": str(item.get("feed") or ""), "stance": str(item.get("stance") or ""),
                         "seen": str(item.get("first_seen_at") or item.get("published_at") or "")[:19],
                         "tickers": [str(t) for t in tickers] if isinstance(tickers, list) else []})
        self._cache[day] = (mtime, rows)
        return rows

    def _recent(self, at: dt.datetime) -> tuple:
        """前一個交易日收盤（13:30）之後、查詢時間之前收到的全部 RSS 項目。"""
        start = f"{self.prev_session}T13:30:00"
        stop = at.replace(tzinfo=None).isoformat()[:19]
        rows, available = [], False
        day = dt.date.fromisoformat(self.prev_session)
        while day <= at.date():
            items = self._day_items(day.isoformat())
            if items is not None:
                available = True
                rows.extend(i for i in items if start <= i["seen"] <= stop)
            day += dt.timedelta(days=1)
        return rows, available

    def __call__(self, symbol: str, at: dt.datetime) -> dict:
        rows, rss_ok = self._recent(at)
        items = [{"source": "rss", "title": i["title"], "url": i["url"], "seen": i["seen"]}
                 for i in rows if symbol in i["tickers"]]
        try:
            material = self.material(symbol, at) or {}
        except Exception as exc:  # noqa: BLE001
            material = {"status": "error", "items": [], "error": type(exc).__name__}
        for item in material.get("items") or []:
            items.append({"source": "material_news", **item})
        sources = {"rss": "available" if rss_ok else "unavailable",
                   "material_news": str(material.get("status") or "unavailable")}
        ok = [v == "available" for v in sources.values()]
        return {"status": "available" if all(ok) else "partial" if any(ok) else "unavailable",
                "items": items, "sources": sources}

    def headlines(self, at: dt.datetime, limit: int = 40) -> List[dict]:
        """全市場類的素材：這段時間最新的標題（官媒立場的不放）。"""
        rows, _ = self._recent(at)
        rows = [i for i in rows if not i["stance"]]
        rows.sort(key=lambda i: i["seen"], reverse=True)
        return [{"source": "rss", "title": i["title"], "url": i["url"], "seen": i["seen"]} for i in rows[:limit]]


def build_prompt(trigger: dict, items: List[dict], *, market: bool) -> str:
    reason = trigger.get("reason") or {}
    subject = "台股大盤今天盤中普遍下跌" if market else f"台股 {trigger['symbol']} 今天盤中大跌"
    lines = [
        f"{subject}（{trigger['date']}，觸發時間 {str(trigger['triggered_at'])[11:19]}）。"
        "請只根據下面列出的資料，判斷下跌的原因。沒有足夠資料就照實回答「沒有找到」，不要猜。", "",
        f"- 名單內跌 3% 以上的比例：{reason.get('market_share')}"
        f"（{reason.get('market_down')}／{reason.get('market_symbols')} 檔）"]
    if not market:
        lines += [f"- 相對前一日收盤 {trigger.get('prev_close')}，觸發時成交價 {trigger.get('tick_price')}",
                  f"- 產業：{reason.get('industry') or '不明'}，同產業跌 3% 以上的比例：{reason.get('industry_share')}"
                  f"（{reason.get('industry_down')}／{reason.get('industry_symbols')} 檔）",
                  f"- 注意／處置：{'、'.join(reason.get('alerts') or []) or '沒有'}"]
    lines += ["", "資料："]
    lines += [f"{n}. {i.get('title', '')}｜{i.get('url', '')}｜{i.get('seen') or i.get('date') or ''}"
              for n, i in enumerate(items, 1)]
    lines += ["", "只回一個 JSON 物件，第一個字元是 {、最後一個是 }，不要用 ``` 包住。欄位：",
              '{"reason": "原因一句話", "source_url": "最主要的一則消息連結，沒有就空字串", '
              '"bearish_type": "' + "｜".join(BEARISH_TYPES) + ' 其中一個"}']
    return "\n".join(lines)


def parse_reply(text: str) -> Optional[dict]:
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(cleaned[start:end + 1])
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    kind = str(data.get("bearish_type") or "").strip()
    return {"reason": str(data.get("reason") or "").strip()[:300],
            "source_url": str(data.get("source_url") or "").strip()[:500],
            "bearish_type": kind if kind in BEARISH_TYPES else "沒有找到",
            "bearish_type_raw": kind}


class ReasonSummarizer:
    """模型摘要的快取與每日上限。``client`` 要有 ``generate(prompt) -> (text, metadata)``。

    一個觸發呼叫一次 ``summarize``；同一檔（或全市場）當天第二次直接回快取。失敗的呼叫也算一次、
    也快取（一檔一天只查一次）；超過上限的記成 ``not_queried``，不補查。
    """

    def __init__(self, path: Path, date: str, *, client: Any = None, enabled: bool = False,
                 news: Optional[LocalNews] = None, daily_calls: int = rules.MODEL_DAILY_CALLS):
        self.path, self.date = Path(path), date
        self.client, self.enabled, self.news, self.daily_calls = client, bool(enabled), news, int(daily_calls)
        self._guard = threading.Lock()
        saved = read_json(self.path, {})
        ok = isinstance(saved, dict) and saved.get("date") == date
        self.calls: int = int(saved.get("calls", 0)) if ok else 0
        self.items: Dict[str, dict] = dict(saved.get("items") or {}) if ok else {}

    def _save(self) -> None:
        atomic_json(self.path, {"date": self.date, "calls": self.calls, "daily_calls": self.daily_calls,
                                "items": self.items})

    def get(self, trigger: dict) -> Optional[dict]:
        market = (trigger.get("reason") or {}).get("category") == "market"
        return self.items.get(MARKET_KEY if market else trigger["symbol"])

    def summarize(self, trigger: dict) -> dict:
        market = (trigger.get("reason") or {}).get("category") == "market"
        key = MARKET_KEY if market else trigger["symbol"]
        with self._guard:
            if key in self.items:
                return self.items[key]
            if not self.enabled or self.client is None:
                return {"status": "disabled"}            # 不快取：之後打開了還可以查
            at = dt.datetime.fromisoformat(trigger["triggered_at"])
            if market:
                items = self.news.headlines(at) if self.news is not None else []
            else:
                items = list((trigger.get("reason") or {}).get("news_items") or [])
            base = {"key": key, "first_trigger": trigger["id"], "requested_at": trigger["triggered_at"],
                    "material_items": len(items)}
            if self.calls >= self.daily_calls:
                result = {**base, "status": "not_queried", "note": f"當天已達 {self.daily_calls} 次上限"}
            elif not items and not (trigger.get("reason") or {}).get("alerts"):
                # 沒有任何素材可以給模型讀：不花這一次呼叫，照實記成沒有素材
                result = {**base, "status": "no_material"}
            else:
                self.calls += 1
                self.items[key] = {**base, "status": "pending"}
                self._save()                             # 先記帳再呼叫：中途當掉也不會重複計費地重查
                try:
                    text, metadata = self.client.generate(build_prompt(trigger, items, market=market))
                except Exception as exc:  # noqa: BLE001
                    text, metadata = "", {"error": type(exc).__name__}
                parsed = parse_reply(text)
                usage = {k: metadata.get(k) for k in ("model", "latency_ms", "usage", "error") if k in metadata}
                if parsed is None:
                    result = {**base, "status": "error", "call": self.calls, **usage,
                              "error": metadata.get("error") or "回覆不是約定的 JSON"}
                else:
                    result = {**base, "status": "ok", "call": self.calls, **parsed, **usage}
            self.items[key] = result
            self._save()
            return result
