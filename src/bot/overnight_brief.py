"""美股隔夜重點的資料產生端：美股行情 + 隔夜美國新聞候選清單，寫成 JSON。

用法：python -m bot.overnight_brief --root <路徑> --slot morning|preopen [--no-notify]

規則篩選在這裡；模型摘要由 `bot.overnight_brief_summary` 產生（main 會接上），沒接上時
summary.status 為 pending_model，模型不可用時為 unavailable 並在 note 寫明原因。當天已有成功的摘要就沿用。
Discord 送圖文卡片與走勢圖（`bot.overnight_brief_rich`），Telegram 送長版文字，本機通知維持短版。
輸出：data/overnight_brief/<date>.json 與 latest.json（結構給顯示端讀，欄位名不可改）。

API 新聞：main 先跑 API_NEWS_COLLECTORS 的收集器（失敗只記警告），build_brief 再把
data/news/api_<來源>_<日期>.json 併入視窗候選；缺口偵測只看 RSS。
"""
from __future__ import annotations

import argparse
import datetime as dt
import importlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable, Optional

from bot.rss_archive import archive_path
from bot.runtime_state import atomic_json, read_json
from bot.smile_sentiment import _parse_ts, _read_day
from bot.utils import configure_utf8_stdio, get_logger, now_tw
from bot.web_search import OFFICIAL_STANCE

SUMMARY_PENDING_NOTE = "模型摘要尚未接上（模型額度恢復後才會有）"
MAX_CANDIDATES = 40
SIMILARITY = 0.4
STALE_ARCHIVE_MINUTES = 90
BRIEF_INDICES = ("^GSPC", "^IXIC", "^DJI", "^SOX", "^VIX")
# 行情缺漏的警告最多列幾個名稱，其餘只寫總數
MISSING_QUOTE_NAMES_SHOWN = 4
MISSING_QUOTES_PREFIX = "美股行情缺少："
_MISSING_NOTE_RE = re.compile(r"^(index|stock) (\S+) 抓不到$")

# 隔夜重點產生前要先跑的 API 新聞收集器：來源名 -> 模組（須有 collect(root, *, now) -> dict）。
# 其他來源接線時各加一行。
API_NEWS_COLLECTORS: dict = {
    "finnhub": "bot.free_sources.collect_finnhub",
}
API_NEWS_RE = re.compile(r"^api_([a-z0-9]+)_(\d{4}-\d{2}-\d{2})\.json$")
COLLECT_WARN_STATUSES = frozenset({"error", "partial", "quota_exceeded", "failed"})

STOPWORDS = frozenset({
    "that", "with", "from", "this", "says", "said", "after", "over", "will", "have",
    "amid", "into", "about", "stock", "stocks", "shares", "company", "their", "than",
    "more", "what", "were", "been", "could", "would", "your", "news", "report",
})

TOPIC_KEYWORDS = {
    "半導體": ["semiconductor", "chip", "chips", "chipmaker", "foundry", "TSMC", "Nvidia",
               "AMD", "Micron", "ASML", "Broadcom"],
    "AI": ["AI", "artificial intelligence", "data center", "datacenter"],
    "聯準會與利率": ["Fed", "Federal Reserve", "rate cut", "rate hike", "interest rate", "Powell",
                "Warsh", "Treasury yield", "inflation", "CPI", "jobs report", "payrolls"],
    "關稅與貿易": ["tariff", "tariffs", "trade war", "export control", "export controls",
               "sanction", "sanctions"],
    "台灣": ["Taiwan", "Taiwanese"],
    "大盤": ["S&P 500", "Nasdaq", "Dow", "Wall Street", "selloff", "sell-off", "rally"],
}
_TOPIC_RE = {
    topic: re.compile(
        "|".join(rf"(?<![A-Za-z0-9]){re.escape(k)}(?![A-Za-z0-9])" for k in words), re.IGNORECASE)
    for topic, words in TOPIC_KEYWORDS.items()
}


def previous_weekday(d: dt.date) -> dt.date:
    """嚴格早於 d 的最近一個平日。"""
    d -= dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


def window_start(now: dt.datetime) -> dt.datetime:
    prev = previous_weekday(now.date())
    return dt.datetime.combine(prev, dt.time(21, 0), tzinfo=now.tzinfo)


def _tokens(title: str) -> frozenset:
    words = re.findall(r"[a-z]+", str(title).lower())
    return frozenset(w for w in words if len(w) >= 4 and w not in STOPWORDS)


