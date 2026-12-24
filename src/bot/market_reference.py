"""market_reference -- 加權指數日資料與可現股當沖名單（#140）。

來源（交易所網頁的 JSON 介面，2026-12-23 實測；欄位不符就整份拒收）：

- 加權指數：上市 `twse.com.tw/rwd/zh/TAIEX/MI_5MINS_HIST?date=YYYYMMDD`，一次給一個月的開高低收，
  民國年日期、數字有千分位。查未來的月份回「查詢日期大於今日」。
- 可現股當沖名單：
  上市 `twse.com.tw/rwd/zh/dayTrading/TWTB4U?date=YYYYMMDD&selectType=All`、
  上櫃 `tpex.org.tw/www/zh-tw/intraday/list?date=YYYY/MM/DD`。
  名單上的都可以現股當沖；註記欄有值（上市 Y、上櫃 ＊）代表「暫停先賣後買」，仍可先買後賣。
  上櫃另附當天臨時變更交易的證券（disposalData），它們當天暫停現股當沖，存成 eligible=0；上市的回應沒有這一份。
  休市日回空表。**上市查還沒有資料的日期會回前一份名單**（date 欄位是舊的），所以一定要核對回應日期。

寫入：原始回應登錄到 `source_documents`，解析結果寫 `taiex_daily`（每日一列）與
`day_trade_list`（每日每市場每代號一列）。已收齊的日期不再連線，重跑不會多出列。

    python -m bot.market_reference --root C:\\skymiku\\stock                      # 每日：本月指數＋最近 7 天缺的名單
    python -m bot.market_reference --root C:\\skymiku\\stock --mode backfill --start 2026-11 --end 2026-12
    python -m bot.market_reference --root C:\\skymiku\\stock --mode backfill --only taiex --start 2024-01 --end 2026-12
    python -m bot.market_reference --root C:\\skymiku\\stock --query 2330 --date 2026-12-24

查詢函式（只讀資料庫、不連網）：`taiex_prev_close(day)`、`day_trade_status(day, ticker)`、
`day_trade_statuses(day, tickers)`。
"""
from __future__ import annotations

import argparse
import calendar
import datetime as dt
import json
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from bot.backtest_universe import fetch_json
from bot.ex_rights import roc_to_iso
from bot.runtime_state import atomic_json, read_json
from bot.utils import now_tw

TAIEX_URL = "https://www.twse.com.tw/rwd/zh/TAIEX/MI_5MINS_HIST?date={day}&response=json"
TWSE_LIST_URL = "https://www.twse.com.tw/rwd/zh/dayTrading/TWTB4U?date={day}&selectType=All&response=json"
TPEX_LIST_URL = "https://www.tpex.org.tw/www/zh-tw/intraday/list?date={day}&response=json"

SOURCE_TAIEX = "twse_taiex_daily"
MARKETS = ("twse", "tpex")
DATASETS = ("taiex", "daytrade")
MIN_ROWS = {"twse": 500, "tpex": 300}     # 2026-12 上市約 1,250 檔、上櫃約 850 檔
DAILY_LOOKBACK_DAYS = 7
FINAL_HOUR = 15                           # 當天 15:00 前的指數不收；15:00 前收的當天名單之後會重收一次
REQUEST_PAUSE_SECONDS = 3.0
DEFAULT_MAX_AGE_DAYS = 14                 # 查詢往回找的上限（日曆天）；農曆年連假最長約 10 天
STATUS_RELATIVE_PATH = Path("data") / "market_reference" / "status.json"

TAIEX_COLUMNS = ("trade_date", "open", "high", "low", "close",
                 "source", "source_url", "retrieved_at", "quality_status", "source_record_id")
LIST_COLUMNS = ("trade_date", "market", "symbol", "name", "eligible", "sell_first_suspended", "note",
                "source", "source_url", "retrieved_at", "quality_status", "source_record_id")

_LIST_FIELDS = ("證券代號", "證券名稱", "暫停現股賣出後現款買進當沖註記")
_ALTERED_NOTE = "當日臨時變更交易"


# ---------------------------------------------------------------- 解析

