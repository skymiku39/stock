"""market_movers -- 全市場即時漲跌幅掃描 (TWSE MIS 分批查詢)。

設計
====
* 代號清單來自 ``market_meta.load_market_map`` (每日快取)
* 依已知上市/上櫃只查單一 exchange，避免 MIS 雙查
* 分批請求 (預設 45 檔/批)，合併後排序取 Top N
* 純函式、無 Streamlit 依賴；儀表板用 ``dashboard.cache_helpers`` 加 TTL
"""

from __future__ import annotations

import datetime as dt
import logging
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

import requests

from bot.market_meta import is_etf, load_market_map
from bot.source_registry import SourceRegistry
from bot.utils import get_logger, now_tw

MIS_INDEX_URL = "https://mis.twse.com.tw/stock/index.jsp"
MIS_API_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"

Direction = Literal["gainers", "losers", "abs"]

# 連續這麼多個批次失敗就停止掃描：被擋或 MIS 故障時不再把剩下的幾十個請求送出去
# （每個批次逾時 20 秒，不停的話一次掃描會卡十幾分鐘）。
MAX_FAILED_BATCHES_IN_A_ROW = 3

# 全市場掃描時，兩次送出請求之間至少隔這麼多秒（進站的首頁請求也算一次）。
# 社群回報的 MIS 上限是「5 秒 3 個請求，超過會被封」（twstock README；不是官方數字），
# 1.7 秒一個剛好在上限內。原本只隔 0.12～0.15 秒，被封會連帶讓盯盤查不到價。
# 這是掃描自己的下限；有 root 時每個請求還要向報價層排跨行程的時槽（SharedMisThrottle，2 秒一個），
# 所以約 1,990 檔、45 個批次，一次掃描約 90～100 秒（別的行程也在查價時更久）。背景見 docs/quote-strategy.md。
SCAN_BATCH_INTERVAL_SEC = 1.7

MIS_BACKOFF_STARTED_MSG = "MIS 進入退避（別的行程剛登記連續失敗）"


def wait_for_send_slot(last_sent_at: float, interval_sec: float) -> float:
    """等到距離上一次送出滿 interval_sec 秒，回傳這一次送出的時間（time.monotonic）。

    請求本身花掉的時間算在間隔裡：上一個請求已經花了超過 interval_sec 秒就不再等。
    """
    if interval_sec > 0:
        left = interval_sec - (time.monotonic() - last_sent_at)
        if left > 0:
            time.sleep(left)
    return time.monotonic()


def _throttle_service(root: Path, logger: logging.Logger):
    from bot.quotes import QuoteService
    # sleep 每次呼叫才取 time.sleep：測試會換掉這個模組的 time
    return QuoteService(Path(root), logger=logger, sleep=lambda seconds: time.sleep(seconds))


class SharedMisThrottle:
    """全市場掃描送出每個 MIS 請求之前，先向報價層（bot.quotes）排同一列跨行程的時槽。

    SCAN_BATCH_INTERVAL_SEC 只管單一次掃描；兩個掃描同時跑、或掃描中別的行程也在查價時，
    要靠這一層才能讓所有行程對 MIS 的合計速率受同一個限制（兩個請求至少隔 bot.quotes.MIN_INTERVAL 秒）。

    報價層的時槽沒有優先權（先登記先送），所以掃描不預先佔位：等滿自己的批次間隔、真的要送了才來登記。
    這樣每兩批之間的那個時槽，別的行程（持倉、觀察名單的查價）只要在掃描等間隔的時候來排，就排在掃描前面，
    最多等一個時槽；掃描則往後順延。

    沒有 root、或節流檔讀寫失敗時，退回只靠掃描自己的間隔（記一次警告），不讓掃描失敗。
    """

    def __init__(self, root: Optional[Path], logger: logging.Logger) -> None:
        self._logger = logger
        self._service = None
        self._warned = False
        if root is None:
            return
        try:
            self._service = _throttle_service(Path(root), logger)
        except Exception as exc:  # noqa: BLE001 - 節流只是保護，建不起來不能讓掃描壞掉
            self._fallback(type(exc).__name__)

    def _fallback(self, reason: str) -> None:
        if not self._warned:
            self._warned = True
            self._logger.warning("MIS 跨行程節流沒辦法登記（%s），這次掃描只靠自己的批次間隔", reason)

    def wait(self) -> bool:
        """等到輪到自己。回傳 False＝MIS 正在退避（別的行程剛登記失敗），這個請求不要送。"""
        if self._service is None:
            return True
        try:
            if not self._service.claim_mis_slot():
                return False
            if not self._service.last_claim_registered:
                self._fallback("節流檔的鎖或寫入失敗")
        except Exception as exc:  # noqa: BLE001
            self._fallback(type(exc).__name__)
        return True


