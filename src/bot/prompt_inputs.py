"""送進模型之前的資料整理：依訊號種類只給需要的欄位與期數，相同結構的資料合成表格。

為什麼集中在這裡：各個呼叫點原本各自 ``json.dumps`` 整包資料，每一列都重複欄位名稱、公司名稱與
來源識別碼，也帶著模型用不到的欄位（出表日期、章程全文）和已經過時的期數。這個檔案是
「哪一種訊號需要什麼資料」的唯一定義；要增減欄位或期數，改這裡的常數。

原則：
- 完整資料仍然存檔（研究的 inputs.json、原始文件），這裡只決定模型看到什麼。
- 只拿掉欄位與舊資料、只改寫法，不自行推算新的數字；缺值照樣顯示成空白，不補 0。
- 研究報告的引用要能對回原始列：表格的代號與精簡過的數字，由 ``restore_observations`` 換回原值。

全部是純函式，不讀檔、不連線。
"""
from __future__ import annotations

import datetime as dt
import json
import re
from typing import Any, Callable, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Tuple


def dumps(value: Any) -> str:
    """給模型看的 JSON：不縮排、不留分隔空白（空白也算 token）。"""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and value.strip() in ("", "-"))


def table(rows: Sequence[Mapping[str, Any]], columns: Sequence[str]) -> dict:
    """同一種資料的多列合成 ``{"columns": [...], "rows": [[...]]}``；整欄都空白的欄位不列。"""
    used = [c for c in columns if any(not _blank(r.get(c)) for r in rows)]
    return {"columns": used, "rows": [[r.get(c) for c in used] for r in rows]}


def rounded(value: Any, digits: int = 2) -> Any:
    """浮點數取到指定位數（217.94000244140625 → 217.94）；其他型別原樣。"""
    return round(value, digits) if isinstance(value, float) else value


def pick(row: Mapping[str, Any], fields: Sequence[str]) -> dict:
    """只留需要的欄位；沒有值的不列，浮點數取兩位。"""
    return {f: rounded(row[f]) for f in fields if f in row and not _blank(row[f]) and row[f] != []}


def within_hours(items: Iterable[Any], now: dt.datetime, hours: float,
                 published: Callable[[Any], Any]) -> List[Any]:
    """只留最近 ``hours`` 小時內發布的項目。時間讀不出來的保留：不能證明它過期。"""
    out = []
    for item in items:
        raw = published(item)
        try:
            at = raw if isinstance(raw, dt.datetime) else dt.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            out.append(item)
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=now.tzinfo)
        if now - at <= dt.timedelta(hours=hours):
            out.append(item)
    return out


# ----------------------------------------------------------------------
# 每日研究（verified_research_batch）
# ----------------------------------------------------------------------

class ResearchTable(NamedTuple):
    name: str
    marker: Tuple[str, ...]      # 列裡有其中一個欄位，就屬於這張表
    period: Tuple[str, ...]      # 期間欄位：決定新舊與保留幾期
    columns: Tuple[str, ...]     # 給模型看的欄位
    keep: int                    # 最多保留最近幾期
    years: int                   # 比最新一期早超過這麼多年的不送（中間缺期時，舊的不會遞補上來）