def _index(text: object) -> float:
    try:
        value = float(str(text).replace(",", "").strip())
    except ValueError:
        raise ValueError(f"指數不是數字：{text!r}") from None
    if value <= 0:
        raise ValueError(f"指數不是正數：{text!r}")
    return value


def _columns(fields: Sequence[object], expected: Sequence[str], what: str) -> List[int]:
    clean = [re.sub(r"\s+", "", str(f)) for f in fields]     # 上市的註記欄名有時夾一個換行
    missing = [name for name in expected if name not in clean]
    if missing:
        raise ValueError(f"{what} 欄位與預期不符，缺 {missing}：{clean}")
    return [clean.index(name) for name in expected]


def parse_taiex(payload: dict, month: dt.date) -> List[dict]:
    """一個月的加權指數；還沒有資料的月份回空清單。"""
    stat = str(payload.get("stat", ""))
    if "沒有符合條件" in stat:
        return []
    if stat.upper() != "OK":
        raise ValueError(f"加權指數回應狀態：{stat!r}")
    idx = _columns(payload.get("fields") or [], ("日期", "開盤指數", "最高指數", "最低指數", "收盤指數"), "加權指數")
    data = payload.get("data") or []
    total = payload.get("total")
    if isinstance(total, int) and total != len(data):
        raise ValueError(f"加權指數回應 {len(data)} 列，總數 {total}")
    rows = []
    for raw in data:
        day = roc_to_iso(str(raw[idx[0]]))
        if day[:7] != month.strftime("%Y-%m"):
            raise ValueError(f"加權指數日期 {raw[idx[0]]!r} 不在 {month:%Y-%m}")
        open_, high, low, close = (_index(raw[i]) for i in idx[1:])
        if low > min(open_, close) or high < max(open_, close):
            raise ValueError(f"加權指數高低點不合理：{raw}")
        rows.append({"trade_date": day, "open": open_, "high": high, "low": low, "close": close})
    if len({r["trade_date"] for r in rows}) != len(rows):
        raise ValueError("加權指數有重複日期")
    return rows


def _list_rows(data: Sequence[Sequence[object]], idx: Sequence[int], market: str) -> List[dict]:
    rows = []
    for raw in data:
        symbol, name, note = (str(raw[i]).strip() for i in idx)
        if not symbol:
            raise ValueError(f"{market} 當沖名單有沒有代號的列：{raw}")
        rows.append({"market": market, "symbol": symbol, "name": name, "eligible": 1,
                     "sell_first_suspended": int(bool(note)), "note": note})
    if len(rows) < MIN_ROWS[market]:
        raise ValueError(f"{market} 當沖名單只有 {len(rows)} 檔，少於 {MIN_ROWS[market]}，視為不完整")
    if len({r["symbol"] for r in rows}) != len(rows):
        raise ValueError(f"{market} 當沖名單有重複代號")
    return rows


def parse_twse_list(payload: dict, day: dt.date, today: dt.date) -> Optional[List[dict]]:
    """回傳 None 代表那天沒有名單（休市，或今天的還沒公布）。"""
    stat = str(payload.get("stat", ""))
    if "沒有符合條件" in stat:
        return None
    if stat.upper() != "OK":
        raise ValueError(f"TWSE 當沖名單回應狀態：{stat!r}")
    got = str(payload.get("date", ""))
    if got != day.strftime("%Y%m%d"):
        if day >= today and got < day.strftime("%Y%m%d"):   # 還沒公布時會回上一份名單
            return None
        raise ValueError(f"TWSE 當沖名單日期 {got!r} 不是 {day.isoformat()}")
    # 兩張表的順序不固定，所以用標題找：有統計後標題變成「…當日沖銷交易標的及成交量值」
    tables = [t for t in payload.get("tables") or [] if "當日沖銷交易標的" in str(t.get("title", ""))]
    if len(tables) != 1:
        raise ValueError(f"TWSE 回應裡有 {len(tables)} 份當沖名單")
    table = tables[0]
    data = table.get("data") or []
    total = table.get("total")
    if isinstance(total, int) and total != len(data):
        raise ValueError(f"TWSE 當沖名單 {len(data)} 列，總數 {total}")
    idx = _columns(table.get("fields") or [], _LIST_FIELDS, "上市當沖名單")
    return _list_rows(data, idx, "twse") if data else None


