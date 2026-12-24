"""news_fetcher -- 抓鉅亨網台股新聞 (含每日快取)。

設計
====
* 鉅亨網 API (https://api.cnyes.com) — 免註冊、回 JSON、最即時的台股新聞
* 每日快取於 `data/news/news_YYYY-MM-DD.json`
* 自動清理 HTML entities，輸出乾淨的 `title / summary / url / published_at`

用法
====
```python
from bot.news_fetcher import fetch_today_news
items = fetch_today_news(limit=200)         # 用快取
items = fetch_today_news(limit=200, force_refresh=True)
```
"""

from __future__ import annotations

import datetime as dt
import hashlib
import html
import json
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

from bot.cloud_file_cache import mirror_file_to_cloud, restore_file_from_cloud
from bot.source_registry import SourceRegistry
from bot.utils import TW_TZ, get_logger, mk_folder, now_tw


CNYES_TW_STOCK = "https://api.cnyes.com/media/api/v1/newslist/category/tw_stock"
CNYES_PAGE_ATTEMPTS = 2            # 每頁最多嘗試幾次（逾時、5xx 才重試）
CNYES_RETRY_DELAY_SECONDS = 2.0
CNYES_TW_HEADLINE = "https://api.cnyes.com/media/api/v1/newslist/category/headline"

REQ_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/123.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
}


# ----------------------------------------------------------------------
# 模型
# ----------------------------------------------------------------------


@dataclass
class NewsItem:
    news_id: str
    title: str
    summary: str = ""
    url: str = ""
    source: str = "cnyes"
    category: str = ""
    published_at: str = ""        # ISO 8601
    keywords: List[str] = field(default_factory=list)
    related_tickers: List[str] = field(default_factory=list)
    source_document_id: str = ""


# ----------------------------------------------------------------------
# 抓取
# ----------------------------------------------------------------------


_TICKER_RE = re.compile(r"\(([0-9]{4,6}[A-Z]?)(-?T?W?)\)")
_PURE_TICKER_RE = re.compile(r"\b([0-9]{4,6})\b")


def _clean_html(s: str) -> str:
    if not s:
        return ""
    s = html.unescape(s)
    s = re.sub(r"<[^>]+>", "", s)
    return re.sub(r"\s+", " ", s).strip()


def _extract_tickers(text: str) -> List[str]:
    """從新聞標題/摘要找出疑似 4-6 位數股票代號。

    優先抓 `(2330-TW)` 這種有明確 marker 的；再 fallback 全文 4-6 位數。
    """
    out: List[str] = []
    for m in _TICKER_RE.finditer(text or ""):
        t = m.group(1)
        if not m.group(2) and re.fullmatch(r"(?:19|20)\d\d", t):
            continue                    # 「(2027)」是年份，不是 2027 大成鋼；代號會寫成 (2027-TW)
        if t not in out:
            out.append(t)
    if not out:
        for m in _PURE_TICKER_RE.finditer(text or ""):
            t = m.group(1)
            # 過濾年份 / 日期
            if t.startswith(("19", "20", "21")) and len(t) == 4:
                continue
            if t not in out:
                out.append(t)
    return out[:5]


def _parse_cnyes_item(d: Dict[str, Any]) -> Optional[NewsItem]:
    title = _clean_html(d.get("title") or "")
    if not title:
        return None
    summary = _clean_html(d.get("content") or d.get("summary") or "")
    if len(summary) > 300:
        summary = summary[:297] + "…"
    pub_ts = d.get("publishAt") or d.get("publish_at") or 0
    try:
        pub_iso = dt.datetime.fromtimestamp(
            int(pub_ts), tz=dt.timezone.utc,
        ).astimezone(TW_TZ).isoformat(timespec="seconds")
    except Exception:
        pub_iso = ""
    news_id = str(d.get("newsId") or d.get("id") or "")
    url = f"https://news.cnyes.com/news/id/{news_id}" if news_id else ""

    keywords_raw = d.get("keyword") or d.get("keywords") or []
    if isinstance(keywords_raw, str):
        keywords = [k.strip() for k in keywords_raw.split(",") if k.strip()]
    else:
        keywords = [str(k) for k in keywords_raw][:10]

    tickers = _extract_tickers(title + " " + summary)
    return NewsItem(
        news_id=news_id, title=title, summary=summary, url=url,
        source="cnyes", category=str(d.get("categoryName") or "台股"),
        published_at=pub_iso, keywords=keywords, related_tickers=tickers,
    )