# 期數的依據：月營收每列已含年增率，6 個月足以看出方向；季報要能和去年同季比，所以 5 季；
# 股利看近 5 年；估值每天變，只有最新一筆有意義。
RESEARCH_TABLES = (
    ResearchTable("monthly_revenue", ("營業收入-當月營收",), ("資料年月",), (
        "資料年月", "營業收入-當月營收", "營業收入-上月比較增減(%)", "營業收入-去年同月增減(%)",
        "累計營業收入-當月累計營收", "累計營業收入-前期比較增減(%)", "備註"), 6, 1),
    ResearchTable("quarterly_report", ("季別", "Season"), ("年度", "Year", "季別", "Season"), (
        "年度", "Year", "季別", "Season",
        # 一般業
        "營業收入", "營業毛利（毛損）", "營業利益（損失）", "營業外收入及支出", "稅前淨利（淨損）",
        # 金融、保險
        "利息淨收益", "利息以外淨收益", "利息以外淨損益", "淨收益",
        "呆帳費用、承諾及保證責任準備提存", "保險負債準備淨變動", "保險其他營業成本",
        "保險服務結果", "財務結果", "其他營業結果",
        "繼續營業單位稅前損益", "繼續營業單位稅前淨利（淨損）", "本期稅後淨利（淨損）",
        # 證券、其他業別的損益表
        "收入", "收益", "支出", "支出及費用", "營業利益", "營業外損益",
        "繼續營業單位稅前純益（純損）", "繼續營業單位本期純益（純損）",
        # 共同
        "營業費用", "本期淨利（淨損）", "淨利（淨損）歸屬於母公司業主", "淨利（損）歸屬於母公司業主",
        "基本每股盈餘（元）"), 5, 2),
    ResearchTable("valuation", ("PEratio", "PriceEarningRatio", "PBratio", "PriceBookRatio"), ("Date",), (
        "Date", "PEratio", "PriceEarningRatio", "PBratio", "PriceBookRatio", "DividendYield", "YieldRatio",
        "DividendPerShare"), 1, 1),
    ResearchTable("dividend", ("股利年度",), ("股利年度",), (
        "股利年度", "股利所屬年(季)度", "決議（擬議）進度",
        "股東配發-盈餘分配之現金股利(元/股)", "股東配發-法定盈餘公積發放之現金(元/股)",
        "股東配發-資本公積發放之現金(元/股)", "股東配發-盈餘轉增資配股(元/股)",
        "股東配發-法定盈餘公積轉增資配股(元/股)", "股東配發-資本公積轉增資配股(元/股)"), 5, 5),
)
SEC_COLUMNS = ("start", "end", "val", "form")
_COMPARISON_COLUMNS = ("metric", "comparison", "end", "previous_end", "period", "change_pct", "premium_pct", "refs")
_NAME_FIELDS = ("公司名稱", "CompanyName", "Name")
_DECIMAL = re.compile(r"-?\d+\.\d+")
_GROUPED = re.compile(r"-?\d{1,3}(?:,\d{3})+(?:\.\d+)?")


def shown_value(field: str, value: Any) -> Any:
    """模型看到的寫法：百分比取兩位、去掉千分位與小數尾端的 0（``"204,009,681.00"`` → ``"204009681"``）。

    歷史檔的數字帶千分位、每日檔沒有；同一張表混用時，模型常統一成沒有逗號而被當成抄錯。
    """
    if field == "資料年月" and re.fullmatch(r"\d{5}", str(value)):
        return f"{str(value)[:3]}/{int(str(value)[3:])}"        # 每日檔寫 11511、歷史檔寫 115/11，統一成後者
    if isinstance(value, str) and _GROUPED.fullmatch(value.strip()):
        value = value.strip().replace(",", "")
    if not isinstance(value, str) or not _DECIMAL.fullmatch(value):
        return value
    if field.endswith("(%)"):
        value = f"{float(value):.2f}"
    trimmed = value.rstrip("0").rstrip(".")
    return "0" if trimmed in ("-0", "") else trimmed


def _row_ids(item: Mapping[str, Any]) -> Dict[str, str]:
    """evidence_id → 這一檔裡的短代號（r1、r2…，依 sources 的順序）。"""
    return {s["evidence_id"]: f"r{i}" for i, s in enumerate(item["sources"], 1)}


def _table_of(source: Mapping[str, Any]) -> Optional[ResearchTable]:
    if source.get("format"):
        return None
    return next((t for t in RESEARCH_TABLES if any(m in source["row"] for m in t.marker)), None)


def _period_key(spec: ResearchTable, row: Mapping[str, Any]) -> tuple:
    """期間由字串裡的數字排序（民國年月、年度＋季別都適用）。

    月營收的年月有兩種寫法：每日檔是 ``11511``，歷史回補檔是 ``115/11``，要算成同一期。
    """
    key = tuple(tuple(int(n) for n in re.findall(r"\d+", str(row[f]))) for f in spec.period if f in row)
    if spec.name == "monthly_revenue" and key and len(key[0]) == 1 and key[0][0] >= 10000:
        return (divmod(key[0][0], 100),)
    return key


def _year(period: tuple) -> int:
    """期間的年份（``11511``、``1151222`` 這種連在一起的寫法取前面的年）；讀不出來當成 0。"""
    number = period[0][0] if period and period[0] else 0
    while number >= 10000:
        number //= 100
    return number


