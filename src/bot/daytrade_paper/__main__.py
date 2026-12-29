"""當沖模擬盤的命令列入口（純內部記帳，不送委託）。

    python -m bot.daytrade_paper live   [--root .] [--until 13:40]
    python -m bot.daytrade_paper replay --date 2026-12-24 [--root .] [--out <資料夾>] [--ledger]
    python -m bot.daytrade_paper status [--root .]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path
from typing import Optional, Sequence

from bot.daytrade_paper import runner
from bot.daytrade_paper.store import BASE_REL, REPLAY_REL
from bot.runtime_state import read_json
from bot.utils import configure_utf8_stdio, get_logger, now_tw


def main(argv: Optional[Sequence[str]] = None) -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(prog="python -m bot.daytrade_paper",
                                     description="當沖模擬盤（#105）：照凍結的規則做內部記帳，不送任何委託")
    sub = parser.add_subparsers(dest="command", required=True)
    live = sub.add_parser("live", help="即時：追著今天的 tick 存檔，收盤後結算與對帳")
    live.add_argument("--root", type=Path, default=Path.cwd())
    live.add_argument("--until", default="", help="今天跑到幾點（台灣時間），預設讀設定檔（13:40）")
    live.add_argument("--seconds", type=int, default=0, help="只跑這麼多秒就結算（測試用）")
    replay = sub.add_parser("replay", help="重播：讀某一天已存的 tick 檔")
    replay.add_argument("--root", type=Path, default=Path.cwd(), help="資料所在的專案根目錄（讀 data/ticks 等）")
    replay.add_argument("--date", required=True, nargs="+", help="YYYY-MM-DD，可以多個（依序重播，留倉會接續）")
    replay.add_argument("--out", type=Path, default=None, help=f"輸出資料夾（預設 <root>/{REPLAY_REL}）")
    replay.add_argument("--ledger", action="store_true",
                        help=f"寫進正式的前瞻紀錄（<root>/{BASE_REL}）；只用來補即時模式漏跑的那一天")
    replay.add_argument("--symbols", nargs="*", default=None, help="只重播這些代號")
    replay.add_argument("--model-summary", action="store_true", help="照設定呼叫模型摘要（會計費）；預設不呼叫")
    status = sub.add_parser("status", help="顯示即時模式的狀態檔與最後結算日")
    status.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    root = args.root.resolve()
    config = runner.load_config(root)

    if args.command == "status":
        out = {"status": read_json(root / runner.STATUS_REL, {}),
               "state": {k: v for k, v in read_json(root / BASE_REL / "state.json", {}).items() if k != "carries"}}
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0

    if args.command == "replay":
        base = (root / BASE_REL) if args.ledger else (args.out or root / REPLAY_REL)
        use_model = bool(args.model_summary and config.get("model_summary"))
        client = runner.model_client(root) if use_model else None
        results = []
        for date in sorted(args.date):
            results.append(runner.run_replay(root, date, base, symbols=args.symbols, client=client,
                                             model_summary=use_model))
        print(json.dumps(results, ensure_ascii=False, indent=1))
        return 0

    started = now_tw()
    if started.weekday() >= 5:
        print(json.dumps({"skipped": "週末不開盤"}, ensure_ascii=False))
        return 0
    if args.seconds > 0:
        until = started + dt.timedelta(seconds=args.seconds)
    else:
        hour, minute = (int(part) for part in str(args.until or config["until"]).split(":", 1))
        until = dt.datetime.combine(started.date(), dt.time(hour, minute), tzinfo=started.tzinfo)
    use_model = bool(config.get("model_summary"))
    result = runner.run_live(
        root, until=until, now=now_tw, poll_seconds=float(config["poll_seconds"]),
        lag_seconds=float(config["lag_seconds"]), client=runner.model_client(root) if use_model else None,
        model_summary=use_model, logger=get_logger("daytrade_paper", log_dir=root / "log"))
    if not result.get("interrupted") and result.get("date"):
        # 結算完送每日結果到 Discord；今天已經送過或還沒結算時不會送。沒送出的話，排程器在時段內重派時再試
        from bot.config import Settings
        from bot.daytrade_paper import notify
        result["notified"] = notify.notify_result(
            root, result["date"], Settings(_env_file=str(root / ".env"), simulation=True, run_mode="watch"))
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
