"""price_band_heat -- 價格區間內現貨成交熱度排行 (TWSE MIS 全市場掃描).

用於觀察「約 10 元」等價格帶中，哪些標的成交量排名靠前。
"""

from __future__ import annotations

import logging
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

from bot.market_meta import is_etf, load_market_map
from bot.market_movers import (
    MIS_API_URL,
    MIS_INDEX_URL,
    MAX_FAILED_BATCHES_IN_A_ROW,
    MIS_BACKOFF_STARTED_MSG,
    SCAN_BATCH_INTERVAL_SEC,
    MoverRow,
    SharedMisThrottle,
    _ex_ch_for_batch,
    _parse_mis_response,
    _parse_mis_items,
    _session,
    filter_current_mis_rows,
    list_scan_tickers,
    mis_backoff_left,
    report_scan_blocked,
    wait_for_send_slot,
)
from bot.source_registry import SourceRegistry
from bot.utils import get_logger, now_tw

DEFAULT_PRICE_LOW = 9.0
DEFAULT_PRICE_HIGH = 12.5

# 先前建議的 ~10 元監控清單（供儀表板標記）
DEFAULT_WATCH_SYMBOLS = (
    "2538", "1464", "1517", "1805", "2104", "1506",
    "9934", "5521", "1316", "1313", "2323", "2547",
)


@dataclass
class PriceBandHeatRow:
    ticker: str
    name: str = ""
    price: Optional[float] = None
    pct_chg: Optional[float] = None
    volume: int = 0
    band_rank: int = 0
    market_volume_rank: int = 0
    tick2_pct: Optional[float] = None
    quote_time: str = ""
    quote_date: str = ""
    price_basis: str = ""
    in_watchlist: bool = False


@dataclass
class PriceBandHeatResult:
    asof: str
    price_low: float
    price_high: float
    scanned: int = 0
    quoted: int = 0
    band_count: int = 0
    batch_count: int = 0
    duration_sec: float = 0.0
    source_date: str = ""
    stale_count: int = 0
    rows: List[PriceBandHeatRow] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            **{k: v for k, v in asdict(self).items() if k != "rows"},
            "rows": [asdict(r) for r in self.rows],
        }


@dataclass
class MarketScanResult:
    """一次全市場掃描的整份結果（只留當日報價）。儀表板快取的是這個，篩選與排名在本地做。"""

    asof: str
    source_date: str = ""
    exclude_etf: bool = True
    scanned: int = 0
    batch_count: int = 0
    duration_sec: float = 0.0
    stale_count: int = 0
    rows: List[MoverRow] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MarketScanResult":
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__ and k != "rows"}
        return cls(**known, rows=[MoverRow(**row) for row in data.get("rows") or []])


def _tick2_pct(price: float) -> float:
    tick = 0.05 if price >= 10 else 0.01
    return round(tick / price * 100 * 2, 2) if price > 0 else 0.0


def _is_dr_like(row: MoverRow) -> bool:
    name = (row.name or "").upper()
    if "DR" in name or "存託" in (row.name or ""):
        return True
    return row.ticker.startswith("91") and len(row.ticker) == 4