def _comparable(spec: ResearchTable, row: Mapping[str, Any]) -> dict:
    """比對兩列是否同一份數字用：不看期間寫法、備註、千分位與小數尾端的 0。"""
    out = {}
    for column in spec.columns:
        value = row.get(column)
        if _blank(value) or column in spec.period or column == "備註":
            continue
        out[column] = shown_value(column, value.replace(",", "").strip() if isinstance(value, str) else value)
    return out


def _recent(spec: ResearchTable, rows: Sequence[Mapping[str, Any]]) -> list:
    """由新到舊保留最近 ``keep`` 期；同一期重複收錄、沒有多出或不同數字的列只留最完整的一筆。"""
    periods = sorted({_period_key(spec, s["row"]) for s in rows}, reverse=True)[:spec.keep]
    periods = [p for p in periods if _year(periods[0]) - _year(p) <= spec.years]
    out = []
    for period in periods:
        kept: List[dict] = []
        same = [(s, _comparable(spec, s["row"])) for s in rows if _period_key(spec, s["row"]) == period]
        for source, values in sorted(same, key=lambda pair: -len(pair[1])):
            if any(values.items() <= other.items() for other in kept):
                continue
            kept.append(values)
            out.append(source)
    return out


def _split_sources(item: Mapping[str, Any]) -> Tuple[Dict[str, list], Dict[tuple, list], list]:
    """分成（國內官方表格, SEC 依會計項目分組, 其他原樣送出的列），並套用保留期數。"""
    grouped: Dict[str, list] = {}
    sec: Dict[tuple, list] = {}
    other = []
    for source in item["sources"]:
        spec = _table_of(source)
        if spec is not None:
            grouped.setdefault(spec.name, []).append(source)
        elif source.get("format") == "sec_fact":
            sec.setdefault((source["row"].get("concept"), source["row"].get("unit")), []).append(source)
        else:
            other.append(source)
    for spec in RESEARCH_TABLES:
        rows = grouped.get(spec.name)
        if rows:
            grouped[spec.name] = _recent(spec, rows)
    return grouped, sec, other


def _comparisons(item: Mapping[str, Any], ids: Mapping[str, str], sent: set) -> list:
    """程式算好的比較：每個項目只留最近一期的前期比與年增；row 已有的月增、年增不重複送。"""
    rows = {s["evidence_id"]: s["row"] for s in item["sources"]}
    out, seen = [], set()
    for comparison in (item.get("analysis") or {}).get("comparisons", []):
        refs = comparison.get("evidence_ids") or []
        if not refs or not all(r in sent for r in refs):
            continue                                    # 引用的列沒有送出，比較也不送
        kind = (comparison.get("metric"), comparison.get("comparison"))
        if kind[0] == "monthly_revenue":
            field = {"month_over_month": "營業收入-上月比較增減(%)",
                     "year_over_year": "營業收入-去年同月增減(%)"}.get(kind[1])
            if field and all(not _blank(rows[r].get(field)) for r in refs):
                continue
            kind += (comparison.get("period"),)
        if kind in seen:                                # analyze() 由新到舊排列，第一筆就是最近一期
            continue
        seen.add(kind)
        out.append({**{k: rounded(comparison.get(k)) for k in _COMPARISON_COLUMNS if k != "refs"},
                    "refs": ",".join(ids[r] for r in refs)})
    return out


def sent_evidence_ids(item: Mapping[str, Any]) -> List[str]:
    """這一檔實際送給模型的來源列；執行紀錄只連結這些，沒送的不能說模型看過。"""
    grouped, sec, other = _split_sources(item)
    kept = {s["evidence_id"] for rows in (*grouped.values(), *sec.values(), other) for s in rows}
    return [s["evidence_id"] for s in item["sources"] if s["evidence_id"] in kept]


def research_key_points(item: Mapping[str, Any]) -> list:
    """這一檔摘要一定要寫到的重點（``bot.research_key_points``），用的就是送給模型的那幾期。"""
    from bot.research_key_points import key_points

    grouped, _, _ = _split_sources(item)
    return key_points({name: [s["row"] for s in rows] for name, rows in grouped.items()})


