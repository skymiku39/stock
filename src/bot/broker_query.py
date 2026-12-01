"""在獨立行程裡唯讀查詢券商庫存，結果以 JSON 檔交回呼叫端。

為什麼：2026-11-25 起盯盤行程的狀態檔出現截斷的鍵、通知寫到錯誤路徑、結束時 0xC0000005，
都發生在券商登入失敗的那幾天；推測是券商套件在登入失敗後弄壞同一個行程的記憶體（未證實）。
把登入與查詢放到用完即結束的子行程，長時間執行的盯盤行程就不再載入券商連線；
子行程就算在結束時當掉，只要結果檔已經寫完，查到的庫存仍然可用。

只做登入與列出庫存、逐筆明細、已實現損益，不建立任何委託。
金鑰由子行程自己從 `.env` 讀取，不經命令列或結果檔傳遞。
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional

from bot.portfolio import BrokerPosition, BrokerPositionsSnapshot, _now_iso

DEFAULT_TIMEOUT_SECONDS = 120.0
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def snapshot_to_dict(snapshot: BrokerPositionsSnapshot) -> dict:
    return dataclasses.asdict(snapshot)


def snapshot_from_dict(data: dict) -> BrokerPositionsSnapshot:
    from bot.lot_view import Lot, Sale

    def positions(rows) -> list:
        return [BrokerPosition(**row) for row in rows or []]

    history: Dict[str, Dict[str, list]] = {}
    for symbol, part in (data.get("lot_history") or {}).items():
        history[symbol] = {
            "remaining": [Lot(**lot) for lot in part.get("remaining") or []],
            "sales": [Sale(sale["date"], sale["qty"], sale["proceeds"],
                           tuple(Lot(**lot) for lot in sale.get("matched") or []),
                           sale.get("ref", ""))
                      for sale in part.get("sales") or []],
        }
    return BrokerPositionsSnapshot(
        broker=str(data.get("broker", "shioaji")), account=str(data.get("account", "")),
        asof=str(data.get("asof", "")), simulation=bool(data.get("simulation", False)),
        positions=positions(data.get("positions")), error=str(data.get("error", "")),
        share_positions=positions(data.get("share_positions")), lot_history=history,
        lot_history_error=str(data.get("lot_history_error", "")))


def _failed(simulation: bool, message: str) -> BrokerPositionsSnapshot:
    return BrokerPositionsSnapshot(broker="shioaji", account="", asof=_now_iso(),
                                   simulation=simulation, error=message)


def fetch_positions_isolated(settings: Any, *, lots_since: Optional[Dict[str, str]] = None,
                             timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
                             logger=None) -> BrokerPositionsSnapshot:
    """和 `portfolio.fetch_shioaji_positions` 回傳相同的快照，但查詢在子行程裡做。

    只取 settings.simulation 決定查模擬或實際帳戶；其餘設定由子行程自己從 `.env` 讀。
    子行程逾時、沒留下結果或結果讀不懂時，回傳帶 error 的快照（和查詢失敗同樣處理）。
    """
    simulation = bool(getattr(settings, "simulation", True))
    with tempfile.TemporaryDirectory(prefix="broker-query-") as folder:
        out = Path(folder) / "snapshot.json"
        command = [sys.executable, "-m", "bot.broker_query", "--out", str(out)]
        if not simulation:
            command.append("--real")
        if lots_since:
            command += ["--lots-since", json.dumps(lots_since, ensure_ascii=True)]
        try:
            done = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, timeout=timeout_seconds,
                                  creationflags=_NO_WINDOW)
        except subprocess.TimeoutExpired:
            return _failed(simulation, f"券商查詢子行程超過 {timeout_seconds:g} 秒沒有結束，已強制結束")
        except OSError as exc:
            return _failed(simulation, f"券商查詢子行程無法啟動：{exc}")
        code = done.returncode
        try:
            snapshot = snapshot_from_dict(json.loads(out.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return _failed(simulation, f"券商查詢子行程沒有留下結果（結束碼 {_code(code)}）")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return _failed(simulation, f"券商查詢子行程的結果讀不懂（結束碼 {_code(code)}）："
                                       f"{type(exc).__name__}")
    if code != 0 and logger is not None:
        # 結果檔是整份寫完才換名的，所以仍然可用；記下來是為了之後判斷套件是否還在結束時當掉。
        logger.warning("券商查詢子行程結束碼 %s，但結果已完整寫出，照常使用", _code(code))
    return snapshot


def _code(code: int) -> str:
    return f"0x{code & 0xFFFFFFFF:08X}" if code < 0 or code > 255 else str(code)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="唯讀查詢券商庫存並寫成 JSON（給其他行程呼叫）")
    parser.add_argument("--out", required=True, help="結果檔路徑")
    parser.add_argument("--real", action="store_true", help="查實際帳戶（只登入與列出庫存）")
    parser.add_argument("--lots-since", default="", help="JSON：{代號: 日期}，另查逐筆庫存與已實現損益")
    parser.add_argument("--timeout-ms", type=int, default=8000, help="每個券商查詢的逾時")
    args = parser.parse_args(argv)

    from bot.config import Settings
    from bot.portfolio import fetch_shioaji_positions
    from bot.runtime_state import atomic_json

    lots_since = json.loads(args.lots_since) if args.lots_since else None
    settings = Settings().model_copy(update={"simulation": not args.real})
    snapshot = fetch_shioaji_positions(settings, timeout=args.timeout_ms, lots_since=lots_since)
    atomic_json(args.out, snapshot_to_dict(snapshot))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