def _jaccard(a: frozenset, b: frozenset) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _read_archives(root: Path, start: dt.datetime, now: dt.datetime):
    """讀 start 那天到 now 那天的存檔，回傳 (全部項目, 最新 collected_at)。"""
    rows: list = []
    collected: list = []
    day = start.date()
    while day <= now.date():
        data = _read_day(archive_path(root, day.isoformat()))
        day += dt.timedelta(days=1)
        if data is None:
            continue
        if data.get("collected_at"):
            collected.append(str(data["collected_at"]))
        items = data.get("items")
        if isinstance(items, list):
            rows.extend(i for i in items if isinstance(i, dict))
    parsed = [(_parse_ts(c, now.tzinfo), c) for c in collected]
    parsed = [p for p in parsed if p[0] is not None]
    latest = max(parsed, key=lambda p: p[0]) if parsed else None
    return rows, latest


def read_api_news(root: Path, start: dt.datetime, now: dt.datetime):
    """讀 start 那天到 now 那天的 data/news/api_<來源>_<日期>.json。

    回傳 (全部項目, {來源: {"files": [檔名], "items": 筆數}})；損毀或非 list 的檔視為空。
    """
    news_dir = Path(root) / "data" / "news"
    days = set()
    day = start.date()
    while day <= now.date():
        days.add(day.isoformat())
        day += dt.timedelta(days=1)
    rows: list = []
    sources: dict = {}
    try:
        paths = sorted(news_dir.iterdir())
    except OSError:
        return rows, sources
    for path in paths:
        m = API_NEWS_RE.match(path.name)
        if not m or m.group(2) not in days:
            continue
        src = sources.setdefault(m.group(1), {"files": [], "items": 0})
        src["files"].append(path.name)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, list):
            continue
        items = [i for i in data if isinstance(i, dict)]
        src["items"] += len(items)
        rows.extend(items)
    return rows, sources


def _source_key(item: dict) -> str:
    """算「幾個來源」用：API 新聞以發布者（source 欄）計，RSS 以 feed 計。

    Finnhub 的 feed 是查詢代號（finnhub:NVDA、finnhub:AMD），同一發布者在多檔查詢出現不能算多個來源。
    """
    publisher = str(item.get("source") or "").strip()
    return f"publisher:{publisher.lower()}" if publisher else str(item.get("feed") or "")


def _source_of(item: dict) -> str:
    return str(item.get("feed") or "").split(":", 1)[0]


def run_api_collectors(root: Path, now: dt.datetime, collectors: Optional[dict] = None) -> dict:
    """依序跑收集器；任何例外都吞掉並記成 {"status": "failed"}，回傳 {來源: 摘要}。"""
    from bot.free_sources.base import redact

    results: dict = {}
    for name, module in (API_NEWS_COLLECTORS if collectors is None else collectors).items():
        try:
            fn = module if callable(module) else importlib.import_module(module).collect
            summary = fn(Path(root), now=now)
            results[name] = summary if isinstance(summary, dict) else {"status": "failed",
                                                                       "error": "回傳不是 dict"}
        except Exception as exc:  # noqa: BLE001 - 收集失敗不能讓隔夜重點失敗
            results[name] = {"status": "failed", "error": redact(f"{type(exc).__name__}: {exc}")}
    return results


_KIND_TEXT = {"network": "連不上對方網站", "http_error": "對方網站回應錯誤", "rate_limited": "查詢太頻繁被限流",
              "quota_exhausted": "用量已達上限", "auth": "金鑰沒有被接受", "forbidden": "對方網站拒絕查詢"}


def _collect_warning(name: str, summary: dict) -> Optional[str]:
    status = str(summary.get("status") or "")
    if status not in COLLECT_WARN_STATUSES:
        return None
    errors = summary.get("errors") or {}
    detail = summary.get("error") or "、".join(sorted(errors))
    kinds = {_KIND_TEXT.get(str(text).split(":", 1)[0]) for text in errors.values()} - {None}
    if detail and kinds and not summary.get("error"):
        detail += f"（{'、'.join(sorted(kinds))}）"
    label = {"partial": "部分失敗", "quota_exceeded": "用量已達上限"}.get(status, "失敗")
    return f"{name} 新聞收集{label}" + (f"：{detail}" if detail else "") + "，隔夜重點只用已有的資料"


def _item_ts(item: dict, tz) -> Optional[dt.datetime]:
    return _parse_ts(item.get("published_at") or item.get("first_seen_at"), tz)


def _window_us_items(rows, start: dt.datetime, now: dt.datetime) -> list:
    """美國、非官媒、時間落在視窗內、依 url 去重；回傳 [(ts, item)] 依時間由舊到新。"""
    seen: set = set()
    out: list = []
    for item in rows:
        if item.get("region") != "us" or item.get("stance") == OFFICIAL_STANCE:
            continue
        ts = _item_ts(item, now.tzinfo)
        if ts is None or ts < start or ts > now + dt.timedelta(hours=1):
            continue
        key = item.get("url") or item.get("title")
        if key in seen:
            continue
        seen.add(key)
        out.append((ts, item))
    out.sort(key=lambda p: p[0])
    return out


