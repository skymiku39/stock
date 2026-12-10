"""TwsePublicMarketSource -- 從 TWSE 公開延遲報價產生 MarketTick。

TWSE MIS API 回傳的行情相較即時行情延遲 20 分鐘以上，
本模組以輪詢方式將延遲報價轉為 tick-like 序列供 report 模式使用。
"""

from __future__ import annotations

import logging
import datetime as dt
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

from bot.models import MarketTick
from bot.data_quality import persist_source_result, response_to_rows
from bot.utils import get_logger, now_tw


class TwsePublicMarketSource:
    """輪詢 TWSE 公開資訊觀測站延遲報價。"""

    MIS_INDEX_URL = "https://mis.twse.com.tw/stock/index.jsp"
    MIS_API_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"

    def __init__(
        self,
        symbols: List[str],
        poll_seconds: int = 5,
        logger: Optional[logging.Logger] = None,
        root: Optional[Path] = None,
        request_timeout: float = 10.0,
    ):
        self.symbols = symbols
        self.poll_seconds = poll_seconds
        self.logger = logger or get_logger("twse-source")
        # None intentionally means no provenance write.  Read-only validators
        # and isolated tests must not silently mutate the formal project DB.
        self.root = Path(root) if root is not None else None
        try:
            self.request_timeout = max(0.25, float(request_timeout))
        except (TypeError, ValueError):
            self.request_timeout = 10.0

        self._session = requests.Session()
        self._session.headers.update({
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/json",
        })

        self._exchange_map: Dict[str, str] = {}
        self._prev_volumes: Dict[str, int] = {}
        self._prev_close: Dict[str, float] = {}
        self._last_source_document_id = ""
        # 最近一次查詢有沒有拿到可用的回應：None＝還沒查過。讓呼叫端分得出「連線或格式失敗」
        # 和「回應正常、只是沒有這幾檔」。
        self.last_fetch_ok: Optional[bool] = None
        self._initialized = False

    # ------------------------------------------------------------------
    # Session / 查詢構建
    # ------------------------------------------------------------------

    def _init_session(self) -> None:
        try:
            self._session.get(self.MIS_INDEX_URL, timeout=self.request_timeout)
            self._initialized = True
            self.logger.info("TWSE MIS session 初始化完成")
        except Exception:
            self.logger.exception("TWSE MIS session 初始化失敗")

    def _build_ex_ch(self, symbols: List[str]) -> str:
        parts: List[str] = []
        for s in symbols:
            if s in self._exchange_map:
                parts.append(f"{self._exchange_map[s]}_{s}.tw")
            else:
                parts.append(f"tse_{s}.tw")
                parts.append(f"otc_{s}.tw")
        return "|".join(parts)

    def _fetch_raw(self, symbols: List[str]) -> List[dict]:
        if not self._initialized:
            self._init_session()

        self._last_source_document_id = ""
        self.last_fetch_ok = False
        ex_ch = self._build_ex_ch(symbols)
        try:
            resp = self._session.get(
                self.MIS_API_URL,
                params={"ex_ch": ex_ch, "json": "1", "delay": "0"},
                timeout=self.request_timeout,
            )
            result = response_to_rows(
                resp,
                source="twse_mis_quote",
                url=self.MIS_API_URL,
                list_key="msgArray",
                min_rows=0,
            )
            if self.root is not None:
                self._last_source_document_id = str(
                    persist_source_result(result, root=self.root) or ""
                )
            if not result.usable:
                self.logger.warning(
                    "TWSE MIS 回應品質=%s: %s", result.status, result.error,
                )
                return []
            self.last_fetch_ok = True
            return result.rows
        except Exception:
            self.logger.exception("TWSE 資料拉取失敗")
            return []

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_float(value: Any) -> Optional[float]:
        try:
            text = str(value or "").replace(",", "").strip()
            if not text or text == "-":
                return None
            return float(text)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _parse_int(value: Any) -> int:
        try:
            text = str(value or "").replace(",", "").strip()
            if not text or text == "-":
                return 0
            return int(float(text))
        except (TypeError, ValueError):
            return 0

    @classmethod
    def _parse_price(cls, value: Any) -> Optional[float]:
        """Parse a quote price; MIS uses 0 for "no price" (e.g. 市價委買 at limit-up)."""
        price = cls._parse_float(value)
        if price is None or price <= 0:
            return None
        return price

    @classmethod
    def _first_book_price(cls, value: Any) -> Optional[float]:
        text = str(value or "").strip()
        if not text or text == "-":
            return None
        return cls._parse_price(text.split("_", 1)[0])

    def get_prev_close(self, symbols: List[str]) -> Dict[str, float]:
        """取得昨日收盤價 (y 欄位)。"""
        items = self._fetch_raw(symbols)
        result: Dict[str, float] = {}
        for item in items:
            code = item.get("c", "")
            y_str = item.get("y", "")
            ex = item.get("ex", "")
            if not code or not y_str or y_str == "-":
                continue
            try:
                result[code] = float(y_str)
                self._prev_close[code] = float(y_str)
                if ex:
                    self._exchange_map[code] = ex
            except ValueError:
                pass

        self.logger.info("TWSE 前日收盤: %s", result)
        return result

    def get_quotes(self) -> Dict[str, Dict[str, Any]]:
        """Return latest TWSE MIS quote payloads without suppressing unchanged volume."""
        items = self._fetch_raw(self.symbols)
        ts = now_tw()
        result: Dict[str, Dict[str, Any]] = {}
        for item in items:
            code = item.get("c", "")
            if not code:
                continue
            z_str = item.get("z", "-")
            v_str = item.get("v", "0")
            y_str = item.get("y", "0")
            pz_str = item.get("pz", "-")
            ex = item.get("ex", "")
            raw_date = str(item.get("d") or "")
            quote_date = ""
            if len(raw_date) == 8 and raw_date.isdigit():
                quote_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}"

            last_trade = self._parse_price(z_str)
            previous_trade = self._parse_price(pz_str)
            best_bid = self._first_book_price(item.get("b"))
            best_ask = self._first_book_price(item.get("a"))
            price: Optional[float] = None
            price_basis = ""
            if last_trade is not None:
                price = last_trade
                price_basis = "last_trade"
            elif previous_trade is not None:
                price = previous_trade
                price_basis = "previous_trade"
            elif best_bid is not None and best_ask is not None:
                price = round((best_bid + best_ask) / 2, 4)
                price_basis = "bid_ask_mid"
            elif best_bid is not None:
                price = best_bid
                price_basis = "best_bid"
            elif best_ask is not None:
                price = best_ask
                price_basis = "best_ask"

            prev_close = self._parse_float(y_str) or 0.0
            volume = self._parse_int(v_str)

            pct_chg: Optional[float] = None
            if price is not None and prev_close > 0:
                pct_chg = round(100 * (price - prev_close) / prev_close, 2)
            if ex:
                self._exchange_map[code] = ex
            if prev_close > 0:
                self._prev_close[code] = prev_close

            result[code] = {
                "symbol": code,
                "name": item.get("n", ""),
                "price": price,
                "prev_close": prev_close,
                "pct_chg": pct_chg,
                "volume": volume,
                "best_bid": best_bid,
                "best_ask": best_ask,
                "price_basis": price_basis,
                "quote_date": quote_date,
                "quote_time": item.get("t", ""),
                "exchange": ex,
                "fetched_at": ts.isoformat(timespec="seconds"),
                "source": "twse_mis",
                "source_document_id": self._last_source_document_id,
                "raw": item,
                # 新增欄位（不改既有欄位語意）：當日開盤價 o 與這一輪的成交價 z；沒有就是 None。
                "open": self._parse_price(item.get("o")),
                "last_trade": last_trade,
                # ts="1" 是試算撮合（開盤前、收盤前集合競價等）：這時 z 是 "-"、pz 是試算價，不是成交價
                # （2026-12-10 08:31 實測）。price_basis 沿用 previous_trade，要不要用由呼叫端看這個旗標。
                "mis_trial": str(item.get("ts") or "").strip() == "1",
            }
        return result

    def poll(self) -> List[MarketTick]:
        """輪詢一次，回傳有新成交量的 MarketTick 清單。"""
        items = self._fetch_raw(self.symbols)
        ticks: List[MarketTick] = []
        fetched_at = now_tw()

        for item in items:
            code = item.get("c", "")
            z_str = item.get("z", "-")
            v_str = item.get("v", "0")
            y_str = item.get("y", "0")
            ex = item.get("ex", "")

            if not code or z_str == "-":
                continue

            try:
                price = float(z_str)
                volume = int(v_str.replace(",", "")) if v_str != "-" else 0
                prev_close = (
                    float(y_str) if y_str != "-" else self._prev_close.get(code, 0.0)
                )
            except ValueError:
                continue
            if price <= 0:
                # MIS reports 0 when there is no usable trade price.
                continue

            if ex and code not in self._exchange_map:
                self._exchange_map[code] = ex
            if prev_close > 0:
                self._prev_close[code] = prev_close

            pct_chg = (
                100 * (price - prev_close) / prev_close if prev_close > 0 else 0.0
            )

            observed_at = self._parse_quote_datetime(item) or fetched_at

            prev_vol = self._prev_volumes.get(code, -1)
            if volume == prev_vol:
                continue
            self._prev_volumes[code] = volume

            ticks.append(
                MarketTick(
                    ts=observed_at,
                    symbol=code,
                    price=price,
                    volume=volume,
                    pct_chg=pct_chg,
                    prev_close=prev_close,
                    source="twse_public",
                    observed_at=observed_at,
                    quality_status="ok" if prev_close > 0 else "partial",
                    price_basis="last_trade",
                    source_document_id=self._last_source_document_id,
                )
            )

        return ticks

    @staticmethod
    def _parse_quote_datetime(item: Dict[str, Any]) -> Optional[dt.datetime]:
        """使用 MIS 的 ``d`` / ``t``；欄位缺失時由呼叫端退回本機抓取時間。"""
        raw_date = str(item.get("d") or "").strip()
        raw_time = str(item.get("t") or "").strip()
        if len(raw_date) != 8 or not raw_date.isdigit() or not raw_time:
            return None
        try:
            parsed = dt.datetime.strptime(
                f"{raw_date} {raw_time}", "%Y%m%d %H:%M:%S",
            )
        except ValueError:
            return None
        return parsed.replace(tzinfo=now_tw().tzinfo)
