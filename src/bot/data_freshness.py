"""資料新鮮度檢查：每一類資料最新到哪一天、是否落後。唯讀、不連網、不呼叫模型。

為什麼需要：排程器活著、工作回報成功，不代表資料有更新（2026-11 曾發生日 K 只更新兩檔、
ETF 持股與籌碼停更數日而沒有任何警示）。這裡直接看資料本身的日期。

用法::

    python -m bot.data_freshness --root C:\\skymiku\\stock [--json]

結束碼：0 全部正常、1 有警告、2 有落後。假日無法從資料判斷，所以落後一個工作日只算警告。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import shutil
import sqlite3
from pathlib import Path
from typing import AbstractSet, Any, Callable, Dict, List, Optional

from bot.runtime_state import read_json
from bot.trading_calendar import closed_dates
from bot.utils import now_tw

OK, WARN, FAIL, INFO = "ok", "warn", "fail", "info"
RETIRED_JOB_DAYS = 14
_DATE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def expected_market_date(now: dt.datetime, ready_hour: int = 16, closed: AbstractSet[dt.date] = frozenset()) -> dt.date:
    """最近一個「收盤資料應該已經公布」的交易日；``closed`` 是休市日（``closed_dates(root)``），不給就只排除週末。

    2026-12-28 15:32：前一個平日 12-25 休市，期限前的標準被算成 12-25，分批更新到一半的日 K 被當成落後。
    """
    day = now.date()
    if day.weekday() >= 5 or day in closed or now.hour < ready_hour:
        day -= dt.timedelta(days=1)
    while day.weekday() >= 5 or day in closed:
        day -= dt.timedelta(days=1)
    return day


def weekday_lag(latest: str, expected: dt.date, closed: AbstractSet[dt.date] = frozenset()) -> Optional[int]:
    """latest 之後到 expected（含）之間有幾個交易日（``closed`` 的休市日不算）；latest 無法解析回 None。"""
    try:
        day = dt.date.fromisoformat(str(latest)[:10])
    except ValueError:
        return None
    lag = 0
    while day < expected:
        day += dt.timedelta(days=1)
        if day.weekday() < 5 and day not in closed:
            lag += 1
    return lag


def _grade(lag: Optional[int], warn_at: int, fail_at: int) -> str:
    if lag is None:
        return FAIL
    return FAIL if lag >= fail_at else WARN if lag >= warn_at else OK


def _check(name: str, status: str, detail: str, **extra: Any) -> Dict[str, Any]:
    return {"name": name, "status": status, "detail": detail, **({"extra": extra} if extra else {})}


def _dated(root: Path, latest: str, expected: dt.date, name: str, warn_at: int, fail_at: int, what: str = "") -> Dict[str, Any]:
    if not latest:
        return _check(name, FAIL, "沒有任何資料")
    lag = weekday_lag(latest, expected, closed_dates(root))
    tail = "" if not lag else f"，落後 {lag} 個工作日（預期 {expected.isoformat()}；遇假日屬正常）"
    return _check(name, _grade(lag, warn_at, fail_at), f"最新 {latest}{what}{tail}", latest=latest, lag=lag)


def _newest_date_in_names(directory: Path) -> str:
    try:
        names = [m.group(1) for p in directory.iterdir() if (m := _DATE.search(p.name))]
    except OSError:
        return ""
    return max(names, default="")


def _hours_since(value: str, now: dt.datetime) -> Optional[float]:
    try:
        then = dt.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=now.tzinfo)
    return (now - then).total_seconds() / 3600


# 排程工作多久沒有成功要警告：max(最少天數, 排程間隔的倍數)。
# 只在平日跑的工作（每日一次的時段工作、有時間窗或只在盤中跑的）另用較寬的天數：
# 排程器不判斷休市日，但長假時電腦常整段關機，最長連假約 9 天，不能一開機就誤報。
STALE_SUCCESS_MIN_DAYS = 3
STALE_SUCCESS_INTERVAL_MULTIPLE = 3
STALE_SUCCESS_WEEKDAY_JOB_DAYS = 10


def _job_definitions(root: Path, settings: Any) -> Optional[Dict[str, tuple]]:
    """排程器照目前設定會建立的工作：{名稱: (間隔分鐘, 是否只在平日跑)}。設定不完整時回 None。

    狀態檔沒有記錄間隔與是否啟用，所以直接用排程器的工作定義（只組清單，不啟動任何東西）。
    """
    if settings is None:
        return None
    try:
        from types import SimpleNamespace

        from bot.scheduler import Scheduler
        jobs = Scheduler._build_jobs(SimpleNamespace(settings=settings, project_root=Path(root)))
    except Exception:  # 測試用的精簡設定、或設定缺欄位：改用保守的固定門檻
        return None
    return {j.name: (int(j.interval_min),
                     bool(j.run_once_per_day or j.window_start is not None or j.market_hours_only))
            for j in jobs}


def stale_success_hours(interval_min: int, weekday_only: bool) -> float:
    """這個工作超過幾小時沒有成功就算太久。"""
    floor_days = STALE_SUCCESS_WEEKDAY_JOB_DAYS if weekday_only else STALE_SUCCESS_MIN_DAYS
    return max(floor_days * 24.0, interval_min / 60.0 * STALE_SUCCESS_INTERVAL_MULTIPLE)


def _stale_jobs(status: Dict[str, Any], definitions: Optional[Dict[str, tuple]], now: dt.datetime,
                skip: set) -> List[str]:
    """啟用中的工作裡，太久沒有成功（或啟用後從未成功）的；skip 是已經列為問題或視為停用的。"""
    jobs = status.get("jobs") or {}
    config = status.get("config") if isinstance(status.get("config"), dict) else {}
    running_for = _hours_since(config.get("started_at") or "", now)  # 舊版排程器沒有這一欄
    if definitions is None:  # 不知道哪些啟用、間隔多少：只看狀態檔裡最近還有動靜的，門檻用最寬的
        definitions = {}
        for name, job in jobs.items():
            idle = _hours_since(job.get("finished_at") or job.get("started_at") or "", now)
            if idle is not None and idle <= RETIRED_JOB_DAYS * 24:
                definitions[name] = (0, True)
        running_for = None
    out = []
    for name, (interval_min, weekday_only) in sorted(definitions.items()):
        if name in skip:
            continue
        job = jobs.get(name) if isinstance(jobs.get(name), dict) else {}
        limit = stale_success_hours(interval_min, weekday_only)
        last = str(job.get("last_success_at") or "")
        if not last and job.get("state") == "succeeded":  # 舊紀錄沒有 last_success_at
            last = str(job.get("finished_at") or "")
            if not last:
                continue
        if last:
            age = _hours_since(last, now)
            if age is not None and age > limit:
                out.append(f"{name}：已 {age / 24:.0f} 天沒有成功（最後成功 {last}；"
                           f"超過 {limit / 24:.0f} 天就提醒）")
        elif running_for is not None and running_for > limit:
            out.append(f"{name}：啟用後沒有成功過（排程器自 {config.get('started_at')} 起執行；"
                       f"超過 {limit / 24:.0f} 天就提醒）")
    return out


def _scheduler(root: Path, now: dt.datetime, settings: Any = None) -> List[Dict[str, Any]]:
    status = read_json(root / "data/scheduler_status.json")
    if not status:
        return [_check("排程器", FAIL, "找不到 data/scheduler_status.json")]
    age = _hours_since(status.get("heartbeat_at", ""), now)
    out = [_check("排程器心跳", OK if age is not None and age * 60 <= 10 else FAIL,
                  f"最後心跳 {status.get('heartbeat_at', '未知')}")]
    problems, retired = [], []
    reported = set()
    for name, job in sorted((status.get("jobs") or {}).items()):
        state = job.get("state", "")
        # waiting：每日研究在等 Message Batch 的結果（CLAUDE_API_BATCH），是正常流程
        if state in {"succeeded", "running", "busy", "dry_run", "waiting"}:
            continue
        reported.add(name)
        # 狀態檔會留著已從設定停用的工作；兩週沒有任何動靜的視為已停用，不當成問題。
        idle = _hours_since(job.get("finished_at") or job.get("started_at") or "", now)
        if idle is not None and idle > RETIRED_JOB_DAYS * 24:
            retired.append(name)
            continue
        reason = str(job.get("error") or "").strip()
        problems.append(f"{name}：{state}（最後成功 {job.get('last_success_at') or '無紀錄'}；"
                        f"下次重試 {job.get('next_retry_at') or '未排定'}"
                        + (f"；原因 {reason[:160]}" if reason else "") + "）")
    # 狀態是 running／busy／succeeded 的工作也要看最後成功時間：研究曾經兩個月沒有成功，
    # 但每次檢查時剛好在執行中，所以一直顯示正常。上面已經列出的（訊息裡有最後成功時間）不重複。
    problems += _stale_jobs(status, _job_definitions(root, settings), now, reported)
    out.append(_check("排程工作", WARN if problems else OK,
                      ("；".join(problems) if problems else "執行中的工作上次都成功")
                      + (f"（{RETIRED_JOB_DAYS} 天以上沒有執行、視為已停用：{'、'.join(retired)}）" if retired else "")))
    # 排程器的設定與工作清單只在啟動時讀一次；之後改了 .env 或排程器程式，要重啟才生效。
    # 只有 .env 與排程器程序自己載入的模組有變才警告；其他程式（文件、測試不算在內）由各工作
    # 另開的程序載入，下一輪就是新的，只列為資訊。
    from bot.runtime_state import scheduler_code_changes, scheduler_restart_reasons
    reasons = scheduler_restart_reasons(root, status)
    if reasons:
        out.append(_check("排程器需要重啟", WARN, "；".join(reasons) + "。重啟排程器後才會生效"))
    other = scheduler_code_changes(root, status)["other"]
    if other:
        names = [n[len("src/bot/"):] if n.startswith("src/bot/") else n for n in other]
        out.append(_check("排程器啟動後的程式變更", INFO,
                          f"{len(names)} 個排程器沒有載入的檔案有變更（{'、'.join(names[:5])}"
                          f"{' 等' if len(names) > 5 else ''}）；各工作另開程序執行，下一輪就會用到，不需要重啟排程器",
                          changed=names))
    return out


def _news(root: Path, now: dt.datetime) -> List[Dict[str, Any]]:
    out = []
    latest, count = "", 0
    for offset in (0, 1):
        day = (now.date() - dt.timedelta(days=offset)).isoformat()
        payload = read_json(root / "data/news" / f"news_{day}.json")
        items = payload.get("items") or []
        if items:
            latest = max((str(i.get("published_at") or "") for i in items), default="")
            count = len(items)
            break
    age = _hours_since(latest, now)
    if age is None:
        out.append(_check("新聞（鉅亨）", FAIL, "今天與昨天都沒有新聞日快取"))
    else:
        out.append(_check("新聞（鉅亨）", FAIL if age > 72 else WARN if age > 30 else OK,
                          f"最新一則發布於 {latest}（{age:.0f} 小時前），日快取 {count} 則"))
    rss = read_json(root / "data/news" / f"rss_{now.date().isoformat()}.json")
    if not rss:
        out.append(_check("RSS 存檔", WARN if now.hour < 1 else FAIL, "今天還沒有 RSS 存檔"))
    else:
        total, good = int(rss.get("feeds_total") or 0), int(rss.get("feeds_ok") or 0)
        seen = int(rss.get("feeds_seen") or 0)
        age = _hours_since(rss.get("collected_at", ""), now)
        # 來源分好幾輪才抓完一遍；正常率只看已經輪到的來源。
        bad = age is None or age > 3 or (seen and good / seen < 0.7)
        # 不正常的來源列出名稱、原因與從哪天開始；少數來源長期被拒（403、406）不算警告，但要看得到。
        states = rss.get("feeds") if isinstance(rss.get("feeds"), dict) else {}
        since = rss.get("failing_since") if isinstance(rss.get("failing_since"), dict) else {}
        failed = [str(n) for n in rss.get("feeds_failed") or []]
        notes = []
        for feed in failed[:8]:
            reason = str(states.get(feed) or "")[:40]
            start = str(since.get(feed) or "")
            tail = "，".join(x for x in (reason, f"自 {start} 起" if start else "") if x)
            notes.append(f"{feed}（{tail}）" if tail else feed)
        out.append(_check("RSS 存檔", WARN if bad else OK,
                          f"已輪到的 {seen} 個來源中 {good} 個正常（共 {total} 個），累積 {rss.get('total_items', 0)} 則，"
                          f"上次收集 {rss.get('collected_at', '未知')}"
                          + (f"；不正常：{'、'.join(notes)}{' 等' if len(failed) > 8 else ''}" if notes else ""),
                          failed=failed))
    return out


REVENUE_DUE_DAY = 12     # 月營收的申報期限是次月 10 日；多留兩天緩衝，次月 12 日起才算「應該已經有」


def latest_due_revenue_month(today: dt.date) -> str:
    """今天為止申報期限（含緩衝）已過的最新月營收月份（YYYY-MM）。

    12 月 12 日起是 11 月，12 月 11 日以前是 10 月。新鮮度檢查、FinMind 交叉核對的「尚未到期」
    與每日收集的「月營收更正重抓」共用這一條規則。
    """
    month = today.replace(day=1)
    for _ in range(1 if today.day >= REVENUE_DUE_DAY else 2):
        month = (month - dt.timedelta(days=1)).replace(day=1)
    return month.strftime("%Y-%m")


COLLECTING_MAX_AGE_MIN = 30   # 收集每 5 分鐘一輪、每輪最多約 4 分鐘；超過這麼久沒有新進度就不算還在收集


def _still_collecting(root: Path, now: dt.datetime, reference: str) -> set:
    """收集端還排著、而且最近一輪確實有抓到資料的擴充名單代號；收集停住或全數失敗時回空集合。"""
    state = read_json(root / "data/daily_research" / now.date().isoformat() / "daily-inputs.json")
    extended = state.get("extended") if isinstance(state, dict) else None
    if not isinstance(extended, dict) or not extended.get("fetched") or extended.get("target_date") != reference:
        return set()
    try:
        age = (now - dt.datetime.fromisoformat(state["finished_at"])).total_seconds() / 60
    except (KeyError, TypeError, ValueError):
        return set()
    return set(extended.get("pending") or []) if 0 <= age <= COLLECTING_MAX_AGE_MIN else set()


def _prices(root: Path, now: dt.datetime, core: List[str], extended: List[str]) -> List[Dict[str, Any]]:
    db_path = root / "data/stock.db"
    if not db_path.exists():
        return [_check("日 K", FAIL, "找不到 data/stock.db")]
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        latest = dict(con.execute("SELECT symbol, MAX(date) FROM price_history GROUP BY symbol"))
        valuation = con.execute("SELECT MAX(as_of) FROM valuation_daily").fetchone()[0] or ""
        revenue = con.execute("SELECT MAX(year_month) FROM monthly_revenue").fetchone()[0] or ""
    finally:
        con.close()
    expected = expected_market_date(now, closed=closed_dates(root))
    out = []
    core_latest = min((latest.get(s, "") for s in core), default="")
    out.append(_dated(root, core_latest, expected, "日 K（主要追蹤）", 1, 3, f"（{'、'.join(core) or '未設定'}）"))
    reference = max((latest.get(s, "") for s in core), default="") or max(latest.values(), default="")
    # 主要追蹤的標的先更新，擴充名單三百多檔要分好幾輪才抓完；收盤資料的期限前只要求到前一個交易日，
    # 否則每天下午更新到一半都會被當成異常（2026-12-24 15:23 發生過）。
    reference = min(reference, expected.isoformat())
    from bot.daily_collection import EXTENDED_RETIRED_DAYS
    # 收集端已停止更新的標的（下市、長期停牌）不算落後，只在明細列出；完全沒有日 K 的仍算落後。
    retired = sorted(s for s in extended if latest.get(s) and reference
                     and (dt.date.fromisoformat(reference[:10]) - dt.date.fromisoformat(latest[s][:10])).days
                     > EXTENDED_RETIRED_DAYS)
    extended = [s for s in extended if s not in retired]
    if extended:
        behind = sorted(s for s in extended if latest.get(s, "") < reference)
        collecting = _still_collecting(root, now, reference) & set(behind)
        share = 1 - (len(behind) - len(collecting)) / len(extended)
        sample = "、".join(f"{s}（{latest.get(s) or '無'}）" for s in behind[:8])
        out.append(_check("日 K（ETF、ETF 持股、回測名單）",
                          FAIL if share < 0.8 else WARN if share < 0.95 else OK,
                          f"{len(extended) - len(behind)}/{len(extended)} 檔已到 {reference or '未知'}"
                          + (f"；落後：{sample}{' 等' if len(behind) > 8 else ''}" if behind else "")
                          + (f"；仍在分批收集，剩 {len(collecting)} 檔" if collecting else "")
                          + (f"；已下市或長期停牌，不計入：{'、'.join(retired[:8])}{' 等' if len(retired) > 8 else ''}"
                             if retired else ""),
                          behind=behind, retired=retired))
    out.append(_dated(root, str(valuation)[:10], expected, "本益比／殖利率", 3, 6))
    want = latest_due_revenue_month(now.date())
    got = str(revenue).replace("/", "-")[:7]
    out.append(_check("月營收", OK if got >= want else WARN if got else FAIL,
                      f"最新 {got or '無'}（預期至少 {want}）"))
    return out


def _etf_holdings(root: Path, now: dt.datetime) -> Dict[str, Any]:
    from bot.active_etf import list_holdings_dates, load_tracked_etfs
    expected = expected_market_date(now, ready_hour=20, closed=closed_dates(root) if root else frozenset())
    stale, missing, total = [], [], 0
    daily: List[tuple] = []
    for etf in load_tracked_etfs(root):
        total += 1
        dates = list_holdings_dates(etf.symbol, root)
        if not dates:
            missing.append(etf.symbol)
            continue
        # 有些基金每月才揭露一次；用它自己最近兩期的間隔判斷，不拿每日揭露的標準去量。
        if len(dates) >= 2 and (dates[0] - dates[1]).days >= 20:
            if (weekday_lag(dates[0].isoformat(), expected) or 0) >= 30:
                stale.append(f"{etf.symbol}（{dates[0].isoformat()}）")
        else:
            daily.append((etf.symbol, dates[0]))
    # 每日揭露的 ETF 和同期其他 ETF 比：有些投信（00986A、00997A、00402A）通常比同期晚兩個交易日揭露
    # （不固定：2026-11-28～12-01 來源頁四天沒更新，落後到 4 個工作日，那次的警告是對的），
    # 拿固定的預期日去量會天天誤報；落後同期最新 3 個工作日以上才算過期。
    # 參考日（大家最新的那天）本身也落後預期日太多時，代表可能全部停更，改回用預期日判斷。
    reference = max((d for _, d in daily), default=None)
    reference_note = ""
    if reference is not None:
        ref_lag = weekday_lag(reference.isoformat(), expected) or 0
        if ref_lag >= 3:
            point, limit = expected, 3
            reference_note = (f"；每日揭露的 ETF 最新也只到 {reference.isoformat()}，"
                              f"落後 {ref_lag} 個工作日（預期 {expected.isoformat()}），可能全部停更")
        else:
            point, limit = reference, 3
        stale.extend(f"{symbol}（{day.isoformat()}）" for symbol, day in daily
                     if (weekday_lag(day.isoformat(), point) or 0) >= limit)
    bad = len(stale) + len(missing)
    detail = f"{total - bad}/{total} 檔的持股資料在預期的揭露週期內"
    if reference is not None and not reference_note:
        detail += f"（每日揭露的以同期最新 {reference.isoformat()} 為準）"
    if stale:
        detail += "；過期：" + "、".join(stale[:10]) + (" 等" if len(stale) > 10 else "")
    if missing:
        detail += "；沒有資料：" + "、".join(missing[:10])
    detail += reference_note          # 參考日停更時，參考日那檔本身也落後 ≥3 天，必定列入過期
    return _check("ETF 持股", OK if not bad else FAIL if total and bad / total > 0.5 else WARN, detail)


def _crosscheck(root: Path) -> Dict[str, Any]:
    folder = root / "data/price_crosscheck"
    latest = _newest_date_in_names(folder)
    if not latest:
        return _check("日 K 交叉核對", INFO, "還沒有核對紀錄")
    result = read_json(folder / f"{latest}.json")
    from bot.price_crosscheck import describe
    status = {"ok": OK, "warn": WARN, "fail": FAIL}.get(result.get("status"), WARN)
    return _check("日 K 交叉核對", status, describe(result) if "matched" in result else f"{latest} 的紀錄無法讀取")


FINMIND_REPORT_STALE_DAYS = 3


def _finmind_crosscheck(root: Path, now: dt.datetime) -> Dict[str, Any]:
    """最新一份 FinMind 台股交叉核對報告（bot.free_sources.finmind_crosscheck）。"""
    name = "FinMind 交叉核對"
    folder = root / "data/reports"
    try:
        days = sorted(m.group(1) for p in folder.glob("finmind_crosscheck_*.json")
                      if (m := _DATE.search(p.name)))
    except OSError:
        days = []
    if not days:
        return _check(name, INFO, "還沒有核對報告")
    day = days[-1]
    report = read_json(folder / f"finmind_crosscheck_{day}.json")
    if not report:
        return _check(name, WARN, f"{day} 的報告無法讀取")
    try:
        age = (now.date() - dt.date.fromisoformat(day)).days
    except ValueError:
        age = None
    status = str(report.get("status") or "")
    summary = report.get("summary") or {}
    mismatch, missing = int(summary.get("mismatch") or 0), int(summary.get("db_missing") or 0)
    extra = {"report_date": day, "report_status": status, "mismatch": mismatch, "db_missing": missing}
    if status == "skipped":
        return _check(name, INFO, f"{day} 沒有 FINMIND_TOKEN，未核對", **extra)
    problems = []
    if status in {"quota_exceeded", "error", "partial"}:
        problems.append(f"報告狀態 {status}")
    if mismatch:
        bad = [f"{i.get('symbol')} {i.get('period')} {i.get('field')}"
               for i in report.get("items") or [] if i.get("status") == "mismatch"]
        problems.append(f"{mismatch} 項與資料庫不一致（{'、'.join(bad[:5])}{' 等' if len(bad) > 5 else ''}）")
    if missing:
        problems.append(f"{missing} 項資料庫缺資料")
    outstanding = [o for o in report.get("outstanding") or [] if isinstance(o, dict)]
    if outstanding:
        names = [str(o.get("symbol")) for o in outstanding]
        problems.append(f"另有 {len(names)} 檔先前核對仍有問題（{'、'.join(names[:5])}{' 等' if len(names) > 5 else ''}）")
        extra["outstanding"] = len(names)
    if age is None or age > FINMIND_REPORT_STALE_DAYS:
        problems.append(f"報告已 {age if age is not None else '?'} 天沒更新")
    # 只寫「核對 120 項，一致 82 項」會被讀成 38 項不一致；其實是金融業沒有營業利益率這類不適用的項目
    skipped = sum(int(summary.get(k) or 0) for k in ("not_applicable", "not_comparable", "source_missing", "not_yet_due"))
    head = (f"{day}（來源 FinMind）核對 {summary.get('total', 0)} 項，一致 {summary.get('match', 0)} 項"
            + (f"，不適用或無法比對 {skipped} 項（不是不一致）" if skipped else ""))
    if problems:
        return _check(name, WARN, head + "；" + "；".join(problems), **extra)
    return _check(name, OK, head, **extra)


def _collection(root: Path, now: dt.datetime) -> Dict[str, Any]:
    """今天的收集管線有沒有完成。

    為什麼需要：2026-11-01 起 collection_complete 每天都是 false（籌碼一直回報海外持股沒資料），
    管線每輪重跑約 20 分鐘，但其他檢查都看資料日期，所以沒有任何警示。
    """
    state = read_json(root / "data/daily_research" / now.date().isoformat() / "status.json")
    if not state:
        return _check("每日收集", INFO if now.hour < 6 else WARN, "今天還沒有收集紀錄")
    errors = list(state.get("collection_errors") or []) + list(state.get("official_errors") or [])
    advisory = set(state.get("collection_advisory_warnings") or [])
    blocking = [w for w in state.get("collection_warnings") or [] if w not in advisory]
    if state.get("collection_complete") and state.get("official_complete"):
        tail = f"（{len(advisory)} 則只需註明限制的提醒）" if advisory else ""
        return _check("每日收集", OK, f"今天已完成，收集於 {state.get('collected_at') or state.get('attempted_at') or '未知'}{tail}")
    sample = "；".join(str(x)[:80] for x in (errors + blocking)[:3])
    return _check("每日收集", WARN,
                  f"今天尚未完成（已嘗試 {state.get('attempts', 0)} 次；錯誤 {len(errors)} 則、"
                  f"未完成原因 {len(blocking)} 則）" + (f"：{sample}" if sample else ""),
                  errors=errors[:10], blocking_warnings=blocking[:10])


SHAREHOLDING_WARN_DAYS, SHAREHOLDING_FAIL_DAYS = 9, 16


def _shareholding(root: Path, now: dt.datetime) -> Dict[str, Any]:
    """集保戶股權分散表（#62）：每週五的資料，超過 9 天沒有新的一週就提醒。"""
    import sqlite3

    name = "集保股權分散表"
    path = root / "data/stock.db"
    if not path.exists():
        return _check(name, INFO, "找不到 data/stock.db")
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        latest, symbols = con.execute(
            "SELECT data_date, COUNT(DISTINCT symbol) FROM shareholding_distribution "
            "WHERE data_date = (SELECT MAX(data_date) FROM shareholding_distribution)").fetchone()
    except sqlite3.OperationalError:
        latest, symbols = None, 0
    finally:
        con.close()
    if not latest:
        return _check(name, WARN, "還沒有資料")
    age = (now.date() - dt.date.fromisoformat(latest)).days
    status = OK if age <= SHAREHOLDING_WARN_DAYS else WARN if age <= SHAREHOLDING_FAIL_DAYS else FAIL
    return _check(name, status, f"最新一週 {latest}（{age} 天前），{symbols} 檔", latest=latest, age_days=age)