def mis_backoff_left(root: Optional[Path]) -> float:
    """報價層（bot.quotes）登記的 MIS 退避還剩幾秒；沒有 root 或讀不到就是 0。"""
    if root is None:
        return 0.0
    try:
        from bot.quotes import QuoteService
        return float(QuoteService(Path(root)).mis_backoff_seconds())
    except Exception:  # noqa: BLE001 - 退避狀態只是保護，讀不到不能讓掃描壞掉
        return 0.0


def report_scan_blocked(root: Optional[Path], logger: logging.Logger) -> None:
    """掃描因為連續失敗而中止：登記到報價層，讓所有行程一起退避，不立即重試。"""
    if root is None:
        return
    try:
        from bot.quotes import QuoteService
        wait = QuoteService(Path(root), logger=logger).report_mis_failure()
        logger.warning("MIS 連續失敗，已登記退避 %d 秒", wait)
    except Exception:  # noqa: BLE001
        logger.debug("登記 MIS 退避失敗", exc_info=True)


@dataclass
class MoverRow:
    ticker: str
    name: str = ""
    price: Optional[float] = None
    prev_close: float = 0.0
    pct_chg: Optional[float] = None
    volume: int = 0
    exchange: str = ""
    quote_time: str = ""
    quote_date: str = ""
    price_basis: str = ""


@dataclass
class MarketMoversResult:
    asof: str
    direction: str
    limit: int
    scanned: int = 0
    quoted: int = 0
    batch_count: int = 0
    duration_sec: float = 0.0
    source_date: str = ""
    stale_count: int = 0
    rows: List[MoverRow] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            **{k: v for k, v in asdict(self).items() if k != "rows"},
            "rows": [asdict(r) for r in self.rows],
        }


def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        ),
        "Accept": "application/json",
    })
    return s


def _parse_float(value: Any) -> Optional[float]:
    try:
        text = str(value or "").replace(",", "").strip()
        if not text or text == "-":
            return None
        return float(text)
    except (TypeError, ValueError):
        return None


def _parse_int(value: Any) -> int:
    try:
        text = str(value or "").replace(",", "").strip()
        if not text or text == "-":
            return 0
        return int(float(text))
    except (TypeError, ValueError):
        return 0


def _first_book_price(value: Any) -> Optional[float]:
    text = str(value or "").strip()
    if not text or text == "-":
        return None
    return _parse_float(text.split("_", 1)[0])


def _parse_mis_date(value: Any) -> str:
    raw = str(value or "").strip()
    if len(raw) == 8 and raw.isdigit():
        return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
    return ""


def _parse_mis_response(response: Any) -> List[dict]:
    """Validate one MIS response before any row is allowed downstream."""
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("MIS payload 不是 JSON object")
    items = payload.get("msgArray")
    if items is None:
        return []
    if not isinstance(items, list):
        raise ValueError("MIS msgArray 不是 list")
    return [item for item in items if isinstance(item, dict)]


def _resolve_price(item: Dict[str, Any]) -> tuple[Optional[float], str]:
    z_str = item.get("z", "-")
    pz_str = item.get("pz", "-")
    # 0 或負數不是價格：漲跌停鎖住時另一邊的第一檔會是 0（market_source 已有同樣的過濾）
    positive = lambda v: v if v is not None and v > 0 else None  # noqa: E731
    last_trade = positive(_parse_float(z_str))
    previous_trade = positive(_parse_float(pz_str))
    best_bid = positive(_first_book_price(item.get("b")))
    best_ask = positive(_first_book_price(item.get("a")))
    if last_trade is not None:
        return last_trade, "last_trade"
    if previous_trade is not None:
        return previous_trade, "previous_trade"
    if best_bid is not None and best_ask is not None:
        return round((best_bid + best_ask) / 2, 4), "bid_ask_mid"
    if best_bid is not None:
        return best_bid, "best_bid"
    if best_ask is not None:
        return best_ask, "best_ask"
    return None, ""