def build_candidates(items: list) -> list:
    """items 為 [(ts, item)]（由舊到新）；同一件事歸群後打分，回傳前 MAX_CANDIDATES 群。"""
    groups: list = []  # 每群 {"seed": tokens, "members": [(ts, item)]}
    for ts, item in items:
        toks = _tokens(item.get("title", ""))
        for g in groups:
            if _jaccard(toks, g["seed"]) >= SIMILARITY:
                g["members"].append((ts, item))
                break
        else:
            groups.append({"seed": toks, "members": [(ts, item)]})
    out: list = []
    for g in groups:
        members = g["members"]  # 已依時間由舊到新，第一則最早
        ts0, rep = members[0]
        feeds = sorted({str(i.get("feed", "")) for _, i in members if i.get("feed")})
        n_sources = len({k for _, i in members for k in [_source_key(i)] if k})
        tickers = sorted({t for _, i in members for t in (i.get("related_tickers") or [])})
        us_tickers = sorted({str(t) for _, i in members for t in (i.get("us_tickers") or [])})
        text = " ".join(str(i.get("title", "")) for _, i in members)
        topics = [name for name, rx in _TOPIC_RE.items() if rx.search(text)]
        score = 2 * n_sources + (2 if tickers else 0) + (1 if topics else 0)
        out.append((score, ts0, {
            "title": rep.get("title", ""), "url": rep.get("url", ""), "feed": rep.get("feed", ""),
            # 各來源的時區不同（API 新聞是 UTC），統一成中原標準時間
            "published_at": ts0.astimezone(now_tw().tzinfo).isoformat(timespec="seconds"),
            "desc": rep.get("desc", ""), "feeds": feeds, "source_count": n_sources,
            "related_tickers": tickers, "us_tickers": us_tickers, "topics": topics,
            "score": score,
        }))
    out.sort(key=lambda p: p[1], reverse=True)       # 同分：新的在前
    out.sort(key=lambda p: p[0], reverse=True)       # 穩定排序，分數高的在前
    return [c for _, _, c in out[:MAX_CANDIDATES]]


def detect_gaps(rows, start: dt.datetime, now: dt.datetime):
    """以 first_seen_at 數每個完整整點小時的新項目；連續 >= 2 小時為 0 記一個缺口。"""
    hour = start.replace(minute=0, second=0, microsecond=0)
    if hour < start:
        hour += dt.timedelta(hours=1)
    last_full = now.replace(minute=0, second=0, microsecond=0)  # 此刻所在小時尚未結束
    counts: dict = {}
    for item in rows:
        ts = _parse_ts(item.get("first_seen_at"), now.tzinfo)
        if ts is None:
            continue
        h = ts.replace(minute=0, second=0, microsecond=0)
        counts[h] = counts.get(h, 0) + 1
    gaps: list = []
    warnings: list = []
    run_start = None
    run_len = 0

    def close(run_end):
        if run_start is not None and run_len >= 2:
            gaps.append({"start": run_start.isoformat(), "end": run_end.isoformat()})
            warnings.append(
                f"{run_start:%m-%d %H}:00～{run_end:%H}:00 沒有收到任何新項目，"
                "電腦可能關機或睡眠，這段時間的新聞可能有缺")

    while hour + dt.timedelta(hours=1) <= last_full:
        if counts.get(hour, 0) == 0:
            if run_len == 0:
                run_start = hour
            run_len += 1
        else:
            close(hour)
            run_start, run_len = None, 0
        hour += dt.timedelta(hours=1)
    close(hour)
    return gaps, warnings


def _quote_row(q: Any, extra: tuple = ()) -> dict:
    row = {"symbol": q.symbol, "name": q.name, "price": q.price,
           "pct_change": q.pct_change, "source_date": q.source_date}
    for k in extra:
        row[k] = getattr(q, k, "")
    return row


def _missing_quotes(snap: Any) -> list:
    """從 snap.notes（market_macro 寫的「index／stock <代號> 抓不到」）找出隔夜重點會顯示、這次卻沒抓到的名稱。"""
    from bot.market_macro import DEFAULT_INDICES, DEFAULT_STOCKS

    names = {row[0]: row[1] for row in list(DEFAULT_INDICES) + list(DEFAULT_STOCKS)}
    out: list = []
    for note in getattr(snap, "notes", None) or []:
        m = _MISSING_NOTE_RE.match(str(note))
        if not m:
            continue
        kind, sym = m.groups()
        if kind == "index" and sym not in BRIEF_INDICES:  # 例如加權指數：隔夜重點不顯示
            continue
        if sym in snap.indices or sym in snap.stocks:
            continue
        name = names.get(sym, sym)
        if name not in out:
            out.append(name)
    return out