def _scan_all_quotes(
    *,
    root: Optional[Path],
    exclude_etf: bool,
    batch_size: int,
    batch_pause_sec: float,
    sess: requests.Session,
    logger: logging.Logger,
) -> tuple[Dict[str, MoverRow], int, int, List[str]]:
    market_map = load_market_map(root=root)
    tickers = list_scan_tickers(root=root, exclude_etf=exclude_etf)
    errors: List[str] = []
    if not tickers:
        return {}, 0, 0, ["無可掃描代號 (market_map 為空)"]

    backoff_left = mis_backoff_left(root)
    if backoff_left > 0:
        return {}, len(tickers), 0, [
            f"MIS 最近連續失敗，退避中（還有 {backoff_left:.0f} 秒），這次不掃描"]

    throttle = SharedMisThrottle(root, logger)      # 和報價層排同一列跨行程的時槽，見 bot.market_movers
    if not throttle.wait():
        return {}, len(tickers), 0, [MIS_BACKOFF_STARTED_MSG + "，這次不掃描"]
    sent_at = time.monotonic()
    try:
        sess.get(MIS_INDEX_URL, timeout=10)
    except Exception as exc:  # noqa: BLE001
        return {}, len(tickers), 0, [f"MIS session 初始化失敗: {exc}"]

    merged: Dict[str, MoverRow] = {}
    batches = [tickers[i: i + batch_size] for i in range(0, len(tickers), batch_size)]
    failed_in_a_row = 0
    for idx, batch in enumerate(batches):
        ex_ch = _ex_ch_for_batch(batch, market_map)
        wait_for_send_slot(sent_at, batch_pause_sec)
        if not throttle.wait():
            msg = (f"{MIS_BACKOFF_STARTED_MSG}，停止掃描"
                   f"（還有 {len(batches) - idx} 個批次沒有查），結果不完整")
            logger.warning(msg)
            errors.append(msg)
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
                    as_of = now_tw().date().isoformat()
                    SourceRegistry(Path(root)).capture_document(
                        "twse_mis_price_band",
                        resp.content,
                        source_url=MIS_API_URL,
                        source_ref=f"{as_of}:batch-{idx + 1}",
                        title=f"TWSE MIS 價格帶行情批次 {idx + 1}",
                        kind="http_response",
                        suffix="json",
                        mime_type=str(
                            getattr(resp, "headers", {}).get("Content-Type", "")
                            or "application/json"
                        ),
                        as_of=as_of,
                        quality_status=(
                            "ok"
                            if 200 <= int(getattr(resp, "status_code", 200)) < 300
                            else "invalid"
                        ),
                        metadata={"batch_index": idx, "batch_size": len(batch)},
                    )
                except Exception:
                    logger.debug("TWSE MIS 價格帶 raw 保存失敗", exc_info=True)
            merged.update(_parse_mis_items(_parse_mis_response(resp)))
            failed_in_a_row = 0
        except Exception as exc:  # noqa: BLE001
            msg = f"批次 {idx + 1}/{len(batches)} 失敗: {exc}"
            logger.warning(msg)
            errors.append(msg)
            failed_in_a_row += 1
            if failed_in_a_row >= MAX_FAILED_BATCHES_IN_A_ROW:
                msg = (f"連續 {failed_in_a_row} 個批次失敗，停止掃描"
                       f"（還有 {len(batches) - idx - 1} 個批次沒有查），結果不完整")
                logger.warning(msg)
                errors.append(msg)
                report_scan_blocked(root, logger)
                break
    return merged, len(tickers), len(batches), errors


def fetch_price_band_heat(
    *,
    root: Optional[Path] = None,
    price_low: float = DEFAULT_PRICE_LOW,
    price_high: float = DEFAULT_PRICE_HIGH,
    limit: int = 50,
    exclude_etf: bool = True,
    exclude_dr: bool = True,
    watch_symbols: Optional[List[str]] = None,
    batch_size: int = 45,
    batch_pause_sec: float = SCAN_BATCH_INTERVAL_SEC,
    session: Optional[requests.Session] = None,
    logger: Optional[logging.Logger] = None,
) -> PriceBandHeatResult:
    """掃描全市場，篩選價格區間並依成交量排名。"""
    log = logger or get_logger("price-band-heat")
    t0 = time.time()
    scan = scan_market_quotes(
        root=root,
        exclude_etf=exclude_etf,
        batch_size=batch_size,
        batch_pause_sec=batch_pause_sec,
        session=session,
        logger=log,
    )
    result = rank_price_band(
        scan,
        price_low=price_low,
        price_high=price_high,
        limit=limit,
        exclude_dr=exclude_dr,
        watch_symbols=watch_symbols,
    )
    result.duration_sec = round(time.time() - t0, 2)
    log.info(
        "price band %.1f-%.1f: scanned=%d band=%d -> top %d (%.1fs)",
        result.price_low,
        result.price_high,
        result.scanned,
        result.band_count,
        len(result.rows),
        result.duration_sec,
    )
    return result