def parse_tpex_list(payload: dict, day: dt.date, today: dt.date) -> Optional[List[dict]]:
    tables = payload.get("tables") or []
    if str(payload.get("stat", "")).lower() != "ok" or not tables:
        raise ValueError(f"TPEx 當沖名單回應狀態：{payload.get('stat')!r}")
    if str(payload.get("date", "")) != day.strftime("%Y%m%d"):
        raise ValueError(f"TPEx 當沖名單日期 {payload.get('date')!r} 不是 {day.isoformat()}")
    table = tables[0]
    data = table.get("data") or []
    total = table.get("totalCount")
    if isinstance(total, int) and total != len(data):
        raise ValueError(f"TPEx 當沖名單 {len(data)} 列，總數 {total}")
    idx = _columns(table.get("fields") or [], _LIST_FIELDS, "上櫃當沖名單")
    if not data:
        return None
    rows = {r["symbol"]: r for r in _list_rows(data, idx, "tpex")}
    for raw in table.get("disposalData") or []:
        symbol, name = str(raw[0]).strip(), str(raw[1]).strip()
        rows[symbol] = {"market": "tpex", "symbol": symbol, "name": name, "eligible": 0,
                        "sell_first_suspended": 1, "note": _ALTERED_NOTE}
    return list(rows.values())


_LISTS = {"twse": ("twse_day_trade_list", TWSE_LIST_URL, "%Y%m%d", parse_twse_list),
          "tpex": ("tpex_day_trade_list", TPEX_LIST_URL, "%Y/%m/%d", parse_tpex_list)}


# ---------------------------------------------------------------- 寫入

def _capture(registry, source: str, url: str, payload: dict, as_of: str, stamp: str, rows: int) -> str:
    return registry.capture_document(
        source, json.dumps(payload, ensure_ascii=False), source_url=url, source_ref=as_of,
        title=f"{source} {as_of}", kind="http_response", suffix="json", mime_type="application/json",
        as_of=as_of, retrieved_at=stamp, metadata={"rows": rows}).document_id


def _store_taiex(registry, url: str, payload: dict, rows: List[dict], stamp: str) -> Tuple[int, int]:
    """只寫新的日期與數值有變的日期；都沒有就不登錄原始回應。回傳（新增、更新）。"""
    if not rows:
        return 0, 0
    known = {r[0]: tuple(r[1:]) for r in registry.db.conn.execute(
        "SELECT trade_date, open, high, low, close FROM taiex_daily WHERE trade_date BETWEEN ? AND ?",
        (rows[0]["trade_date"], rows[-1]["trade_date"]))}
    todo = [r for r in rows if known.get(r["trade_date"]) != (r["open"], r["high"], r["low"], r["close"])]
    if not todo:
        return 0, 0
    document_id = _capture(registry, SOURCE_TAIEX, url, payload, rows[-1]["trade_date"], stamp, len(rows))
    full = [dict(r, source=SOURCE_TAIEX, source_url=url, retrieved_at=stamp, quality_status="ok",
                 source_record_id=document_id) for r in todo]
    with registry.db.transaction(immediate=True) as c:
        c.executemany(f"INSERT OR REPLACE INTO taiex_daily ({', '.join(TAIEX_COLUMNS)}) "
                      f"VALUES ({', '.join('?' for _ in TAIEX_COLUMNS)})",
                      [tuple(r[col] for col in TAIEX_COLUMNS) for r in full])
    new = sum(1 for r in todo if r["trade_date"] not in known)
    return new, len(todo) - new