def missing_quotes_warning(names: list) -> str:
    if not names:
        return ""
    shown = "、".join(names[:MISSING_QUOTE_NAMES_SHOWN])
    more = f" 等 {len(names)} 項" if len(names) > MISSING_QUOTE_NAMES_SHOWN else ""
    return f"{MISSING_QUOTES_PREFIX}{shown}{more}（來源沒有給最新收盤，通知上會少這幾行）"


def _market_section(macro_loader: Callable, now: dt.datetime, expected_date: str):
    warnings: list = []
    market = {"status": "ok", "error": "", "fetched_at": "", "usdtwd": None,
              "indices": [], "stocks": [], "adr_premiums": [], "missing": []}
    try:
        snap = macro_loader()
        market["fetched_at"] = snap.fetched_at
        market["usdtwd"] = snap.usdtwd
        market["indices"] = [_quote_row(snap.indices[s]) for s in BRIEF_INDICES if s in snap.indices]
        market["stocks"] = [_quote_row(q, ("parent_tw_ticker",)) for q in snap.stocks.values()]
        market["adr_premiums"] = [
            {"adr_symbol": a.adr_symbol, "tw_ticker": a.tw_ticker,
             "premium_pct": a.premium_pct, "temporal_status": a.temporal_status}
            for a in snap.adr_premiums]
        if not market["indices"]:
            raise RuntimeError("沒有拿到任何美股指數")
        market["missing"] = _missing_quotes(snap)  # 警告由 build_brief 排在其他警告之後
        # 同一則裡混進前一天的漲跌幅會被當成昨晚的（2026-12-23 的 S&P 500 與道瓊仍是 12-21）：不顯示。
        # VIX 在部分美股休市日仍有報價，不拿它當最新日期。
        latest = max((r["source_date"] for r in market["indices"] + market["stocks"]
                      if r["symbol"] != "^VIX"), default="")
        for group in ("indices", "stocks"):
            market["missing"] += [r["name"] for r in market[group] if r["source_date"] < latest]
            market[group] = [r for r in market[group] if r["source_date"] >= latest]
        gspc = snap.indices.get("^GSPC")
        if gspc is not None and gspc.source_date != expected_date:
            warnings.append(
                f"美股行情的日期是 {gspc.source_date}，不是預期的 {expected_date}，"
                "可能不是最新收盤（美股休市時屬正常）")
    except Exception as exc:  # noqa: BLE001 - 行情失敗不能讓整個工作失敗
        market["status"] = "unavailable"
        market["error"] = f"{type(exc).__name__}: {exc}"
        warnings.append(f"行情取得失敗：{market['error']}")
    return market, warnings


def _pct(row: dict) -> str:
    return f"{row['pct_change']:+.2f}%"


REMOTE_CHANNELS = ("telegram", "discord")


def notification_text(brief: dict) -> str:
    """第一行標題，其餘為內文。"""
    lines = [f"美股隔夜重點（{brief['date'][5:]}）"]
    market = brief["market"]
    rows = {r["symbol"]: r for r in market["indices"] + market["stocks"]}
    parts = [f"{label} {_pct(rows[sym])}"
             for sym, label in (("^GSPC", "S&P 500"), ("^IXIC", "NASDAQ"),
                                ("^SOX", "費半"), ("TSM", "台積電 ADR")) if sym in rows]
    lines.append("、".join(parts) if market["status"] == "ok" and parts else "行情暫時取不到")
    night = brief.get("night_futures") or {}
    front = night.get("front") or {}
    if night.get("status") == "ok" and front.get("pct_change") is not None:
        lines.append(f"台指期夜盤 {front['last']:,.0f}（{front['pct_change']:+.2f}%，"
                     f"低 {front['low']:,.0f}）" if front.get("low") is not None else
                     f"台指期夜盤 {front['last']:,.0f}（{front['pct_change']:+.2f}%）")
    summary = brief["summary"]
    points = summary.get("points") or []
    if points:
        first = points[0]
        lines.append(str(summary.get("headline") or "")
                     or (str(first.get("text", first)) if isinstance(first, dict) else str(first)))
    elif summary.get("status") in ("unavailable", "failed") and summary.get("note"):
        lines.append(f"模型摘要沒有產生：{summary['note']}")
    else:
        n = len(brief["news"]["candidates"])
        lines.append(f"模型摘要尚未可用；候選新聞 {n} 則，詳見系統匣或儀表板")
    if brief["warnings"]:
        lines.append(f"注意：{brief['warnings'][0]}")
    return "\n".join(lines)


CORRECTION_PCT = 0.5  # 漲跌幅和已送出的差到幾個百分點就算送錯


