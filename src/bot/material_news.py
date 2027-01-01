"""material_news -- 全市場重大訊息定時收集與查詢（#133）。

來源（2026-12-23 實測）：

- 即時：MOPS「即時重大訊息」`mopsov.twse.com.tw/mops/web/ajax_t05sr01_1`（POST，TYPEK=all）。
  只列「今天」的公告（上市、上櫃、興櫃、公開發行都在同一頁），公告後幾分鐘內就看得到；
  沒有市場別與說明全文。盤中判斷「當天有沒有重大訊息」只能靠這個來源。
- 每日彙總：上市 `openapi.twse.com.tw/v1/opendata/t187ap04_L`、
  上櫃 `www.tpex.org.tw/openapi/v1/mopsfin_t187ap04_O`。**兩者都是隔天才出前一天的公告**
  （出表日期 = 今天、發言日期 = 昨天），盤中抓不到當天的；有說明全文。
- 依日期：MOPS `ajax_t05st02`（POST，year／month／day）。查 D 日會回「D-1 日 17:30 之後到 D 日整天」
  的公告（四種市場別、含說明全文），筆數與上面兩個 OpenAPI 相同；可查任意日期，用來補洞與回補。

寫入：每份回應照專案的原始文件流程登錄到 `source_documents`（內容相同的回應是同一列），
每則公告一列寫進 `material_news`（主鍵：代號、發言時間、主旨指紋），重複抓取只補空欄位、不新增列。
回應裡沒有新公告時不登錄原始回應也不寫資料庫，所以盤中每幾分鐘抓一次不會一直長資料。

用法：

    python -m bot.material_news --root C:\\skymiku\\stock --mode intraday   # 只抓即時頁（盤中）
    python -m bot.material_news --root C:\\skymiku\\stock --mode full       # 即時頁＋兩個 OpenAPI＋補最近幾天
    python -m bot.material_news --root C:\\skymiku\\stock --mode backfill --start 2026-10-21 --end 2026-12-22
    python -m bot.material_news --root C:\\skymiku\\stock --query 2330 --at 2026-12-23T10:15:00

查詢函式（給 #105 的下跌原因分類用）：`material_news_since_prev_close(ticker, at, root=...)`。
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html as html_lib
import json
import re
import sqlite3
import time
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

from bot.mops_scraper import MOPS_HOST, _is_security_block, _new_session
from bot.runtime_state import atomic_json, read_json
from bot.utils import now_tw

URL_REALTIME = f"{MOPS_HOST}/mops/web/ajax_t05sr01_1"
URL_MOPS_DAILY = f"{MOPS_HOST}/mops/web/ajax_t05st02"
URL_TWSE_OPENAPI = "https://openapi.twse.com.tw/v1/opendata/t187ap04_L"
URL_TPEX_OPENAPI = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap04_O"

SOURCE_REALTIME = "material_news_realtime"
SOURCE_TWSE_OPENAPI = "material_news_twse_openapi"
SOURCE_TPEX_OPENAPI = "material_news_tpex_openapi"
SOURCE_MOPS_DAILY = "material_news_mops_daily"
SOURCES = (SOURCE_REALTIME, SOURCE_TWSE_OPENAPI, SOURCE_TPEX_OPENAPI, SOURCE_MOPS_DAILY)

MARKET_CLOSE = dt.time(13, 30)
REQUEST_TIMEOUT_SECONDS = 20.0
DEFAULT_DEADLINE_SECONDS = 120.0
DEFAULT_GAP_DAYS = 7
BACKFILL_PAUSE_SECONDS = 3.0
STATUS_RELATIVE_PATH = Path("data") / "material_news" / "status.json"
_DAILY_DONE_KEEP = 120

_TYPEK_MARKET = {"sii": "twse", "otc": "tpex", "rotc": "emerging", "pub": "public"}
_ROW = re.compile(r"<tr class='(?:even|odd)'>(.*?)</tr>", re.S | re.I)
_CELL = re.compile(r"<td[^>]*>(.*?)</td>", re.S | re.I)
_TAG = re.compile(r"<[^>]+>")
_TYPEK = re.compile(r"""TYPEK\.value\s*=\s*["'](\w+)["']""")
_HIDDEN = re.compile(r"name='h\d*([5678])' value='(.*?)'>\s*<input", re.S)

COLUMNS = ("ticker", "announced_at", "subject_key", "announced_date", "company", "market", "subject",
           "clause", "fact_date", "description", "source", "sources", "source_url", "source_record_id",
           "first_seen_at", "retrieved_at", "quality_status")


class MaterialNewsError(RuntimeError):
    """這個來源這次沒有拿到可信的結果（連線、HTTP、被擋、格式不符）。"""


@dataclass(frozen=True)
class MaterialNewsItem:
    ticker: str
    announced_at: str            # 台灣時間 YYYY-MM-DDTHH:MM:SS
    subject: str
    company: str = ""
    market: str = ""             # twse／tpex／emerging／public；即時頁不分市場，留空
    clause: str = ""
    fact_date: str = ""
    description: str = ""

    @property
    def announced_date(self) -> str:
        return self.announced_at[:10]

    @property
    def subject_key(self) -> str:
        # 同一則公告在各來源的主旨只差在換行、HTML 字元參照與康熙部首字（⾦／金），正規化後才比對
        plain = unicodedata.normalize("NFKC", html_lib.unescape(self.subject))
        return hashlib.sha1(re.sub(r"\s+", "", plain).encode("utf-8")).hexdigest()[:16]

    @property
    def key(self) -> tuple:
        return (self.ticker, self.announced_at, self.subject_key)


# ---------------------------------------------------------------- 解析

def _iso_date(text: object) -> str:
    """民國 115/12/23、1151223 或西元 20261223 → 2026-12-23；看不懂回空字串。"""
    raw = str(text or "").strip()
    parts = re.findall(r"\d+", raw)
    try:
        if len(parts) == 3:
            year, month, day = (int(p) for p in parts)
        else:
            digits = "".join(parts)
            if len(digits) not in (7, 8):
                return ""
            year, month, day = int(digits[:-4]), int(digits[-4:-2]), int(digits[-2:])
        if year < 1911:
            year += 1911
        return dt.date(year, month, day).isoformat()
    except ValueError:
        return ""


def _iso_time(text: object) -> str:
    """15:02:52、150252、62014（OpenAPI 不補零）→ HH:MM:SS；看不懂回空字串。"""
    digits = re.sub(r"\D", "", str(text or ""))
    if not digits or len(digits) > 6:
        return ""
    digits = digits.zfill(6)
    hour, minute, second = int(digits[:2]), int(digits[2:4]), int(digits[4:])
    if hour > 23 or minute > 59 or second > 59:
        return ""
    return f"{hour:02d}:{minute:02d}:{second:02d}"


def _text(fragment: str) -> str:
    return html_lib.unescape(_TAG.sub("", fragment)).replace("\xa0", " ").strip()


def _item(code: object, date: object, clock: object, subject: object, **extra: str) -> Optional[MaterialNewsItem]:
    ticker = str(code or "").strip()
    day, moment = _iso_date(date), _iso_time(clock)
    title = str(subject or "").strip()
    if not (ticker and day and moment and title):
        return None
    # OpenAPI 的文字欄位帶 HTML 字元參照（&#12198;），存進資料庫前還原成字
    return MaterialNewsItem(ticker=ticker, announced_at=f"{day}T{moment}", subject=html_lib.unescape(title),
                            **{k: html_lib.unescape(str(v or "")).strip() for k, v in extra.items()})


def _html_rows(html: str, what: str, skeleton: str) -> List[str]:
    if _is_security_block(html):
        raise MaterialNewsError(f"{what}：MOPS 安全性阻擋頁")
    rows = _ROW.findall(html)
    if not rows and skeleton not in html:
        raise MaterialNewsError(f"{what}：回應不是預期的頁面（找不到 {skeleton}）")
    return rows


def parse_realtime_html(html: str) -> List[MaterialNewsItem]:
    """即時重大訊息頁：欄位依序是代號、簡稱、發言日期、發言時間、主旨。"""
    rows = _html_rows(html, "即時重大訊息", "t05sr01_1")
    items = []
    for row in rows:
        cells = [_text(c) for c in _CELL.findall(row)]
        if len(cells) < 5:
            continue
        item = _item(cells[0], cells[2], cells[3], cells[4], company=cells[1])
        if item:
            items.append(item)
    if rows and not items:
        raise MaterialNewsError("即時重大訊息：有資料列但一筆都解析不出來，欄位可能改了")
    return items


def parse_daily_html(html: str) -> List[MaterialNewsItem]:
    """依日期查詢頁：欄位依序是發言日期、發言時間、代號、名稱、主旨；隱藏欄位帶條款、事實發生日、說明。"""
    rows = _html_rows(html, "依日期重大訊息", "t05st02")
    items = []
    for row in rows:
        cells = [_text(c) for c in _CELL.findall(row)[:5]]
        if len(cells) < 5:
            continue
        hidden = {k: html_lib.unescape(v).strip() for k, v in _HIDDEN.findall(row)}
        typek = _TYPEK.search(row)
        item = _item(cells[2], cells[0], cells[1], cells[4], company=cells[3],
                     market=_TYPEK_MARKET.get(typek.group(1) if typek else "", ""),
                     clause=f"第{hidden['6']}款" if hidden.get("6") else "",
                     fact_date=_iso_date(hidden.get("7")), description=hidden.get("8", ""))
        if item:
            items.append(item)
    if rows and not items:
        raise MaterialNewsError("依日期重大訊息：有資料列但一筆都解析不出來，欄位可能改了")
    return items


def parse_openapi(payload: object, market: str) -> List[MaterialNewsItem]:
    """上市（公司代號／公司名稱／「主旨 」）與上櫃（SecuritiesCompanyCode／CompanyName／主旨）的每日彙總。"""
    if not isinstance(payload, list):
        raise MaterialNewsError(f"{market} OpenAPI：回應不是清單")
    items = []
    for raw in payload:
        if not isinstance(raw, dict):
            continue
        row = {str(k).strip(): v for k, v in raw.items()}
        item = _item(row.get("公司代號") or row.get("SecuritiesCompanyCode"), row.get("發言日期"),
                     row.get("發言時間"), row.get("主旨"),
                     company=row.get("公司名稱") or row.get("CompanyName") or "", market=market,
                     clause=row.get("符合條款") or "", fact_date=_iso_date(row.get("事實發生日")),
                     description=row.get("說明") or "")
        if item:
            items.append(item)
    if payload and not items:
        raise MaterialNewsError(f"{market} OpenAPI：有 {len(payload)} 列但一筆都解析不出來，欄位可能改了")
    return items


def openapi_report_date(payload: object) -> str:
    """OpenAPI 這一版的出表日期（上市「出表日期」、上櫃「Date」）；沒有資料列時回空字串。"""
    if isinstance(payload, list) and payload and isinstance(payload[0], dict):
        row = {str(k).strip(): v for k, v in payload[0].items()}
        return _iso_date(row.get("出表日期") or row.get("Date"))
    return ""


# ---------------------------------------------------------------- 抓取

def _request(session, method: str, url: str, *, data: Optional[dict] = None,
             timeout: float = REQUEST_TIMEOUT_SECONDS) -> bytes:
    try:
        resp = session.request(method, url, data=data, timeout=timeout)
    except Exception as exc:  # requests 的各種連線例外
        raise MaterialNewsError(f"{type(exc).__name__}: {exc}") from exc
    if resp.status_code != 200:
        raise MaterialNewsError(f"HTTP {resp.status_code}")
    if not resp.content:
        raise MaterialNewsError("空的回應")
    return bytes(resp.content)


def _decode(content: bytes) -> str:
    return content.decode("utf-8", errors="replace")


def _json(content: bytes) -> object:
    try:
        return json.loads(content.decode("utf-8-sig"))
    except ValueError as exc:
        raise MaterialNewsError(f"不是 JSON：{exc}") from exc


def _daily_form(day: dt.date) -> dict:
    return {"encodeURIComponent": "1", "step": "1", "step00": "0", "firstin": "1", "off": "1", "TYPEK": "all",
            "year": str(day.year - 1911), "month": f"{day.month:02d}", "day": f"{day.day:02d}"}


_REALTIME_FORM = {"encodeURIComponent": "1", "step": "0", "firstin": "1", "off": "1", "TYPEK": "all"}


# ---------------------------------------------------------------- 寫入

def _pending(db, items: Sequence[MaterialNewsItem], source: str) -> tuple:
    """回傳（這個來源還沒寫過的公告、其中資料庫完全沒有的筆數）。"""
    dates = sorted({i.announced_date for i in items})
    known: Dict[tuple, str] = {}
    for start in range(0, len(dates), 200):
        chunk = dates[start:start + 200]
        marks = ",".join("?" for _ in chunk)
        for row in db.conn.execute(
                "SELECT ticker, announced_at, subject_key, sources FROM material_news "
                f"WHERE announced_date IN ({marks})", chunk):
            known[(row[0], row[1], row[2])] = row[3] or ""
    todo: Dict[tuple, MaterialNewsItem] = {}
    for item in items:
        if item.key in todo:
            continue
        seen = known.get(item.key)
        if seen is None or source not in seen.split(","):
            todo[item.key] = item
    return list(todo.values()), sum(1 for key in todo if key not in known)


_UPSERT = (
    f"INSERT INTO material_news ({', '.join(COLUMNS)}) VALUES ({', '.join('?' for _ in COLUMNS)}) "
    "ON CONFLICT(ticker, announced_at, subject_key) DO UPDATE SET "
    + ", ".join(f"{col} = CASE WHEN material_news.{col} = '' THEN excluded.{col} ELSE material_news.{col} END"
                for col in ("company", "market", "clause", "fact_date", "description"))
    + ", sources = CASE WHEN instr(',' || material_news.sources || ',', ',' || excluded.source || ',') > 0 "
      "THEN material_news.sources ELSE material_news.sources || ',' || excluded.source END"
    ", retrieved_at = excluded.retrieved_at"
)


def store(registry, source: str, url: str, content: bytes, items: Sequence[MaterialNewsItem], *,
          as_of: str, stamp: str, suffix: str, mime_type: str) -> dict:
    """有這個來源還沒寫過的公告才登錄原始回應並寫入；回傳解析筆數與新增筆數。"""
    todo, new = _pending(registry.db, items, source)
    result = {"rows": len(items), "new": new, "updated": len(todo) - new, "document_id": ""}
    if not todo:
        return result
    document = registry.capture_document(
        source, content, source_url=url, source_ref=as_of, title=f"{source} {as_of}",
        kind="http_response", suffix=suffix, mime_type=mime_type, as_of=as_of, retrieved_at=stamp,
        metadata={"rows": len(items), "new": new})
    result["document_id"] = document.document_id
    with registry.db.transaction(immediate=True) as c:
        c.executemany(_UPSERT, [
            (i.ticker, i.announced_at, i.subject_key, i.announced_date, i.company, i.market, i.subject,
             i.clause, i.fact_date, i.description, source, source, url, document.document_id,
             stamp, stamp, "ok") for i in todo])
    return result


# ---------------------------------------------------------------- 收集

def _status_path(root: Path) -> Path:
    return Path(root) / STATUS_RELATIVE_PATH


def load_status(root: Path) -> dict:
    return read_json(_status_path(root))


@dataclass
class _Run:
    root: Path
    session: Any
    now: dt.datetime
    deadline: Optional[float]
    registry: Any = None
    sources: Dict[str, dict] = field(default_factory=dict)
    daily_done: List[str] = field(default_factory=list)
    daily_failed: List[str] = field(default_factory=list)

    @property
    def stamp(self) -> str:
        return self.now.isoformat(timespec="seconds")

    def timeout(self) -> float:
        if self.deadline is None:
            return REQUEST_TIMEOUT_SECONDS
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise MaterialNewsError("超過這一輪的時間上限，留到下一輪")
        return max(1.0, min(REQUEST_TIMEOUT_SECONDS, remaining))

    def step(self, source: str, work: Callable[[], dict]) -> Optional[dict]:
        entry = self.sources.setdefault(source, {"status": "ok", "rows": 0, "new": 0, "updated": 0, "requests": 0})
        entry["requests"] += 1
        try:
            result = work()
        except MaterialNewsError as exc:
            entry.update(status="failed", error=str(exc)[:300])
            return None
        except sqlite3.Error as exc:
            entry.update(status="failed", error=f"資料庫寫入失敗：{type(exc).__name__}: {exc}"[:300])
            return None
        for key in ("rows", "new", "updated"):
            entry[key] += result.get(key, 0)
        for key in ("report_date", "latest_announced_at"):
            if result.get(key):
                entry[key] = max(entry.get(key, ""), result[key])
        return result


def _latest(items: Sequence[MaterialNewsItem]) -> str:
    return max((i.announced_at for i in items), default="")


def _collect_realtime(run: _Run) -> dict:
    content = _request(run.session, "POST", URL_REALTIME, data=_REALTIME_FORM, timeout=run.timeout())
    items = parse_realtime_html(_decode(content))
    out = store(run.registry, SOURCE_REALTIME, URL_REALTIME, content, items, as_of=run.now.date().isoformat(),
                stamp=run.stamp, suffix="html", mime_type="text/html; charset=utf-8")
    return dict(out, latest_announced_at=_latest(items))


def _collect_openapi(run: _Run, source: str, url: str, market: str) -> dict:
    content = _request(run.session, "GET", url, timeout=run.timeout())
    payload = _json(content)
    items = parse_openapi(payload, market)
    report_date = openapi_report_date(payload)
    out = store(run.registry, source, url, content, items, as_of=report_date or run.now.date().isoformat(),
                stamp=run.stamp, suffix="json", mime_type="application/json")
    return dict(out, report_date=report_date, latest_announced_at=_latest(items))


def _collect_daily(run: _Run, day: dt.date) -> dict:
    content = _request(run.session, "POST", URL_MOPS_DAILY, data=_daily_form(day), timeout=run.timeout())
    items = parse_daily_html(_decode(content))
    out = store(run.registry, SOURCE_MOPS_DAILY, URL_MOPS_DAILY, content, items, as_of=day.isoformat(),
                stamp=run.stamp, suffix="html", mime_type="text/html; charset=utf-8")
    return dict(out, latest_announced_at=_latest(items))


def _days(start: dt.date, end: dt.date) -> List[dt.date]:
    return [start + dt.timedelta(days=n) for n in range((end - start).days + 1)]


def collect(root: Path, *, mode: str = "intraday", session: Any = None, now: Optional[dt.datetime] = None,
            deadline_seconds: Optional[float] = DEFAULT_DEADLINE_SECONDS, gap_days: int = DEFAULT_GAP_DAYS,
            start: Optional[dt.date] = None, end: Optional[dt.date] = None,
            pause_seconds: float = BACKFILL_PAUSE_SECONDS, sleep: Callable[[float], None] = time.sleep) -> dict:
    """收集一輪。各來源互不影響：一個失敗，其他照常寫入；有任何來源失敗時 status 不是 ok。

    - intraday：只抓即時頁（一次請求）。
    - full：即時頁＋上市、上櫃 OpenAPI（今天這一版已經收過就跳過）＋最近 gap_days 天裡還沒補過的日期各查一次依日期頁。
    - backfill：start～end 每天查一次依日期頁，請求之間停 pause_seconds 秒。
    """
    from bot.source_registry import SourceRegistry

    if mode not in {"intraday", "full", "backfill"}:
        raise ValueError(f"unknown mode: {mode}")
    root = Path(root)
    now = now or now_tw()
    today = now.date()
    previous = load_status(root)
    run = _Run(root=root, session=session or _new_session(), now=now,
               deadline=time.monotonic() + deadline_seconds if deadline_seconds else None)
    done_before = set(previous.get("daily_done") or [])
    with SourceRegistry(root) as registry:
        run.registry = registry
        if mode in {"intraday", "full"}:
            run.step(SOURCE_REALTIME, lambda: _collect_realtime(run))
        if mode == "full":
            for source, url, market in ((SOURCE_TWSE_OPENAPI, URL_TWSE_OPENAPI, "twse"),
                                        (SOURCE_TPEX_OPENAPI, URL_TPEX_OPENAPI, "tpex")):
                if (previous.get("sources") or {}).get(source, {}).get("report_date") == today.isoformat():
                    run.sources[source] = {"status": "skipped", "note": "今天這一版已經收過",
                                           "report_date": today.isoformat()}
                    continue
                run.step(source, lambda s=source, u=url, m=market: _collect_openapi(run, s, u, m))
            days = [d for d in _days(today - dt.timedelta(days=max(0, gap_days)), today - dt.timedelta(days=1))
                    if d.isoformat() not in done_before]
        elif mode == "backfill":
            if start is None or end is None or start > end:
                raise ValueError("backfill 需要 start <= end")
            days = _days(start, end)
        else:
            days = []
        for index, day in enumerate(days):
            if index:
                sleep(pause_seconds)
            ok = run.step(SOURCE_MOPS_DAILY, lambda d=day: _collect_daily(run, d))
            if ok is None:
                run.daily_failed.append(day.isoformat())
                if run.deadline is not None and time.monotonic() >= run.deadline:
                    run.daily_failed.extend(d.isoformat() for d in days[index + 1:])
                    break
            elif day < today:  # 當天還沒過完的日期不算補過：晚上還會有新公告
                run.daily_done.append(day.isoformat())
    if run.daily_failed and SOURCE_MOPS_DAILY in run.sources:
        run.sources[SOURCE_MOPS_DAILY]["status"] = "failed"
        run.sources[SOURCE_MOPS_DAILY]["failed_dates"] = run.daily_failed[:30]
    failed = [name for name, entry in run.sources.items() if entry["status"] == "failed"]
    worked = [name for name, entry in run.sources.items() if entry["status"] == "ok"]
    result = {"status": "ok" if not failed else "partial" if worked else "failed", "mode": mode,
              "collected_at": run.stamp, "sources": run.sources,
              "new": sum(e.get("new", 0) for e in run.sources.values())}
    _write_status(root, previous, result, run)
    return result


def _write_status(root: Path, previous: dict, result: dict, run: _Run) -> None:
    """記下每個來源最近一次成功與失敗；新鮮度檢查與查詢函式用它判斷「沒有公告」還是「沒有在收」。"""
    sources = dict(previous.get("sources") or {})
    for name, entry in result["sources"].items():
        if entry["status"] == "skipped":
            continue
        kept = dict(sources.get(name) or {})
        if entry["status"] == "ok":
            kept.update(last_ok_at=run.stamp, last_rows=entry["rows"], last_new=entry["new"], last_error="")
            for key in ("report_date", "latest_announced_at"):
                if entry.get(key):
                    kept[key] = entry[key]
        else:
            kept.update(last_error=entry.get("error", ""), last_error_at=run.stamp)
        sources[name] = kept
    done = sorted(set(previous.get("daily_done") or []) | set(run.daily_done))[-_DAILY_DONE_KEEP:]
    try:
        atomic_json(_status_path(root), {"updated_at": run.stamp, "last_mode": result["mode"],
                                         "last_status": result["status"], "sources": sources, "daily_done": done})
    except OSError:
        pass  # 狀態檔寫不進去不影響已經寫入資料庫的公告


# ---------------------------------------------------------------- 查詢

@dataclass(frozen=True)
class MaterialNewsCheck:
    """「當天或前一個交易日收盤後」有沒有重大訊息。

    has_news=False 而 last_collected_at 是空字串或離 as_of 很遠時，代表資料沒有在收，不能當成沒有公告。
    """
    ticker: str
    as_of: str                    # 查詢時間（台灣時間）
    window_start: str             # 前一個交易日收盤（預設 13:30）；只算這之後到 as_of 的公告
    has_news: bool
    items: List[dict]             # 由新到舊；每筆有 announced_at、subject、market、clause、description、sources、first_seen_at
    last_collected_at: str        # 即時來源最近一次成功收集的時間；從沒收過是空字串

    def to_dict(self) -> dict:
        return asdict(self)


def previous_trading_day(day: dt.date, holidays: Iterable[dt.date] = ()) -> dt.date:
    """day 之前最近一個不是週末、也不在 holidays 裡的日子（專案沒有休市日曆，國定假日要由呼叫端給）。"""
    closed = set(holidays)
    cur = day - dt.timedelta(days=1)
    while cur.weekday() >= 5 or cur in closed:
        cur -= dt.timedelta(days=1)
    return cur


def _local_naive(at: dt.datetime) -> dt.datetime:
    if at.tzinfo is not None:
        at = at.astimezone(now_tw().tzinfo)
    return at.replace(tzinfo=None, microsecond=0)


def material_news_since_prev_close(
    ticker: str,
    at: Optional[dt.datetime] = None,
    *,
    root: Optional[Path] = None,
    db_path: Optional[Path] = None,
    close_time: dt.time = MARKET_CLOSE,
    holidays: Iterable[dt.date] = (),
) -> MaterialNewsCheck:
    """ticker 在「前一個交易日收盤之後、到 at 為止」的重大訊息（at 預設現在；沒有時區的時間當成台灣時間）。

    只讀資料庫、不連網。at 之後才公告的不會回傳，回測時不會偷看到未來。
    """
    from bot.stock_db import default_db_path

    moment = _local_naive(at or now_tw())
    start = dt.datetime.combine(previous_trading_day(moment.date(), holidays), close_time)
    path = Path(db_path) if db_path else default_db_path(root)
    rows: List[dict] = []
    if path.exists():
        con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=30)
        con.row_factory = sqlite3.Row
        try:
            rows = [dict(r) for r in con.execute(
                "SELECT ticker, announced_at, company, market, subject, clause, fact_date, description, "
                "sources, first_seen_at FROM material_news "
                "WHERE ticker = ? AND announced_at > ? AND announced_at <= ? ORDER BY announced_at DESC",
                (str(ticker).strip(), start.isoformat(timespec="seconds"), moment.isoformat(timespec="seconds")))]
        except sqlite3.OperationalError:
            rows = []  # 還沒有這張表：從來沒有收過
        finally:
            con.close()
    status_root = Path(root) if root else (path.parent.parent if db_path else Path.cwd())
    collected = ((load_status(status_root).get("sources") or {}).get(SOURCE_REALTIME) or {}).get("last_ok_at", "")
    return MaterialNewsCheck(ticker=str(ticker).strip(), as_of=moment.isoformat(timespec="seconds"),
                             window_start=start.isoformat(timespec="seconds"), has_news=bool(rows),
                             items=rows, last_collected_at=collected)