def research_view(item: Mapping[str, Any]) -> dict:
    """一檔標的送給模型的內容。相同結構的列合成表格，第一欄 ``id`` 是引用時用的短代號。"""
    ids = _row_ids(item)
    grouped, sec, other = _split_sources(item)
    analysis = item.get("analysis") or {}
    view: Dict[str, Any] = {k: v for k, v in item.items() if k not in ("sources", "analysis")}
    first = next((s["row"] for rows in grouped.values() for s in rows), {})
    name = next((first[f] for f in _NAME_FIELDS if first.get(f)), None)
    if name:
        view["name"] = name
    industry = next((s["row"]["產業別"] for s in grouped.get("monthly_revenue", []) if s["row"].get("產業別")), None)
    if industry:
        view["industry"] = industry
    issuers = {s["row"].get("issuer") for rows in sec.values() for s in rows} - {None}
    if len(issuers) == 1:
        view["issuer"] = issuers.pop()
    if analysis:
        view["kind"] = analysis.get("kind")
        view["missing"] = analysis.get("missing", [])
    tables = {}
    for spec in RESEARCH_TABLES:
        rows = [{"id": ids[s["evidence_id"]], **{c: shown_value(c, s["row"].get(c)) for c in spec.columns}}
                for s in grouped.get(spec.name, [])]
        if rows:
            tables[spec.name] = table(rows, ("id",) + spec.columns)
    if tables:
        view["tables"] = tables
    if sec:
        columns = SEC_COLUMNS + (("issuer",) if "issuer" not in view else ())
        view["sec_facts"] = [
            {"concept": concept, "unit": unit,
             **table([{"id": ids[s["evidence_id"]], **s["row"]} for s in rows], ("id",) + columns)}
            for (concept, unit), rows in sec.items()]
    if other:
        view["sources"] = [{"id": ids[s["evidence_id"]], "row": s["row"]} for s in other]
    comparisons = _comparisons(item, ids, set(sent_evidence_ids(item)))
    if comparisons:
        view["comparisons"] = table(comparisons, _COMPARISON_COLUMNS)
    points = research_key_points(item)
    if points:
        view["must_cover"] = [p.text for p in points]
    return view


def complete_summary(report: Mapping[str, Any], item: Mapping[str, Any]) -> dict:
    """摘要漏寫的重點由程式補在後面；數字本來就是程式算的，不必為此重送模型。"""
    from bot.research_key_points import missing_points

    missing = missing_points(report["summary"], research_key_points(item))
    if not missing:
        return dict(report)
    return {**report, "summary": report["summary"].rstrip() + "\n\n程式補充：" + "；".join(p.text for p in missing) + "。"}


def restore_observations(report: Any, item: Mapping[str, Any]) -> Any:
    """把模型引用的短代號與精簡數字換回原始列的 evidence_id 與原值。

    只在「模型寫的正是它看到的那個值」時才換；對不上的原樣留著，由 ``validate_report`` 拒收。
    """
    observations = report.get("observations") if isinstance(report, dict) else None
    if not isinstance(observations, list):
        return report
    full = {short: eid for eid, short in _row_ids(item).items()}
    rows = {s["evidence_id"]: s["row"] for s in item["sources"]}
    allowed = set(sent_evidence_ids(item))
    restored = []
    for entry in observations:
        if isinstance(entry, dict):
            entry = dict(entry)
            reference = entry.get("evidence_id")
            if isinstance(reference, str):
                entry["evidence_id"] = full.get(reference, reference)
            field, eid = entry.get("field"), entry.get("evidence_id")
            row = rows.get(eid, {}) if isinstance(eid, str) and eid in allowed else {}
            if isinstance(field, str) and field in row:
                original, value = row[field], entry.get("value")
                if type(value) is type(original) and shown_value(field, value) == shown_value(field, original):
                    entry["value"] = original
        restored.append(entry)
    return {**report, "observations": restored}