def scan_market_quotes(
    *,
    root: Optional[Path] = None,
    exclude_etf: bool = True,
    batch_size: int = 45,
    batch_pause_sec: float = SCAN_BATCH_INTERVAL_SEC,
    session: Optional[requests.Session] = None,
    logger: Optional[logging.Logger] = None,
) -> MarketScanResult:
    """掃描全市場一次，回傳整份當日報價（不篩選、不排名）。

    會改變送出的請求的參數只有這裡的幾個（root＝代號清單與節流檔、exclude_etf＝要不要掃 ETF）；
    價格區間、檔數、排除 DR、監控清單都是對這份結果做的本地運算，見 rank_price_band。
    """
    log = logger or get_logger("price-band-heat")
    t0 = time.time()
    fetched_at = now_tw()
    scan = MarketScanResult(
        asof=fetched_at.isoformat(timespec="seconds"),
        source_date=fetched_at.date().isoformat(),
        exclude_etf=exclude_etf,
    )
    merged, scan.scanned, scan.batch_count, errors = _scan_all_quotes(
        root=root,
        exclude_etf=exclude_etf,
        batch_size=batch_size,
        batch_pause_sec=batch_pause_sec,
        sess=session or _session(),
        logger=log,
    )
    scan.errors.extend(errors)
    merged, scan.stale_count = filter_current_mis_rows(merged, fetched_at.date())
    if scan.stale_count:
        scan.errors.append(
            f"已忽略 {scan.stale_count} 筆非 {scan.source_date} 的 MIS 報價"
        )
    scan.rows = list(merged.values())
    scan.duration_sec = round(time.time() - t0, 2)
    return scan


def rank_price_band(
    scan: MarketScanResult,
    *,
    price_low: float = DEFAULT_PRICE_LOW,
    price_high: float = DEFAULT_PRICE_HIGH,
    limit: int = 50,
    exclude_dr: bool = True,
    watch_symbols: Optional[List[str]] = None,
) -> PriceBandHeatResult:
    """對一份全市場掃描結果篩選價格區間並依成交量排名。只做本地運算，不連網。"""
    low = min(price_low, price_high)
    high = max(price_low, price_high)
    watch_set = set(watch_symbols or DEFAULT_WATCH_SYMBOLS)
    exclude_etf = scan.exclude_etf
    result = PriceBandHeatResult(
        asof=scan.asof,
        price_low=low,
        price_high=high,
        scanned=scan.scanned,
        batch_count=scan.batch_count,
        duration_sec=scan.duration_sec,
        source_date=scan.source_date,
        stale_count=scan.stale_count,
        errors=list(scan.errors),
    )
    result.quoted = sum(1 for r in scan.rows if r.price is not None)

    by_volume = sorted(
        [r for r in scan.rows if r.volume > 0 and r.price is not None],
        key=lambda r: r.volume,
        reverse=True,
    )
    market_rank: Dict[str, int] = {
        row.ticker: idx + 1 for idx, row in enumerate(by_volume)
    }

    band_rows: List[PriceBandHeatRow] = []
    for row in scan.rows:
        if row.price is None or not (low <= row.price <= high):
            continue
        if exclude_etf and is_etf(row.ticker):
            continue
        if exclude_dr and _is_dr_like(row):
            continue
        band_rows.append(PriceBandHeatRow(
            ticker=row.ticker,
            name=row.name,
            price=row.price,
            pct_chg=row.pct_chg,
            volume=row.volume,
            market_volume_rank=market_rank.get(row.ticker, 0),
            tick2_pct=_tick2_pct(row.price),
            quote_time=row.quote_time,
            quote_date=row.quote_date,
            price_basis=row.price_basis,
            in_watchlist=row.ticker in watch_set,
        ))

    band_rows.sort(key=lambda r: r.volume, reverse=True)
    for idx, row in enumerate(band_rows):
        row.band_rank = idx + 1

    result.band_count = len(band_rows)
    result.rows = band_rows[: max(1, limit)]
    return result


__all__ = [
    "DEFAULT_PRICE_HIGH",
    "DEFAULT_PRICE_LOW",
    "DEFAULT_WATCH_SYMBOLS",
    "MarketScanResult",
    "PriceBandHeatResult",
    "PriceBandHeatRow",
    "fetch_price_band_heat",
    "rank_price_band",
    "scan_market_quotes",
]
