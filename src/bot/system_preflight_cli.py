"""``stock-system-preflight`` -- 本地研究／證據／記憶整合唯讀檢查。"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
from pathlib import Path
from typing import List, Optional

from bot.cli_encoding import configure_console
from bot.config import Settings
from bot.system_preflight import report_to_dict, run_system_preflight


def main(argv: Optional[List[str]] = None) -> int:
    configure_console()
    parser = argparse.ArgumentParser(
        prog="stock-system-preflight",
        description="唯讀檢查 SQLite、raw、research、evidence、LLM 與可選雲端設定",
    )
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--imports", action="store_true", help="逐一 import 所有 bot 模組")
    parser.add_argument("--json", action="store_true", help="輸出 JSON")
    parser.add_argument("--skip-audit", action="store_true",
                        help="略過完整資料稽核（正式資料空閒時數分鐘，有其他行程寫入資料庫時可能到 40 分鐘）；"
                             "完整稽核請另跑 stock-data-audit")
    parser.add_argument("--full-integrity", action="store_true",
                        help="資料稽核改跑完整 PRAGMA integrity_check（預設只跑 quick_check；"
                             "建議每週離峰跑一次）")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    audit_progress = None
    if not args.skip_audit:
        # 先說一聲，之後每個稽核階段開始與結束各印一行，才不會被當成卡住。
        # 寫到這裡取得的 stderr：--json 的輸出不受影響，下面 --json --imports 的重導也不會吃掉進度。
        stream = sys.stderr
        print("完整資料稽核進行中：要逐檔核對 raw hash，空閒時數分鐘，有其他行程寫入資料庫時可能到 40 分鐘；"
              "每個階段開始與結束會印一行。只想快速檢查請加 --skip-audit。", file=stream, flush=True)

        def audit_progress(line: str) -> None:
            print(line, file=stream, flush=True)
    # Optional dashboard/market packages can log deprecation notices while
    # being imported.  Keep --json a strict JSON stream for CI and schedulers.
    with contextlib.ExitStack() as stack:
        if args.json and args.imports:
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        settings = Settings(_env_file=str(root / ".env"))  # type: ignore[call-arg]
        report = run_system_preflight(
            root,
            settings=settings,
            check_imports=args.imports,
            check_audit=not args.skip_audit,
            audit_progress=audit_progress,
            full_integrity=args.full_integrity,
        )
    if args.json:
        print(json.dumps(report_to_dict(report), ensure_ascii=False, indent=2, default=str))
    else:
        print(f"=== System preflight ({report.fetched_at}) ===")
        print(report.summary)
        for item in report.checks:
            print(f"[{item.status.upper()}] {item.name}: {item.detail}")
            if item.suggestion:
                print(f"  -> {item.suggestion}")
    return 2 if report.status == "blocked" else 0


if __name__ == "__main__":
    sys.exit(main())