def quote_corrections(sent: Any, market: dict, expected_date: str) -> list:
    """比對先前那次與這次的漲跌幅，回傳 [{name, old, new}]。

    同一天重抓後數字變了（來源補上漏掉的日線，或上次還是前一天的行情），表示先前送出的是錯的。
    日期晚於 expected_date 的是新一天的盤中價，不是更正。
    """
    if not isinstance(sent, dict) or sent.get("status") != "ok" or market["status"] != "ok":
        return []
    before = {r.get("symbol"): r for r in (sent.get("indices") or []) + (sent.get("stocks") or [])}
    out = []
    for row in market["indices"] + market["stocks"]:
        old = (before.get(row["symbol"]) or {}).get("pct_change")
        if old is not None and row["source_date"] <= expected_date and abs(old - row["pct_change"]) >= CORRECTION_PCT:
            out.append({"name": row["name"], "old": round(old, 2), "new": round(row["pct_change"], 2)})
    return out


def correction_text(brief: dict) -> str:
    lines = [f"更正｜美股隔夜重點（{brief['date'][5:]}）", "先前那則的漲跌幅有誤，請以這則為準："]
    lines += [f"- {c['name']}：{c['old']:+.2f}% → {c['new']:+.2f}%" for c in brief["correction"]["quotes"]]
    summary = brief["summary"]
    if summary.get("status") == "ok" and summary.get("headline"):
        lines.append(f"重寫後的摘要：{summary['headline']}")
    else:
        lines.append("先前的文字摘要是照錯的數字寫的，請忽略。")
    return "\n".join(lines)


US_SENTIMENT_NO_DATA = "無資料"
US_SENTIMENT_NOTE = "Marketaux 個股隔夜情緒，分數由 Marketaux 計算、方法不透明，僅供參考，不進交易規則"


def _sentiment_display(row: dict) -> str:
    avg = row.get("avg")
    if row.get("status") != "ok" or not isinstance(avg, (int, float)) or isinstance(avg, bool):
        return US_SENTIMENT_NO_DATA
    return (f"{avg:+.2f}（{int(row.get('count') or 0)} 則："
            f"正 {int(row.get('positive') or 0)}／負 {int(row.get('negative') or 0)}）")


def us_sentiment_section(root: Path, day: dt.date) -> dict:
    """讀 data/news/marketaux_sentiment_<日期>.json；沒有檔或代號無資料時標「無資料」，不以 0 分代替。"""
    path = Path(root) / "data" / "news" / f"marketaux_sentiment_{day.isoformat()}.json"
    data = read_json(path, None)
    out = {"status": "missing", "source": "marketaux", "published_after": "", "note": US_SENTIMENT_NOTE,
           "rows": []}
    if not isinstance(data, dict) or not isinstance(data.get("symbols"), dict):
        return out
    rows = []
    for sym, row in data["symbols"].items():
        row = row if isinstance(row, dict) else {}
        ok = row.get("status") == "ok" and isinstance(row.get("avg"), (int, float))
        rows.append({
            "symbol": str(sym), "status": "ok" if ok else str(row.get("status") or "no_data"),
            "avg": float(row["avg"]) if ok else None, "count": int(row.get("count") or 0),
            "positive": int(row.get("positive") or 0), "negative": int(row.get("negative") or 0),
            "neutral": int(row.get("neutral") or 0), "display": _sentiment_display(row),
        })
    out.update(status="ok" if any(r["status"] == "ok" for r in rows) else "no_data",
               published_after=str(data.get("published_after") or ""), rows=rows)
    return out