def filter_current_mis_rows(
    rows: Dict[str, MoverRow],
    asof_date: dt.date,
) -> tuple[Dict[str, MoverRow], int]:
    """Keep only rows explicitly stamped with the requested Taiwan date."""
    expected = asof_date.isoformat()
    current: Dict[str, MoverRow] = {}
    stale_count = 0
    for ticker, row in rows.items():
        if row.quote_date != expected:
            stale_count += 1
            continue
        current[ticker] = row
    return current, stale_count


def _ex_ch_for_batch(
    tickers: List[str],
    market_map: Dict[str, str],
) -> str:
    parts: List[str] = []
    for ticker in tickers:
        market = market_map.get(ticker, "twse")
        ex = "tse" if market == "twse" else "otc"
        parts.append(f"{ex}_{ticker}.tw")
    return "|".join(parts)


def _parse_mis_items(items: List[dict]) -> Dict[str, MoverRow]:
    out: Dict[str, MoverRow] = {}
    for item in items:
        code = str(item.get("c") or "").strip()
        if not code:
            continue
        price, basis = _resolve_price(item)
        prev_close = _parse_float(item.get("y")) or 0.0
        pct_chg: Optional[float] = None
        if price is not None and prev_close > 0:
            pct_chg = round(100 * (price - prev_close) / prev_close, 2)
        quote_date = _parse_mis_date(item.get("d"))
        out[code] = MoverRow(
            ticker=code,
            name=str(item.get("n") or ""),
            price=price,
            prev_close=prev_close,
            pct_chg=pct_chg,
            volume=_parse_int(item.get("v")),
            exchange=str(item.get("ex") or ""),
            quote_time=str(item.get("t") or ""),
            quote_date=quote_date,
            price_basis=basis,
        )
    return out


def list_scan_tickers(
    *,
    root: Optional[Path] = None,
    exclude_etf: bool = True,
    markets: Optional[List[str]] = None,
) -> List[str]:
    """回傳可掃描的代號清單 (上市+上櫃一般股)。"""
    market_map = load_market_map(root=root)
    allowed = set(markets or ["twse", "tpex"])
    tickers: List[str] = []
    for code, market in market_map.items():
        if market not in allowed:
            continue
        if not code.isdigit() or len(code) != 4:
            continue
        if exclude_etf and is_etf(code):
            continue
        tickers.append(code)
    return sorted(set(tickers))


