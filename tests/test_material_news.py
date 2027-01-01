"""全市場重大訊息收集與查詢（#133）。不連網：回應都是照 2026-12-23 實測格式寫的固定樣本。"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot import material_news as mn
from bot.utils import TW_TZ

NOW = dt.datetime(2026, 12, 23, 15, 10, tzinfo=TW_TZ)


def _realtime_row(code, name, date, clock, subject):
    return (f"<tr class='even'>\n<td>{code}</td>\n<td style='text-align:left !important;' nowrap>{name}</td>\n"
            f"<td style='text-align:left !important;'>{date}</td>\n<td style='text-align:left !important;'>{clock}</td>\n"
            f"<td style='text-align:left !important;'>{subject}</td>\n"
            "<td><input type='button' value='詳細資料' onclick=\"document.fm_t05sr01_1.SEQ_NO.value='1';"
            "openWindow(this.form ,'');\">\n</td></tr>\n")


def _realtime_page(*rows):
    return ("<html><body><form name='fm_t05sr01_1_1' action='/mops/web/ajax_t05sr01_1' method='post'>"
            "<table class='hasBorder'><tr class='tblHead'><th nowrap>公司代號</th><th nowrap>公司簡稱</th>"
            "<th nowrap>發言日期</th><th nowrap>發言時間</th><th nowrap>主旨</th><th nowrap>&nbsp;</th></tr>\n"
            + "".join(_realtime_row(*r) for r in rows) + "</table></form></body></html>")


def _daily_row(index, typek, date, clock, code, name, subject, clause="11", fact="20261222", text="1.事實發生日:115/12/22\n2.說明:測試"):
    compact = date.replace("/", "")
    return (f"<tr class='odd'>\n<td align=center>&nbsp;{date}</td><td align=center>&nbsp;{clock}</td>"
            f"<td align=center><pre>&nbsp;{code}</pre></td><td align=center>&nbsp;{name}</td>"
            f"<td style='text-align:left !important;'>&nbsp;{subject}</td><td>"
            f"<form action='/mops/web/ajax_t05st02' method='post' name='{typek}_fm{index}'>\n"
            f"<input type='hidden' name='pgname' value='t05st02'><input type='hidden' name='h{index}0' value='{name}'>"
            f"<input type='hidden' name='h{index}1' value='{code}'><input type='hidden' name='h{index}2' value='{compact}'>"
            f"<input type='hidden' name='h{index}3' value='{clock.replace(':', '')}'>"
            f"<input type='hidden' name='h{index}4' value='{subject}'><input type='hidden' name='h{index}5' value='1'>"
            f"<input type='hidden' name='h{index}6' value='{clause}'><input type='hidden' name='h{index}7' value='{fact}'>"
            f"<input type='hidden' name='h{index}8' value='{text}'><input type='button' value='詳細資料' "
            f"onclick='document.{typek}_fm{index}.TYPEK.value=\"{typek}\";openWindow(this.form ,\"\");'>\n</td>\n</form>\n</tr>\n")


def _daily_page(*rows):
    return ("<html><body><table class='noBorder'><tr><td class='reportName'>公司當日重大訊息之詳細內容</td></tr></table>"
            "<script>function popupWindow(){ win = window.open('/mops/web/ajax_t05st02','popup'); }</script><TABLE >"
            "<tr><th class='tblHead' nowrap>發言日期</th><th class='tblHead' nowrap>發言時間</th>"
            "<th class='tblHead' nowrap>公司代號</th><th class='tblHead' nowrap>公司名稱</th>"
            "<th class='tblHead' nowrap>主旨</th><th class='tblHead' nowrap></th></tr>\n"
            + "".join(_daily_row(i, *r) for i, r in enumerate(rows)) + "</TABLE></body></html>")


TWSE_ROWS = [
    {"出表日期": "1151223", "發言日期": "1151222", "發言時間": "62014", "公司代號": "2327", "公司名稱": "國巨*",
     "主旨 ": "本公司網路資安事件說明", "符合條款": "第26款", "事實發生日": "1151220", "說明": "1.事實發生日:115/12/20"},
    {"出表日期": "1151223", "發言日期": "1151222", "發言時間": "173005", "公司代號": "2330", "公司名稱": "台積電",
     "主旨 ": "代子公司公告取得設備", "符合條款": "第20款", "事實發生日": "1151222", "說明": "內容"},
]
TPEX_ROWS = [
    {"Date": "1151223", "發言日期": "1151222", "發言時間": "173225", "SecuritiesCompanyCode": "6725",
     "CompanyName": "矽科宏晟", "主旨": "公告本公司背書保證&#12198;額達\r\n標準", "符合條款": "第22款",
     "事實發生日": "1151222", "說明": "說明"},
]
DAILY_1222 = _daily_page(
    ("sii", "115/12/22", "06:20:14", "2327", "國巨*", "本公司網路資安事件說明", "26", "20261220"),
    ("sii", "115/12/22", "17:30:05", "2330", "台積電", "代子公司公告取得設備", "20"),
    ("otc", "115/12/22", "17:32:25", "6725", "矽科宏晟", "公告本公司背書保證⾦額達\n標準", "22"),
    ("rotc", "115/12/22", "20:03:28", "7610", "聯友金屬-創", "董事會決議減資"),
)
DAILY_1221 = _daily_page(("sii", "115/12/21", "17:35:23", "2330", "台積電", "公告董事會決議股利分派"))
REALTIME = _realtime_page(
    ("5364", "力麗店", "115/12/23", "15:02:52", "本公司受邀參加線上法人說明會"),
    ("2330", "台積電", "115/12/23", "09:41:07", "澄清媒體報導"),
)


class FakeSession:
    """照網址回固定樣本；responses 的值可以是位元組、(狀態碼, 位元組) 或例外。"""

    def __init__(self, **overrides):
        self.responses = {
            mn.URL_REALTIME: REALTIME.encode("utf-8"),
            mn.URL_TWSE_OPENAPI: json.dumps(TWSE_ROWS, ensure_ascii=False).encode("utf-8"),
            mn.URL_TPEX_OPENAPI: json.dumps(TPEX_ROWS, ensure_ascii=False).encode("utf-8"),
            "daily:22": DAILY_1222.encode("utf-8"),
            "daily:21": DAILY_1221.encode("utf-8"),
        }
        self.responses.update(overrides)
        self.calls = []

    def request(self, method, url, data=None, timeout=None):
        key = f"daily:{data['day']}" if url == mn.URL_MOPS_DAILY else url
        self.calls.append((method, key))
        value = self.responses.get(key, _daily_page().encode("utf-8"))
        if isinstance(value, Exception):
            raise value
        status, content = value if isinstance(value, tuple) else (200, value)
        return SimpleNamespace(status_code=status, content=content)


def _collect(root, session=None, **kwargs):
    kwargs.setdefault("mode", "full")
    kwargs.setdefault("gap_days", 2)
    return mn.collect(root, session=session or FakeSession(), now=kwargs.pop("now", NOW),
                      sleep=lambda seconds: None, **kwargs)


def _rows(root, sql="SELECT * FROM material_news ORDER BY announced_at", args=()):
    con = sqlite3.connect(root / "data" / "stock.db")
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, args)]
    finally:
        con.close()


# ---- 解析 --------------------------------------------------------------------

def test_parse_realtime_keeps_date_time_code_subject():
    items = mn.parse_realtime_html(REALTIME)
    assert [(i.ticker, i.announced_at, i.subject, i.company, i.market) for i in items] == [
        ("5364", "2026-12-23T15:02:52", "本公司受邀參加線上法人說明會", "力麗店", ""),
        ("2330", "2026-12-23T09:41:07", "澄清媒體報導", "台積電", ""),
    ]


def test_parse_openapi_handles_both_field_layouts_and_unpadded_time():
    twse = mn.parse_openapi(TWSE_ROWS, "twse")
    assert (twse[0].ticker, twse[0].announced_at, twse[0].market) == ("2327", "2026-12-22T06:20:14", "twse")
    assert (twse[0].clause, twse[0].fact_date) == ("第26款", "2026-12-20")
    tpex = mn.parse_openapi(TPEX_ROWS, "tpex")[0]
    assert (tpex.ticker, tpex.company, tpex.announced_at) == ("6725", "矽科宏晟", "2026-12-22T17:32:25")
    assert "&#" not in tpex.subject                      # HTML 字元參照還原成字
    assert mn.openapi_report_date(TWSE_ROWS) == mn.openapi_report_date(TPEX_ROWS) == "2026-12-23"


def test_parse_daily_reads_market_and_hidden_detail_fields():
    items = {i.ticker: i for i in mn.parse_daily_html(DAILY_1222)}
    assert items["6725"].market == "tpex" and items["7610"].market == "emerging"
    assert items["2327"].clause == "第26款" and items["2327"].fact_date == "2026-12-20"
    assert items["2327"].description.startswith("1.事實發生日") and "測試" in items["2327"].description


def test_same_announcement_has_the_same_key_across_sources():
    api = mn.parse_openapi(TPEX_ROWS, "tpex")[0]         # &#12198;（康熙部首）＋ \r\n
    page = next(i for i in mn.parse_daily_html(DAILY_1222) if i.ticker == "6725")
    assert api.subject != page.subject and api.key == page.key


@pytest.mark.parametrize("parser, page", [
    (mn.parse_realtime_html, "<html>FOR SECURITY REASONS, THIS PAGE CAN NOT BE ACCESSED</html>"),
    (mn.parse_realtime_html, "<html><body>系統維護中</body></html>"),
    (mn.parse_daily_html, "<html><body>系統維護中</body></html>"),
    (mn.parse_realtime_html, _realtime_page(("5364", "力麗店", "日期", "時間", "主旨"))),
])
def test_blocked_or_unexpected_pages_are_errors_not_empty_results(parser, page):
    with pytest.raises(mn.MaterialNewsError):
        parser(page)


def test_empty_pages_and_bad_openapi_payloads():
    assert mn.parse_realtime_html(_realtime_page()) == []          # 凌晨還沒有公告
    assert mn.parse_daily_html(_daily_page()) == []
    assert mn.parse_openapi([], "twse") == []
    with pytest.raises(mn.MaterialNewsError):
        mn.parse_openapi({"stat": "error"}, "twse")
    with pytest.raises(mn.MaterialNewsError):
        mn.parse_openapi([{"欄位改名": "x"}], "twse")


# ---- 收集 --------------------------------------------------------------------

def test_full_collection_stores_every_announcement_once(tmp_path: Path):
    result = _collect(tmp_path)
    assert result["status"] == "ok" and result["new"] == 7
    rows = _rows(tmp_path)
    assert len(rows) == 7 and len({(r["ticker"], r["announced_at"], r["subject_key"]) for r in rows}) == 7
    merged = next(r for r in rows if r["ticker"] == "6725")
    assert merged["sources"] == f"{mn.SOURCE_TPEX_OPENAPI},{mn.SOURCE_MOPS_DAILY}"
    assert merged["market"] == "tpex" and merged["announced_at"] == "2026-12-22T17:32:25"
    realtime = next(r for r in rows if r["ticker"] == "5364")
    assert (realtime["source"], realtime["market"], realtime["announced_date"]) == (mn.SOURCE_REALTIME, "", "2026-12-23")
    assert realtime["source_record_id"].startswith(f"source-doc:{mn.SOURCE_REALTIME}:")
    docs = {r["source"]: r["n"] for r in _rows(
        tmp_path, "SELECT source, COUNT(*) AS n FROM source_documents GROUP BY source")}
    assert docs == {mn.SOURCE_REALTIME: 1, mn.SOURCE_TWSE_OPENAPI: 1, mn.SOURCE_TPEX_OPENAPI: 1, mn.SOURCE_MOPS_DAILY: 2}
    status = mn.load_status(tmp_path)
    assert status["daily_done"] == ["2026-12-21", "2026-12-22"]
    assert status["sources"][mn.SOURCE_TWSE_OPENAPI]["report_date"] == "2026-12-23"
    assert status["sources"][mn.SOURCE_REALTIME]["latest_announced_at"] == "2026-12-23T15:02:52"


def test_repeated_collection_adds_no_rows_documents_or_requests_already_done(tmp_path: Path):
    _collect(tmp_path)
    before = (_rows(tmp_path), _rows(tmp_path, "SELECT document_id FROM source_documents ORDER BY 1"),
              _rows(tmp_path, "SELECT COUNT(*) AS n FROM ingestion_runs"))
    session = FakeSession()
    again = _collect(tmp_path, session, now=NOW + dt.timedelta(minutes=5))
    assert again["status"] == "ok" and again["new"] == 0
    assert session.calls == [("POST", mn.URL_REALTIME)]   # OpenAPI 今天這一版收過、兩天都補過：不再請求
    assert again["sources"][mn.SOURCE_TWSE_OPENAPI]["status"] == "skipped"
    after = (_rows(tmp_path), _rows(tmp_path, "SELECT document_id FROM source_documents ORDER BY 1"),
             _rows(tmp_path, "SELECT COUNT(*) AS n FROM ingestion_runs"))
    assert after == before


def test_later_source_fills_blank_fields_without_adding_a_row(tmp_path: Path):
    page = _realtime_page(("2330", "台積電", "115/12/22", "17:30:05", "代子公司公告取得設備"))
    _collect(tmp_path, FakeSession(**{mn.URL_REALTIME: page.encode("utf-8")}), mode="intraday",
             now=dt.datetime(2026, 12, 22, 17, 35, tzinfo=TW_TZ))
    first = _rows(tmp_path)
    assert len(first) == 1 and first[0]["market"] == "" and first[0]["description"] == ""
    _collect(tmp_path)
    row = next(r for r in _rows(tmp_path) if r["ticker"] == "2330" and r["announced_date"] == "2026-12-22")
    assert row["market"] == "twse" and row["description"] == "內容" and row["clause"] == "第20款"
    assert row["source"] == mn.SOURCE_REALTIME and row["first_seen_at"] == "2026-12-22T17:35:00+08:00"
    assert row["sources"].split(",") == [mn.SOURCE_REALTIME, mn.SOURCE_TWSE_OPENAPI, mn.SOURCE_MOPS_DAILY]
    assert len(_rows(tmp_path, "SELECT 1 FROM material_news WHERE ticker='2330' AND announced_date='2026-12-22'")) == 1


def test_one_failing_source_does_not_block_the_others(tmp_path: Path):
    session = FakeSession(**{mn.URL_REALTIME: (503, b"busy"), "daily:21": ConnectionError("reset")})
    result = _collect(tmp_path, session)
    assert result["status"] == "partial"
    assert result["sources"][mn.SOURCE_REALTIME] == {
        "status": "failed", "rows": 0, "new": 0, "updated": 0, "requests": 1, "error": "HTTP 503"}
    assert result["sources"][mn.SOURCE_MOPS_DAILY]["failed_dates"] == ["2026-12-21"]
    assert {r["ticker"] for r in _rows(tmp_path)} == {"2327", "2330", "6725", "7610"}
    status = mn.load_status(tmp_path)
    assert status["daily_done"] == ["2026-12-22"]         # 失敗的那天下一輪再補
    assert status["sources"][mn.SOURCE_REALTIME]["last_error"] == "HTTP 503"
    assert "last_ok_at" not in status["sources"][mn.SOURCE_REALTIME]
    retry = FakeSession()
    assert _collect(tmp_path, retry)["status"] == "ok"
    assert ("POST", "daily:21") in retry.calls and ("POST", "daily:22") not in retry.calls


def test_blocked_realtime_page_fails_and_writes_nothing(tmp_path: Path):
    blocked = "<html>FOR SECURITY REASONS, THIS PAGE CAN NOT BE ACCESSED</html>".encode("utf-8")
    result = _collect(tmp_path, FakeSession(**{mn.URL_REALTIME: blocked}), mode="intraday")
    assert result["status"] == "failed" and "安全性阻擋" in result["sources"][mn.SOURCE_REALTIME]["error"]
    assert _rows(tmp_path) == [] and _rows(tmp_path, "SELECT 1 FROM source_documents") == []


def test_deadline_stops_the_round_and_leaves_remaining_dates_for_later(tmp_path: Path, monkeypatch):
    clock = iter([0.0] + [1000.0] * 50)
    monkeypatch.setattr(mn.time, "monotonic", lambda: next(clock))
    session = FakeSession()
    result = _collect(tmp_path, session, mode="backfill", deadline_seconds=10,
                      start=dt.date(2026, 12, 21), end=dt.date(2026, 12, 22))
    assert result["status"] == "failed" and session.calls == []
    assert result["sources"][mn.SOURCE_MOPS_DAILY]["failed_dates"] == ["2026-12-21", "2026-12-22"]


def test_backfill_fetches_each_day_and_cli_exit_codes(tmp_path: Path, monkeypatch, capsys):
    pauses = []
    result = mn.collect(tmp_path, mode="backfill", session=FakeSession(), now=NOW, sleep=pauses.append,
                        start=dt.date(2026, 12, 21), end=dt.date(2026, 12, 23))
    assert result["sources"][mn.SOURCE_MOPS_DAILY]["requests"] == 3 and pauses == [mn.BACKFILL_PAUSE_SECONDS] * 2
    assert mn.load_status(tmp_path)["daily_done"] == ["2026-12-21", "2026-12-22"]   # 今天還沒過完，不算補過

    monkeypatch.setattr(mn, "_new_session", lambda: FakeSession(**{mn.URL_REALTIME: (500, b"x")}))
    assert mn.main(["--root", str(tmp_path), "--mode", "intraday"]) == 1
    # 失敗時最後一行要看得出哪個來源、什麼錯（排程器拿這行當通知裡的原因）
    assert capsys.readouterr().out.strip().splitlines()[-1] == f"沒收完：{mn.SOURCE_REALTIME} HTTP 500"
    monkeypatch.setattr(mn, "_new_session", lambda: FakeSession())
    assert mn.main(["--root", str(tmp_path), "--mode", "intraday"]) == 0
    capsys.readouterr()
    assert mn.main(["--root", str(tmp_path), "--query", "2330", "--at", "2026-12-23T10:00:00"]) == 0
    assert json.loads(capsys.readouterr().out)["has_news"] is True


# ---- 查詢 --------------------------------------------------------------------

def test_query_returns_news_since_previous_close_only(tmp_path: Path):
    _collect(tmp_path)
    check = mn.material_news_since_prev_close("2330", dt.datetime(2026, 12, 23, 10, 0), root=tmp_path)
    assert check.window_start == "2026-12-22T13:30:00" and check.as_of == "2026-12-23T10:00:00"
    assert check.has_news and [i["announced_at"] for i in check.items] == ["2026-12-23T09:41:07", "2026-12-22T17:30:05"]
    assert check.items[1]["market"] == "twse" and check.items[0]["subject"] == "澄清媒體報導"
    assert check.last_collected_at == "2026-12-23T15:10:00+08:00"
    # 09:41 的公告在 09:30 還不存在：回測不會偷看到未來
    early = mn.material_news_since_prev_close("2330", dt.datetime(2026, 12, 23, 9, 30), root=tmp_path)
    assert [i["announced_at"] for i in early.items] == ["2026-12-22T17:30:05"]
    # 12/22 06:20 的公告早於前一交易日收盤（12/22 13:30），12/23 盤中不算
    assert mn.material_news_since_prev_close("2327", dt.datetime(2026, 12, 23, 10, 0), root=tmp_path).has_news is False
    # 帶時區的時間先換成台灣時間
    utc = dt.datetime(2026, 12, 23, 2, 0, tzinfo=dt.timezone.utc)
    assert mn.material_news_since_prev_close("2330", utc, root=tmp_path).as_of == "2026-12-23T10:00:00"


def test_query_window_skips_weekends_and_given_holidays(tmp_path: Path):
    monday = dt.datetime(2026, 12, 28, 9, 5)
    assert mn.material_news_since_prev_close("2330", monday, root=tmp_path).window_start == "2026-12-25T13:30:00"
    check = mn.material_news_since_prev_close("2330", monday, root=tmp_path, holidays=[dt.date(2026, 12, 25)])
    assert check.window_start == "2026-12-24T13:30:00"
    assert (check.has_news, check.items, check.last_collected_at) == (False, [], "")   # 沒有資料庫：從沒收過


# ---- 排程、新鮮度、來源驗證 ----------------------------------------------------

def test_scheduler_registers_both_jobs_with_a_short_timeout(tmp_path: Path):
    from bot import scheduler
    from bot.config import Settings

    sch = scheduler.Scheduler(Settings(symbols=["2330"], _env_file=None), project_root=tmp_path, dry_run=True)
    jobs = {j.name: j for j in sch.jobs}
    intraday, full = jobs["material_news"], jobs["material_news_full"]
    assert (intraday.interval_min, intraday.window_start, intraday.window_end) == (5, dt.time(8, 30), dt.time(13, 35))
    assert intraday.module == full.module == "bot.material_news"
    assert intraday.extra_args[-2:] == ["--mode", "intraday"] and full.extra_args[-2:] == ["--mode", "full"]
    assert (full.interval_min, full.window_start, full.market_hours_only) == (60, None, False)
    assert scheduler.MATERIAL_NEWS_TIMEOUT_SECONDS < sch.settings.scheduler_job_timeout_seconds

    off = scheduler.Scheduler(Settings(symbols=["2330"], _env_file=None, scheduler_material_news_interval_min=0),
                              project_root=tmp_path, dry_run=True)
    assert not [j for j in off.jobs if j.name.startswith("material_news")]
    only = scheduler.Scheduler(Settings(symbols=["2330"], _env_file=None, scheduler_material_news_full_interval_min=0),
                               project_root=tmp_path, dry_run=True)
    assert [j.name for j in only.jobs if j.name.startswith("material_news")] == ["material_news"]


def test_freshness_check_states(tmp_path: Path):
    from bot.data_freshness import FAIL, INFO, OK, WARN, _material_news

    settings = SimpleNamespace(scheduler_material_news_interval_min=5, scheduler_material_news_full_interval_min=60)
    assert _material_news(tmp_path, NOW, SimpleNamespace(scheduler_material_news_interval_min=0)) == []
    assert _material_news(tmp_path, NOW, settings)[0]["status"] == INFO          # 沒有資料庫
    _collect(tmp_path)
    fresh = _material_news(tmp_path, NOW + dt.timedelta(minutes=20), settings)[0]
    assert fresh["status"] == OK and "最新 2026-12-23" in fresh["detail"] and "15:02" in fresh["detail"]
    # 盤後 4 小時沒有成功收集：警告
    idle = _material_news(tmp_path, NOW + dt.timedelta(hours=4), settings)[0]
    assert idle["status"] == WARN and "沒有成功" in idle["detail"]
    # 隔天盤中：最新公告落後一個工作日，而且即時來源超過 15 分鐘沒成功
    next_day = _material_news(tmp_path, dt.datetime(2026, 12, 24, 11, 0, tzinfo=TW_TZ), settings)[0]
    assert next_day["status"] == WARN and "落後 1 個工作日" in next_day["detail"] and "盤中上限 15 分鐘" in next_day["detail"]
    # 隔天 10 點前還不要求有當天的公告，只看有沒有在收
    mn._write_status(tmp_path, mn.load_status(tmp_path), {"mode": "intraday", "status": "ok", "sources": {
        mn.SOURCE_REALTIME: {"status": "ok", "rows": 0, "new": 0}}}, SimpleNamespace(
            stamp="2026-12-24T09:00:00+08:00", daily_done=[]))
    assert _material_news(tmp_path, dt.datetime(2026, 12, 24, 9, 5, tzinfo=TW_TZ), settings)[0]["status"] == OK
    stale = _material_news(tmp_path, dt.datetime(2026, 12, 29, 11, 0, tzinfo=TW_TZ), settings)[0]
    assert stale["status"] == FAIL and "落後 4 個工作日" in stale["detail"]

    empty = tmp_path / "empty"
    from bot.stock_db import StockDB
    StockDB.open(root=empty).close()
    assert _material_news(empty, NOW, settings)[0]["status"] == WARN             # 有資料庫但從沒收過


def test_validate_store_check_requires_recent_rows(tmp_path: Path, monkeypatch):
    from bot import utils, validate_sources as vs

    assert vs.check_material_news_store(tmp_path).error == "還沒有資料"
    _collect(tmp_path)
    monkeypatch.setattr(utils, "now_tw", lambda: NOW)
    ok = vs.check_material_news_store(tmp_path)
    assert ok.ok and ok.rows == 7 and ok.sample_date == "2026-12-23" and ok.details["weekday_lag"] == 0
    monkeypatch.setattr(utils, "now_tw", lambda: dt.datetime(2026, 12, 29, 9, 0, tzinfo=TW_TZ))
    late = vs.check_material_news_store(tmp_path)
    assert not late.ok and "落後 4 個工作日" in late.error