def build_brief(root: Path, *, now: dt.datetime, slot: str, macro_loader=None, notifier=None,
                notify: bool = True, summarize=None, collect_results: Optional[dict] = None,
                telegram_notifier=None, night_loader=None, discord_notifier=None,
                trend_loader=None) -> dict:
    root = Path(root)
    # 只有正式路徑（沒注入本機通知器）才從設定建立 Telegram 與 Discord；測試注入本機假通知器時不會連網
    default_telegram = notifier is None
    # 夜盤同理：只有行情也走正式路徑（沒注入 macro_loader）時才連 TAIFEX
    default_night = macro_loader is None and night_loader is None
    start = window_start(now)
    expected_date = previous_weekday(now.date()).isoformat()
    warnings: list = []

    rows, latest = _read_archives(root, start, now)
    rss_in_window = _window_us_items(rows, start, now)
    api_rows, api_files = read_api_news(root, start, now)
    in_window = _window_us_items(rows + api_rows, start, now)  # RSS 在前，同 url 以 RSS 為準
    rss_ids = {id(i) for _, i in rss_in_window}
    api_in_window = [i for _, i in in_window if id(i) not in rss_ids]
    api_sources: dict = {}
    for name in sorted(set(api_files) | set(collect_results or {})):
        api_sources[name] = {
            "items_in_window": sum(1 for i in api_in_window if _source_of(i) == name),
            "files": api_files.get(name, {}).get("files", []),
            "collect": (collect_results or {}).get(name),
        }
    for name, summary in (collect_results or {}).items():
        msg = _collect_warning(name, summary) if isinstance(summary, dict) else None
        if msg:
            warnings.append(msg)
    gaps, gap_warnings = detect_gaps(rows, start, now)  # 只看 RSS
    warnings += gap_warnings
    collected_at = latest[1] if latest else ""
    if latest is None:
        warnings.append("找不到任何 RSS 存檔，新聞可能完全沒有收到")
    elif now - latest[0] > dt.timedelta(minutes=STALE_ARCHIVE_MINUTES):
        warnings.append(f"RSS 存檔最後更新於 {collected_at}，已超過 {STALE_ARCHIVE_MINUTES} 分鐘，新聞可能不是最新")
    if not in_window:
        warnings.append("視窗內沒有任何美國新聞項目")

    if macro_loader is None:
        from bot.market_macro import fetch_macro_snapshot

        def macro_loader():
            return fetch_macro_snapshot(root=root, force_refresh=True)
    market, market_warnings = _market_section(macro_loader, now, expected_date)
    warnings += market_warnings
    if trend_loader is not None and market["status"] == "ok":
        try:  # 走勢圖用的近一個月收盤；抓不到只是少一張圖
            market["trend"] = trend_loader() or {}
        except Exception:  # noqa: BLE001
            market["trend"] = {}

    from bot import night_futures
    from bot.trading_calendar import previous_session

    if night_loader is None and default_night:
        def night_loader():
            return night_futures.fetch_night_futures(root=root, now=now)
    if night_loader is not None:
        night, night_warnings = night_futures.brief_section(
            night_loader, expected_session_date=previous_session(root, now.date()).isoformat())
        warnings += night_warnings
    else:
        night = {"status": "skipped", "error": "", "fetched_at": "", "spot_close": None,
                 "front": None}
    # 部分行情缺漏：排在所有既有警告之後。本機通知的「注意」只顯示第一則，不搶掉更重要的
    missing_warning = missing_quotes_warning(market.get("missing") or [])
    if missing_warning:
        warnings.append(missing_warning)

    day = now.date().isoformat()
    out_dir = root / "data" / "overnight_brief"
    existing = read_json(out_dir / f"{day}.json", {})
    if not isinstance(existing, dict):
        existing = {}
    at = now.isoformat(timespec="seconds")
    from bot.trading_calendar import is_market_closed, next_session
    tw_closed = is_market_closed(root, now.date())
    brief = {
        "date": day,
        "generated_at": at,
        "slot": slot,
        # 台股今天休市時標出來：2027-01-01 那則沒寫休市，還提醒「留意 2330 開盤」
        "tw_closed": tw_closed,
        "tw_next_session": next_session(root, now.date()).isoformat() if tw_closed else "",
        "runs": list(existing.get("runs") or []) + [{"slot": slot, "at": at}],
        "window": {"start": start.isoformat(), "end": now.isoformat(timespec="seconds")},
        "market": market,
        "night_futures": night,
        "news": {
            "items_in_window": len(in_window),
            "rss_items_in_window": len(rss_in_window),
            "api_items_in_window": len(api_in_window),
            "api_sources": api_sources,
            "feeds_in_window": len({i.get("feed") for _, i in in_window if i.get("feed")}),
            "archive_collected_at": collected_at,
            "gaps": gaps,
            "candidates": build_candidates(in_window),
        },
        "us_sentiment": us_sentiment_section(root, now.date()),
        "summary": {"status": "pending_model", "points": [], "model": "", "generated_at": "",
                    "note": SUMMARY_PENDING_NOTE},
        "warnings": warnings,
        "notified_at": str(existing.get("notified_at") or ""),
        "summary_notified_at": str(existing.get("summary_notified_at") or ""),
        # 各頻道送出的結果（ok／failed／skipped）；notified_at 只代表「至少一個頻道送出」
        "notify_results": dict(existing.get("notify_results") or {}),
        "summary_notify_results": dict(existing.get("summary_notify_results") or {}),
    }
    previous = existing.get("summary")
    corrections = quote_corrections(existing.get("market"), market, expected_date)
    earlier_correction = existing.get("correction") if isinstance(existing.get("correction"), dict) else {}
    brief["correction"] = {"quotes": corrections, "results": {}} if corrections else earlier_correction
    if (isinstance(previous, dict) and previous.get("status") == "ok" and previous.get("points")
            and not corrections):
        brief["summary"] = previous  # 當天已有成功的摘要就沿用，不再花一次模型額度
    elif summarize is not None:
        try:
            brief["summary"] = summarize(brief)
        except Exception as exc:  # noqa: BLE001
            brief["summary"] = {"status": "failed", "points": [], "model": "", "generated_at": "",
                                "note": f"{type(exc).__name__}: {exc}"}

    from bot import overnight_brief_rich as rich

    has_summary = rich.summary_ok(brief)
    # morning 整個沒跑（08:00～08:49 電腦沒開）：preopen 這次當成第一則來發。
    # morning 有跑過（不論送出成功或失敗）就不走這條路，交給下面的補送邏輯。
    morning_ran = any(isinstance(r, dict) and r.get("slot") == "morning"
                      for r in existing.get("runs") or [])
    never_sent = not brief["notified_at"] and "ok" not in brief["notify_results"].values()
    first_slot = slot == "morning" or (slot == "preopen" and never_sent and not morning_ran)
    first_notice = notify and first_slot and not brief["notified_at"]
    # 早上那則送出時還沒有摘要、之後才產生：補送一則只有摘要的
    followup = (notify and not first_notice and bool(brief["notified_at"]) and has_summary
                and not brief["summary_notified_at"])
    # 早上那則當時沒送到的頻道（Telegram 或 Discord 失敗）：之後的時段補送完整的那一則。
    # 不看 notified_at：早上所有頻道都失敗時 notified_at 是空的，更需要補送。
    missed = ([] if first_notice or not notify
              else [c for c in REMOTE_CHANNELS if brief["notify_results"].get(c) == "failed"])
    if first_notice or followup or missed:
        wanted = set(REMOTE_CHANNELS) if first_notice or followup else set(missed)
        outcome: dict = {}  # 這一次各頻道的結果

        def record(channel: str, result: str) -> None:
            outcome[channel] = result
            full = first_notice or channel in missed  # 這個頻道這次收到的是完整的那一則
            if full:
                brief["notify_results"][channel] = result
            if followup:
                brief["summary_notify_results"][channel] = result

        if first_notice:
            try:  # 本機通知
                if notifier is None:
                    from bot.config import Settings
                    from bot.local_notify import LocalNotifier
                    notifier = LocalNotifier(Settings().local_notify_enabled)
                if getattr(notifier, "enabled", True):
                    notifier.send(notification_text(brief))
                    record("local", "ok")
                else:  # 停用（或不是 Windows）時 send 什麼都不做，不能記成已送出
                    record("local", "skipped")
            except Exception:  # noqa: BLE001 - 通知失敗不能讓工作失敗
                record("local", "failed")
        for channel in REMOTE_CHANNELS:
            if channel not in wanted:
                continue
            # 早上沒送到的頻道補完整的一則；其餘頻道在補送摘要時只收摘要
            only_summary = followup and channel not in missed
            try:  # 各頻道互不影響；沒設定就略過。組文字也放在裡面：出錯只算這個頻道失敗
                long_text = rich.detail_text(brief, followup=only_summary)
                if channel == "telegram":
                    if telegram_notifier is None and default_telegram:
                        from bot.config import Settings
                        from bot.notifier import TelegramNotifier
                        s = Settings()
                        telegram_notifier = TelegramNotifier(s.telegram_bot_token, s.telegram_chat_id)
                    if telegram_notifier is not None and telegram_notifier.enabled:
                        record(channel, "ok" if telegram_notifier.send_plain(long_text) else "failed")
                    else:
                        record(channel, "skipped")
                else:
                    if discord_notifier is None and default_telegram:
                        from bot.config import Settings
                        from bot.discord_notify import DiscordNotifier
                        s = Settings()
                        discord_notifier = DiscordNotifier(s.discord_bot_token, s.discord_user_id,
                                                           channel_ids=s.discord_channel_ids, root=root)
                    if discord_notifier is not None and discord_notifier.enabled:
                        ok = _send_discord(discord_notifier, brief, long_text, out_dir,
                                           followup=only_summary)
                        record(channel, "ok" if ok else "failed")
                    else:
                        record(channel, "skipped")
            except Exception:  # noqa: BLE001
                record(channel, "failed")
        failed = [c for c in ("local", *REMOTE_CHANNELS) if outcome.get(c) == "failed"]
        if failed:  # 原本失敗完全沒有紀錄，事後查不出哪個頻道沒送到
            get_logger("overnight_brief", log_dir=root / "log").warning(
                "隔夜重點通知沒送出的頻道：%s（Telegram、Discord 會在當天下一次執行時補送）", "、".join(failed))
        if "ok" in outcome.values():
            if not brief["notified_at"] and (first_notice or missed):
                brief["notified_at"] = at
            if has_summary and not brief["summary_notified_at"]:
                brief["summary_notified_at"] = at

    if notify and brief["correction"].get("quotes"):
        # 已經收到錯誤數字的頻道才需要更正；這次才收到完整一則的頻道，內容已經是對的
        results = brief["correction"]["results"]
        senders = {"telegram": telegram_notifier, "discord": discord_notifier}
        if default_telegram:
            from bot.config import Settings
            from bot.discord_notify import DiscordNotifier
            from bot.notifier import TelegramNotifier
            s = Settings()
            senders = {"telegram": TelegramNotifier(s.telegram_bot_token, s.telegram_chat_id),
                       "discord": DiscordNotifier(s.discord_bot_token, s.discord_user_id,
                                                  channel_ids=s.discord_channel_ids, root=root)}
        for channel, sender in senders.items():
            received = (existing.get("notify_results") or {}).get(channel) == "ok"
            if not received or results.get(channel) == "ok" or sender is None or not sender.enabled:
                continue
            try:
                results[channel] = "ok" if sender.send_plain(correction_text(brief)) else "failed"
            except Exception:  # noqa: BLE001 - 通知失敗不能讓工作失敗；下一次執行會再試
                results[channel] = "failed"

    atomic_json(out_dir / f"{day}.json", brief)
    atomic_json(out_dir / "latest.json", brief)
    return brief