def fetch_cnyes(
    *,
    limit: int = 100,
    timeout: int = 12,
    logger: Optional[logging.Logger] = None,
) -> List[NewsItem]:
    log = logger or get_logger("news")
    out: List[NewsItem] = []
    per_page = min(50, limit)
    pages = (limit + per_page - 1) // per_page
    for p in range(1, pages + 1):
        data = None
        # 逾時與 5xx 幾乎每天都有，多半下一次就好：同一頁重試一次；仍失敗就留給下一輪收集。
        for attempt in range(CNYES_PAGE_ATTEMPTS):
            if attempt:
                time.sleep(CNYES_RETRY_DELAY_SECONDS)
            try:
                resp = requests.get(
                    CNYES_TW_STOCK,
                    params={"limit": per_page, "page": p},
                    headers=REQ_HEADERS, timeout=timeout,
                )
                if resp.status_code != 200:
                    log.warning("cnyes p%d HTTP %d", p, resp.status_code)
                    if resp.status_code >= 500:
                        continue
                    break
                data = resp.json().get("items", {}).get("data") or []
                break
            except requests.RequestException as exc:
                # 連線層的錯誤是預期內的降級，一行就夠，不印 traceback。
                log.warning("cnyes p%d 失敗：%s: %s", p, type(exc).__name__, str(exc)[:200])
            except Exception:
                log.exception("cnyes p%d 失敗", p)
                break
        if data is None:
            break
        for d in data:
            item = _parse_cnyes_item(d)
            if item is None:
                continue
            out.append(item)
            if len(out) >= limit:
                break
        time.sleep(0.3)
        if len(out) >= limit:
            break
    log.info("cnyes 抓到 %d 條新聞", len(out))
    return out


# ----------------------------------------------------------------------
# 快取
# ----------------------------------------------------------------------


def _cache_path(date: dt.date, root: Optional[Path]) -> Path:
    return (root or Path.cwd()) / "data" / "news" / f"news_{date.isoformat()}.json"


def _load_cache(date: dt.date, root: Optional[Path]) -> Optional[List[NewsItem]]:
    p = _cache_path(date, root)
    restore_file_from_cloud(p, root=root)
    if not p.exists():
        return None
    try:
        payload = p.read_bytes()
        raw = json.loads(payload)
        items = [NewsItem(**d) for d in raw.get("items", []) or []]
        # A day can have many revisions, and restored caches can be older than
        # the latest manifest. Bind only the exact bytes read, never the newest
        # document for the day or an unverified ID embedded in a cache.
        for item in items:
            item.source_document_id = ""
        if items:
            registry = SourceRegistry(root or Path.cwd())
            try:
                digest = hashlib.sha256(payload).hexdigest()
                document = registry.db.get_source_document(f"source-doc:cnyes:{digest}")
                if document is None:
                    document = registry.db.find_source_document(content_hash=digest)
                if (document is not None and document.content_hash == digest
                        and document.source == "cnyes" and document.kind == "news_cache"
                        and document.source_ref == f"news:{date.isoformat()}"):
                    for item in items:
                        item.source_document_id = document.document_id
            finally:
                registry.close()
        return items
    except Exception:
        return None