def _store_list(registry, market: str, url: str, payload: dict, rows: List[dict], iso: str, stamp: str) -> int:
    """整份換掉那一天那個市場的名單（15:00 前收過的當天名單會重收），回傳比原本多出的代號數。"""
    source = _LISTS[market][0]
    document_id = _capture(registry, source, url, payload, iso, stamp, len(rows))
    full = [dict(r, trade_date=iso, source=source, source_url=url, retrieved_at=stamp, quality_status="ok",
                 source_record_id=document_id) for r in rows]
    with registry.db.transaction(immediate=True) as c:
        before = {r[0] for r in c.execute(
            "SELECT symbol FROM day_trade_list WHERE trade_date=? AND market=?", (iso, market)).fetchall()}
        c.execute("DELETE FROM day_trade_list WHERE trade_date=? AND market=?", (iso, market))
        c.executemany(f"INSERT INTO day_trade_list ({', '.join(LIST_COLUMNS)}) "
                      f"VALUES ({', '.join('?' for _ in LIST_COLUMNS)})",
                      [tuple(r[col] for col in LIST_COLUMNS) for r in full])
    return sum(1 for r in rows if r["symbol"] not in before)


# ---------------------------------------------------------------- 收集

def load_status(root: Path) -> dict:
    return read_json(Path(root) / STATUS_RELATIVE_PATH)


def _months(start: dt.date, end: dt.date) -> List[dt.date]:
    out, cur = [], start.replace(day=1)
    while cur <= end:
        out.append(cur)
        cur = (cur + dt.timedelta(days=32)).replace(day=1)
    return out


def _has_index(db, iso: str) -> bool:
    return db.conn.execute("SELECT 1 FROM taiex_daily WHERE trade_date=?", (iso,)).fetchone() is not None


def _is_closed(db, day: dt.date, months_done: Iterable[str]) -> bool:
    """用加權指數判斷過去某天是不是休市：那個月收到更後面的日期（或整月收完）卻沒有這一天。"""
    iso, month = day.isoformat(), day.strftime("%Y-%m")
    if _has_index(db, iso):
        return False
    return month in months_done or db.conn.execute(
        "SELECT 1 FROM taiex_daily WHERE trade_date > ? AND trade_date <= ? LIMIT 1",
        (iso, f"{month}-31")).fetchone() is not None


def _list_is_final(db, iso: str, market: str) -> bool:
    latest = db.conn.execute("SELECT MAX(retrieved_at) FROM day_trade_list WHERE trade_date=? AND market=?",
                             (iso, market)).fetchone()[0]
    return bool(latest) and latest[:16] >= f"{iso}T{FINAL_HOUR:02d}:00"