# ----------------------------------------------------------------------
# 盤中檢討、明日預備、每日簡報：各自需要的欄位
# ----------------------------------------------------------------------
# 盤中只看「現在」：價格、量比、與早盤假設的差距；不送抓取時間、資料來源代號、五檔與重複的報價欄位。
LIVE_ROW_FIELDS = (
    "ticker", "name", "theme", "role", "rank", "initial_action", "initial_pct_change", "initial_technical_score",
    "current_close", "current_pct_change", "current_volume_ratio", "current_technical_score",
    "quote_time", "quote_quality", "technical_last_date", "signals", "chip_text", "status", "reason", "news_titles")
LIVE_NEWS_HOURS = 6             # 盤中檢討只看今早以來的新聞；更早的已反映在早盤簡報裡
INTRADAY_CANDIDATE_FIELDS = (
    "ticker", "name", "theme", "theme_heat", "role", "action", "day_trade_score", "today_close", "today_pct_change",
    "volume_ratio", "technical_score", "adr_premium_pct", "chip_summary_text", "risk_text", "sources",
    "data_asof", "data_quality_note")
NEXT_DAY_CANDIDATE_FIELDS = (
    "ticker", "name", "sources", "theme", "theme_heat", "entry_logic", "next_day_score", "today_close",
    "today_pct_change", "volume_ratio", "strength_score", "chip_summary_text", "event", "event_time", "event_side",
    "adr_premium_pct", "watch_level", "note", "data_asof", "data_quality_note")
MARKET_FIELDS = ("symbol", "name", "source_date", "price", "pct_change")
ADR_FIELDS = ("tw_ticker", "tw_name", "adr_symbol", "premium_pct", "adr_source_date", "tw_source_date", "temporal_status")
FUTURES_FIELDS = ("contract_month", "futures_price", "spot_price", "basis", "basis_pct", "state", "asof_date")

CHIP_DAYS = 5                   # 每日簡報的籌碼只看最近 5 個交易日
CHIP_TICKERS = 40               # 只送外資＋投信買賣超最大的幾檔，其餘在 omitted_tickers 註明檔數
CONSENSUS_HOLDERS = 5           # 每檔共識股只列權重最高的幾檔 ETF（檔數與合計權重照樣完整）


def short_ids(evidence: Iterable[str]) -> Dict[str, str]:
    """evidence_id → 送給模型的短代號（E1、E2…，依順序）。"""
    return {eid: f"E{i}" for i, eid in enumerate(evidence, 1)}


def rows_table(rows: Iterable[Mapping[str, Any]], fields: Sequence[str]) -> dict:
    """候選股、追蹤清單這類同結構的列：只留需要的欄位並合成表格。"""
    return table([pick(r, fields) for r in rows if isinstance(r, Mapping)], fields)


def quotes_table(quotes: Any) -> dict:
    """指數或個股報價（``{代號: {...}}``）合成表格；沒有報價就是空的。"""
    return rows_table(quotes.values(), MARKET_FIELDS) if quotes else {}


def macro_view(macro: Optional[Mapping[str, Any]], short: Optional[Mapping[str, str]] = None) -> dict:
    """跨市場資料：指數、個股、ADR、台指期各一張表。``short`` 有給時附上來源的短代號。"""
    macro = macro or {}
    out: Dict[str, Any] = {}
    for key in ("indices", "stocks"):
        if macro.get(key):
            out[key] = quotes_table(macro[key])
    if macro.get("adr_premiums"):
        out["adr_premiums"] = rows_table(macro["adr_premiums"], ADR_FIELDS)
    if macro.get("futures_basis"):
        basis = macro["futures_basis"]
        # 算不出價差時欄位是 0；只送期貨價，避免模型把 0 讀成平水
        known = str(basis.get("state") or "unknown") != "unknown"
        out["futures_basis"] = pick(basis, FUTURES_FIELDS if known else ("contract_month", "futures_price", "asof_date"))
    out.update(pick(macro, ("usdtwd",)))
    if short:
        cited = [short[e] for e in (macro.get("evidence_id"), (macro.get("futures_basis") or {}).get("evidence_id"))
                 if e in short]
        if cited:
            out["evidence"] = ",".join(cited)
    return out