def _save_cache(items: List[NewsItem], date: dt.date, root: Optional[Path]) -> Path:
    p = _cache_path(date, root)
    mk_folder(str(p.parent))
    # Manifest identity belongs to SourceRegistry, not to the replay payload.
    # Keep the raw/cache bytes independent from the document ID so the same
    # response can be replayed and verified byte-for-byte.
    payload_items = []
    for item in items:
        item_payload = asdict(item)
        item_payload["source_document_id"] = ""
        payload_items.append(item_payload)
    payload = json.dumps(
        {"asof": date.isoformat(), "items": payload_items},
        ensure_ascii=False, indent=2,
    )
    # Raw-first: preserve the exact response-derived cache payload under a
    # content-addressed path before any later parser/cache rewrite can occur.
    # A registry failure must not discard the usable local news cache.
    registry = None
    try:
        registry = SourceRegistry(root or Path.cwd())
        run = registry.start_ingestion("cnyes", source_url=CNYES_TW_STOCK)
        try:
            document = registry.register_document(
                "cnyes",
                payload,
                kind="news_cache",
                source_ref=f"news:{date.isoformat()}",
                url=CNYES_TW_STOCK,
                title=f"鉅亨台股新聞 {date.isoformat()}",
                suffix="json",
                mime_type="application/json",
                as_of=date.isoformat(),
                retrieved_at=now_tw().isoformat(timespec="seconds"),
                ingestion_run_id=run.run_id,
                metadata={"item_count": len(items), "cache_path": str(p)},
            )
            # 回傳給本次呼叫的 in-memory rows 帶 exact ID；磁碟上的 raw/cache
            # payload 不帶 ID，避免 manifest identity 汙染可重播內容。
            for item in items:
                item.source_document_id = document.document_id
            ingest_status = "ok"
            ingest_error = ""
            try:
                from bot.news_research import materialize_news_cache_slice

                research_result = materialize_news_cache_slice(
                    root=root or Path.cwd(),
                    source_document_id=document.document_id,
                    items=items,
                    db=registry.db,
                )
                if research_result.status == "failed":
                    ingest_status = "partial"
                    ingest_error = (
                        str(research_result.error or "").strip()
                        or "新聞 research slice 失敗"
                    )
                    get_logger("news").warning(
                        "新聞 research slice 失敗: %s", research_result.error,
                    )
            except Exception as exc:
                # raw cache 與來源 manifest 已成功保存；research slice 失敗
                # 必須可稽核，但不能讓可用新聞快取整批消失。
                ingest_status = "partial"
                ingest_error = f"{type(exc).__name__}: {exc}"
                get_logger("news").exception("新聞 research slice 寫入失敗")
            registry.finish_ingestion(
                run.run_id,
                status=ingest_status,
                document_count=1,
                error=ingest_error,
            )
        except Exception as exc:
            registry.finish_ingestion(
                run.run_id,
                status="failed",
                error=str(exc),
            )
            raise
    except Exception:
        get_logger("news").exception("新聞 raw manifest 寫入失敗，仍保留日快取")
    finally:
        if registry is not None:
            registry.close()
    # write_bytes avoids Windows newline translation; the cache must be the
    # exact byte replay of the immutable raw archive.
    p.write_bytes(payload.encode("utf-8"))
    mirror_file_to_cloud(p, root=root)
    return p


NEWS_DAY_CACHE_MAX = 3000


def merge_news_items(fresh: List[NewsItem], existing: List[NewsItem]) -> List[NewsItem]:
    """以 news_id（沒有就用 url）去重，新抓到的版本優先，依發布時間由新到舊排序。"""
    merged: Dict[str, NewsItem] = {}
    for item in list(fresh) + list(existing):
        key = item.news_id or item.url
        if key and key not in merged:
            merged[key] = item
    ordered = sorted(merged.values(), key=lambda i: i.published_at or "", reverse=True)
    return ordered[:NEWS_DAY_CACHE_MAX]


def load_cached_news_only(
    *,
    root: Optional[Path] = None,
    date: Optional[dt.date] = None,
    limit: int = 200,
) -> List[NewsItem]:
    """只讀本地日快取，快取不存在時回空清單（不打外網）。"""
    day = date or now_tw().date()
    cached = _load_cache(day, root)
    if not cached:
        return []
    return cached[:limit]


def fetch_today_news(
    *,
    limit: int = 150,
    use_cache: bool = True,
    force_refresh: bool = False,
    root: Optional[Path] = None,
    logger: Optional[logging.Logger] = None,
    cumulative: bool = False,
) -> List[NewsItem]:
    """主要入口：抓今天的台股新聞 (有日快取)。

    重新抓取時，日快取累積當天看過的所有新聞；``cumulative=True`` 回傳完整累積清單，
    否則只回最新的 ``limit`` 則。
    """
    log = logger or get_logger("news")
    today = now_tw().date()
    if use_cache and not force_refresh:
        cached = _load_cache(today, root)
        if cached:
            log.info("news 命中快取 %s (%d 條)", today, len(cached))
            return cached[:limit]
    items = fetch_cnyes(limit=limit, logger=log)
    if items:
        # 來源只回最新的一百多則；直接覆寫會把當天較早的新聞擠掉，所以併入既有日快取。
        merged = merge_news_items(items, _load_cache(today, root) or [])
        try:
            _save_cache(merged, today, root)
        except Exception:
            log.exception("news 快取寫入失敗")
            return items
        return merged if cumulative else merged[:limit]
    return items


def news_to_compact_text(items: List[NewsItem], max_chars: int = 8000) -> str:
    """壓成緊湊文字，給 LLM 當 prompt input。"""
    lines: List[str] = []
    total = 0
    for i, it in enumerate(items, 1):
        line = f"{i:03d}. [{it.category}] {it.title}"
        if it.related_tickers:
            line += f" ({','.join(it.related_tickers)})"
        if it.summary and len(line) < 200:
            line += f" — {it.summary[:120]}"
        lines.append(line)
        total += len(line) + 1
        if total > max_chars:
            lines.append("…(以下省略)")
            break
    return "\n".join(lines)


__all__ = [
    "NewsItem",
    "fetch_cnyes",
    "fetch_today_news",
    "load_cached_news_only",
    "news_to_compact_text",
]