def _trading_alerts(root: Path, now: dt.datetime) -> Dict[str, Any]:
    """注意股、處置股（#63）：交易所幾乎每個交易日都有注意股公告，最新公告日落後太多代表沒在收。"""
    import sqlite3

    name = "注意股／處置股"
    path = root / "data/stock.db"
    if not path.exists():
        return _check(name, INFO, "找不到 data/stock.db")
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        notice = con.execute("SELECT MAX(notice_date) FROM trading_attention").fetchone()[0]
        snapshot = con.execute("SELECT MAX(snapshot_date) FROM trading_status_snapshots").fetchone()[0]
    except sqlite3.OperationalError:
        notice = snapshot = None
    finally:
        con.close()
    if not notice:
        return _check(name, WARN, "還沒有資料")
    # 每日收集在隔天凌晨才收前一天的公告，所以容許落後 2 個交易日
    check = _dated(root, notice, expected_market_date(now, closed=closed_dates(root)), name, 3, 5, f"（交易狀態快照 {snapshot or '沒有'}）")
    return check


def _odd_lot(root: Path, now: dt.datetime) -> Dict[str, Any]:
    """盤中零股每日行情（#70）：每日收集在隔天凌晨收前一個交易日，所以容許落後 2 個交易日。"""
    import sqlite3

    name = "盤中零股行情"
    path = root / "data/stock.db"
    if not path.exists():
        return _check(name, INFO, "找不到 data/stock.db")
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        latest, symbols, markets = con.execute(
            "SELECT trade_date, COUNT(*), COUNT(DISTINCT market) FROM odd_lot_daily "
            "WHERE trade_date = (SELECT MAX(trade_date) FROM odd_lot_daily)").fetchone()
    except sqlite3.OperationalError:
        latest, symbols, markets = None, 0, 0
    finally:
        con.close()
    if not latest:
        return _check(name, WARN, "還沒有資料")
    check = _dated(root, latest, expected_market_date(now, closed=closed_dates(root)), name, 3, 5, f"（{symbols} 檔）")
    if markets < 2 and check["status"] == OK:
        return _check(name, WARN, f"最新 {latest} 只收到一個市場（{symbols} 檔）", latest=latest)
    return check


