"""全市場重大訊息的定時收集（#133）。

來源是兩份「每日重大訊息」開放資料，各一次請求就是整個市場：

- 上市 `openapi.twse.com.tw/v1/opendata/t187ap04_L`
- 上櫃 `tpex.org.tw/openapi/v1/mopsfin_t187ap04_O`

兩份都只有**前一日**的公告（2026-12-23 下午實測：出表日期 12-23，發言日期全部是 12-22），沒有當天的，
也沒有歷史：檔案換日之後，前一份就抓不到了。所以要每天收；盤中要知道當天的公告，得另接即時來源。

存放（沿用既有的表，不另開新表）：

- 整份回應登錄成一份 `source_documents`（以內容 hash 去重，內容沒變就不寫）。
- 每則公告一列 `research_documents`：`document_type='material_news'`、`symbol`、`title`＝主旨、
  `published_at`＝公告日期與時間（+08:00）、`canonical_text`＝全文；`metadata_json.retrieved_at` 是第一次抓到的時間。

來源沒有公告序號，改用（代號、公告時間、主旨）當鍵；已有的不重寫，第一次抓到的時間才不會被蓋掉。
最後成功抓取的時間記在 `data/material_news/status.json`，新鮮度檢查讀它；內容沒變的那幾輪不寫資料庫。

    python -m bot.material_news --root C:\\skymiku\\stock
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from bot.backtest_universe import fetch_json
from bot.mops_scraper import URL_MATERIAL_OPENAPI, _roc_to_date
from bot.runtime_state import atomic_json, read_json
from bot.utils import now_tw

URL_MATERIAL_TPEX = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap04_O"
DOCUMENT_TYPE = "material_news"
STATUS_REL = "data/material_news/status.json"
REFRESH_SECONDS = 3600     # 來源一天更新一次但時間不固定（上市約 05:24、上櫃檔案時間 14:00），每小時看一次
SAVE_BATCH = 50            # 一筆交易最多寫幾則，避免長時間握著資料庫寫入鎖
_TW = dt.timezone(dt.timedelta(hours=8))
_SPACE = re.compile(r"\s+")

# 市場 → 來源名稱、網址、（出表日期、代號、名稱）的欄位名；其餘欄位兩邊相同。
MARKETS: Dict[str, Dict[str, Any]] = {
    "twse": {"label": "上市", "source": "twse_material_news", "url": URL_MATERIAL_OPENAPI,
             "columns": ("出表日期", "公司代號", "公司名稱")},
    "tpex": {"label": "上櫃", "source": "tpex_material_news", "url": URL_MATERIAL_TPEX,
             "columns": ("Date", "SecuritiesCompanyCode", "CompanyName")},
}
SOURCES = tuple(m["source"] for m in MARKETS.values())
COMMON_COLUMNS = ("發言日期", "發言時間", "主旨", "符合條款", "事實發生日", "說明")


def _published_at(day: object, clock: object) -> str:
    """民國日期與 HMMSS（早上的時間沒有補零）→ 帶時區的 ISO 時間；無法解析丟 ValueError。"""
    date = _roc_to_date(str(day))
    text = str(clock).strip().replace(":", "")
    if date is None or not re.fullmatch(r"\d{1,6}", text):
        raise ValueError(f"發言時間無法解析：{day!r} {clock!r}")
    text = text.zfill(6)
    time = dt.time(int(text[:2]), int(text[2:4]), int(text[4:]))
    return dt.datetime.combine(date, time, _TW).isoformat()


def parse(payload: Any, market: str) -> Dict[str, Any]:
    """回傳 {report_date, rows, rejected}。欄位不符整份拒收；單列的代號、主旨或時間壞掉只拒收那一列。"""
    if not isinstance(payload, list):
        raise ValueError(f"{MARKETS[market]['label']}重大訊息應為 list：{type(payload).__name__}")
    report, code, name = MARKETS[market]["columns"]
    rows, rejected, report_date = [], [], ""
    for raw in payload:
        item = {str(k).strip(): v for k, v in raw.items()} if isinstance(raw, dict) else {}   # 上市的「主旨 」有尾端空白
        missing = [c for c in (report, code, name, *COMMON_COLUMNS) if c not in item]
        if missing:
            raise ValueError(f"{MARKETS[market]['label']}重大訊息欄位與預期不符，缺 {missing}：{sorted(item)}")
        day = _roc_to_date(str(item[report]))
        report_date = max(report_date, day.isoformat() if day else "")
        symbol, subject = str(item[code]).strip(), _SPACE.sub(" ", str(item["主旨"])).strip()
        try:
            published = _published_at(item["發言日期"], item["發言時間"])
            if not symbol or not subject:
                raise ValueError("沒有代號或主旨")
        except ValueError as exc:
            rejected.append(f"{symbol or '?'}：{exc}")
            continue
        event = _roc_to_date(str(item["事實發生日"]))
        rows.append({"market": market, "symbol": symbol, "name": str(item[name]).strip(), "subject": subject,
                     "published_at": published, "clause": str(item["符合條款"]).strip(),
                     "event_date": event.isoformat() if event else "", "detail": str(item["說明"]).strip()})
    if payload and not rows:
        raise ValueError(f"{MARKETS[market]['label']}重大訊息 {len(payload)} 列都無法解析：{rejected[:3]}")
    return {"report_date": report_date, "rows": rows, "rejected": rejected}


def _text(row: Dict[str, str]) -> str:
    return (f"{row['name']}（{row['symbol']}）{row['subject']}\n公告時間：{row['published_at']}\n"
            f"符合條款：{row['clause']}\n事實發生日：{row['event_date']}\n{row['detail']}").strip()


def announcements(db, start: str, end: str = "", symbol: str = "") -> List[Dict[str, Any]]:
    """已存的公告，依公告時間排序；start／end 是日期或 ISO 時間（start 含、end 不含，end 空白為不限）。

    公告一定早於抓到它的時間，所以從 start 之後登錄的原始文件找起就不會漏，也走得到索引
    （`research_documents` 沒有代號或類型的索引，直接掃會很慢）。
    """
    sql = ("SELECT r.document_id, r.symbol, r.title, r.published_at, r.canonical_text, r.metadata_json, "
           "r.source_document_id FROM source_documents s "
           "JOIN research_documents r ON r.source_document_id = s.document_id "
           f"WHERE s.source IN ({','.join('?' for _ in SOURCES)}) AND s.retrieved_at >= ? "
           "AND r.document_type = ? AND r.published_at >= ?")
    args: List[Any] = [*SOURCES, start, DOCUMENT_TYPE, start]
    if end:
        sql += " AND r.published_at < ?"
        args.append(end)
    if symbol:
        sql += " AND r.symbol = ?"
        args.append(symbol)
    return [{**json.loads(r["metadata_json"] or "{}"), "document_id": r["document_id"], "symbol": r["symbol"],
             "subject": r["title"], "published_at": r["published_at"], "text": r["canonical_text"],
             "source_document_id": r["source_document_id"]}
            for r in db.conn.execute(sql + " ORDER BY r.published_at, r.symbol", args)]


def _save(root: Path, market: str, payload: list, parsed: Dict[str, Any], stamp: str) -> int:
    """登錄原始回應並寫入還沒有的公告；回傳新增幾則。中途失敗時，下一輪只補缺的。"""
    from bot.source_registry import SourceRegistry

    spec, rows = MARKETS[market], parsed["rows"]
    content = json.dumps(payload, ensure_ascii=False)
    first, last = (f(r["published_at"][:10] for r in rows) for f in (min, max))
    with SourceRegistry(root) as registry:
        # 同一份內容已登錄就沿用：重新登錄會把 retrieved_at 改成這一次，看不出第一次抓到的時間。
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        document = registry.db.get_source_document(f"source-doc:{spec['source']}:{digest}")
        if document is None:
            document = registry.capture_document(
                spec["source"], content, source_url=spec["url"], source_ref=parsed["report_date"],
                title=f"{spec['label']}公司每日重大訊息 {parsed['report_date']}", kind="http_response", suffix="json",
                mime_type="application/json", as_of=last, retrieved_at=stamp,
                metadata={"rows": len(rows), "rejected": len(parsed["rejected"])})
        known = {(a["symbol"], a["published_at"], a["subject"]) for a in announcements(registry.db, first)}
        new = [r for r in rows if (r["symbol"], r["published_at"], r["subject"]) not in known]
        for begin in range(0, len(new), SAVE_BATCH):
            with registry.db.transaction(immediate=True):
                for row in new[begin:begin + SAVE_BATCH]:
                    registry.materialize_research_document(
                        document.document_id, _text(row), document_type=DOCUMENT_TYPE, symbol=row["symbol"],
                        title=row["subject"], published_at=row["published_at"],
                        metadata={"market": market, "name": row["name"], "clause": row["clause"],
                                  "event_date": row["event_date"], "retrieved_at": stamp})
    return len(new)


def _due(entry: Dict[str, Any], now: dt.datetime) -> bool:
    try:
        age = (now - dt.datetime.fromisoformat(entry["fetched_at"])).total_seconds()
    except (KeyError, TypeError, ValueError):
        return True
    return bool(entry.get("error")) or not 0 <= age < REFRESH_SECONDS


def collect(root: Path, *, force: bool = False, fetcher: Callable = fetch_json) -> Dict[str, Any]:
    """收集兩個市場；各自判斷要不要抓，一個失敗不影響另一個。可重複執行。

    `fetched_at` 只在抓取、解析、寫入都成功時前進；失敗只留下 `error` 與 `failed_at`，下一輪再試。
    """
    root = Path(root)
    path = root / STATUS_REL
    status = read_json(path)
    markets: Dict[str, Dict[str, Any]] = {}
    changed = False
    for market, spec in MARKETS.items():
        entry = status.get(market) if isinstance(status.get(market), dict) else {}
        now = now_tw()
        if force or _due(entry, now):
            stamp = now.isoformat(timespec="seconds")
            changed = True
            try:
                payload = fetcher(spec["url"])
                parsed = parse(payload, market)
                # 0 則是有效回應（例如連假），但沒有東西可存；一直是 0 則時由公告日期落後看出來。
                saved = _save(root, market, payload, parsed, stamp) if parsed["rows"] else 0
                entry = {"fetched_at": stamp, "report_date": parsed["report_date"] or entry.get("report_date", ""),
                         "latest_published_at": max((r["published_at"] for r in parsed["rows"]),
                                                    default=entry.get("latest_published_at", "")),
                         "rows": len(parsed["rows"]), "saved": saved, "rejected": parsed["rejected"][:10]}
            except Exception as exc:
                entry = {**entry, "error": f"{type(exc).__name__}: {exc}"[:500], "failed_at": stamp}
        markets[market] = entry
    if changed:
        atomic_json(path, markets)
    errors = [f"{MARKETS[m]['label']}：{e['error']}" for m, e in markets.items() if e.get("error")]
    return {"status": "failed" if errors else "ok", "collected_at": now_tw().isoformat(), **markets,
            **({"error": "；".join(errors)} if errors else {})}


def main(argv: Optional[Sequence[str]] = None) -> int:
    from bot.cli_encoding import configure_console

    configure_console()
    parser = argparse.ArgumentParser(description="全市場重大訊息（上市、上櫃）")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--force", action="store_true", help="不管上次多久前抓過，現在就抓")
    args = parser.parse_args(argv)
    result = collect(args.root.resolve(), force=args.force)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0 if result["status"] == "ok" else 2


if __name__ == "__main__":
    raise SystemExit(main())