# ---------------------------------------------------------------- CLI

def main(argv: Optional[Sequence[str]] = None) -> int:
    from bot.cli_encoding import configure_console

    configure_console()
    parser = argparse.ArgumentParser(description="全市場重大訊息收集與查詢（#133）")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--mode", choices=("intraday", "full", "backfill"), default="intraday")
    parser.add_argument("--start", help="backfill 起日 YYYY-MM-DD")
    parser.add_argument("--end", help="backfill 迄日 YYYY-MM-DD")
    parser.add_argument("--gap-days", type=int, default=DEFAULT_GAP_DAYS, help="full：往回補幾天（預設 7）")
    parser.add_argument("--deadline-seconds", type=float, default=None,
                        help="這一輪最多跑幾秒（intraday／full 預設 120；backfill 預設不限）")
    parser.add_argument("--query", metavar="TICKER", help="不收集，只查這個代號當天或前一交易日收盤後的重大訊息")
    parser.add_argument("--at", help="--query 的時間點（台灣時間 ISO 格式；預設現在）")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if args.query:
        check = material_news_since_prev_close(
            args.query, dt.datetime.fromisoformat(args.at) if args.at else None, root=root)
        print(json.dumps(check.to_dict(), ensure_ascii=False, indent=1))
        return 0
    if args.mode == "backfill" and not (args.start and args.end):
        parser.error("backfill 要給 --start 與 --end")
    deadline = args.deadline_seconds
    if deadline is None:
        deadline = None if args.mode == "backfill" else DEFAULT_DEADLINE_SECONDS
    result = collect(root, mode=args.mode, deadline_seconds=deadline, gap_days=args.gap_days,
                     start=dt.date.fromisoformat(args.start) if args.start else None,
                     end=dt.date.fromisoformat(args.end) if args.end else None)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    if result["status"] != "ok":
        # 排程器拿最後一行輸出當失敗原因；沒有這行，通知裡只會是一個「}」（2026-12-28、12-29 的 HTTP 502）
        failed = [f"{name} {info.get('error') or info.get('status')}"
                  for name, info in (result.get("sources") or {}).items()
                  if isinstance(info, dict) and info.get("status") not in ("ok", "skipped")]
        print("沒收完：" + ("；".join(failed) or str(result["status"])), flush=True)
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
