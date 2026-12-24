"""讀 #103 的 tick 存檔（``data/ticks/<日期>/<代號>.jsonl`` 或 ``.jsonl.gz``），轉成引擎吃的成交事件。

重播：整天讀進來、依交易所時間排序。即時：追著當天的檔案尾端讀（串流行程是唯一登入券商的行程，
模擬盤不另外登入、不訂閱，只讀它寫的檔）。只讀，不寫 tick 資料夾。
"""
from __future__ import annotations

import datetime as dt
import gzip
import json
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, NamedTuple, Optional, Sequence

TICKS_REL = "data/ticks"
_TICK_MARK = '"kind": "tick"'


class Tick(NamedTuple):
    at: dt.datetime
    symbol: str
    order: int                 # 同一檔案內的順序（同一時間戳的先後）
    price: float
    volume: float
    reference: Optional[float]


def parse_line(line: str, order: int = 0) -> Optional[Tick]:
    """存檔的一行 → 盤中整股成交。五檔、試撮、盤中零股、壞掉的行回 None。"""
    if _TICK_MARK not in line:
        return None
    try:
        row = json.loads(line)
        payload = row["payload"]
        if row.get("kind") != "tick" or payload.get("simtrade") or payload.get("intraday_odd"):
            return None
        price = float(payload["close"])
        at = dt.datetime.fromisoformat(str(payload["datetime"]).replace(" ", "T")).replace(tzinfo=None)
        symbol = str(payload["code"])
    except (ValueError, KeyError, TypeError):
        return None
    if not symbol or not price > 0:
        return None
    reference = None
    try:
        reference = round(price - float(payload["price_chg"]), 4)
    except (ValueError, KeyError, TypeError):
        pass
    try:
        volume = float(payload.get("volume") or 0)
    except (ValueError, TypeError):
        volume = 0.0
    return Tick(at, symbol, order, price, volume, reference if reference and reference > 0 else None)


def day_symbols(root: Path, day: str) -> List[str]:
    folder = Path(root) / TICKS_REL / day
    if not folder.is_dir():
        return []
    return sorted({p.name.split(".")[0] for p in folder.glob("*.jsonl*") if not p.name.startswith("_")})


def read_lines(root: Path, day: str, symbol: str) -> Iterator[str]:
    """某一檔某一天存檔的原始行；沒有檔案就是空的。"""
    folder = Path(root) / TICKS_REL / day
    plain, packed = folder / f"{symbol}.jsonl", folder / f"{symbol}.jsonl.gz"
    if plain.exists():
        handle = plain.open("r", encoding="utf-8", errors="replace")
    elif packed.exists():
        handle = gzip.open(packed, "rt", encoding="utf-8", errors="replace")
    else:
        return
    with handle:
        yield from handle


def read_symbol(root: Path, day: str, symbol: str) -> Iterator[Tick]:
    for order, line in enumerate(read_lines(root, day, symbol)):
        tick = parse_line(line, order)
        if tick is not None:
            yield tick


def read_day(root: Path, day: str, symbols: Optional[Sequence[str]] = None) -> List[Tick]:
    """某一天全部（或指定代號）的成交，依（時間、代號、檔內順序）排序。"""
    ticks: List[Tick] = []
    for symbol in symbols if symbols is not None else day_symbols(root, day):
        ticks.extend(read_symbol(root, day, symbol))
    ticks.sort()
    return ticks


class Tailer:
    """追著當天的 ``.jsonl`` 讀新增的行。每次 ``poll`` 回傳這次新讀到的成交（各檔內順序不變）。"""

    def __init__(self, root: Path, day: str):
        self.folder = Path(root) / TICKS_REL / day
        self._offsets: Dict[str, int] = {}
        self._orders: Dict[str, int] = {}
        self._tails: Dict[str, bytes] = {}
        self.read_errors = 0

    def poll(self) -> List[Tick]:
        out: List[Tick] = []
        if not self.folder.is_dir():
            return out
        for path in sorted(self.folder.glob("*.jsonl")):
            name = path.name
            if name.startswith("_"):
                continue
            offset = self._offsets.get(name, 0)
            try:
                if path.stat().st_size <= offset:
                    continue
                with path.open("rb") as handle:
                    handle.seek(offset)
                    chunk = handle.read()
            except OSError:
                self.read_errors += 1
                continue
            self._offsets[name] = offset + len(chunk)
            data = self._tails.pop(name, b"") + chunk
            lines = data.split(b"\n")
            if lines and lines[-1]:
                self._tails[name] = lines[-1]            # 還沒寫完的最後一行，下次接著讀
            order = self._orders.get(name, 0)
            for raw in lines[:-1]:
                tick = parse_line(raw.decode("utf-8", errors="replace"), order)
                order += 1
                if tick is not None:
                    out.append(tick)
            self._orders[name] = order
        return out


def merge(ticks: Iterable[Tick]) -> List[Tick]:
    return sorted(ticks)
