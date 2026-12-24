"""fundamentals_fetcher -- 從 TWSE / MOPS 公開資料抓基本面指標。

涵蓋面向（對應 Gemini 對話框架）：
* 每月營收 (含 YoY/MoM) -- TWSE OpenAPI `t187ap05_L`
* 每日 PER / PBR / 殖利率 -- TWSE OpenAPI `BWIBBU_ALL`
* 歷年股利政策 -- TWSE OpenAPI `t187ap45_L` (上市) + mopsfin `t187ap45_O.csv` (上櫃)
* EPS / 三率（毛利率、營業利益率、淨利率）-- MOPS 季報，
  另支援使用者匯入 CSV (data/fundamentals_manual/<ticker>.json)

設計
====
* 所有資料以日為單位或以年/月為單位快取在 `data/fundamentals/`。
* HTTP 失敗時靜默回傳空資料，呼叫端能用 `.has_data` 判斷。
* 不額外引入大型套件，僅依賴 requests + pandas。
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import logging
import math
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

from bot.cloud_file_cache import (
    read_json_cache as _read_cloud_json_cache,
    write_json_cache as _write_cloud_json_cache,
)
from bot.data_quality import persist_source_result, response_to_rows
from bot.income_statement_check import checked_rows
from bot.utils import get_logger, mk_folder, now_tw


# ----------------------------------------------------------------------
# Endpoint 集中表
# ----------------------------------------------------------------------

# 月營收 — TWSE OpenAPI 公開
URL_MONTHLY_REVENUE = "https://openapi.twse.com.tw/v1/opendata/t187ap05_L"
# 月營收 — TPEx 上櫃
URL_TPEX_MONTHLY_REVENUE = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O"

# 個股每日 PER / PBR / 殖利率
URL_BWIBBU_ALL = "https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL"
# 上櫃個股本益比 / 殖利率 / 股價淨值比
URL_TPEX_VALUATION = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis"

# 個股股利分派情形 (決議/擬議)
# 舊端點 t187ap46_L_ex 已失效 (回 HTML 404)；改用 TWSE OpenAPI 目前列出的
# t187ap45_L「股利分派情形－決議（擬議）」。注意此資料為「現行決議」快照，
# 含現金/股票股利各構成欄位，但**不含除息/除權日**。
URL_DIVIDEND = "https://openapi.twse.com.tw/v1/opendata/t187ap45_L"
# 上櫃股利分派情形 (CSV，欄位與上市相同；mopsfin 提供)
URL_TPEX_DIVIDEND_CSV = "https://mopsfin.twse.com.tw/opendata/t187ap45_O.csv"

_DIVIDEND_SOURCE_STATE_FILE = "dividends_source_state.json"
_DIVIDEND_MIN_RETRY_SECONDS = 6 * 3600
_DIVIDEND_MAX_RETRY_SECONDS = 48 * 3600
_DIVIDEND_BLOCK_MARKERS = (
    "\u60a8\u7684\u700f\u89bd\u91cf\u7570\u5e38",
    "\u76ee\u524d\u66ab\u6642\u95dc\u9589\u670d\u52d9",
    "FOR SECURITY REASONS",
    "Too Many Requests",
    "rate limit",
)

# 季報綜合損益表 (EPS、三率) — TWSE OpenAPI，依產業別分檔，免登入且穩定。
# 注意：TWSE 季報的損益數字為「年度累計」(Q2=上半年、Q3=前三季、Q4=全年)，
# 需自行 de-cumulate 成單季值。
QUARTERLY_ENDPOINTS = {
    "ci": "https://openapi.twse.com.tw/v1/opendata/t187ap06_L_ci",      # 一般業
    "ins": "https://openapi.twse.com.tw/v1/opendata/t187ap06_L_ins",    # 保險業
    "basi": "https://openapi.twse.com.tw/v1/opendata/t187ap06_L_basi",  # 銀行業
    "bd": "https://openapi.twse.com.tw/v1/opendata/t187ap06_L_bd",      # 證券業
    "fh": "https://openapi.twse.com.tw/v1/opendata/t187ap06_L_fh",      # 金控業
    "mim": "https://openapi.twse.com.tw/v1/opendata/t187ap06_L_mim",    # 其他業
}

# 上櫃季報綜合損益表 (同樣分產業別)。注意：TPEx 端點的識別欄位常為英文鍵
# (SecuritiesCompanyCode / Year / Season)，解析時需同時相容中英文。
QUARTERLY_ENDPOINTS_TPEX = {
    "ci": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_ci",
    "ins": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_ins",
    "basi": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_basi",
    "bd": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_bd",
    "fh": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_fh",
    "mim": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_mim",
}


# ----------------------------------------------------------------------
# 資料模型
# ----------------------------------------------------------------------


@dataclass
class MonthlyRevenue:
    """單月營收。"""

    ticker: str
    name: str = ""
    year: int = 0
    month: int = 0
    revenue: float = 0.0           # 當月營收（千元）
    revenue_last_year: float = 0.0  # 去年同期
    yoy: Optional[float] = None               # 年增率 %
    mom: Optional[float] = None               # 月增率 %
    cum_revenue: float = 0.0       # 累計營收
    cum_yoy: Optional[float] = None           # 累計年增率


@dataclass
class ValuationDaily:
    """個股當日 PER / PBR / 殖利率。"""

    ticker: str
    name: str = ""
    date: str = ""        # ISO 日期
    pe_ratio: float = 0.0
    pb_ratio: float = 0.0
    dividend_yield: float = 0.0      # %
    dividend_year: str = ""          # 殖利率所屬股利所屬年度
    source_url: str = ""
    source_date: str = ""
    retrieved_at: str = ""
    quality_status: str = "unknown"
    source_document_id: str = ""


_DIVIDEND_PERIODS = ("年度", "上半年", "下半年", "第1季", "第2季", "第3季", "第4季")
_DIVIDEND_YEARS = (("年度",), ("上半年", "下半年"), ("第1季", "第2季", "第3季", "第4季"))


@dataclass
class DividendRecord:
    """單一年度股利分派。"""

    ticker: str
    year: int = 0                    # 股利所屬年度
    cash_dividend: float = 0.0       # 每股現金股利
    stock_dividend: float = 0.0      # 每股股票股利
    ex_dividend_date: str = ""       # 除息日
    ex_right_date: str = ""          # 除權日
    fill_date: str = ""              # 填息日
    fill_days: Optional[int] = None  # 填息所花天數
    payout_ratio: Optional[float] = None  # 盈餘分配率 %
    source_url: str = ""
    source_date: str = ""
    retrieved_at: str = ""
    quality_status: str = "unknown"
    source_document_id: str = ""
    periods: str = ""                # 合計涵蓋的股利所屬期間，例如「第1季、第2季」

    @property
    def coverage_note(self) -> str:
        """季配／半年配只收到部分期間時的說明；收齊、年配或來源沒有標示期間時是空字串。

        官方端點只給最近約一年的決議，前一年度常只剩第 4 季或下半年，合計不能當成全年股利。
        """
        found = set(filter(None, self.periods.split("、")))
        if not found or not found <= set(_DIVIDEND_PERIODS) or any(set(full) <= found for full in _DIVIDEND_YEARS):
            return ""
        return "僅含" + "、".join(p for p in _DIVIDEND_PERIODS if p in found)

    def add(self, other: "DividendRecord") -> None:
        """加上同一年度另一期的分派。"""
        self.cash_dividend += other.cash_dividend
        self.stock_dividend += other.stock_dividend
        self.ex_dividend_date = self.ex_dividend_date or other.ex_dividend_date
        self.ex_right_date = self.ex_right_date or other.ex_right_date
        self.periods = "、".join(filter(None, (self.periods, other.periods)))


@dataclass
class QuarterlyFinancials:
    """個股單季財報摘要 (來源優先 MOPS，失敗則手動匯入)。"""

    ticker: str
    year: int = 0
    quarter: int = 0                 # 1-4
    eps: Optional[float] = None
    gross_margin: Optional[float] = None        # %；未提供／不適用保持缺值
    operating_margin: Optional[float] = None
    net_margin: Optional[float] = None
    revenue: Optional[float] = None
    operating_income: Optional[float] = None
    net_income: Optional[float] = None
    roe: Optional[float] = None
    note: str = ""
    # exact raw provenance；舊手動匯入資料可保持空白，不猜來源。
    source_url: str = ""
    source_date: str = ""
    retrieved_at: str = ""
    quality_status: str = "unknown"
    source_document_id: str = ""


@dataclass
class FundamentalSnapshot:
    """整合單一個股的基本面快照。"""

    ticker: str
    name: str = ""
    fetched_at: str = ""
    valuation: Optional[ValuationDaily] = None
    revenues: List[MonthlyRevenue] = field(default_factory=list)
    dividends: List[DividendRecord] = field(default_factory=list)
    quarterlies: List[QuarterlyFinancials] = field(default_factory=list)

    @property
    def has_data(self) -> bool:
        return bool(
            self.valuation
            or self.revenues
            or self.dividends
            or self.quarterlies,
        )

    # --------- 摘要式衍生指標 ---------
    def latest_revenue(self) -> Optional[MonthlyRevenue]:
        if not self.revenues:
            return None
        return sorted(self.revenues, key=lambda r: (r.year, r.month))[-1]

    def revenue_yoy_streak(self) -> int:
        """連續幾個月 YoY > 0 (從最新月份向過去算)。"""
        sorted_rev = sorted(self.revenues, key=lambda r: (r.year, r.month), reverse=True)
        streak = 0
        previous = None
        for r in sorted_rev:
            ordinal = r.year * 12 + r.month
            if previous is not None and ordinal != previous - 1:
                break
            if r.yoy is not None and r.yoy > 0:
                streak += 1
                previous = ordinal
            else:
                break
        return streak

    def avg_payout_ratio(self, lookback: int = 5) -> Optional[float]:
        ratios = [d.payout_ratio for d in self.dividends if d.payout_ratio is not None]
        ratios = ratios[-lookback:]
        if not ratios:
            return None
        return sum(ratios) / len(ratios)

    def rolling_eps_progress(self) -> Dict[str, Any]:
        """以目前已公布的最新年度，回傳「該年度逐季累計 EPS」進度。"""
        if not self.quarterlies:
            return {}
        latest_year = max(q.year for q in self.quarterlies)
        items = sorted(
            [q for q in self.quarterlies if q.year == latest_year],
            key=lambda q: q.quarter,
        )
        from bot.quarterly import cumulative_eps
        by_quarter = {q.quarter: q for q in items}
        progress = []
        for q in items:
            progress.append({
                "label": f"Q{q.quarter}",
                "eps": q.eps,
                "cum_eps": cumulative_eps(by_quarter, q.quarter),
            })
        prev_year_items = sorted(
            [q for q in self.quarterlies if q.year == latest_year - 1],
            key=lambda q: q.quarter,
        )
        prev_total = cumulative_eps({q.quarter: q for q in prev_year_items}, 4)
        return {
            "year": latest_year,
            "progress": progress,
            "prev_year_total_eps": prev_total,
        }


# ----------------------------------------------------------------------
# HTTP / 快取
# ----------------------------------------------------------------------


def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-TW,zh;q=0.9",
    })
    return s


def _cache_root(root: Optional[Path] = None) -> Path:
    base = (root or Path.cwd()) / "data" / "fundamentals"
    mk_folder(str(base))
    return base


def _read_json_cache(path: Path, ttl_seconds: Optional[int] = None) -> Optional[Any]:
    return _read_cloud_json_cache(path, ttl_seconds=ttl_seconds)


def _write_json_cache(path: Path, data: Any) -> None:
    _write_cloud_json_cache(path, data, indent=2)


def _cache_retrieved_at(path: Path) -> str:
    """回傳快取檔案的本機保存時間，不能把現在時間冒充資料抓取時間。"""
    try:
        return dt.datetime.fromtimestamp(
            path.stat().st_mtime,
            tz=now_tw().tzinfo,
        ).isoformat(timespec="seconds")
    except OSError:
        return ""


def _merge_monthly_revenue(
    existing: List[MonthlyRevenue],
    fallback: List[MonthlyRevenue],
) -> List[MonthlyRevenue]:
    """合併個股與全市場月營收；個股歷史優先於全市場快照。"""
    merged: Dict[tuple[int, int], MonthlyRevenue] = {
        (row.year, row.month): row for row in fallback
    }
    merged.update({(row.year, row.month): row for row in existing})
    return sorted(merged.values(), key=lambda row: (row.year, row.month))


def _merge_dividend_records(
    existing: List[DividendRecord],
    fallback: List[DividendRecord],
) -> List[DividendRecord]:
    """合併股利年度快照；個股歷史優先於全市場回退資料。"""
    merged: Dict[int, DividendRecord] = {row.year: row for row in fallback}
    merged.update({row.year: row for row in existing})
    return sorted(merged.values(), key=lambda row: row.year)


def _merge_quarterly_records(
    existing: List[QuarterlyFinancials],
    fallback: List[QuarterlyFinancials],
) -> List[QuarterlyFinancials]:
    """合併季報；同年度同季度以個股快取／手動資料優先。"""
    merged: Dict[tuple[int, int], QuarterlyFinancials] = {
        (row.year, row.quarter): row for row in fallback
    }
    merged.update({(row.year, row.quarter): row for row in existing})
    return sorted(merged.values(), key=lambda row: (row.year, row.quarter))


def _aggregate_dividend_records(
    rows: List[Dict[str, Any]],
    ticker: str,
) -> List[DividendRecord]:
    """把全市場股利快照聚合成個股年度資料，不寫回個股快取。"""
    by_year: Dict[int, DividendRecord] = {}
    for raw in rows:
        record = _parse_dividend(raw, ticker)
        if record is None:
            continue
        current = by_year.get(record.year)
        if current is None:
            by_year[record.year] = record
            continue
        current.cash_dividend += record.cash_dividend
        current.stock_dividend += record.stock_dividend
        current.ex_dividend_date = current.ex_dividend_date or record.ex_dividend_date
        current.ex_right_date = current.ex_right_date or record.ex_right_date
    for record in by_year.values():
        record.cash_dividend = round(record.cash_dividend, 4)
        record.stock_dividend = round(record.stock_dividend, 4)
    return sorted(by_year.values(), key=lambda row: row.year)


def _parse_tw_datetime(value: Any) -> Optional[dt.datetime]:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=now_tw().tzinfo)
    return parsed


def _dividend_source_state_path(root: Optional[Path] = None) -> Path:
    return _cache_root(root) / _DIVIDEND_SOURCE_STATE_FILE


def _read_dividend_source_state(root: Optional[Path] = None) -> Dict[str, Any]:
    data = _read_json_cache(_dividend_source_state_path(root))
    return data if isinstance(data, dict) else {}


def _write_dividend_source_state(
    root: Optional[Path],
    state: Dict[str, Any],
) -> None:
    _write_json_cache(_dividend_source_state_path(root), state)


def _dividend_fetch_deferred(
    state: Dict[str, Any],
    now: Optional[dt.datetime] = None,
) -> bool:
    next_attempt = _parse_tw_datetime(state.get("next_attempt_at"))
    return bool(next_attempt and next_attempt > (now or now_tw()))


def _record_dividend_fetch_success(root: Optional[Path]) -> None:
    now_iso = now_tw().isoformat(timespec="seconds")
    prev = _read_dividend_source_state(root)
    _write_dividend_source_state(root, {
        "source": "twse_tpex_dividend",
        "status": "ok",
        "last_attempt_at": now_iso,
        "last_success_at": now_iso,
        "next_attempt_at": "",
        "fail_count": 0,
        "last_error": "",
        "previous_error": str(prev.get("last_error") or ""),
    })


def _record_dividend_fetch_failure(
    root: Optional[Path],
    errors: List[str],
    *,
    partial: bool = False,
) -> Dict[str, Any]:
    prev = _read_dividend_source_state(root)
    now = now_tw()
    fail_count = int(prev.get("fail_count") or 0) + 1
    delay = min(
        _DIVIDEND_MIN_RETRY_SECONDS * (2 ** max(0, fail_count - 1)),
        _DIVIDEND_MAX_RETRY_SECONDS,
    )
    next_attempt = now + dt.timedelta(seconds=delay)
    state = {
        "source": "twse_tpex_dividend",
        "status": "partial" if partial else "failed",
        "last_attempt_at": now.isoformat(timespec="seconds"),
        "last_success_at": str(prev.get("last_success_at") or ""),
        "next_attempt_at": next_attempt.isoformat(timespec="seconds"),
        "fail_count": fail_count,
        "last_error": "; ".join(e for e in errors if e)[:500],
    }
    _write_dividend_source_state(root, state)
    return state


def _looks_like_source_block(text: str) -> bool:
    sample = (text or "")[:3000].lower()
    return any(marker.lower() in sample for marker in _DIVIDEND_BLOCK_MARKERS)


def _to_float(x: Any) -> float:
    if x is None:
        return 0.0
    if isinstance(x, (int, float)):
        return float(x)
    s = str(x).replace(",", "").replace("--", "").strip()
    if not s or s in ("-", "N/A"):
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


# ----------------------------------------------------------------------
# 公開 API：月營收
# ----------------------------------------------------------------------


def fetch_monthly_revenue_all(
    *,
    root: Optional[Path] = None,
    session: Optional[requests.Session] = None,
    use_cache: bool = True,
    cache_ttl: int = 6 * 3600,
    logger: Optional[logging.Logger] = None,
) -> List[Dict[str, Any]]:
    """抓 TWSE OpenAPI 全市場最新月營收 (回傳原始 list[dict])。"""
    combined, _batches = _fetch_monthly_revenue_batches(
        root=root,
        session=session,
        use_cache=use_cache,
        cache_ttl=cache_ttl,
        logger=logger,
    )
    return combined


def _fetch_monthly_revenue_batches(
    *,
    root: Optional[Path] = None,
    session: Optional[requests.Session] = None,
    use_cache: bool = True,
    cache_ttl: int = 6 * 3600,
    logger: Optional[logging.Logger] = None,
) -> tuple[List[Dict[str, Any]], List[tuple[str, List[Dict[str, Any]]]]]:
    """抓月營收並保留每個 raw 回應的 exact source document ID。

    ``fetch_monthly_revenue_all`` 維持既有的原始 rows API；個股 refresh 路徑
    另使用這個 helper，才能把「哪一個市場 raw 文件」精確傳入 research slice。
    """
    log = logger or get_logger("fundamentals")
    sess = session or _session()
    cache = _cache_root(root) / "monthly_revenue_all.json"
    if use_cache:
        cached = _read_json_cache(cache, ttl_seconds=cache_ttl)
        if cached is not None:
            return cached, []
    combined: List[Dict[str, Any]] = []
    batches: List[tuple[str, List[Dict[str, Any]]]] = []
    successful_sources = 0
    for label, url in (("上市", URL_MONTHLY_REVENUE), ("上櫃", URL_TPEX_MONTHLY_REVENUE)):
        try:
            resp = sess.get(url, timeout=20)
            result = response_to_rows(
                resp,
                source=f"monthly_revenue_{label}",
                url=url,
                min_rows=1,
            )
            source_document_id = persist_source_result(result, root=root)
            if result.usable:
                combined.extend(result.rows)
                if source_document_id:
                    batches.append((source_document_id, result.rows))
                else:
                    log.warning(
                        "月營收(%s) raw 已取得但 provenance 未建立，"
                        "不進行 canonical/research materialize",
                        label,
                    )
                if result.rows:
                    successful_sources += 1
            else:
                log.warning("月營收(%s) 品質=%s: %s", label, result.status, result.error)
        except Exception:
            log.exception("月營收(%s)抓取失敗", label)
    # 只成功單一市場時可供本次研究使用，但不覆蓋可能完整的舊快取。
    if combined and successful_sources == 2:
        _write_json_cache(cache, combined)
    return combined, batches


def _parse_one_revenue(raw: Dict[str, Any]) -> Optional[MonthlyRevenue]:
    """欄位名稱會偶爾調整；採容錯抽取。"""
    if not isinstance(raw, dict):
        return None
    code_keys = ["公司代號", "公司代碼", "證券代號", "stock_code"]
    name_keys = ["公司名稱", "證券名稱", "company_name"]
    year_keys = ["資料年月", "年月", "datatime"]
    rev_keys = ["營業收入-當月營收", "當月營收", "revenue"]
    last_year_keys = ["營業收入-去年當月營收", "去年當月營收"]
    yoy_keys = ["營業收入-去年同月增減(%)", "去年同月增減(%)"]
    mom_keys = ["營業收入-上月比較增減(%)", "上月比較增減(%)"]
    cum_keys = ["營業收入-當月累計營收", "累計營業收入-當月累計營收", "當月累計營收"]
    cum_yoy_keys = ["營業收入-前期比較增減(%)", "累計營業收入-前期比較增減(%)", "前期比較增減(%)"]

    def pick(keys: List[str]) -> Any:
        for k in keys:
            if k in raw:
                return raw[k]
        return None

    code = str(pick(code_keys) or "").strip()
    if not code:
        return None
    yyyymm = str(pick(year_keys) or "").strip()
    year = 0
    month = 0
    separated = re.fullmatch(r"(\d{3,4})[/-](\d{1,2})", yyyymm)
    if separated:
        year, month = map(int, separated.groups())
        if year < 1911:
            year += 1911
    elif yyyymm and yyyymm.isdigit() and len(yyyymm) in {5, 6}:
        try:
            year = int(yyyymm[:-2])
            if year < 1911:
                year += 1911
            month = int(yyyymm[-2:])
        except ValueError:
            pass
    if not (1912 <= year <= 2200 and 1 <= month <= 12):
        return None
    try:
        revenue = float(str(pick(rev_keys)).replace(",", ""))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(revenue):
        return None
    return MonthlyRevenue(
        ticker=code,
        name=str(pick(name_keys) or ""),
        year=year,
        month=month,
        revenue=revenue,
        revenue_last_year=_to_float(pick(last_year_keys)),
        yoy=_financial_number(pick(yoy_keys)),
        mom=_financial_number(pick(mom_keys)),
        cum_revenue=_to_float(pick(cum_keys)),
        cum_yoy=_financial_number(pick(cum_yoy_keys)),
    )


def fetch_monthly_revenue(
    ticker: str,
    *,
    root: Optional[Path] = None,
    session: Optional[requests.Session] = None,
    logger: Optional[logging.Logger] = None,
) -> List[MonthlyRevenue]:
    """傳回個股已快取的所有月營收紀錄 (依檔案內 manual 累積)。

    流程：
    1. 從 `monthly_revenue_all.json` (TWSE 全市場) 抓最新一筆。
    2. 從 `data/fundamentals/<ticker>/monthly_revenue.json` 載入歷史，
       將新一筆合併 (相同年月會覆寫)，再寫回。
    3. 回傳依年月排序的清單。
    """
    log = logger or get_logger("fundamentals")
    # 個股 refresh 必須取得本次 HTTP raw 的 exact manifest，不能只讀全市場
    # rows cache 後猜 source_document_id。
    project_root = Path(root) if root is not None else Path.cwd()
    all_rev, source_batches = _fetch_monthly_revenue_batches(
        root=root,
        session=session,
        use_cache=False,
        logger=log,
    )
    matched = None
    for raw in all_rev:
        try:
            mr = _parse_one_revenue(raw)
        except Exception:
            continue
        if mr and mr.ticker == ticker:
            matched = mr
            break

    ticker_dir = _cache_root(root) / ticker
    mk_folder(str(ticker_dir))
    history_path = ticker_dir / "monthly_revenue.json"
    history: List[Dict[str, Any]] = []
    if history_path.exists():
        try:
            history = json.loads(history_path.read_text(encoding="utf-8"))
        except Exception:
            history = []

    if matched:
        # 將同一個已登錄的 raw 文件重播到 canonical SQLite、research chunks、
        # evidence 與 source claims。任何 provenance 缺口都只保留 file cache，
        # 不臆造來源 ID。
        from bot.monthly_revenue_research import ingest_monthly_revenue_from_source_document

        for source_document_id, source_rows in source_batches:
            if not source_document_id:
                continue
            has_ticker = False
            for raw in source_rows:
                try:
                    candidate = _parse_one_revenue(raw)
                except Exception:
                    candidate = None
                if candidate and candidate.ticker == ticker:
                    has_ticker = True
                    break
            if not has_ticker:
                continue
            slice_result = ingest_monthly_revenue_from_source_document(
                root=project_root,
                source_document_id=source_document_id,
                ticker=ticker,
            )
            if slice_result.status not in {"ok", "reused", "stale_skipped"}:
                log.warning(
                    "[%s] monthly revenue research slice %s: %s",
                    ticker,
                    slice_result.status,
                    slice_result.error,
                )
            break

        key = (matched.year, matched.month)
        history = [h for h in history if (h.get("year"), h.get("month")) != key]
        history.append(asdict(matched))
        history.sort(key=lambda r: (r.get("year", 0), r.get("month", 0)))
        _write_json_cache(history_path, history)

    out: List[MonthlyRevenue] = []
    for h in history:
        try:
            out.append(MonthlyRevenue(**h))
        except TypeError:
            continue
    return out


# ----------------------------------------------------------------------
# 公開 API：PER / PBR / 殖利率
# ----------------------------------------------------------------------


def fetch_valuation_all(
    *,
    root: Optional[Path] = None,
    session: Optional[requests.Session] = None,
    use_cache: bool = True,
    cache_ttl: int = 6 * 3600,
    logger: Optional[logging.Logger] = None,
) -> List[Dict[str, Any]]:
    """抓 TWSE OpenAPI 全市場最新 PER/PBR/殖利率 (回傳原始 list[dict])。"""
    log = logger or get_logger("fundamentals")
    sess = session or _session()
    cache = _cache_root(root) / "valuation_all.json"
    if use_cache:
        cached = _read_json_cache(cache, ttl_seconds=cache_ttl)
        if cached is not None:
            return cached
    combined: List[Dict[str, Any]] = []
    successful_sources = 0
    # 上市 BWIBBU
    try:
        resp = sess.get(URL_BWIBBU_ALL, timeout=20)
        result = response_to_rows(
            resp,
            source="valuation_twse",
            url=URL_BWIBBU_ALL,
            min_rows=1,
        )
        source_document_id = persist_source_result(result, root=root)
        if result.usable:
            for raw in result.rows:
                row = dict(raw)
                row["_source_document_id"] = source_document_id or ""
                row["_source_url"] = URL_BWIBBU_ALL
                row["_retrieved_at"] = result.fetched_at
                row["_quality_status"] = result.status
                combined.append(row)
            if result.rows:
                successful_sources += 1
        else:
            log.warning("Valuation(上市) 品質=%s: %s", result.status, result.error)
    except Exception:
        log.exception("Valuation(上市)抓取失敗")
    # 上櫃 — 正規化成與 BWIBBU 相容的欄位
    try:
        resp = sess.get(URL_TPEX_VALUATION, timeout=20)
        result = response_to_rows(
            resp,
            source="valuation_tpex",
            url=URL_TPEX_VALUATION,
            min_rows=1,
        )
        source_document_id = persist_source_result(result, root=root)
        if result.usable:
            for row in result.rows:
                combined.append({
                    "Code": row.get("SecuritiesCompanyCode"),
                    "Name": row.get("CompanyName"),
                    "PEratio": row.get("PriceEarningRatio"),
                    "PBratio": row.get("PriceBookRatio"),
                    "DividendYield": row.get("YieldRatio"),
                    "Date": row.get("Date") or row.get("資料日期") or "",
                    "_source_document_id": source_document_id or "",
                    "_source_url": URL_TPEX_VALUATION,
                    "_retrieved_at": result.fetched_at,
                    "_quality_status": result.status,
                })
            if result.rows:
                successful_sources += 1
        else:
            log.warning("Valuation(上櫃) 品質=%s: %s", result.status, result.error)
    except Exception:
        log.exception("Valuation(上櫃)抓取失敗")
    if combined and successful_sources == 2:
        _write_json_cache(cache, combined)
    return combined


def _parse_valuation(raw: Dict[str, Any]) -> Optional[ValuationDaily]:
    if not isinstance(raw, dict):
        return None
    code = str(raw.get("Code") or raw.get("證券代號") or "").strip()
    if not code:
        return None
    raw_date = str(
        raw.get("Date")
        or raw.get("資料日期")
        or raw.get("日期")
        or ""
    ).strip()
    parsed_date = _normalize_source_date(raw_date) or ""
    dividend_yield = _to_float(raw.get("DividendYield") or raw.get("殖利率(%)"))
    # TWSE occasionally publishes a malformed extreme value (for example
    # 102.66) in this field.  Preserve the raw row in the source archive and
    # full-market response, but never expose the invalid value as a usable
    # per-ticker valuation object.
    if dividend_yield < -100.0 or dividend_yield > 100.0:
        return None
    return ValuationDaily(
        ticker=code,
        name=str(raw.get("Name") or raw.get("證券名稱") or ""),
        # 來源沒有日期時保留空白，不能用本機抓取日冒充觀測日。
        date=parsed_date,
        pe_ratio=_to_float(raw.get("PEratio") or raw.get("本益比")),
        pb_ratio=_to_float(raw.get("PBratio") or raw.get("股價淨值比")),
        dividend_yield=dividend_yield,
        dividend_year=str(raw.get("FinancialYear") or raw.get("股利年度") or ""),
        source_url=str(raw.get("_source_url") or ""),
        source_date=str(raw.get("_source_date") or parsed_date),
        retrieved_at=str(raw.get("_retrieved_at") or ""),
        quality_status=str(raw.get("_quality_status") or "unknown"),
        source_document_id=str(raw.get("_source_document_id") or ""),
    )


def _normalize_source_date(raw: str) -> Optional[str]:
    """把常見西元/民國日期轉成 ISO；未知格式回 None。"""
    value = str(raw or "").strip().replace("/", "").replace("-", "")
    if not value.isdigit():
        return None
    try:
        if len(value) == 8:
            year, month, day = int(value[:4]), int(value[4:6]), int(value[6:8])
        elif len(value) == 7:
            year, month, day = int(value[:3]) + 1911, int(value[3:5]), int(value[5:7])
        else:
            return None
        return dt.date(year, month, day).isoformat()
    except ValueError:
        return None


def fetch_valuation(
    ticker: str,
    *,
    root: Optional[Path] = None,
    session: Optional[requests.Session] = None,
    logger: Optional[logging.Logger] = None,
) -> Optional[ValuationDaily]:
    """個股當日估值。"""
    # 個股正式 refresh 不能只吃舊 JSON cache；必須取得本次 response 的
    # exact source_document_id 才能寫入 canonical/evidence。
    rows = fetch_valuation_all(
        root=root, session=session, logger=logger, use_cache=False,
    )
    for raw in rows:
        v = _parse_valuation(raw)
        if v and v.ticker == ticker:
            ticker_dir = _cache_root(root) / ticker
            mk_folder(str(ticker_dir))
            _write_json_cache(ticker_dir / "valuation_latest.json", asdict(v))
            try:
                from bot.stock_db import StockDB, ValuationDaily as CanonicalValuation
                from bot.valuation_research import materialize_valuation_slice, valuation_already_recorded

                database = StockDB.open(root=root)
                try:
                    canonical = CanonicalValuation(
                        symbol=v.ticker,
                        as_of=v.date,
                        pe_ratio=v.pe_ratio,
                        pb_ratio=v.pb_ratio,
                        dividend_yield=v.dividend_yield,
                        dividend_year=v.dividend_year,
                        source_url=v.source_url,
                        source_date=v.source_date,
                        retrieved_at=v.retrieved_at,
                        quality_status=v.quality_status,
                        source_record_id=v.source_document_id,
                    )
                    if valuation_already_recorded(Path(root) if root is not None else Path.cwd(), database, canonical):
                        return v
                    database.upsert_valuation(canonical)
                    if v.source_document_id:
                        materialize_valuation_slice(
                            root=Path(root) if root is not None else Path.cwd(),
                            valuation=canonical,
                            db=database,
                        )
                finally:
                    database.close()
            except Exception:
                log.exception("[%s] valuation canonical/research materialize 失敗", ticker)
            return v
    cached = _read_json_cache(_cache_root(root) / ticker / "valuation_latest.json")
    if cached:
        try:
            return ValuationDaily(**cached)
        except TypeError:
            return None
    return None


# ----------------------------------------------------------------------
# 公開 API：股利
# ----------------------------------------------------------------------


def _parse_tpex_dividend_csv(text: str) -> List[Dict[str, Any]]:
    """把上櫃 t187ap45_O.csv 解析成與上市 JSON 相容的 list[dict]。"""
    out: List[Dict[str, Any]] = []
    try:
        reader = csv.DictReader(io.StringIO(text))
        for row in reader:
            # csv 鍵與 JSON 鍵相同 (公司代號/股利年度/股東配發-...)，可直接沿用
            out.append({k: (v or "").strip() for k, v in row.items() if k})
    except Exception:
        pass
    return out


def fetch_dividend_all(
    *,
    root: Optional[Path] = None,
    session: Optional[requests.Session] = None,
    use_cache: bool = True,
    cache_ttl: int = 24 * 3600,
    logger: Optional[logging.Logger] = None,
) -> List[Dict[str, Any]]:
    """抓全市場股利分派情形 (上市 JSON + 上櫃 CSV，合併原始 list[dict])。"""
    return _fetch_dividend_all_resilient(
        root=root,
        session=session,
        use_cache=use_cache,
        cache_ttl=cache_ttl,
        logger=logger,
    )


# t187ap45_L / t187ap45_O 的現金/股票股利各構成欄位 (盈餘 + 法定盈餘公積 + 資本公積)
def _fetch_dividend_all_resilient(
    *,
    root: Optional[Path] = None,
    session: Optional[requests.Session] = None,
    use_cache: bool = True,
    cache_ttl: int = 24 * 3600,
    logger: Optional[logging.Logger] = None,
) -> List[Dict[str, Any]]:
    log = logger or get_logger("fundamentals")
    sess = session or _session()
    cache = _cache_root(root) / "dividends_all.json"
    stale_cached = _read_json_cache(cache) if use_cache else None

    if use_cache:
        cached = _read_json_cache(cache, ttl_seconds=cache_ttl)
        if cached is not None:
            return cached
        state = _read_dividend_source_state(root)
        if _dividend_fetch_deferred(state):
            next_attempt = str(state.get("next_attempt_at") or "")
            if stale_cached is not None:
                log.info(
                    "Dividend source in backoff until %s; using stale local cache",
                    next_attempt,
                )
                return stale_cached
            log.info(
                "Dividend source in backoff until %s; no local cache available",
                next_attempt,
            )
            return []

    combined: List[Dict[str, Any]] = []
    failures: List[str] = []
    source_ok = 0
    retrieved_at = now_tw().isoformat(timespec="seconds")

    def capture_raw(source: str, url: str, response: Any, quality: str) -> str:
        try:
            from bot.source_registry import SourceRegistry

            content = getattr(response, "content", b"") or b""
            if not content:
                content = str(getattr(response, "text", "") or "").encode("utf-8")
            document = SourceRegistry(root or Path.cwd()).capture_document(
                source,
                content,
                source_url=url,
                source_ref=f"{source}:{now_tw().date().isoformat()}",
                title=f"{source} 股利資料 {now_tw().date().isoformat()}",
                kind="http_response",
                suffix="json" if source.endswith("twse") else "csv",
                mime_type="application/json" if source.endswith("twse") else "text/csv",
                as_of=now_tw().date().isoformat(),
                retrieved_at=retrieved_at,
                quality_status=quality,
            )
            return document.document_id
        except Exception:
            log.debug("%s raw provenance 寫入失敗", source, exc_info=True)
            return ""

    try:
        resp = sess.get(URL_DIVIDEND, timeout=20)
        if resp.status_code == 200:
            if _looks_like_source_block(resp.text):
                failures.append("twse: source block")
                log.warning("Dividend(twse) source block detected")
            else:
                data = resp.json()
                if isinstance(data, list):
                    source_document_id = capture_raw(
                        "dividend_twse", URL_DIVIDEND, resp, "ok",
                    )
                    combined.extend({
                        **dict(row),
                        "_source_document_id": source_document_id,
                        "_source_url": URL_DIVIDEND,
                        "_source_date": now_tw().date().isoformat(),
                        "_retrieved_at": retrieved_at,
                        "_quality_status": "ok",
                    } for row in data if isinstance(row, dict))
                    source_ok += 1
                else:
                    failures.append("twse: unexpected JSON payload")
        else:
            failures.append(f"twse: HTTP {resp.status_code}")
            log.warning("Dividend(twse) HTTP %d", resp.status_code)
    except Exception as exc:
        failures.append(f"twse: {type(exc).__name__}")
        log.exception("Dividend(twse) fetch failed")

    try:
        resp = sess.get(URL_TPEX_DIVIDEND_CSV, timeout=20)
        if resp.status_code == 200:
            resp.encoding = "utf-8-sig"
            if _looks_like_source_block(resp.text):
                failures.append("tpex: source block")
                log.warning("Dividend(tpex) source block detected")
            else:
                source_document_id = capture_raw(
                    "dividend_tpex", URL_TPEX_DIVIDEND_CSV, resp, "ok",
                )
                combined.extend({
                    **dict(row),
                    "_source_document_id": source_document_id,
                    "_source_url": URL_TPEX_DIVIDEND_CSV,
                    "_source_date": now_tw().date().isoformat(),
                    "_retrieved_at": retrieved_at,
                    "_quality_status": "ok",
                } for row in _parse_tpex_dividend_csv(resp.text))
                source_ok += 1
        else:
            failures.append(f"tpex: HTTP {resp.status_code}")
            log.warning("Dividend(tpex) HTTP %d", resp.status_code)
    except Exception as exc:
        failures.append(f"tpex: {type(exc).__name__}")
        log.exception("Dividend(tpex) fetch failed")

    if combined and not failures and source_ok >= 2:
        _write_json_cache(cache, combined)
        _record_dividend_fetch_success(root)
        return combined

    if combined and stale_cached is None:
        _write_json_cache(cache, combined)
        if failures:
            _record_dividend_fetch_failure(root, failures, partial=True)
        else:
            _record_dividend_fetch_success(root)
        return combined

    if failures:
        _record_dividend_fetch_failure(root, failures, partial=bool(combined))
        if stale_cached is not None:
            log.warning(
                "Dividend fetch incomplete; using stale local cache (%d rows)",
                len(stale_cached) if isinstance(stale_cached, list) else 0,
            )
            return stale_cached

    if not combined:
        _record_dividend_fetch_failure(root, ["no dividend rows returned"])
    return combined


_DIV_CASH_KEYS = [
    "股東配發-盈餘分配之現金股利(元/股)",
    "股東配發-法定盈餘公積發放之現金(元/股)",
    "股東配發-資本公積發放之現金(元/股)",
]
_DIV_STOCK_KEYS = [
    "股東配發-盈餘轉增資配股(元/股)",
    "股東配發-法定盈餘公積轉增資配股(元/股)",
    "股東配發-資本公積轉增資配股(元/股)",
]


def _parse_dividend(raw: Dict[str, Any], ticker: str) -> Optional[DividendRecord]:
    """解析單筆 t187ap45 股利分派。

    新端點不含除息/除權日，僅有現金/股票股利各構成欄位；現金與股票股利分別
    為三個構成欄位之和。`股利年度` 為民國年。
    """
    code = str(
        raw.get("公司代號") or raw.get("Code")
        or raw.get("股票代號") or ""
    ).strip()
    if code != ticker:
        return None
    year_str = str(raw.get("股利年度") or raw.get("Year") or raw.get("年度") or "").strip()
    try:
        year = int(year_str)
        if year < 1911:
            year += 1911
    except ValueError:
        year = 0
    if year == 0:
        return None
    # 相容舊欄位 (現金股利/股票股利) 與新欄位 (分構成加總)
    cash = sum(_to_float(raw.get(k)) for k in _DIV_CASH_KEYS)
    stock = sum(_to_float(raw.get(k)) for k in _DIV_STOCK_KEYS)
    if cash == 0 and stock == 0:
        cash = _to_float(raw.get("CashEarningsDistribution") or raw.get("現金股利"))
        stock = _to_float(raw.get("StockEarningsDistribution") or raw.get("股票股利"))
    return DividendRecord(
        ticker=code,
        year=year,
        cash_dividend=cash,
        stock_dividend=stock,
        ex_dividend_date=str(raw.get("CashExDividendTradingDate") or raw.get("除息日") or ""),
        ex_right_date=str(raw.get("StockExDividendTradingDate") or raw.get("除權日") or ""),
        fill_date=str(raw.get("FillDate") or ""),
        source_url=str(raw.get("_source_url") or ""),
        source_date=str(raw.get("_source_date") or ""),
        retrieved_at=str(raw.get("_retrieved_at") or ""),
        quality_status=str(raw.get("_quality_status") or "unknown"),
        source_document_id=str(raw.get("_source_document_id") or ""),
        periods=str(raw.get("股利所屬年(季)度") or "").strip(),
    )


def fetch_dividends(
    ticker: str,
    *,
    root: Optional[Path] = None,
    session: Optional[requests.Session] = None,
    logger: Optional[logging.Logger] = None,
) -> List[DividendRecord]:
    """個股歷年股利紀錄。

    t187ap45 為「現行決議」快照，同一股利年度可能有多筆 (季配/半年配/年度)，
    因此依「股利年度」彙總：現金、股票股利皆**加總**，舊年度需靠本地 history 累積。
    """
    log = logger or get_logger("fundamentals")
    # 正式個股 refresh 需取得本次原始 response 的 exact provenance；
    # 舊 dividends_all.json 沒有 source_document_id 時不可直接升格。
    rows = fetch_dividend_all(
        root=root, session=session, logger=log, use_cache=False,
    )

    # 依股利年度彙總本次抓到的多筆 (季配/年度) → 單一年度合計
    by_year: Dict[int, DividendRecord] = {}
    for raw in rows:
        rec = _parse_dividend(raw, ticker)
        if not rec:
            continue
        agg = by_year.get(rec.year)
        if agg is None:
            by_year[rec.year] = rec
        else:
            agg.add(rec)
            if agg.source_document_id != rec.source_document_id:
                # 同年度若跨多個來源／文件，不能猜一個代表來源。
                agg.source_document_id = ""
                agg.source_url = ""
                agg.source_date = ""
                agg.retrieved_at = ""
                agg.quality_status = "partial"
    new_records = list(by_year.values())
    for r in new_records:
        r.cash_dividend = round(r.cash_dividend, 4)
        r.stock_dividend = round(r.stock_dividend, 4)

    ticker_dir = _cache_root(root) / ticker
    mk_folder(str(ticker_dir))
    history_path = ticker_dir / "dividends.json"
    history: List[Dict[str, Any]] = []
    if history_path.exists():
        try:
            history = json.loads(history_path.read_text(encoding="utf-8"))
        except Exception:
            history = []

    for r in new_records:
        history = [h for h in history if h.get("year") != r.year]
        history.append(asdict(r))
    history.sort(key=lambda x: x.get("year", 0))
    _write_json_cache(history_path, history)

    out: List[DividendRecord] = []
    for h in history:
        try:
            out.append(DividendRecord(**h))
        except TypeError:
            continue

    try:
        from bot.dividend_research import dividend_already_recorded, materialize_dividend_slice
        from bot.stock_db import DividendHistory, StockDB

        database = StockDB.open(root=root)
        try:
            for item in out:
                canonical = DividendHistory(
                    symbol=item.ticker,
                    year=item.year,
                    cash_dividend=item.cash_dividend,
                    stock_dividend=item.stock_dividend,
                    ex_dividend_date=item.ex_dividend_date,
                    ex_right_date=item.ex_right_date,
                    fill_date=item.fill_date,
                    fill_days=item.fill_days,
                    payout_ratio=item.payout_ratio,
                    note=item.coverage_note,
                    source_url=item.source_url,
                    source_date=item.source_date,
                    retrieved_at=item.retrieved_at,
                    quality_status=item.quality_status,
                    source_record_id=item.source_document_id,
                )
                if dividend_already_recorded(Path(root) if root is not None else Path.cwd(), database, canonical):
                    continue
                database.upsert_dividend_history(canonical)
                if item.source_document_id:
                    materialize_dividend_slice(
                        root=Path(root) if root is not None else Path.cwd(),
                        dividend=canonical,
                        db=database,
                    )
        finally:
            database.close()
    except Exception:
        log.exception("[%s] 股利 canonical/research materialize 失敗", ticker)
    return out


# ----------------------------------------------------------------------
# 公開 API：季報 (EPS / 三率)
# ----------------------------------------------------------------------


def load_manual_quarterlies(
    ticker: str,
    *,
    root: Optional[Path] = None,
) -> List[QuarterlyFinancials]:
    """從 data/fundamentals_manual/<ticker>.json 載入使用者手動匯入的季報。

    手動匯入 JSON 格式：
        {
          "ticker": "2330",
          "quarterlies": [
            {"year": 2025, "quarter": 3, "eps": 14.71, "gross_margin": 59.1, ...},
            ...
          ]
        }

    這設計讓我們在沒有付費 API 的狀況下，仍能讓 Q1~Q4 滾動 EPS、三率走勢圖
    等功能可用。
    """
    base = (root or Path.cwd()) / "data" / "fundamentals_manual"
    path = base / f"{ticker}.json"
    raw = _read_json_cache(path)
    if not raw:
        return []
    items = raw.get("quarterlies", [])
    out: List[QuarterlyFinancials] = []
    for it in items:
        try:
            out.append(QuarterlyFinancials(
                ticker=ticker,
                year=int(it.get("year", 0)),
                quarter=int(it.get("quarter", 0)),
                eps=_to_float(it.get("eps")),
                gross_margin=_to_float(it.get("gross_margin")),
                operating_margin=_to_float(it.get("operating_margin")),
                net_margin=_to_float(it.get("net_margin")),
                revenue=_to_float(it.get("revenue")),
                operating_income=_to_float(it.get("operating_income")),
                net_income=_to_float(it.get("net_income")),
                roe=_to_float(it.get("roe")) if it.get("roe") is not None else None,
                note=str(it.get("note", "")),
            ))
        except Exception:
            continue
    return out


def save_manual_quarterlies(
    ticker: str,
    quarterlies: List[QuarterlyFinancials],
    *,
    root: Optional[Path] = None,
) -> Path:
    base = (root or Path.cwd()) / "data" / "fundamentals_manual"
    mk_folder(str(base))
    path = base / f"{ticker}.json"
    payload = {
        "ticker": ticker,
        "updated_at": now_tw().isoformat(timespec="seconds"),
        "quarterlies": [asdict(q) for q in quarterlies],
    }
    _write_cloud_json_cache(path, payload, indent=2)
    return path


# ----------------------------------------------------------------------
# 公開 API：季報 EPS / 三率 (TWSE 綜合損益表 OpenAPI)
# ----------------------------------------------------------------------


def fetch_quarterly_financials_all(
    *,
    root: Optional[Path] = None,
    session: Optional[requests.Session] = None,
    use_cache: bool = True,
    cache_ttl: int = 6 * 3600,
    logger: Optional[logging.Logger] = None,
) -> List[Dict[str, Any]]:
    """抓 TWSE 全市場「最近一季」綜合損益表 (合併各產業別 endpoint)。

    回傳原始 list[dict]，每筆額外帶一個 `_sector` 標記其來源產業別。
    """
    log = logger or get_logger("fundamentals")
    sess = session or _session()
    cache = _cache_root(root) / "quarterly_financials_all.json"
    if use_cache:
        cached = _read_json_cache(cache, ttl_seconds=cache_ttl)
        if cached is not None:
            return cached

    combined: List[Dict[str, Any]] = []
    endpoints = [(m, s, u) for m, mp in (("twse", QUARTERLY_ENDPOINTS), ("tpex", QUARTERLY_ENDPOINTS_TPEX))
                 for s, u in mp.items()]
    for market, sector, url in endpoints:
        try:
            resp = sess.get(url, timeout=20)
            result = response_to_rows(
                resp,
                source=f"quarterly_financials_{market}_{sector}",
                url=url,
                min_rows=1,
            )
            source_document_id = persist_source_result(result, root=root)
            if not result.usable:
                log.warning(
                    "季報 %s/%s 品質=%s: %s",
                    market, sector, result.status, result.error,
                )
                continue
            for raw in checked_rows(result.rows, f"quarterly_financials_{market}_{sector}"):
                # OpenAPI 回應尾端可能帶空白 footer/sentinel rows；
                # 它們不是公司季報，不應進入品質稽核或快取資料集。
                identity = (
                    raw.get("公司代號") or raw.get("SecuritiesCompanyCode"),
                    raw.get("年度") or raw.get("Year"),
                    raw.get("季別") or raw.get("Season"),
                )
                if not any(str(value or "").strip() for value in identity):
                    continue
                row = dict(raw)
                row["_sector"] = sector
                row["_market"] = market
                row["_source_document_id"] = source_document_id or ""
                row["_source_url"] = url
                row["_retrieved_at"] = result.fetched_at
                row["_quality_status"] = result.status
                combined.append(row)
        except Exception:
            log.exception("季報 %s/%s 抓取失敗", market, sector)

    if combined:
        _write_json_cache(cache, combined)
    return combined


def _pick_key(raw: Dict[str, Any], includes: List[str], excludes: Optional[List[str]] = None) -> Any:
    """回傳第一個 key 同時包含 includes 任一關鍵字、且不含 excludes 任一關鍵字的值。"""
    excludes = excludes or []
    for k in raw.keys():
        if any(inc in k for inc in includes) and not any(exc in k for exc in excludes):
            return raw[k]
    return None


def _financial_number(value):
    """An absent financial field is unknown, while an explicit zero is a fact."""
    try:
        number = float(str(value).replace(',', '').strip())
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _parse_quarterly_raw(raw: Dict[str, Any], ticker: str) -> Optional[Dict[str, Any]]:
    """把一筆綜合損益表轉成累計 (cumulative) 原始值 dict。

    識別欄位同時相容上市 (公司代號/年度/季別) 與上櫃 (SecuritiesCompanyCode/Year/Season)。
    """
    code = str(raw.get("公司代號") or raw.get("SecuritiesCompanyCode") or "").strip()
    if code != ticker:
        return None
    year_str = str(raw.get("年度") or raw.get("Year") or "").strip()
    quarter_str = str(raw.get("季別") or raw.get("Season") or "").strip()
    try:
        year = int(year_str)
        if year < 1911:  # 民國年 → 西元年
            year += 1911
        quarter = int(quarter_str)
    except ValueError:
        return None
    if quarter < 1 or quarter > 4:
        return None

    # 營業收入只在「一般業 / 保險業」有意義；金融、證券、金控以淨收益概念呈現，
    # 為避免毛利率/營益率誤導，僅在抓得到 "營業收入" 時計算三率。
    revenue = _financial_number(_pick_key(raw, ["營業收入"], excludes=["外"]))
    if revenue is None and "收入" in raw and "支出" in raw:
        # 「其他業」（OpenAPI t187ap06_*_mim、MOPS t163sb04 的最後一張表；1409、1718、2207、2905）
        # 的表頭是「收入」「支出」，沒有毛利與營業利益。只認完整欄名「收入」且同一列有「支出」，
        # 不用包含比對，才不會抓到「利息收入」「其他收入」或金融、證券業的「淨收益」「收益」。
        revenue = _financial_number(raw["收入"])
    gross =_financial_number(raw.get("營業毛利（毛損）淨額", _pick_key(raw, ["營業毛利"])))
    op_income = _financial_number(_pick_key(raw, ["營業利益"]))
    # 本期淨利：排除「繼續營業單位」「綜合損益」「歸屬」等變體
    net_income = _financial_number(
        _pick_key(raw, ["本期淨利", "本期稅後淨利"], excludes=["繼續", "綜合", "歸屬"])
    )
    eps = _financial_number(_pick_key(raw, ["每股盈餘"]))

    return {
        "year": year,
        "quarter": quarter,
        "sector": str(raw.get("_sector") or ""),
        "cum_revenue": revenue,
        "cum_gross": gross,
        "cum_op_income": op_income,
        "cum_net_income": net_income,
        "cum_eps": eps,
        "source_document_id": str(raw.get("_source_document_id") or ""),
        "source_url": str(raw.get("_source_url") or ""),
        "retrieved_at": str(raw.get("_retrieved_at") or ""),
        "quality_status": str(raw.get("_quality_status") or "unknown"),
    }


def _decumulate_quarterlies(
    ticker: str,
    raw_records: List[Dict[str, Any]],
) -> List[QuarterlyFinancials]:
    """把年度累計的季報轉成「單季」QuarterlyFinancials，並計算三率。

    台股季報損益為年度累計：Q2=上半年、Q3=前三季、Q4=全年。
    單季值 = 本季累計 - 上一季累計 (同年度且上一季存在時)；Q1 直接採用。
    """
    by_year: Dict[int, Dict[int, Dict[str, Any]]] = {}
    for r in raw_records:
        by_year.setdefault(int(r["year"]), {})[int(r["quarter"])] = r

    out: List[QuarterlyFinancials] = []
    def delta(current, prior):
        return current - prior if current is not None and prior is not None else None

    def ratio(numerator, denominator):
        return round(100.0 * numerator / denominator, 2) if numerator is not None and denominator not in (None, 0) else None

    for year, quarters in by_year.items():
        for q, rec in quarters.items():
            prev = quarters.get(q - 1) if q > 1 else None
            if prev is not None:
                rev = delta(rec["cum_revenue"], prev["cum_revenue"])
                gross = delta(rec["cum_gross"], prev["cum_gross"])
                op_income = delta(rec["cum_op_income"], prev["cum_op_income"])
                net_income = delta(rec["cum_net_income"], prev["cum_net_income"])
                eps_delta = delta(rec["cum_eps"], prev["cum_eps"])
                eps = round(eps_delta, 2) if eps_delta is not None else None
                note = "公開資料自動 (單季)"
            else:
                # 上一季累計缺漏：Q1 為單季；Q2~Q4 缺前季時只能先用累計值
                rev = rec["cum_revenue"]
                gross = rec["cum_gross"]
                op_income = rec["cum_op_income"]
                net_income = rec["cum_net_income"]
                eps = round(rec["cum_eps"], 2) if rec["cum_eps"] is not None else None
                note = "公開資料自動 (單季)" if q == 1 else "公開資料自動 (累計，缺前季)"

            gross_margin = ratio(gross, rev)
            operating_margin = ratio(op_income, rev)
            net_margin = ratio(net_income, rev)

            out.append(QuarterlyFinancials(
                ticker=ticker,
                year=year,
                quarter=q,
                eps=eps,
                gross_margin=gross_margin,
                operating_margin=operating_margin,
                net_margin=net_margin,
                revenue=rev,
                operating_income=op_income,
                net_income=net_income,
                note=note,
                source_url=str(rec.get("source_url") or ""),
                source_date=f"{year}Q{q}",
                retrieved_at=str(rec.get("retrieved_at") or ""),
                quality_status=str(rec.get("quality_status") or "unknown"),
                source_document_id=str(rec.get("source_document_id") or ""),
            ))
    out.sort(key=lambda x: (x.year, x.quarter))
    return out


_QUARTERLY_VALUE_FIELDS = ("eps", "revenue", "gross_margin", "op_margin", "net_margin")


def _cached_quarter_is_stale(existing: Any, report: Any) -> bool:
    """滾動快取回寫 quarterly_report 前的防護：快取這筆會把資料庫改壞時回傳 True。

    快取裡的舊季別可能比資料庫舊（之後別的路徑寫入了較新的來源），或是用舊版解析器存的
    （例如其他業、保險業的營收當時抓不到而是空的）。兩種都不能覆蓋資料庫：
    - 資料庫的 retrieved_at 比快取這筆晚；快取沒有時間而資料庫有，也視為較舊。
    - 資料庫有值的欄位，快取這筆是空值（整列跳過，不混用兩個來源的欄位）。
    取得時間相同時照寫，讓同一份來源的口徑修正（#97 單季→累計）仍會生效。
    """
    for name in _QUARTERLY_VALUE_FIELDS:
        if getattr(report, name) is None and getattr(existing, name) is not None:
            return True
    existing_at = _parse_tw_datetime(existing.retrieved_at)
    if existing_at is None:
        return False
    cached_at = _parse_tw_datetime(report.retrieved_at)
    return cached_at is None or cached_at < existing_at


def fetch_quarterly_financials(
    ticker: str,
    *,
    root: Optional[Path] = None,
    session: Optional[requests.Session] = None,
    logger: Optional[logging.Logger] = None,
) -> List[QuarterlyFinancials]:
    """個股季報 EPS / 三率。

    TWSE OpenAPI 只提供「最近一季」全市場資料，因此本函式採滾動累積：
    把每次抓到的最新一季累計值合併到 `data/fundamentals/<ticker>/quarterlies_raw.json`，
    再 de-cumulate 成單季 QuarterlyFinancials 回傳。
    """
    log = logger or get_logger("fundamentals")
    rows = fetch_quarterly_financials_all(root=root, session=session, logger=log)

    new_raw: List[Dict[str, Any]] = []
    for raw in rows:
        try:
            parsed = _parse_quarterly_raw(raw, ticker)
        except Exception:
            continue
        if parsed:
            new_raw.append(parsed)

    ticker_dir = _cache_root(root) / ticker
    mk_folder(str(ticker_dir))
    raw_path = ticker_dir / "quarterlies_raw.json"
    history: List[Dict[str, Any]] = []
    if raw_path.exists():
        try:
            history = json.loads(raw_path.read_text(encoding="utf-8"))
        except Exception:
            history = []

    for rec in new_raw:
        key = (rec["year"], rec["quarter"])
        history = [h for h in history if (h.get("year"), h.get("quarter")) != key]
        history.append(rec)
    history.sort(key=lambda x: (x.get("year", 0), x.get("quarter", 0)))
    if new_raw:
        _write_json_cache(raw_path, history)

    quarterlies = _decumulate_quarterlies(ticker, history)

    # 正式 refresh 不能只停留在 JSON cache；將可追溯結果寫入 canonical
    # quarterly_report，並由 research slice 建立 evidence／claims。無 exact
    # source_document_id 的舊快取仍可回傳給相容 API，但不會被冒充成已驗證來源。
    try:
        from bot.quarterly_research import materialize_quarterly_slice, quarterly_already_recorded
        from bot.stock_db import QuarterlyReport, StockDB

        database = StockDB.open(root=root)
        try:
            # quarterly_report 存年初至當季的累計值（financial_history、研究批次、factor_research、
            # lowprice_screen、FinMind 核對都依這個口徑）。回傳給呼叫端的 quarterlies 是單季值，
            # 不能直接寫進去：逐筆以累計原始值轉換，和 financial_history 寫入的值與註記一致。
            for rec in history:
                if rec.get("year") is None or rec.get("quarter") is None:
                    continue
                item = _decumulate_quarterlies(ticker, [rec])[0]
                report = QuarterlyReport(
                    symbol=item.ticker,
                    period=f"{item.year}Q{item.quarter}",
                    eps=item.eps,
                    revenue=item.revenue,
                    gross_margin=item.gross_margin,
                    op_margin=item.operating_margin,
                    net_margin=item.net_margin,
                    note=item.note,
                    source_url=item.source_url,
                    source_date=item.source_date,
                    retrieved_at=item.retrieved_at,
                    quality_status=item.quality_status,
                    source_record_id=item.source_document_id,
                )
                existing = database.get_quarterly_report(report.symbol, report.period)
                if existing and _cached_quarter_is_stale(existing[0], report):
                    log.info("[%s] %s 快取較舊或缺值，保留資料庫既有季報", ticker, report.period)
                    continue
                if quarterly_already_recorded(Path(root) if root is not None else Path.cwd(), database, report):
                    continue
                database.upsert_quarterly_report(report)
                if item.source_document_id:
                    materialize_quarterly_slice(
                        root=Path(root) if root is not None else Path.cwd(),
                        report=report,
                        db=database,
                    )
        finally:
            database.close()
    except Exception:
        # canonical/research 落點失敗要記錄但不破壞既有 fetcher 回傳契約；
        # audit 會透過缺少 canonical/evidence 顯示後續需要處理。
        log.exception("[%s] 季報 canonical/research materialize 失敗", ticker)

    return quarterlies


# ----------------------------------------------------------------------
# 整合 Snapshot
# ----------------------------------------------------------------------


def build_fundamental_snapshot(
    ticker: str,
    *,
    name_hint: str = "",
    root: Optional[Path] = None,
    session: Optional[requests.Session] = None,
    logger: Optional[logging.Logger] = None,
    refresh: bool = True,
) -> FundamentalSnapshot:
    """組合單一個股的基本面 snapshot。

    Args:
        refresh: True 會打 TWSE OpenAPI 更新最新月營收/估值/股利。
                 False 只讀本地 cache。
    """
    log = logger or get_logger("fundamentals")
    sess = session or _session() if refresh else None
    revs: List[MonthlyRevenue] = []
    val: Optional[ValuationDaily] = None
    divs: List[DividendRecord] = []
    auto_quarterlies: List[QuarterlyFinancials] = []
    name = name_hint

    if refresh:
        try:
            revs = fetch_monthly_revenue(ticker, root=root, session=sess, logger=log)
        except Exception:
            log.exception("[%s] monthly revenue refresh 失敗", ticker)
        try:
            val = fetch_valuation(ticker, root=root, session=sess, logger=log)
        except Exception:
            log.exception("[%s] valuation refresh 失敗", ticker)
        try:
            divs = fetch_dividends(ticker, root=root, session=sess, logger=log)
        except Exception:
            log.exception("[%s] dividends refresh 失敗", ticker)
        try:
            auto_quarterlies = fetch_quarterly_financials(ticker, root=root, session=sess, logger=log)
        except Exception:
            log.exception("[%s] 季報 refresh 失敗", ticker)
    else:
        ticker_dir = _cache_root(root) / ticker
        if ticker_dir.exists():
            for h in _read_json_cache(ticker_dir / "monthly_revenue.json") or []:
                try:
                    revs.append(MonthlyRevenue(**h))
                except TypeError:
                    continue
            cached_val = _read_json_cache(ticker_dir / "valuation_latest.json")
            if cached_val:
                try:
                    val = ValuationDaily(**cached_val)
                except TypeError:
                    pass
            for h in _read_json_cache(ticker_dir / "dividends.json") or []:
                try:
                    divs.append(DividendRecord(**h))
                except TypeError:
                    continue
            raw_q = _read_json_cache(ticker_dir / "quarterlies_raw.json") or []
            if raw_q:
                try:
                    auto_quarterlies = _decumulate_quarterlies(ticker, raw_q)
                except Exception:
                    auto_quarterlies = []

        # 全市場檔案是 refresh pipeline 已經成功取得、但尚未拆成個股檔案時的
        # 唯讀回退。這裡不能呼叫 fetch_*：!ask 的 refresh=False 必須保證不打網路、
        # 也不能把全市場快照誤寫成個股快取，避免熱路徑產生隱性副作用。
        monthly_all_path = _cache_root(root) / "monthly_revenue_all.json"
        monthly_rows = _read_json_cache(monthly_all_path) or []
        fallback_revs: List[MonthlyRevenue] = []
        for raw in monthly_rows:
            try:
                parsed = _parse_one_revenue(raw)
            except Exception:
                parsed = None
            if parsed and parsed.ticker == ticker:
                fallback_revs.append(parsed)
        revs = _merge_monthly_revenue(revs, fallback_revs)

        valuation_all_path = _cache_root(root) / "valuation_all.json"
        if val is None:
            valuation_rows = _read_json_cache(valuation_all_path) or []
            for raw in valuation_rows:
                try:
                    parsed = _parse_valuation(raw)
                except Exception:
                    parsed = None
                if parsed and parsed.ticker == ticker:
                    val = parsed
                    break

        dividend_all_path = _cache_root(root) / "dividends_all.json"
        dividend_rows = _read_json_cache(dividend_all_path) or []
        divs = _merge_dividend_records(
            divs,
            _aggregate_dividend_records(dividend_rows, ticker),
        )

        quarterly_all_path = _cache_root(root) / "quarterly_financials_all.json"
        quarterly_rows = _read_json_cache(quarterly_all_path) or []
        fallback_raw: List[Dict[str, Any]] = []
        for raw in quarterly_rows:
            try:
                parsed = _parse_quarterly_raw(raw, ticker)
            except Exception:
                parsed = None
            if parsed:
                fallback_raw.append(parsed)
        fallback_quarterlies: List[QuarterlyFinancials] = []
        if fallback_raw:
            try:
                fallback_quarterlies = _decumulate_quarterlies(ticker, fallback_raw)
            except Exception:
                fallback_quarterlies = []
        auto_quarterlies = _merge_quarterly_records(
            auto_quarterlies,
            fallback_quarterlies,
        )

    # 合併季報：自動抓取為底，使用者手動匯入優先 (覆蓋同年同季)
    manual_quarterlies = load_manual_quarterlies(ticker, root=root)
    quarterlies = _merge_quarterlies(auto_quarterlies, manual_quarterlies)

    if val and val.name:
        name = name or val.name
    if revs and not name:
        name = revs[-1].name

    divs = _enrich_dividends_with_payout(divs, quarterlies)
    divs = _enrich_dividends_with_fill_days(ticker, divs, root=root, logger=log)

    cache_paths = [
        _cache_root(root) / ticker / "monthly_revenue.json",
        _cache_root(root) / ticker / "valuation_latest.json",
        _cache_root(root) / ticker / "dividends.json",
        _cache_root(root) / ticker / "quarterlies_raw.json",
        _cache_root(root) / "monthly_revenue_all.json",
        _cache_root(root) / "valuation_all.json",
        _cache_root(root) / "dividends_all.json",
        _cache_root(root) / "quarterly_financials_all.json",
    ]
    retrieved_at = max(
        (_cache_retrieved_at(path) for path in cache_paths if path.exists()),
        default="",
    )

    return FundamentalSnapshot(
        ticker=ticker,
        name=name,
        # refresh=True 代表本次抓取；refresh=False 則以快取檔案時間為準，
        # 讓 freshness gate 不會把讀取時間誤當成來源更新時間。
        fetched_at=(
            now_tw().isoformat(timespec="seconds")
            if refresh else retrieved_at
        ),
        valuation=val,
        revenues=revs,
        dividends=divs,
        quarterlies=quarterlies,
    )


def _merge_quarterlies(
    auto: List[QuarterlyFinancials],
    manual: List[QuarterlyFinancials],
) -> List[QuarterlyFinancials]:
    """合併自動抓取與手動匯入的季報；相同 (年, 季) 以手動匯入為準。"""
    merged: Dict[tuple, QuarterlyFinancials] = {}
    for q in auto:
        merged[(q.year, q.quarter)] = q
    for q in manual:
        merged[(q.year, q.quarter)] = q
    return sorted(merged.values(), key=lambda x: (x.year, x.quarter))


def _enrich_dividends_with_payout(
    divs: List[DividendRecord],
    quarterlies: List[QuarterlyFinancials],
) -> List[DividendRecord]:
    """以該年度 4 季 EPS 估算 payout_ratio (簡易版)。"""
    if not divs:
        return divs
    from bot.quarterly import cumulative_eps
    by_year: Dict[int, Dict[int, QuarterlyFinancials]] = {}
    for q in quarterlies:
        by_year.setdefault(q.year, {})[q.quarter] = q
    for d in divs:
        eps = cumulative_eps(by_year.get(d.year, {}), 4)
        if eps and eps > 0:
            d.payout_ratio = round(100.0 * (d.cash_dividend + d.stock_dividend) / eps, 1)
    return divs


def _enrich_dividends_with_fill_days(
    ticker: str,
    divs: List[DividendRecord],
    *,
    root: Optional[Path] = None,
    logger: Optional[logging.Logger] = None,
) -> List[DividendRecord]:
    """以快取日 K 計算各除息年度的「填息日」與「填息天數」。

    定義：除息日後第一個「收盤價 >= 除息前一交易日收盤價」的交易日即填息完成；
    填息天數 = 該日與除息日之間的「交易日」數。

    僅使用本地已快取的 K 線 (DB / CSV)，缺資料則保持原值 (不額外打網路)。
    """
    if not divs:
        return divs
    targets = [
        d for d in divs
        if d.ex_dividend_date and d.fill_days is None
    ]
    if not targets:
        return divs

    try:
        from bot.technicals import load_kline_from_db, get_kline_coverage
    except Exception:
        return divs

    cov = None
    try:
        cov = get_kline_coverage(ticker, root=root)
    except Exception:
        cov = None
    if not cov:
        return divs

    for d in targets:
        ex_date = _parse_iso_date(d.ex_dividend_date)
        if ex_date is None:
            continue
        # 取除息日前後約 250 交易日 (約一年) 的 K 線
        start = (ex_date - dt.timedelta(days=10)).isoformat()
        end = (ex_date + dt.timedelta(days=400)).isoformat()
        try:
            df = load_kline_from_db(ticker, start=start, end=end, root=root)
        except Exception:
            df = None
        if df is None or getattr(df, "empty", True):
            continue
        try:
            rows = [
                (str(r["date"]), float(r["close"]))
                for _, r in df.sort_values("date").iterrows()
                if str(r.get("date"))
            ]
        except Exception:
            continue
        ex_iso = ex_date.isoformat()
        before = [c for (dte, c) in rows if dte < ex_iso and c > 0]
        if not before:
            continue
        pre_close = before[-1]
        after = [(dte, c) for (dte, c) in rows if dte >= ex_iso]
        if not after:
            continue
        # after[0] 為除息日當天 (交易日基準)
        fill_idx = None
        for i, (dte, c) in enumerate(after):
            if i == 0:
                continue  # 除息日當天不算填息
            if c >= pre_close:
                fill_idx = i
                d.fill_date = dte
                break
        if fill_idx is not None:
            d.fill_days = fill_idx  # 除息後第幾個交易日填息
    return divs


def _parse_iso_date(s: str) -> Optional[dt.date]:
    """容錯解析日期：支援 'YYYY-MM-DD'、'YYYYMMDD'、民國 'YYYMMDD'。"""
    s = (s or "").strip()
    if not s:
        return None
    try:
        if "-" in s:
            return dt.date.fromisoformat(s[:10])
        digits = "".join(ch for ch in s if ch.isdigit())
        if len(digits) == 8:  # 西元 YYYYMMDD
            return dt.date(int(digits[:4]), int(digits[4:6]), int(digits[6:8]))
        if len(digits) == 7:  # 民國 YYYMMDD
            return dt.date(int(digits[:3]) + 1911, int(digits[3:5]), int(digits[5:7]))
    except ValueError:
        return None
    return None


def snapshot_to_dict(s: FundamentalSnapshot) -> Dict[str, Any]:
    return {
        "ticker": s.ticker,
        "name": s.name,
        "fetched_at": s.fetched_at,
        "valuation": asdict(s.valuation) if s.valuation else None,
        "revenues": [asdict(r) for r in s.revenues],
        "dividends": [asdict(d) for d in s.dividends],
        "quarterlies": [asdict(q) for q in s.quarterlies],
        "derived": {
            "latest_revenue": (
                asdict(s.latest_revenue()) if s.latest_revenue() else None
            ),
            "revenue_yoy_streak": s.revenue_yoy_streak(),
            "avg_payout_ratio": s.avg_payout_ratio(),
            "rolling_eps_progress": s.rolling_eps_progress(),
        },
    }


__all__ = [
    "DividendRecord",
    "FundamentalSnapshot",
    "MonthlyRevenue",
    "QuarterlyFinancials",
    "ValuationDaily",
    "build_fundamental_snapshot",
    "fetch_dividend_all",
    "fetch_dividends",
    "fetch_monthly_revenue",
    "fetch_monthly_revenue_all",
    "fetch_quarterly_financials",
    "fetch_quarterly_financials_all",
    "fetch_valuation",
    "fetch_valuation_all",
    "load_manual_quarterlies",
    "save_manual_quarterlies",
    "snapshot_to_dict",
]