def _quote_stream(root: Path, now: dt.datetime, settings: Any = None) -> List[Dict[str, Any]]:
    """永豐串流行情（bot.quote_stream）：盤中看它是不是活著，其他時間看最近一天的摘要。沒有啟用就不列。"""
    name = "串流行情（永豐）"
    if not (root / "config" / "quote_stream.json").exists() or not getattr(
            settings, "scheduler_quote_stream_enabled", True):
        return []
    from bot.quote_stream import TICKS_REL, status
    from bot.trading_calendar import is_market_closed
    clock = now.timetz().replace(tzinfo=None)
    if not is_market_closed(root, now.date()) and dt.time(8, 35) <= clock < dt.time(13, 30):
        # 盤中沒在跑、或存檔寫不進去，都是當下就在漏資料而且補不回來（模擬盤的前瞻紀錄靠 tick 存檔），
        # 所以算落後（FAIL）：系統異常通知只對落後發訊息，警告不會有人知道。
        live = status(root, now)
        if not live.get("running"):
            return [_check(name, FAIL, "交易時段內串流沒有在跑：" + str(
                live.get("note") or live.get("reason")
                or f"心跳 {live.get('heartbeat_age_seconds')} 秒前、connected={live.get('connected')}"))]
        stats = live.get("stats") or {}
        archive = live.get("archive") or {}
        problems = []
        if archive.get("errors"):
            return [_check(name, FAIL, f"交易時段內 tick 存檔寫入失敗 {archive['errors']} 次（這些資料補不回來）；"
                                       f"已寫 {archive.get('written', 0)} 筆")]
        if live.get("dropped"):
            problems.append(f"超出訂閱額度 {len(live['dropped'])} 檔")
        if live.get("failed"):
            problems.append(f"訂閱失敗 {len(live['failed'])} 個")
        detail = (f"串流中：tick {(live.get('subscribed') or {}).get('tick', 0)} 檔、已收 {stats.get('ticks', 0)} 筆成交、"
                  f"延遲第 95 百分位 {stats.get('latency_p95_seconds')} 秒、重連 {live.get('reconnects', 0)} 次")
        return [_check(name, WARN if problems else OK, detail + ("；" + "；".join(problems) if problems else ""))]
    summaries = sorted((root / TICKS_REL).glob("*/_summary.json")) if (root / TICKS_REL).is_dir() else []
    if not summaries:
        return [_check(name, INFO, "還沒有任何一天的串流摘要")]
    try:
        last = json.loads(summaries[-1].read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [_check(name, WARN, f"{summaries[-1].parent.name} 的摘要無法讀取")]
    day = str(last.get("date") or summaries[-1].parent.name)
    lag = weekday_lag(day, expected_market_date(now, ready_hour=14, closed=closed_dates(root)), closed_dates(root))
    problems = []
    if (last.get("archive") or {}).get("errors"):
        problems.append(f"存檔寫入失敗 {last['archive']['errors']} 次")
    if lag is None or lag >= 1:
        problems.append("最近一個交易日沒有摘要")
    if not last.get("ticks"):
        problems.append("整天沒有收到成交（休市日屬正常）")
    detail = (f"最近一次 {day}：成交 {last.get('ticks', 0)} 筆、五檔 {last.get('bidasks', 0)} 筆、"
              f"延遲第 95 百分位 {last.get('latency_p95_seconds')} 秒、重連 {last.get('reconnects', 0)} 次、"
              f"盤中最長 {last.get('longest_gap_seconds')} 秒沒有事件")
    return [_check(name, WARN if problems else OK, detail + ("；" + "；".join(problems) if problems else ""), latest=day)]


MATERIAL_NEWS_READY_HOUR = 10          # 交易日 10 點前沒有當天的公告是正常的
MATERIAL_NEWS_INTRADAY_STALE_INTERVALS = 3
MATERIAL_NEWS_IDLE_STALE_HOURS = 3.0


def _material_news(root: Path, now: dt.datetime, settings: Any = None) -> List[Dict[str, Any]]:
    """全市場重大訊息（#133，bot.material_news）：最新公告日落後一個工作日就提醒，另看即時來源多久沒成功。

    為什麼需要：2026-10-20 之後資料庫沒有任何新的重大訊息（只有手動與 --llm-only 會抓，沒有排程），
    兩個月內沒有任何檢查發現。沒有啟用（SCHEDULER_MATERIAL_NEWS_INTERVAL_MIN<=0）就不列。
    """
    name = "重大訊息（全市場）"
    interval = int(getattr(settings, "scheduler_material_news_interval_min", 5) or 0)
    if interval <= 0:
        return []
    path = root / "data/stock.db"
    if not path.exists():
        return [_check(name, INFO, "找不到 data/stock.db")]
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        latest = con.execute("SELECT MAX(announced_at) FROM material_news").fetchone()[0]
        count = con.execute("SELECT COUNT(*) FROM material_news WHERE announced_date = ?",
                            ((latest or "")[:10],)).fetchone()[0]
    except sqlite3.OperationalError:
        latest, count = None, 0
    finally:
        con.close()
    if not latest:
        return [_check(name, WARN, "還沒有資料（排程工作 material_news 還沒跑過，或一直失敗）")]
    from bot.material_news import SOURCE_REALTIME, load_status
    check = _dated(root, latest[:10], expected_market_date(now, MATERIAL_NEWS_READY_HOUR, closed=closed_dates(root)), name, 1, 3,
                   f"（最新一則 {latest[11:16]}，當天 {count} 則）")
    realtime = (load_status(root).get("sources") or {}).get(SOURCE_REALTIME) or {}
    hours = _hours_since(realtime.get("last_ok_at", ""), now)
    clock = now.timetz().replace(tzinfo=None)
    intraday = now.weekday() < 5 and dt.time(8, 45) <= clock <= dt.time(13, 35)
    full_interval = int(getattr(settings, "scheduler_material_news_full_interval_min", 60) or 0)
    limit = (interval * MATERIAL_NEWS_INTRADAY_STALE_INTERVALS / 60.0 if intraday
             else max(MATERIAL_NEWS_IDLE_STALE_HOURS, full_interval * 3 / 60.0) if full_interval > 0 else None)
    if limit is not None and (hours is None or hours > limit):
        since = "從來沒有成功過" if hours is None else f"已經 {hours * 60:.0f} 分鐘沒有成功"
        error = str(realtime.get("last_error") or "")[:120]
        check = _check(name, FAIL if check["status"] == FAIL else WARN,
                       f"{check['detail']}；即時來源{since}（{'盤中' if intraday else '盤後'}上限 {limit * 60:.0f} 分鐘）"
                       + (f"：{error}" if error else ""), latest=latest)
    return [check]


def _market_reference(root: Path, now: dt.datetime, settings: Any = None) -> List[Dict[str, Any]]:
    """加權指數日資料與可現股當沖名單（#140，bot.market_reference）：各自最新一天落後幾個工作日。沒有啟用就不列。"""
    if not getattr(settings, "scheduler_market_reference_enabled", True):
        return []
    names = {"taiex_daily": "加權指數日資料", "twse": "可現股當沖名單（上市）", "tpex": "可現股當沖名單（上櫃）"}
    path = root / "data/stock.db"
    if not path.exists():
        return [_check(name, INFO, "找不到 data/stock.db") for name in names.values()]
    latest: Dict[str, str] = {}
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        latest["taiex_daily"] = con.execute("SELECT MAX(trade_date) FROM taiex_daily").fetchone()[0] or ""
        for market in ("twse", "tpex"):
            latest[market] = con.execute("SELECT MAX(trade_date) FROM day_trade_list WHERE market = ?",
                                         (market,)).fetchone()[0] or ""
    except sqlite3.OperationalError:
        pass
    finally:
        con.close()
    # 排程 18:00 起才收，19 點前不要求有當天的資料
    expected = expected_market_date(now, 19, closed=closed_dates(root))
    return [_dated(root, latest[key], expected, name, 2, 4) if latest.get(key)
            else _check(name, WARN, "還沒有資料（排程工作 market_reference 還沒跑過，或一直失敗）")
            for key, name in names.items()]


def _balance_sheet(root: Path, now: dt.datetime) -> Dict[str, Any]:
    """資產負債表與現金流量（#69）：最新已知的一季（法定期限隔天起）應該已經入庫。"""
    import sqlite3

    from bot.lowprice_screen import latest_known_quarter

    name = "資產負債表／現金流量"
    path = root / "data/stock.db"
    if not path.exists():
        return _check(name, INFO, "找不到 data/stock.db")
    expected = latest_known_quarter(now.date())
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        latest = con.execute("SELECT MAX(period) FROM quarterly_balance").fetchone()[0]
        count = con.execute("SELECT COUNT(*) FROM quarterly_balance WHERE period=?", (latest,)).fetchone()[0]
    except sqlite3.OperationalError:
        latest, count = None, 0
    finally:
        con.close()
    if not latest:
        return _check(name, WARN, "還沒有資料")
    status = OK if latest >= expected else WARN
    tail = "" if status == OK else f"；應該已有 {expected}"
    return _check(name, status, f"最新一季 {latest}（{count} 家）{tail}", latest=latest, expected=expected)


def _model(root: Path, now: dt.datetime) -> Dict[str, Any]:
    state = read_json(root / "data/llm_availability.json")
    if not state:
        return _check("模型服務", INFO, "沒有可用性紀錄")
    if state.get("status") != "blocked":
        return _check("模型服務", OK, f"狀態 {state.get('status', '未知')}")
    retry = state.get("next_retry_at")
    when = (dt.datetime.fromtimestamp(float(retry), now.tzinfo).isoformat(timespec="minutes")
            if isinstance(retry, (int, float)) and retry else "未知")
    return _check("模型服務", WARN, f"被擋：{state.get('reason', '未知原因')}；下次重試 {when}。"
                                     "需要模型的研究與草稿在此之前不會產生")


def _model_cost(root: Path, now: dt.datetime) -> List[Dict[str, Any]]:
    """當天模型花費是否達到 LLM_DAILY_COST_ALERT_USD。沒設定門檻（或沒設定價格）就不列這一項。"""
    from bot.llm_log import add_cost, format_cost, format_cost_alert, load_prices, usage_for_date
    prices = load_prices(root)
    if not prices.get("alert_usd"):
        return []
    usage = add_cost(usage_for_date(root, now.date().isoformat()), prices)
    alert = format_cost_alert(usage)
    if alert:
        return [_check("模型花費", WARN, alert + "；用量明細在 data/daily_research/<日期>/status.json 的 llm_usage",
                       cost_usd=usage.get("estimated_cost_usd"))]
    cost = format_cost(usage.get("estimated_cost_usd"))
    return [_check("模型花費", OK, f"當天{cost or '還沒有可估價的呼叫'}（提醒門檻 US${prices['alert_usd']:,.2f}）")]


DISK_WARN_GB, DISK_FAIL_GB = 20.0, 5.0


def disk_free_bytes(root: Path) -> int:
    return shutil.disk_usage(root).free


def _disk(root: Path) -> Dict[str, Any]:
    """資料所在磁碟的剩餘空間。資料庫、raw 與 tick 存檔都在這顆磁碟上，寫滿時每個工作都會失敗，
    而且 SQLite 交易可能留在寫到一半的狀態；2026-12-23 只剩 25.8 GB 時沒有任何檢查會提醒。"""
    free = disk_free_bytes(root) / 1e9
    status = FAIL if free < DISK_FAIL_GB else WARN if free < DISK_WARN_GB else OK
    detail = f"資料所在磁碟剩 {free:.1f} GB"
    if status != OK:
        detail += f"（低於 {DISK_FAIL_GB if status == FAIL else DISK_WARN_GB:.0f} GB）；請清出空間，" \
                  "較大的是 data/stock.db、data/raw、data/ticks"
    return _check("磁碟空間", status, detail, free_gb=round(free, 1))


def check_data_freshness(root: Path, *, settings: Any = None, now: Optional[dt.datetime] = None) -> Dict[str, Any]:
    root = Path(root).resolve()
    now = now or now_tw()
    core: List[str] = sorted(getattr(settings, "symbols", None) or [])
    try:
        from bot.daily_collection import extended_price_symbols
        extended = [s for s in extended_price_symbols(root) if s not in core]
    except Exception:
        extended = []
    expected = expected_market_date(now, closed=closed_dates(root))
    steps: List[Callable[[], Any]] = [
        lambda: _scheduler(root, now, settings),
        lambda: _collection(root, now),
        lambda: _news(root, now),
        lambda: _prices(root, now, core, extended),
        lambda: _crosscheck(root),
        lambda: _finmind_crosscheck(root, now),
        lambda: _etf_holdings(root, now),
        lambda: _dated(root, _newest_date_in_names(root / "data/chips"), expected, "籌碼（三大法人、融資券）", 2, 4),
        lambda: _dated(root, _newest_date_in_names(root / "data/macro"), expected, "跨市場總經", 2, 4),
        lambda: _shareholding(root, now),
        lambda: _trading_alerts(root, now),
        lambda: _odd_lot(root, now),
        lambda: _quote_stream(root, now, settings),
        lambda: _material_news(root, now, settings),
        lambda: _market_reference(root, now, settings),
        lambda: _balance_sheet(root, now),
        lambda: _model(root, now),
        lambda: _model_cost(root, now),
        lambda: _disk(root),
    ]
    checks: List[Dict[str, Any]] = []
    for step in steps:
        try:
            result = step()
            checks.extend(result if isinstance(result, list) else [result])
        except Exception as exc:  # 單一檢查壞掉不該讓整份報告消失
            checks.append(_check("檢查失敗", FAIL, f"{type(exc).__name__}: {exc}"))
    worst = FAIL if any(c["status"] == FAIL for c in checks) else WARN if any(c["status"] == WARN for c in checks) else OK
    return {"checked_at": now.isoformat(timespec="seconds"), "expected_market_date": expected.isoformat(),
            "status": worst, "checks": checks}


def format_report(report: Dict[str, Any]) -> List[str]:
    label = {OK: "正常", WARN: "警告", FAIL: "落後", INFO: "資訊"}
    lines = [f"資料新鮮度（{report['checked_at']}；預期最新交易日 {report['expected_market_date']}）：{label[report['status']]}"]
    lines += [f"- [{label[c['status']]}] {c['name']}：{c['detail']}" for c in report["checks"]]
    return lines


def main(argv: Optional[List[str]] = None) -> int:
    from bot.cli_encoding import configure_console
    from bot.config import Settings
    configure_console()
    parser = argparse.ArgumentParser(description="檢查各類資料最新到哪一天（唯讀）")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    report = check_data_freshness(root, settings=Settings(_env_file=str(root / ".env")))
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else "\n".join(format_report(report)))
    return {OK: 0, WARN: 1, FAIL: 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
