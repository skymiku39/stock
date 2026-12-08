"""集保戶股權分散表（#62）：每週全市場檔存進 shareholding_distribution，算大戶占比與股東人數。

來源：集保結算所開放資料 `getOD.ashx?id=1-5`，只提供最新一週（資料日期是每週五，或該週最後一個
營業日），所以歷史從開始收的那週往後累積。另外可匯入 `bot.chip_distribution` 以前留下的
`data/chip_distribution/raw_*.json`（同一份 CSV 轉成的 JSON，沒有原始回應可重播）。

持股分級（股數）：1：1～999、2：1,000～5,000、3：5,001～10,000、4：10,001～15,000、
5：15,001～20,000、6：20,001～30,000、7：30,001～40,000、8：40,001～50,000、
9：50,001～100,000、10：100,001～200,000、11：200,001～400,000、12：400,001～600,000、
13：600,001～800,000、14：800,001～1,000,000、15：1,000,001 以上；16 是差異數調整、17 是合計。
級距表沒有找到官方說明，是用次要來源加上各級平均每人股數比對出來的（#62 留言）。
所以「400 張以上」是 12～15 級，「1,000 張以上」是 15 級（嚴格說是超過 1,000 張）。

檢查：表頭逐字比對；所有列同一個資料日期；每檔要有 1～17 級各一列，而且
「1～15 級股數合計 − 第 16 級 = 第 17 級」，不符的那一檔不存（記在 rejected）。

    python -m bot.shareholding --root C:\\skymiku\\stock
    python -m bot.shareholding --root C:\\skymiku\\stock --import-cache
    python -m bot.shareholding --root C:\\skymiku\\stock --report data\\lowprice_universe\\latest.json --output x.json
    python -m bot.shareholding --root C:\\skymiku\\stock --no-fetch --backfill-web data\\lowprice_universe\\latest.json

歷史回補（`--backfill-web`）查集保網站個股查詢頁，一檔一週一次，存滿 17 級（第 16 級網站只在不是 0 時才列，
正負號換成開放資料的寫法），quality_status 標 `web`。
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import re
import statistics
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence

from bot.runtime_state import atomic_json
from bot.utils import now_tw

URL = "https://opendata.tdcc.com.tw/getOD.ashx?id=1-5"
SOURCE = "tdcc_shareholding"
HEADER = ["資料日期", "證券代號", "持股分級", "人數", "股數", "占集保庫存數比例%"]
LEVELS = range(1, 18)
LEVEL_DIFF, LEVEL_TOTAL = 16, 17
LARGE_400 = (12, 13, 14, 15)       # 400 張以上
LARGE_1000 = (15,)                 # 1,000 張以上
MIN_SYMBOLS = 1000                 # 少於這個檔數視為回應不完整，整份拒收
COLUMNS = ("symbol", "data_date", "level", "holders", "shares", "pct",
           "source_url", "retrieved_at", "quality_status", "source_record_id")


def _int(text: str, what: str) -> int:
    value = str(text).replace(",", "").strip()
    if not value.lstrip("-").isdigit():
        raise ValueError(f"{what} 不是整數：{text!r}")
    return int(value)


def _iso(yyyymmdd: str) -> str:
    text = str(yyyymmdd).strip()
    try:
        return dt.datetime.strptime(text, "%Y%m%d").date().isoformat()
    except ValueError as exc:
        raise ValueError(f"資料日期格式不符：{text!r}") from exc


def parse_records(records: Iterable[Sequence[str]]) -> dict:
    """records 是不含表頭的列（依 HEADER 的順序）。回傳 {data_date, rows, rejected}。

    格式錯誤（欄數、數字、分級、日期不一致）整份拒收；單檔的分級不齊或合計對不上只拒收那一檔。
    """
    by_symbol: Dict[str, Dict[int, dict]] = {}
    dates = set()
    for line, record in enumerate(records, start=2):
        if not any(str(x).strip() for x in record):
            continue
        if len(record) != len(HEADER):
            raise ValueError(f"第 {line} 列欄數 {len(record)}，預期 {len(HEADER)}")
        date, symbol, level, holders, shares, pct = (str(x).strip() for x in record)
        level_no = _int(level, "持股分級")
        if level_no not in LEVELS:
            raise ValueError(f"第 {line} 列持股分級 {level_no} 不在 1～17")
        dates.add(_iso(date))
        if not symbol:
            raise ValueError(f"第 {line} 列沒有證券代號")
        try:
            pct_value = float(pct.replace(",", ""))
        except ValueError as exc:
            raise ValueError(f"第 {line} 列占比不是數字：{pct!r}") from exc
        levels = by_symbol.setdefault(symbol, {})
        if level_no in levels:
            raise ValueError(f"{symbol} 第 {level_no} 級重複")
        levels[level_no] = {"symbol": symbol, "level": level_no, "holders": _int(holders, "人數"),
                            "shares": _int(shares, "股數"), "pct": pct_value}
    if len(dates) != 1:
        raise ValueError(f"資料日期應只有一個，實際 {sorted(dates)}")
    if len(by_symbol) < MIN_SYMBOLS:
        raise ValueError(f"只有 {len(by_symbol)} 檔，可能不完整")
    data_date = dates.pop()
    rows, rejected = [], []
    for symbol, levels in sorted(by_symbol.items()):
        if set(levels) != set(LEVELS):
            rejected.append({"symbol": symbol, "reason": f"分級不齊：{sorted(levels)}"})
            continue
        listed = sum(levels[n]["shares"] for n in range(1, 16))
        if listed - levels[LEVEL_DIFF]["shares"] != levels[LEVEL_TOTAL]["shares"]:
            rejected.append({"symbol": symbol, "reason": "1～15 級合計 − 第 16 級 ≠ 第 17 級"})
            continue
        rows += [dict(levels[n], data_date=data_date) for n in LEVELS]
    return {"data_date": data_date, "rows": rows, "rejected": rejected}


def parse_csv(content: bytes) -> dict:
    text = content.decode("utf-8-sig")
    reader = csv.reader(io.StringIO(text))
    header = [h.strip().lstrip("\ufeff") for h in next(reader, [])]
    if header != HEADER:
        raise ValueError(f"表頭與預期不符：{header}")
    return parse_records(reader)


def parse_cached_json(items: List[dict]) -> dict:
    """`data/chip_distribution/raw_*.json`：同一份 CSV 轉成的 list-of-dict。"""
    if not items or list(items[0].keys()) != HEADER:
        raise ValueError("快取檔欄位與預期不符")
    return parse_records([[item.get(k, "") for k in HEADER] for item in items])


def stored_dates(db) -> List[str]:
    """已有全市場資料的週別。網站回補（只有名單內幾百檔）的週別不算，免得擋掉全市場檔。"""
    return [r[0] for r in db.conn.execute(
        "SELECT data_date FROM shareholding_distribution GROUP BY data_date "
        "HAVING COUNT(DISTINCT symbol) >= ? ORDER BY data_date", (MIN_SYMBOLS,))]


def save(db, parsed: dict, *, source_url: str, retrieved_at: str, quality_status: str,
         source_record_id: str = "") -> int:
    """已有的 (代號, 資料日期, 分級) 不覆寫；回傳新增筆數。"""
    data = [tuple({**row, "source_url": source_url, "retrieved_at": retrieved_at,
                   "quality_status": quality_status, "source_record_id": source_record_id}[c]
                  for c in COLUMNS) for row in parsed["rows"]]
    with db.transaction(immediate=True) as c:
        before = c.execute("SELECT COUNT(*) FROM shareholding_distribution").fetchone()[0]
        c.executemany(f"INSERT OR IGNORE INTO shareholding_distribution ({', '.join(COLUMNS)}) "
                      f"VALUES ({', '.join('?' for _ in COLUMNS)})", data)
        return c.execute("SELECT COUNT(*) FROM shareholding_distribution").fetchone()[0] - before


def collect(root: Path, *, fetch: Optional[Callable[[str], bytes]] = None) -> dict:
    """下載最新一週並保存；那一週已經有了就不再登錄原始檔、不寫入。"""
    from bot.source_registry import SourceRegistry

    root = Path(root)
    if fetch is None:
        def fetch(url: str) -> bytes:
            from bot.chip_distribution import _session   # 沒有瀏覽器標頭時 TDCC 會無限轉址
            resp = _session().get(url, timeout=60)
            resp.raise_for_status()
            return resp.content
    retrieved_at = now_tw().isoformat(timespec="seconds")
    content = fetch(URL)
    parsed = parse_csv(content)          # 格式不符直接丟例外，不登錄、不寫入
    with SourceRegistry(root) as registry:
        db = registry.db
        result = {"status": "ok", "data_date": parsed["data_date"], "symbols": len(parsed["rows"]) // 17,
                  "rejected": parsed["rejected"], "collected_at": retrieved_at}
        if parsed["data_date"] in stored_dates(db):
            return {**result, "saved": 0, "note": "這一週已經收過"}
        document = registry.capture_document(
            SOURCE, content, source_url=URL, source_ref=f"shareholding:{parsed['data_date']}",
            title=f"TDCC 集保戶股權分散表 {parsed['data_date']}", kind="http_response", suffix="csv",
            mime_type="text/csv", as_of=parsed["data_date"], retrieved_at=retrieved_at,
            metadata={"rows": len(parsed["rows"]), "rejected": len(parsed["rejected"])})
        saved = save(db, parsed, source_url=URL, retrieved_at=retrieved_at, quality_status="ok",
                     source_record_id=document.document_id)
        readback = db.conn.execute("SELECT COUNT(*) FROM shareholding_distribution WHERE data_date=?",
                                   (parsed["data_date"],)).fetchone()[0]
        if readback != len(parsed["rows"]):
            raise ValueError(f"讀回 {readback} 筆，預期 {len(parsed['rows'])}")
        return {**result, "saved": saved, "readback": readback, "source_record_id": document.document_id}


def import_cache(root: Path) -> List[dict]:
    """匯入 data/chip_distribution/raw_*.json 裡資料庫還沒有的週別（quality_status=cached）。"""
    from bot.stock_db import StockDB

    root = Path(root)
    out = []
    db = StockDB.open(root=root)
    try:
        for path in sorted((root / "data/chip_distribution").glob("raw_*.json")):
            items = json.loads(path.read_text(encoding="utf-8"))
            parsed = parse_cached_json(items)
            if parsed["data_date"] in stored_dates(db):
                out.append({"file": path.name, "data_date": parsed["data_date"], "saved": 0})
                continue
            mtime = dt.datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(timespec="seconds")
            saved = save(db, parsed, source_url=URL, retrieved_at=mtime, quality_status="cached")
            out.append({"file": path.name, "data_date": parsed["data_date"], "saved": saved,
                        "rejected": len(parsed["rejected"])})
    finally:
        db.close()
    return out


# ---- 歷史回補：集保網站個股查詢（#62 後續，使用者 2026-12-09 決定 770 檔全補） ----
# 開放資料只給最新一週；網站「集保戶股權分散表查詢」可以查約一年內每一週，但一次只能查一檔一週，
# 而且每次查詢都要先取得一次新的表單驗證碼。網站只在「差異數調整」不是 0 時列出第 16 級，
# 而且人數空白、正負號和開放資料相反；回補時換成開放資料的寫法存滿 17 級（人數空白存 0），
# quality_status 標 `web`。

WEB_URL = "https://www.tdcc.com.tw/portal/zh/smWeb/qryStock"
WEB_SOURCE = "tdcc_shareholding_web"
WEB_BANDS = ("1-999", "1,000-5,000", "5,001-10,000", "10,001-15,000", "15,001-20,000",
             "20,001-30,000", "30,001-40,000", "40,001-50,000", "50,001-100,000",
             "100,001-200,000", "200,001-400,000", "400,001-600,000", "600,001-800,000",
             "800,001-1,000,000", "1,000,001以上")
WEB_NO_DATA = "查無此資料"
_WEB_DATE = re.compile(r"資料日期[：:]\s*(\d+)\s*年\s*(\d+)\s*月\s*(\d+)\s*日")


def parse_web_dates(html: str) -> List[str]:
    """查詢頁的週別下拉選單（YYYYMMDD → ISO 日期，新到舊）。"""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    return [_iso(o.get("value", "")) for o in soup.select("select#scaDate option") if o.get("value")]


def parse_web_page(html: str, symbol: str, data_date: str) -> Optional[List[dict]]:
    """一檔一週的查詢結果。查無資料（那週還沒掛牌等）回傳 None；格式不符丟 ValueError。"""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    rows = [[td.get_text(strip=True) for td in tr.find_all("td")] for tr in soup.select("table.table tr")]
    rows = [r for r in rows if r]
    if len(rows) == 1 and rows[0] == [WEB_NO_DATA]:
        return None
    found = _WEB_DATE.findall(soup.get_text())
    if len(found) != 1:
        raise ValueError(f"{symbol} {data_date}：找不到資料日期")
    roc_year, month, day = (int(x) for x in found[0])
    shown = dt.date(roc_year + 1911, month, day).isoformat()
    if shown != data_date:
        raise ValueError(f"{symbol}：查 {data_date}，頁面是 {shown}")
    if len(rows) not in (16, 17) or any(len(r) != 5 for r in rows):
        raise ValueError(f"{symbol} {data_date}：表格列數 {len(rows)}，預期 16 或 17")
    out = []
    for n, (no, band, holders, shares, pct) in enumerate(rows[:15], start=1):
        if _int(no, "序") != n:
            raise ValueError(f"{symbol} {data_date}：第 {n} 列序號是 {no}")
        if band != WEB_BANDS[n - 1]:
            raise ValueError(f"{symbol} {data_date}：第 {n} 級級距 {band!r}，預期 {WEB_BANDS[n - 1]!r}")
        out.append({"level": n, "holders": _int(holders, "人數"), "shares": _int(shares, "股數"),
                    "pct": float(pct.replace(",", ""))})
    diff = {"level": LEVEL_DIFF, "holders": 0, "shares": 0, "pct": 0.0}
    if len(rows) == 17:
        no, band, holders, shares, pct = rows[15]
        if _int(no, "序") != LEVEL_DIFF or not band.startswith("差異數調整"):
            raise ValueError(f"{symbol} {data_date}：第 16 列不是差異數調整：{band!r}")
        # 網站列的是「加上去」的調整（1～15 級合計 + 調整 = 合計），開放資料的第 16 級是「減掉」的數，正負相反
        diff.update(holders=_int(holders, "人數") if holders else 0, shares=-_int(shares, "股數"),
                    pct=-float(pct.replace(",", "")) + 0.0)
    out.append(diff)
    no, band, holders, shares, pct = rows[-1]
    if _int(no, "序") != len(rows) or band.replace("　", "").replace(" ", "") != "合計":
        raise ValueError(f"{symbol} {data_date}：最後一列不是合計：{band!r}")
    out.append({"level": LEVEL_TOTAL, "holders": _int(holders, "人數"), "shares": _int(shares, "股數"),
                "pct": float(pct.replace(",", ""))})
    listed = sum(r["shares"] for r in out[:15])
    if listed - diff["shares"] != out[-1]["shares"]:
        raise ValueError(f"{symbol} {data_date}：1～15 級合計 − 第 16 級 ≠ 合計")
    out = [dict(r, symbol=symbol, data_date=data_date) for r in out]
    return out


class WebClient:
    """集保網站個股查詢。每次查詢先 GET 取得新的表單驗證碼再 POST（驗證碼只能用一次）。"""

    def __init__(self, session=None, *, pause: float = 1.0, retries: int = 3):
        if session is None:
            from bot.chip_distribution import _session   # 沒有瀏覽器標頭時 TDCC 會無限轉址
            session = _session()
        self.session, self.pause, self.retries = session, pause, retries

    def _form_page(self):
        from bs4 import BeautifulSoup

        resp = self.session.get(WEB_URL, timeout=30)
        resp.raise_for_status()
        html = resp.content.decode("utf-8")
        soup = BeautifulSoup(html, "html.parser")
        form = {i.get("name"): i.get("value", "") for i in soup.select("form#form1 input") if i.get("name")}
        return html, form

    def dates(self) -> List[str]:
        return parse_web_dates(self._form_page()[0])

    def query(self, symbol: str, data_date: str) -> str:
        last: Optional[Exception] = None
        for attempt in range(self.retries):
            try:
                time.sleep(self.pause * (1 + 4 * attempt))
                _, form = self._form_page()
                form.update({"scaDate": data_date.replace("-", ""), "sqlMethod": "StockNo",
                             "stockNo": symbol, "stockName": ""})
                resp = self.session.post(WEB_URL, data=form, timeout=30)
                resp.raise_for_status()
                return resp.content.decode("utf-8")
            except Exception as exc:  # noqa: BLE001 - 網路錯誤重試，最後一次照樣丟出
                last = exc
        raise last  # type: ignore[misc]


def backfill_web(root: Path, symbols: Sequence[str], *, client=None, status_path: Optional[Path] = None,
                 limit_weeks: Optional[int] = None) -> dict:
    """名單內每檔補網站上查得到、資料庫還沒有的週別。

    只補比資料庫最新一個全市場週別更早的週，避免最新一週只有名單內的檔、擋到每日收集與檢查。
    每檔查完才一起登錄原始資料（一檔一份 JSON：每週解析後的列）並寫入，所以中斷後重跑會從沒寫完的那檔接著查。
    """
    from bot.source_registry import SourceRegistry

    root = Path(root)
    client = client or WebClient()
    site_dates = client.dates()
    totals = {"symbols": len(symbols), "done": 0, "weeks_saved": 0, "rows_saved": 0, "no_data": 0,
              "errors": [], "site_dates": [site_dates[-1], site_dates[0]] if site_dates else []}
    with SourceRegistry(root) as registry:
        db = registry.db
        full = stored_dates(db)
        if not full:
            raise ValueError("資料庫還沒有全市場週別，先跑一次 collect")
        targets = sorted(d for d in site_dates if d < full[-1])
        if limit_weeks:
            targets = targets[-limit_weeks:]
        totals["target_weeks"] = len(targets)
        for i, symbol in enumerate(symbols, start=1):
            have = {r[0] for r in db.conn.execute(
                "SELECT DISTINCT data_date FROM shareholding_distribution WHERE symbol=?", (symbol,))}
            todo = [d for d in targets if d not in have]
            weeks, no_data = {}, []
            retrieved_at = now_tw().isoformat(timespec="seconds")
            for day in todo:
                try:
                    parsed = parse_web_page(client.query(symbol, day), symbol, day)
                except Exception as exc:  # noqa: BLE001 - 單週失敗記下來，下次重跑再補
                    totals["errors"].append({"symbol": symbol, "data_date": day,
                                             "error": f"{type(exc).__name__}: {exc}"[:200]})
                    continue
                if parsed is None:
                    no_data.append(day)
                else:
                    weeks[day] = parsed
            totals["no_data"] += len(no_data)
            if weeks:
                payload = json.dumps({"symbol": symbol, "url": WEB_URL, "weeks": weeks, "no_data": no_data},
                                     ensure_ascii=False, sort_keys=True).encode("utf-8")
                document = registry.capture_document(
                    WEB_SOURCE, payload, source_url=WEB_URL, source_ref=f"shareholding_web:{symbol}",
                    title=f"TDCC 集保戶股權分散表查詢 {symbol}（{min(weeks)}～{max(weeks)}，{len(weeks)} 週）",
                    kind="parsed_response", suffix="json", mime_type="application/json",
                    as_of=max(weeks), retrieved_at=retrieved_at,
                    metadata={"weeks": len(weeks), "no_data": len(no_data)})
                rows = [r for day in sorted(weeks) for r in weeks[day]]
                saved = save(db, {"rows": rows}, source_url=WEB_URL, retrieved_at=retrieved_at,
                             quality_status="web", source_record_id=document.document_id)
                readback = db.conn.execute(
                    "SELECT COUNT(*) FROM shareholding_distribution WHERE symbol=? AND quality_status='web' "
                    f"AND data_date IN ({','.join('?' for _ in weeks)})", (symbol, *weeks)).fetchone()[0]
                if readback != len(rows):
                    raise ValueError(f"{symbol} 讀回 {readback} 筆，預期 {len(rows)}")
                totals["weeks_saved"] += len(weeks)
                totals["rows_saved"] += saved
            totals["done"] = i
            if status_path:
                atomic_json(status_path, {**totals, "last_symbol": symbol,
                                          "updated_at": now_tw().isoformat(timespec="seconds"),
                                          "errors": totals["errors"][-50:], "error_count": len(totals["errors"])})
    totals["error_count"] = len(totals["errors"])
    return totals


def summary(db, symbol: str, data_date: Optional[str] = None) -> Optional[dict]:
    """某檔某週（預設最新）的股東人數、400／1,000 張以上占比，與前一週的變化。"""
    dates = [r[0] for r in db.conn.execute(
        "SELECT DISTINCT data_date FROM shareholding_distribution WHERE symbol=? ORDER BY data_date", (symbol,))]
    if data_date:
        dates = [d for d in dates if d <= data_date]
    if not dates:
        return None

    def week(day: str) -> dict:
        levels = {r[0]: (r[1], r[2]) for r in db.conn.execute(
            "SELECT level, holders, shares FROM shareholding_distribution WHERE symbol=? AND data_date=?",
            (symbol, day))}
        total = levels[LEVEL_TOTAL][1]
        pct = (lambda group: round(100 * sum(levels[n][1] for n in group) / total, 4) if total else None)
        return {"data_date": day, "holders": levels[LEVEL_TOTAL][0], "shares": total,
                "pct_400": pct(LARGE_400), "pct_1000": pct(LARGE_1000)}

    out = week(dates[-1])
    if len(dates) > 1:
        prev = week(dates[-2])
        out["prev_date"] = prev["data_date"]
        out["holders_change"] = out["holders"] - prev["holders"]
        for key in ("pct_400", "pct_1000"):
            out[f"{key}_change"] = (None if out[key] is None or prev[key] is None
                                    else round(out[key] - prev[key], 4))
    return out


def _quantiles(values: List[float]) -> dict:
    values = sorted(v for v in values if v is not None)
    if not values:
        return {}
    q = statistics.quantiles(values, n=20, method="inclusive") if len(values) > 1 else [values[0]] * 19
    return {"n": len(values), "min": values[0], "p10": q[1], "p25": q[4], "p50": q[9], "p75": q[14],
            "p90": q[17], "max": values[-1]}


def report(db, symbols: Sequence[str]) -> dict:
    """名單內各檔最新一週的摘要與分布（給 #58／#67 定門檻用）。"""
    rows, missing = {}, []
    for symbol in symbols:
        item = summary(db, symbol)
        if item is None:
            missing.append(symbol)
        else:
            rows[symbol] = item
    vals = list(rows.values())
    return {"symbols": len(symbols), "with_data": len(rows), "missing": missing,
            "data_dates": sorted({v["data_date"] for v in vals}),
            "distribution": {"holders": _quantiles([v["holders"] for v in vals]),
                             "pct_400": _quantiles([v["pct_400"] for v in vals]),
                             "pct_1000": _quantiles([v["pct_1000"] for v in vals])},
            "rows": rows}