def fetch_market_movers(
    *,
    root: Optional[Path] = None,
    limit: int = 50,
    direction: Direction = "gainers",
    exclude_etf: bool = True,
    batch_size: int = 45,
    batch_pause_sec: float = SCAN_BATCH_INTERVAL_SEC,
    session: Optional[requests.Session] = None,
    logger: Optional[logging.Logger] = None,
) -> MarketMoversResult:
    """掃描全市場 MIS 報價並回傳漲跌幅排行。"""
    log = logger or get_logger("market-movers")
    t0 = time.time()
    fetched_at = now_tw()
    result = MarketMoversResult(
        asof=fetched_at.isoformat(timespec="seconds"),
        source_date=fetched_at.date().isoformat(),
        direction=direction,
        limit=max(1, limit),
    )
    market_map = load_market_map(root=root)
    tickers = list_scan_tickers(root=root, exclude_etf=exclude_etf)
    result.scanned = len(tickers)
    if not tickers:
        result.errors.append("無可掃描代號 (market_map 為空)")
        result.duration_sec = round(time.time() - t0, 2)
        return result

    backoff_left = mis_backoff_left(root)
    if backoff_left > 0:
        result.errors.append(f"MIS 最近連續失敗，退避中（還有 {backoff_left:.0f} 秒），這次不掃描")
        result.duration_sec = round(time.time() - t0, 2)
        return result

    sess = session or _session()
    throttle = SharedMisThrottle(root, log)
    if not throttle.wait():
        result.errors.append(MIS_BACKOFF_STARTED_MSG + "，這次不掃描")
        result.duration_sec = round(time.time() - t0, 2)
        return result
    sent_at = time.monotonic()
    try:
        sess.get(MIS_INDEX_URL, timeout=10)
    except Exception as exc:  # noqa: BLE001
        result.errors.append(f"MIS session 初始化失敗: {exc}")
        result.duration_sec = round(time.time() - t0, 2)
        return result

    merged: Dict[str, MoverRow] = {}
    batches = [
        tickers[i: i + batch_size]
        for i in range(0, len(tickers), batch_size)
    ]
    result.batch_count = len(batches)

    failed_in_a_row = 0
    for idx, batch in enumerate(batches):
        ex_ch = _ex_ch_for_batch(batch, market_map)
        wait_for_send_slot(sent_at, batch_pause_sec)
        if not throttle.wait():
            msg = (f"{MIS_BACKOFF_STARTED_MSG}，停止掃描"
                   f"（還有 {len(batches) - idx} 個批次沒有查），結果不完整")
            log.warning(msg)
            result.errors.append(msg)
            break
        sent_at = time.monotonic()
        try:
            resp = sess.get(
                MIS_API_URL,
                params={"ex_ch": ex_ch, "json": "1", "delay": "0"},
                timeout=20,
            )
            if root is not None and getattr(resp, "content", b""):
                try:
                    status_code = getattr(resp, "status_code", 200)
                    status_ok = 200 <= int(status_code) < 300
                    SourceRegistry(Path(root)).capture_document(
                        "twse_mis_market_movers",
                        resp.content,
                        source_url=MIS_API_URL,
                        source_ref=f"{fetched_at.date().isoformat()}:batch-{idx + 1}",
                        title=f"TWSE MIS 全市場排行批次 {idx + 1}",
                        kind="http_response",
                        suffix="json",
                        mime_type=str(
                            getattr(resp, "headers", {}).get("Content-Type", "")
                            or "application/json"
                        ),
                        as_of=fetched_at.date().isoformat(),
                        quality_status="ok" if status_ok else "invalid",
                        metadata={"batch_index": idx, "batch_size": len(batch)},
                    )
                except Exception:
                    log.debug("TWSE MIS market movers raw 保存失敗", exc_info=True)
            merged.update(_parse_mis_items(_parse_mis_response(resp)))
            failed_in_a_row = 0
        except Exception as exc:  # noqa: BLE001
            msg = f"批次 {idx + 1}/{len(batches)} 失敗: {exc}"
            log.warning(msg)
            result.errors.append(msg)
            failed_in_a_row += 1
            if failed_in_a_row >= MAX_FAILED_BATCHES_IN_A_ROW:
                msg = (f"連續 {failed_in_a_row} 個批次失敗，停止掃描"
                       f"（還有 {len(batches) - idx - 1} 個批次沒有查），結果不完整")
                log.warning(msg)
                result.errors.append(msg)
                report_scan_blocked(root, log)
                break

    merged, result.stale_count = filter_current_mis_rows(merged, fetched_at.date())
    if result.stale_count:
        result.errors.append(
            f"已忽略 {result.stale_count} 筆非 {result.source_date} 的 MIS 報價"
        )
    quoted = [r for r in merged.values() if r.pct_chg is not None]
    result.quoted = len(quoted)

    reverse = direction != "losers"
    if direction == "abs":
        quoted.sort(key=lambda r: abs(r.pct_chg or 0.0), reverse=True)
    else:
        quoted.sort(key=lambda r: r.pct_chg or 0.0, reverse=reverse)

    result.rows = quoted[: result.limit]
    result.duration_sec = round(time.time() - t0, 2)
    log.info(
        "market movers %s: scanned=%d quoted=%d batches=%d -> top %d (%.1fs)",
        direction,
        result.scanned,
        result.quoted,
        result.batch_count,
        len(result.rows),
        result.duration_sec,
    )
    return result


__all__ = [
    "Direction",
    "MarketMoversResult",
    "MoverRow",
    "SCAN_BATCH_INTERVAL_SEC",
    "SharedMisThrottle",
    "fetch_market_movers",
    "filter_current_mis_rows",
    "list_scan_tickers",
]