def live_review_variables(*, report: Mapping[str, Any], rows: Iterable[Mapping[str, Any]],
                          macro: Mapping[str, Any], news: Iterable[Any], now: dt.datetime) -> Dict[str, str]:
    """盤中檢討（intraday_live_review）的 prompt 變數；排程顧問與儀表板共用。"""
    from bot.news_fetcher import news_to_compact_text
    rows = [dict(r, news_titles="；".join(r.get("news_titles") or []), signals="；".join(map(str, r.get("signals") or [])))
            for r in rows]
    recent = within_hours(news, now, LIVE_NEWS_HOURS, lambda n: n.published_at)
    return {
        "asof_time": now.isoformat(timespec="seconds"),
        "original_brief": report.get("brief_md") or report.get("overall_brief") or "",
        "themes_json": dumps(report.get("themes") or []),
        "live_rows_json": dumps(rows_table(rows, LIVE_ROW_FIELDS)),
        "macro_json": dumps(macro_view(macro)),
        "news_text": news_to_compact_text(recent, max_chars=5000),
    }


def chips_view(chips: Sequence[Mapping[str, Any]], short: Mapping[str, str]) -> dict:
    """每日簡報的籌碼：先由程式挑出法人買賣超最大的標的，每檔只留最近幾天，合成一張表。

    ``short`` 是 evidence_id → 短代號。沒有法人資料的標的排在最後。
    """
    def size(row: Mapping[str, Any]) -> float:
        days = row["observations"][-CHIP_DAYS:]
        return max((abs(d["values"].get("foreign_net") or 0) + abs(d["values"].get("investment_trust_net") or 0)
                    for d in days), default=0)
    chosen = sorted(chips, key=size, reverse=True)[:CHIP_TICKERS]
    rows = [{"ticker": row["ticker"], "date": day["date"], **{k: int(round(v)) for k, v in day["values"].items()},
             "evidence": ",".join(short[e] for e in day["evidence_ids"])}
            for row in chosen for day in row["observations"][-CHIP_DAYS:]]
    metrics = sorted({k for row in rows for k in row} - {"ticker", "date", "evidence"})
    return {"units": "張; missing metrics are unavailable", "omitted_tickers": len(chips) - len(chosen),
            **table(rows, ("ticker", "date", *metrics, "evidence"))}


def consensus_view(top: Sequence[Mapping[str, Any]], short: Mapping[str, str]) -> dict:
    """ETF 共識股：每檔一列；持有的 ETF 只列權重最高的幾檔，寫成「代號 權重」。ETF 的日期與來源另成一張表。"""
    etfs: Dict[str, dict] = {}
    rows = []
    for stock in top:
        holders = sorted(stock["holdings"], key=lambda h: h["weight_pct"], reverse=True)
        for h in holders:
            etfs.setdefault(h["etf"], {"etf": h["etf"], "date": h["date"], "evidence": short[h["evidence_id"]]})
        rows.append({**{k: stock[k] for k in ("ticker", "name", "etf_count", "total_weight")},
                     "top_holders": ", ".join(f"{h['etf']} {rounded(h['weight_pct'])}" for h in holders[:CONSENSUS_HOLDERS])})
    return {"stocks": table(rows, ("ticker", "name", "etf_count", "total_weight", "top_holders")),
            "etf_sources": table(list(etfs.values()), ("etf", "date", "evidence"))}


def signals_table(signals: Sequence[Mapping[str, Any]], short: Mapping[str, str]) -> dict:
    """ETF 新建倉／加碼訊號：每個訊號一列，比較區間寫成「ETF 前日期→後日期」。"""
    rows = [{**pick(s, ("ticker", "name", "signal_type", "etf_count", "total_weight_delta", "note")),
             "windows": ", ".join(f"{w['etf']} {w['before']}→{w['after']}" for w in s["source_windows"]),
             "evidence": ",".join(dict.fromkeys(short[e] for w in s["source_windows"] for e in w["evidence_ids"]))}
            for s in signals]
    return table(rows, ("ticker", "name", "signal_type", "etf_count", "total_weight_delta", "note", "windows", "evidence"))


def grouped_exclusions(excluded: Iterable[Mapping[str, Any]]) -> List[dict]:
    """排除項目依原因合併，同一個原因只寫一次。"""
    reasons: Dict[str, List[str]] = {}
    for entry in excluded:
        reasons.setdefault(str(entry["reason"]), []).append(str(entry["component"]))
    return [{"component": "、".join(dict.fromkeys(names)), "reason": reason} for reason, names in reasons.items()]
