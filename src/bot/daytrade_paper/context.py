"""當沖模擬盤的「當日背景」：開盤前就知道、整天不變的資料。只讀，不寫資料庫、不連網。

來源：
- ``data/cache/market_daily/``（全市場日報快取，和 #127 同一份）：前一日收盤、名單（前 20 日每天成交且
  平均成交金額 ≥ 0.5 億、普通股、排除 2330）、個股前 5 日累計報酬、名單等權指數。
- 資料庫（唯讀連線）：產業別、處置期間、注意股、除息紀錄（W3）、加權指數與可現股當沖名單（#140）。
- ``bot.drop_context_analysis.SUPPORT_PERIODS``：國安基金期間。

輸出是可以存成 JSON 的 dict；引擎只吃這個 dict，測試時直接手寫一份。
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from bot.daytrade_paper import rules, smile

SESSIONS_NEEDED = 26          # 20 日名單 + 5 日累計；W2 要 20 個「3 日累計」另外用日曆補
TAIEX_BASIS = "加權指數"
INDEX_BASIS = "名單等權指數（當日名單成員的收盤對收盤平均報酬，算法同 #128；加權指數資料不齊時代用）"


def _universe(calendar: Sequence[str], quotes: Dict[str, dict]) -> Dict[str, dict]:
    """→ {代號: {prev_close, in_universe, exclude_reason, run5, avg_value}}。只用到 calendar 最後一天為止。"""
    window = list(calendar[-rules.UNIVERSE_WINDOW:])
    last = quotes[calendar[-1]]
    out: Dict[str, dict] = {}
    for code, q in last.items():
        close = q.get("close")
        if not close or close <= 0:
            continue
        reason = None
        rows = [quotes[d].get(code) for d in window]
        if code in rules.UNIVERSE_EXCLUDED:
            reason = "excluded_symbol"
        elif len(window) < rules.UNIVERSE_WINDOW or any(
                not r or not all(r.get(k) and r[k] > 0 for k in ("open", "high", "low", "close")) for r in rows):
            reason = "not_traded_every_day"
        else:
            average = sum(r.get("amount") or 0.0 for r in rows) / len(rows)
            if average < rules.UNIVERSE_MIN_AVG_VALUE:
                reason = "liquidity"
        run5 = None
        if len(calendar) >= 6:
            base = quotes[calendar[-6]].get(code, {}).get("close")
            if base and base > 0:
                run5 = close / base - 1
        out[code] = {"prev_close": close, "in_universe": reason is None, "exclude_reason": reason,
                     "run5": run5, "run5_met": None if run5 is None else run5 <= rules.RUN5_DROP + 1e-12}
    return out


def _index_returns(calendar: Sequence[str], quotes: Dict[str, dict], members: Sequence[str]) -> List[Optional[float]]:
    """每個交易日名單成員的等權報酬（第一天沒有前一日，回 None）。"""
    out: List[Optional[float]] = [None]
    for prev, day in zip(calendar, calendar[1:]):
        rets = []
        for code in members:
            a, b = quotes[prev].get(code, {}).get("close"), quotes[day].get(code, {}).get("close")
            if a and b and a > 0 and b > 0:
                rets.append(b / a - 1)
        out.append(sum(rets) / len(rets) if rets else None)
    return out


def _cum3(returns: Sequence[Optional[float]]) -> List[Optional[float]]:
    return [None if i < 3 or None in returns[i - 2:i + 1] else
            (1 + returns[i]) * (1 + returns[i - 1]) * (1 + returns[i - 2]) - 1 for i in range(len(returns))]


def _taiex_returns(calendar: Sequence[str], closes: Dict[str, float]) -> List[Optional[float]]:
    """加權指數每個交易日的報酬；當天或前一個交易日沒有收到就是 None，不拿更早的日子硬算。"""
    return [None] + [closes[day] / closes[prev] - 1 if closes.get(prev) and closes.get(day) else None
                     for prev, day in zip(calendar, calendar[1:])]


def _daytrade(root: Path, date: str, members: Sequence[str]) -> tuple:
    """→（{代號: 可不可以現股當沖}，摘要）。當天名單還沒收到時用最近一份；查不到的是 None、不排除。"""
    from bot.market_reference import day_trade_statuses
    try:
        found = day_trade_statuses(date, members, root=root)
    except sqlite3.Error:
        found = {}
    eligible = {s: (found[s].eligible if s in found else None) for s in members}
    listed = [r.list_date for r in found.values() if r.list_date]
    return eligible, {"listed_on": min(listed) if listed else None,
                      "excluded": sum(1 for v in eligible.values() if v is False),
                      "unknown": sum(1 for v in eligible.values() if v is None)}


def _support(date: str, sessions: Sequence[str]) -> dict:
    from bot.drop_context_analysis import SUPPORT_PERIODS
    for start, end in SUPPORT_PERIODS:
        if start <= date <= end:
            elapsed = sum(1 for d in sessions if start <= d < date) + 1      # 含今天
            return {"support_period": True, "support_start": start,
                    "support_within_20": elapsed <= rules.SUPPORT_EARLY_SESSIONS, "support_sessions": elapsed}
    return {"support_period": False, "support_start": None, "support_within_20": False, "support_sessions": None}


def _database(root: Path, date: str, prev_session: str, members: Sequence[str]) -> dict:
    """產業別、處置、注意、配息。資料庫不在或表不存在時，對應欄位是「不可用」。"""
    out = {"available": False, "industry": {}, "disposal": set(), "alerts": {}, "dividend": {}, "taiex": {}}
    path = Path(root) / "data" / "stock.db"
    if not path.is_file():
        return out
    try:
        con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error:
        return out
    try:
        out["available"] = True
        try:
            out["industry"] = {str(s): str(i or "") for s, i in con.execute("SELECT symbol, industry FROM stock_info")}
        except sqlite3.Error:
            pass
        try:
            for (symbol,) in con.execute(
                    "SELECT DISTINCT symbol FROM trading_disposal WHERE start_date<=? AND end_date>=?", (date, date)):
                out["disposal"].add(str(symbol))
            for symbol, day in con.execute(
                    "SELECT symbol, announced_date FROM trading_disposal WHERE announced_date BETWEEN ? AND ?",
                    (prev_session, date)):
                out["alerts"].setdefault(str(symbol), []).append(f"處置公告 {day}")
            for symbol, day in con.execute(
                    "SELECT DISTINCT symbol, notice_date FROM trading_attention WHERE notice_date BETWEEN ? AND ?",
                    (prev_session, date)):
                out["alerts"].setdefault(str(symbol), []).append(f"注意股 {day}")
        except sqlite3.Error:
            pass
        try:
            out["taiex"] = {str(d): float(c) for d, c in con.execute(
                "SELECT trade_date, close FROM taiex_daily WHERE trade_date<=? ORDER BY trade_date DESC LIMIT 60",
                (prev_session,)) if c}
        except sqlite3.Error:
            pass
        try:
            from bot.ex_rights import cash_dividend_years

            class _Db:
                conn = con
            year = int(date[:4])
            for symbol, years in cash_dividend_years(_Db, members, year - 5, year - 1).items():
                out["dividend"][symbol] = sum(1 for y in years.values() if y.get("paid")) >= 3
        except Exception:  # noqa: BLE001 - 表不存在或欄位不同：W3 記成不可用
            out["dividend"] = {}
    finally:
        con.close()
    return out


def build(root: Path, date: str, *, tick_symbols: Optional[Sequence[str]] = None) -> dict:
    """date 當天要用的背景資料。只讀 date 之前的日報快取，所以重播過去的日子也不會偷看當天。"""
    from bot.lowprice_universe import cached_sessions
    from bot.overnight_research import read_cache
    root = Path(root)
    sessions = [d.isoformat() for d in cached_sessions(root) if d.isoformat() < date]
    if len(sessions) < 2:
        raise RuntimeError(f"全市場日報快取在 {date} 之前不到 2 個交易日，算不出前一日收盤")
    calendar, quotes, _markers = read_cache(root, sessions[-SESSIONS_NEEDED:][0], sessions[-1])
    prev_session = calendar[-1]
    symbols = _universe(calendar, quotes)
    members = sorted(s for s, r in symbols.items() if r["in_universe"])
    index = _index_returns(calendar, quotes, members)
    db = _database(root, date, prev_session, members)
    # 規則寫的是加權指數；資料不齊時才用名單等權代替。前一日與 W2 各自判斷，用了哪一種都記下來
    taiex = _taiex_returns(calendar, db["taiex"])
    prev_ret, prev_basis = (taiex[-1], TAIEX_BASIS) if taiex[-1] is not None else (index[-1], INDEX_BASIS)
    recent, w2_basis = [c for c in _cum3(taiex)[-rules.W2_LOOKBACK:] if c is not None], TAIEX_BASIS
    if len(recent) < rules.W2_LOOKBACK:
        recent, w2_basis = [c for c in _cum3(index)[-rules.W2_LOOKBACK:] if c is not None], INDEX_BASIS
    eligible, daytrade_list = _daytrade(root, date, members)
    covered = set(tick_symbols) if tick_symbols is not None else None
    for symbol, row in symbols.items():
        row["industry"] = db["industry"].get(symbol, "")
        row["alerts"] = db["alerts"].get(symbol, [])
        row["dividend_ok"] = db["dividend"].get(symbol) if row["in_universe"] else None
        row["daytrade_eligible"] = eligible.get(symbol)
        if row["in_universe"] and row["daytrade_eligible"] is False:
            row["in_universe"], row["exclude_reason"] = False, "not_daytrade_eligible"
        if row["in_universe"] and symbol in db["disposal"]:
            row["in_universe"], row["exclude_reason"] = False, "disposal"
        if covered is not None:
            row["tick_covered"] = symbol in covered
    gap = (dt.date.fromisoformat(date) - dt.date.fromisoformat(prev_session)).days
    market = {"prev_session": prev_session, "prev_session_gap_days": gap, "index_basis": prev_basis,
              "prev_index_ret": prev_ret, "prev_index_ret_equal_weight": index[-1],
              "prev_index_met": None if prev_ret is None else prev_ret <= rules.PREV_INDEX_DROP + 1e-12,
              "w2_basis": w2_basis, "daytrade_list": daytrade_list,
              "cum3_min_20": min(recent) if recent else None, "cum3_days": len(recent),
              "w2_met": (min(recent) <= rules.W2_CUM3 + 1e-12) if len(recent) >= rules.W2_LOOKBACK else None,
              "db_available": db["available"], **_support(date, sessions)}
    return {"date": date, "rules_version": rules.RULES_VERSION, "sessions_used": len(calendar),
            "universe_size": sum(1 for r in symbols.values() if r["in_universe"]),
            "universe_covered": None if covered is None else sum(
                1 for s, r in symbols.items() if r["in_universe"] and s in covered),
            "disposal_excluded": sorted(s for s, r in symbols.items() if r["exclude_reason"] == "disposal"),
            "market": market, "ladder": smile.ladder_settings(), "symbols": symbols}