def collect(root: Path, *, mode: str = "daily", start: Optional[dt.date] = None, end: Optional[dt.date] = None,
            datasets: Sequence[str] = DATASETS, fetcher: Callable = fetch_json,
            now: Optional[dt.datetime] = None, pause: float = REQUEST_PAUSE_SECONDS,
            sleep: Callable[[float], None] = time.sleep) -> dict:
    """收集一輪；單一月份或單日單市場失敗記在 errors，其餘照收，有任何失敗時 status 不是 ok。

    - daily：本月的加權指數（上個月沒收完整就一起收）＋最近 DAILY_LOOKBACK_DAYS 天缺的當沖名單。
    - backfill：start～end 涵蓋的每個月各一次加權指數請求、每個交易日各兩次名單請求。
    """
    from bot.source_registry import SourceRegistry

    if mode not in {"daily", "backfill"}:
        raise ValueError(f"unknown mode: {mode}")
    root, now = Path(root), now or now_tw()
    today, final = now.date(), now.hour >= FINAL_HOUR
    done = set(load_status(root).get("taiex_months_done") or [])
    if mode == "backfill":
        if start is None or end is None or start > end:
            raise ValueError("backfill 需要 start <= end")
        end = min(end, today)
        months = _months(start, end)
    else:
        start, end = today - dt.timedelta(days=DAILY_LOOKBACK_DAYS), today
        months = [m for m in _months(today.replace(day=1) - dt.timedelta(days=1), today)
                  if m.strftime("%Y-%m") not in done]
    stamp = now.isoformat(timespec="seconds")
    result: dict = {"status": "ok", "mode": mode, "start": start.isoformat(), "end": end.isoformat(),
                    "collected_at": stamp, "requests": 0,
                    "taiex": {"rows": 0, "new": 0, "updated": 0}, "daytrade": {"rows": 0, "new": 0, "days": []},
                    "no_data": [], "errors": []}

    def fetch(url: str) -> dict:
        if result["requests"] and pause > 0:
            sleep(pause)
        result["requests"] += 1
        return fetcher(url)

    def failed(what: str, error: str) -> None:
        result["errors"].append({"what": what, "error": error[:300]})

    with SourceRegistry(root) as registry:
        if "taiex" in datasets:
            for month in months:
                label = month.strftime("%Y-%m")
                current = label == today.strftime("%Y-%m")
                if mode == "daily" and current and _has_index(registry.db, today.isoformat()):
                    continue
                url = TAIEX_URL.format(day=month.strftime("%Y%m%d"))
                try:
                    payload = fetch(url)
                    rows = [r for r in parse_taiex(payload, month) if final or r["trade_date"] < today.isoformat()]
                    new, updated = _store_taiex(registry, url, payload, rows, stamp)
                except Exception as exc:  # noqa: BLE001 - 單月失敗不擋其他月份與名單
                    failed(f"taiex:{label}", f"{type(exc).__name__}: {exc}")
                    continue
                for key, value in (("rows", len(rows)), ("new", new), ("updated", updated)):
                    result["taiex"][key] += value
                if not rows:
                    result["no_data"].append(f"taiex:{label}")
                elif not current:
                    done.add(label)
        if "daytrade" in datasets:
            for offset in range((end - start).days + 1):
                day = start + dt.timedelta(days=offset)
                iso = day.isoformat()
                if day.weekday() >= 5 or (day < today and _is_closed(registry.db, day, done)):
                    continue
                for market in MARKETS:
                    if _list_is_final(registry.db, iso, market):
                        continue
                    _, template, fmt, parser = _LISTS[market]
                    url = template.format(day=day.strftime(fmt))
                    try:
                        payload = fetch(url)
                        rows = parser(payload, day, today)
                        if rows is None:
                            result["no_data"].append(f"{iso}:{market}")
                            if _has_index(registry.db, iso):
                                raise ValueError("加權指數有這一天，名單卻是空的")
                            continue
                        new = _store_list(registry, market, url, payload, rows, iso, stamp)
                    except Exception as exc:  # noqa: BLE001 - 單日單市場失敗不擋其他日子
                        failed(f"{iso}:{market}", f"{type(exc).__name__}: {exc}")
                        continue
                    result["daytrade"]["rows"] += len(rows)
                    result["daytrade"]["new"] += new
                    result["daytrade"]["days"].append(f"{iso}:{market}")
        # 今天有名單代表今天開市；收盤後指數還沒出來就算沒收齊，讓排程稍後重試
        if (mode == "daily" and final and set(datasets) == set(DATASETS) and not result["errors"]
                and not _has_index(registry.db, today.isoformat())
                and registry.db.conn.execute(
                    "SELECT 1 FROM day_trade_list WHERE market IN (?, ?) AND trade_date=? LIMIT 1",
                    (*MARKETS, today.isoformat())).fetchone()):
            failed(f"taiex:{today.isoformat()}", "今天有當沖名單，但加權指數還沒有今天的收盤")
    if result["errors"]:
        saved = result["taiex"]["rows"] or result["daytrade"]["rows"]
        result["status"] = "partial" if saved else "failed"
    try:
        atomic_json(root / STATUS_RELATIVE_PATH, {
            "updated_at": stamp, "last_mode": mode, "last_status": result["status"],
            "last_errors": result["errors"][:10], "taiex_months_done": sorted(done)})
    except OSError:
        pass  # 狀態檔寫不進去不影響已經寫入資料庫的資料
    return result


# ---------------------------------------------------------------- 查詢

