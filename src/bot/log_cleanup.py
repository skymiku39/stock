"""舊日誌清理：刪除 log/ 底下修改時間超過保留天數的檔案。

只刪一般檔案，不刪目錄；不跟隨符號連結與 junction。log/llm_calls/ 是模型呼叫的完整紀錄，不清理。
結束碼：--root 不是本專案的根目錄（沒有 src/bot）時回 2，其餘一律 0。
用法：python -m bot.log_cleanup --root <專案根目錄> [--days N] [--dry-run]
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import stat
import sys
from pathlib import Path
from typing import List, Optional

from bot.utils import now_tw


# log/ 底下不清理的子目錄：llm_calls 是完整 prompt 與回應，保留供重播（資料庫只有摘要）。
KEEP_DIRS = {"llm_calls"}


def _is_link(info: os.stat_result) -> bool:
    """符號連結或 Windows reparse point（含 junction；Python 3.11 沒有 os.path.isjunction）。"""
    attributes = getattr(info, "st_file_attributes", 0)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def cleanup(log_dir: Path, days: int, *, now: Optional[dt.datetime] = None,
            dry_run: bool = False) -> dict:
    """刪除超過 days 天沒修改的日誌檔；days <= 0 代表停用。

    回傳 deleted（dry_run 時為會刪除的數量）、bytes、skipped（刪不掉或讀不到）、kept。
    KEEP_DIRS 整個不進去看，不列入任何數量。
    目錄名稱不是 log（或本身是連結）時丟 ValueError，避免設定錯誤刪到別處。
    """
    result = {"deleted": 0, "bytes": 0, "skipped": 0, "kept": 0}
    if days <= 0:
        return {**result, "disabled": True}
    log_dir = Path(log_dir)
    if log_dir.name != "log":
        raise ValueError(f"只清理名稱為 log 的目錄，拒絕處理：{log_dir}")
    try:
        root_info = os.lstat(log_dir)
    except FileNotFoundError:
        return result
    if _is_link(root_info):
        raise ValueError(f"log 目錄是符號連結或 junction，拒絕處理：{log_dir}")
    base = log_dir.resolve()
    cutoff = (now or now_tw()).timestamp() - days * 86400

    pending = [log_dir]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                children = [Path(entry.path) for entry in entries]
        except OSError:
            result["skipped"] += 1
            continue
        for path in children:
            try:
                info = os.lstat(path)
                if _is_link(info):
                    result["kept"] += 1
                    continue
                if stat.S_ISDIR(info.st_mode):
                    if directory != log_dir or path.name.lower() not in KEEP_DIRS:
                        pending.append(path)
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_mtime >= cutoff:
                    result["kept"] += 1
                    continue
                if not path.resolve().is_relative_to(base):
                    result["kept"] += 1
                    continue
                if not dry_run:
                    path.unlink()
            except OSError:  # 使用中、權限不足或剛好被移走
                result["skipped"] += 1
                continue
            result["deleted"] += 1
            result["bytes"] += info.st_size
    return result


def main(argv: Optional[List[str]] = None) -> int:
    try:
        from bot.cli_encoding import configure_console
        configure_console()
        parser = argparse.ArgumentParser(description="清理舊日誌")
        parser.add_argument("--root", type=Path, default=Path.cwd())
        parser.add_argument("--days", type=int, help="保留天數；省略時用設定 LOG_RETENTION_DAYS")
        parser.add_argument("--dry-run", action="store_true", help="只統計會刪除的檔案，不刪")
        args = parser.parse_args(argv)
        root = args.root.resolve()
        if not (root / "src" / "bot").is_dir():
            print(f"找不到 {root / 'src' / 'bot'}，不是本專案的根目錄，拒絕清理", file=sys.stderr)
            return 2
        days = args.days
        if days is None:
            from bot.config import Settings
            days = Settings(_env_file=str(root / ".env")).log_retention_days  # type: ignore[call-arg]
        result = cleanup(root / "log", days, dry_run=args.dry_run)
        if result.get("disabled"):
            print("舊日誌清理未啟用（保留天數 <= 0），沒有刪除任何檔案")
        else:
            verb = "會刪除" if args.dry_run else "已刪除"
            print(f"{verb} {result['deleted']} 個超過 {days} 天的日誌檔"
                  f"（{result['bytes'] / 1024 / 1024:.1f} MB），略過 {result['skipped']} 個")
    except Exception as exc:  # noqa: BLE001 - 清理失敗不讓排程器重試
        print(f"舊日誌清理失敗：{type(exc).__name__}: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