def main(argv: Optional[Sequence[str]] = None) -> int:
    from bot.cli_encoding import configure_console
    from bot.stock_db import StockDB

    configure_console()
    parser = argparse.ArgumentParser(description="集保戶股權分散表：收最新一週、匯入舊快取、輸出名單分布")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--import-cache", action="store_true", help="匯入 data/chip_distribution/raw_*.json")
    parser.add_argument("--no-fetch", action="store_true", help="不下載最新一週")
    parser.add_argument("--report", type=Path, help="名單檔（latest.json 或一行一個代號），輸出分布")
    parser.add_argument("--output", type=Path, help="--report 的輸出 JSON")
    parser.add_argument("--backfill-web", type=Path, help="名單檔：從集保網站補這些代號約一年內的週別")
    parser.add_argument("--pause", type=float, default=1.0, help="--backfill-web 每次查詢前等幾秒")
    parser.add_argument("--status", type=Path, help="--backfill-web 進度檔（每查完一檔更新）")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    out: dict = {}
    if args.import_cache:
        out["import_cache"] = import_cache(root)
    if not args.no_fetch:
        out["collect"] = collect(root)
    if args.backfill_web:
        from bot.financial_history import load_symbols_file
        result = backfill_web(root, load_symbols_file(args.backfill_web), client=WebClient(pause=args.pause),
                              status_path=args.status)
        out["backfill_web"] = {**result, "errors": result["errors"][:20]}
    if args.report:
        from bot.financial_history import load_symbols_file
        db = StockDB.open(root=root)
        try:
            result = report(db, load_symbols_file(args.report))
        finally:
            db.close()
        if args.output:
            atomic_json(args.output, result)
        out["report"] = {k: v for k, v in result.items() if k != "rows"}
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