@dataclass(frozen=True)
class TaiexPrevClose:
    """某一天之前最近一個有資料的交易日的加權指數收盤與漲跌幅。"""
    as_of: str
    trade_date: str
    close: float
    prev_trade_date: str              # 再前一個交易日；沒有資料時是空字串
    prev_close: Optional[float]
    change_pct: Optional[float]       # 百分比，跌 3.61% 是 -3.61；沒有再前一天的資料時是 None
    gap_weekdays: int                 # trade_date 與 as_of 之間缺幾個工作日；0 正常，大於 0 是遇到休市或漏收

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class DayTradeStatus:
    """某代號某一天可不可以現股當沖。

    eligible：True 可以、False 不可以、None 沒有資料（不能當成不可以）。
    exact=False 代表當天的名單還沒收到，用 list_date 那天的名單近似。
    """
    ticker: str
    as_of: str
    eligible: Optional[bool]
    sell_first_suspended: Optional[bool]   # 暫停先賣後買（仍可先買後賣）；只有 eligible=True 時有意義
    market: str                            # twse／tpex；不在名單上時是空字串
    list_date: str
    exact: bool
    reason: str                            # listed／altered_trading／not_listed／no_data

    def to_dict(self) -> dict:
        return asdict(self)


def _as_date(day: object) -> dt.date:
    if isinstance(day, dt.datetime):
        return day.date()
    return day if isinstance(day, dt.date) else dt.date.fromisoformat(str(day)[:10])


def _read(root: Optional[Path], db_path: Optional[Path], work: Callable[[sqlite3.Connection], object]):
    """唯讀開資料庫；資料庫或資料表還不存在時回 None。"""
    from bot.stock_db import default_db_path

    path = Path(db_path) if db_path else default_db_path(root)
    if not path.exists():
        return None
    with closing(sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=30)) as con:
        try:
            return work(con)
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):
                return None
            raise


def _weekdays_between(first: dt.date, last: dt.date) -> int:
    return sum(1 for n in range(1, (last - first).days) if (first + dt.timedelta(days=n)).weekday() < 5)


def taiex_prev_close(day: object, *, root: Optional[Path] = None, db_path: Optional[Path] = None,
                     max_age_days: int = DEFAULT_MAX_AGE_DAYS) -> Optional[TaiexPrevClose]:
    """day 的前一個交易日的加權指數收盤與漲跌幅；往回 max_age_days 天都沒有資料時回 None。

    不會用到 day 當天的指數，盤中與回測都可以直接用。
    """
    target = _as_date(day)
    rows = _read(root, db_path, lambda con: con.execute(
        "SELECT trade_date, close FROM taiex_daily WHERE trade_date < ? ORDER BY trade_date DESC LIMIT 2",
        (target.isoformat(),)).fetchall())
    if not rows:
        return None
    latest = dt.date.fromisoformat(rows[0][0])
    if (target - latest).days > max_age_days:
        return None
    close, prev_date, prev_close, change = float(rows[0][1]), "", None, None
    # 中間缺了整個月時，兩列不是相鄰的交易日，算出來的漲跌幅沒有意義
    if len(rows) > 1 and (latest - dt.date.fromisoformat(rows[1][0])).days <= DEFAULT_MAX_AGE_DAYS:
        prev_date, prev_close = rows[1][0], float(rows[1][1])
        change = round((close / prev_close - 1) * 100, 4)
    return TaiexPrevClose(as_of=target.isoformat(), trade_date=rows[0][0], close=close, prev_trade_date=prev_date,
                          prev_close=prev_close, change_pct=change, gap_weekdays=_weekdays_between(latest, target))