def _send_discord(notifier, brief: dict, long_text: str, out_dir: Path, *, followup: bool) -> bool:
    """先送圖文卡片；通知器不支援或送不出去就退回純文字。圖另存一份 <日期>.png。"""
    from bot import overnight_brief_rich as rich

    if hasattr(notifier, "send_embed"):
        # 有待補送匣的通知器：卡片只送到一部分目的地時，其餘的之後補送純文字
        extra = {"fallback_text": long_text} if getattr(notifier, "root", None) else {}
        try:
            if followup:
                if notifier.send_embed(rich.summary_followup_embed(brief), **extra):
                    return True
            else:
                image = None
                try:
                    image = rich.render_chart(brief)
                    if image:
                        out_dir.mkdir(parents=True, exist_ok=True)
                        (out_dir / f"{brief['date']}.png").write_bytes(image)
                except Exception:  # noqa: BLE001 - 圖畫不出來就只送卡片
                    image = None
                name = "overnight.png" if image else ""
                if notifier.send_embed(rich.build_embed(brief, image_name=name), image=image,
                                       image_name=name or "overnight.png", **extra):
                    return True
        except Exception:  # noqa: BLE001
            pass
    return bool(notifier.send_plain(long_text))


def main(argv=None) -> int:
    configure_utf8_stdio()
    p = argparse.ArgumentParser(description="產生美股隔夜重點 JSON")
    p.add_argument("--root", default=".")
    p.add_argument("--slot", choices=("morning", "preopen"), required=True)
    p.add_argument("--no-notify", action="store_true")
    p.add_argument("--no-collect", action="store_true", help="不先跑 API 新聞收集")
    p.add_argument("--no-model", action="store_true", help="不呼叫模型寫摘要")
    args = p.parse_args(argv)
    root = Path(args.root)
    now = now_tw()
    collect_results = None
    if not args.no_collect:
        try:
            collect_results = run_api_collectors(root, now)
        except Exception:  # noqa: BLE001
            get_logger("overnight_brief", log_dir=root / "log").exception("API 新聞收集失敗")
    from bot import overnight_brief_rich as rich
    from bot.overnight_brief_summary import model_summarizer

    try:
        brief = build_brief(root, now=now, slot=args.slot, notify=not args.no_notify,
                            collect_results=collect_results,
                            # 油價核對（oil_loader=fetch_oil_closes）先停用：Yahoo 的連續合約代號在換月前後會拿不同月份
                            # 的收盤相比，2026-12-24 布蘭特查到 88.22（3 月約），當天近月（2 月約）其實收 90.80，
                            # 會替正確的句子補上錯的「實際收盤」。換成固定月份的來源並驗證後再接回。
                            summarize=None if args.no_model else model_summarizer(root),
                            trend_loader=rich.fetch_trend)
    except Exception:  # noqa: BLE001
        get_logger("overnight_brief", log_dir=root / "log").exception("美股隔夜重點產生失敗")
        return 2
    print(json.dumps({
        "date": brief["date"], "slot": brief["slot"], "market": brief["market"]["status"],
        "night_futures": brief["night_futures"]["status"],
        "items_in_window": brief["news"]["items_in_window"],
        "api_items_in_window": brief["news"]["api_items_in_window"],
        "api_sources": {k: {"items_in_window": v["items_in_window"],
                            "collect": (v["collect"] or {}).get("status", "")}
                        for k, v in brief["news"]["api_sources"].items()},
        "candidates": len(brief["news"]["candidates"]), "gaps": len(brief["news"]["gaps"]),
        "summary": brief["summary"]["status"], "summary_note": brief["summary"].get("note", ""),
        "warnings": brief["warnings"],
        "notified_at": brief["notified_at"],
        "notify_results": brief.get("notify_results", {}),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