def day_trade_statuses(day: object, tickers: Sequence[str], *, root: Optional[Path] = None,
                       db_path: Optional[Path] = None,
                       max_age_days: int = DEFAULT_MAX_AGE_DAYS) -> Dict[str, DayTradeStatus]:
    """一次查多檔。每個市場用 day 當天的名單；還沒收到就用 max_age_days 天內最近的一份（0＝只認當天）。"""
    target = _as_date(day)
    iso, oldest = target.isoformat(), (target - dt.timedelta(days=max_age_days)).isoformat()

    def load(con: sqlite3.Connection) -> Tuple[Dict[str, str], Dict[str, tuple]]:
        dates, found = {}, {}
        for market in MARKETS:
            latest = con.execute("SELECT MAX(trade_date) FROM day_trade_list "
                                 "WHERE market=? AND trade_date BETWEEN ? AND ?", (market, oldest, iso)).fetchone()[0]
            if not latest:
                continue
            dates[market] = latest
            for ticker in wanted:
                row = con.execute("SELECT eligible, sell_first_suspended FROM day_trade_list "
                                  "WHERE trade_date=? AND market=? AND symbol=?", (latest, market, ticker)).fetchone()
                if row:
                    found[ticker] = (market, latest, bool(row[0]), bool(row[1]))
        return dates, found

    wanted = [str(t).strip() for t in tickers]
    dates, found = _read(root, db_path, load) or ({}, {})
    out = {}
    for ticker in wanted:
        if ticker in found:
            market, listed, eligible, suspended = found[ticker]
            out[ticker] = DayTradeStatus(ticker, iso, eligible, suspended, market, listed, listed == iso,
                                         "listed" if eligible else "altered_trading")
        elif len(dates) == len(MARKETS):
            listed = min(dates.values())
            out[ticker] = DayTradeStatus(ticker, iso, False, None, "", listed, listed == iso, "not_listed")
        else:   # 只收到一個市場時，不在名單上可能是另一個市場的股票
            out[ticker] = DayTradeStatus(ticker, iso, None, None, "", "", False, "no_data")
    return out


def day_trade_status(day: object, ticker: str, *, root: Optional[Path] = None, db_path: Optional[Path] = None,
                     max_age_days: int = DEFAULT_MAX_AGE_DAYS) -> DayTradeStatus:
    """ticker 在 day 這天可不可以現股當沖；說明見 DayTradeStatus。"""
    return day_trade_statuses(day, [ticker], root=root, db_path=db_path,
                              max_age_days=max_age_days)[str(ticker).strip()]


# ---------------------------------------------------------------- CLI

def _parse_bound(text: str, *, last: bool) -> dt.date:
    """YYYY-MM-DD，或 YYYY-MM（起日取月初、迄日取月底）。"""
    if re.fullmatch(r"\d{4}-\d{2}", text):
        year, month = int(text[:4]), int(text[5:])
        return dt.date(year, month, calendar.monthrange(year, month)[1] if last else 1)
    return dt.date.fromisoformat(text)


def main(argv: Optional[Sequence[str]] = None) -> int:
    from bot.cli_encoding import configure_console

    configure_console()
    parser = argparse.ArgumentParser(description="加權指數日資料與可現股當沖名單（#140）")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--mode", choices=("daily", "backfill"), default="daily")
    parser.add_argument("--start", help="backfill 起點 YYYY-MM 或 YYYY-MM-DD")
    parser.add_argument("--end", help="backfill 終點 YYYY-MM 或 YYYY-MM-DD")
    parser.add_argument("--only", choices=DATASETS, help="只收其中一種（預設兩種都收）")
    parser.add_argument("--pause", type=float, default=REQUEST_PAUSE_SECONDS, help="兩次請求之間的秒數（至少 3）")
    parser.add_argument("--query", metavar="TICKER", help="不收集，只查這個代號可不可以現股當沖與前一交易日的加權指數")
    parser.add_argument("--date", help="--query 的日期 YYYY-MM-DD（預設今天）")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if args.query:
        day = dt.date.fromisoformat(args.date) if args.date else now_tw().date()
        taiex = taiex_prev_close(day, root=root)
        print(json.dumps({"day_trade": day_trade_status(day, args.query, root=root).to_dict(),
                          "taiex_prev_close": taiex.to_dict() if taiex else None}, ensure_ascii=False, indent=1))
        return 0
    if args.mode == "backfill" and not (args.start and args.end):
        parser.error("backfill 要給 --start 與 --end")
    if args.mode == "daily" and (args.start or args.end):
        parser.error("--start 與 --end 要搭配 --mode backfill")
    result = collect(root, mode=args.mode, datasets=(args.only,) if args.only else DATASETS,
                     start=_parse_bound(args.start, last=False) if args.start else None,
                     end=_parse_bound(args.end, last=True) if args.end else None,
                     pause=max(REQUEST_PAUSE_SECONDS, args.pause))
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
