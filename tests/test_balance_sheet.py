"""#69 季報的資產負債表與現金流量：解析、拒收、不重複寫入、近四季現金流、涵蓋情形。不連網。"""
from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from bot import balance_sheet as bs
from bot.stock_db import StockDB

GENERAL = ["公司代號", "公司名稱", "流動資產", "非流動資產", "資產總計", "流動負債", "非流動負債", "負債總計", "股本",
           "資本公積", "保留盈餘", "歸屬於母公司業主之權益合計", "非控制權益", "權益總計", "每股參考淨值"]
BANK = ["公司代號", "公司名稱", "現金及約當現金", "資產總額", "負債總額", "股本", "歸屬於母公司業主之權益",
        "權益總額", "每股參考淨值"]
CASH = ["公司代號", "公司名稱", "營業活動之淨現金流入（流出）", "投資活動之淨現金流入（流出）",
        "籌資活動之淨現金流入（流出）", "匯率變動對現金及約當現金之影響", "本期現金及約當現金增加（減少）數",
        "期初現金及約當現金餘額", "期末現金及約當現金餘額"]
QUARTER = {1: "第一季", 2: "第二季", 3: "第三季", 4: "第四季"}


def _table(headers, rows) -> str:
    head = "".join(f"<th>{h}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{v}</td>" for v in r) + "</tr>" for r in rows)
    return f"<table class='hasBorder'><tr>{head}</tr>{body}</table>"


def _page(market: str, quarter: int, tables: str, unit: str = "單位：新台幣仟元") -> bytes:
    label = {"sii": "上市", "otc": "上櫃"}[market]
    return f"<html><body><h2>{label}公司{QUARTER[quarter]}資料</h2><p>{unit}</p>{tables}</body></html>".encode()


def balance_page(market="sii", quarter=3, scale=1, extra=()) -> bytes:
    general = [["2002", "中鋼", f"{199_828 * scale:,}", "482,610", f"{682_438 * scale:,}", "162,688", "183,459",
                f"{346_147 * scale:,}", "157,731", "41,261", "109,654", "297,981", "38,310",
                f"{336_291 * scale:,}", "19.74"], *extra]
    bank = [["2845", "遠東銀", "5,768", "956,222", "883,961", "49,234", "72,261", "72,261", "14.68"]]
    return _page(market, quarter, _table(BANK, bank) + _table(GENERAL, general))


def cash_page(market="sii", quarter=3, operating="17,978", symbols=("2002", "2845")) -> bytes:
    rows = [[s, "x", operating, "-2,943", "-8,692", "1,252", "7,594", "16,818", "24,413"] for s in symbols]
    return _page(market, quarter, _table(CASH, rows))


class FakeResponse:
    status_code = 200

    def __init__(self, content: bytes):
        self.content = content

    def raise_for_status(self):
        return None


class FakeSession:
    def __init__(self, pages=None, fail=()):
        self.calls, self.pages, self.fail = [], pages or {}, set(fail)

    def post(self, url, data=None, timeout=None):
        endpoint = "balance" if bs.BALANCE_ENDPOINT in url else "cashflow"
        market, quarter, year = data["TYPEK"], int(data["season"]), int(data["year"]) + 1911
        self.calls.append((endpoint, market, f"{year}Q{quarter}"))
        if (endpoint, market) in self.fail:
            import requests
            raise requests.ConnectionError("連線失敗")
        custom = self.pages.get((endpoint, f"{year}Q{quarter}"))
        if custom is not None:
            content = custom(market, quarter)
        else:
            content = balance_page(market, quarter) if endpoint == "balance" else cash_page(market, quarter)
        if market == "otc":                      # 上櫃用另一組代號，代號不會跨市場重複
            content = content.replace(b"2002", b"6488").replace(b"2845", b"5820")
        return FakeResponse(content)


@pytest.fixture(autouse=True)
def small_files_are_allowed(monkeypatch):
    monkeypatch.setattr(bs, "MIN_COMPANIES", 2)


def _collect(root, periods, session, **kw):
    return bs.collect(root, periods, session=session, delay_seconds=0, retries=0, sleep=lambda s: None, **kw)


def test_parse_general_and_financial_tables():
    rows = {r["symbol"]: r for r in bs.balance_rows(balance_page(), 2026, 3, "sii")}
    steel, bank = rows["2002"], rows["2845"]
    assert (steel["statement_type"], steel["total_assets"], steel["current_liabilities"], steel["bvps"]) == (
        "general", 682438.0, 162688.0, 19.74)
    assert steel["debt_ratio"] == round(346147 / 682438 * 100, 2)
    assert (bank["statement_type"], bank["current_assets"], bank["parent_equity"], bank["debt_ratio"]) == (
        "financial", None, 72261.0, 92.44)                      # 金融業沒有流動資產；合計欄叫「總額」
    cash = {r["symbol"]: r for r in bs.cashflow_rows(cash_page(), 2026, 3, "sii")}
    assert cash["2002"] == {"symbol": "2002", "operating_cash_flow": 17978.0, "investing_cash_flow": -2943.0,
                            "financing_cash_flow": -8692.0, "cash_end": 24413.0}


def test_rejects_bad_pages(monkeypatch):
    with pytest.raises(ValueError, match="市場或季別"):
        bs.balance_rows(balance_page("otc", 3), 2026, 3, "sii")
    with pytest.raises(ValueError, match="市場或季別"):
        bs.cashflow_rows(cash_page("sii", 2), 2026, 3, "sii")
    with pytest.raises(ValueError, match="單位"):
        bs.balance_rows(_page("sii", 3, _table(GENERAL, []), unit="單位：元"), 2026, 3, "sii")
    broken = ["1101", "台泥", "1", "1", "100", "1", "1", "60", "1", "1", "1", "30", "0", "30", "10.00"]
    with pytest.raises(ValueError, match="資產 ≠ 負債"):
        bs.balance_rows(balance_page(extra=[broken]), 2026, 3, "sii")
    with pytest.raises(ValueError, match="重複"):
        bs.balance_rows(_page("sii", 3, _table(BANK, [["2845", "a", "1", "10", "6", "1", "4", "4", "1"]] * 2)),
                        2026, 3, "sii")
    with pytest.raises(ValueError, match="缺欄位"):
        bs.balance_rows(_page("sii", 3, _table(["公司代號", "公司名稱", "資產總計"], [["1101", "a", "1"],
                                                                                 ["1102", "b", "1"]])), 2026, 3, "sii")
    with pytest.raises(ValueError, match="列寬"):
        bs.cashflow_rows(_page("sii", 3, _table(CASH, [["2002", "x", "1"], ["2845", "y", "1"]])), 2026, 3, "sii")
    monkeypatch.setattr(bs, "MIN_COMPANIES", 500)
    with pytest.raises(ValueError, match="不完整"):
        bs.balance_rows(balance_page(), 2026, 3, "sii")


def test_periods():
    assert bs.periods_between("2025Q3", "2026Q2") == ["2025Q3", "2025Q4", "2026Q1", "2026Q2"]
    with pytest.raises(ValueError):
        bs.periods_between("2026Q2", "2025Q3")
    with pytest.raises(ValueError):
        bs.parse_period("2026-Q2")


def test_collect_stores_once_and_keeps_existing_rows(tmp_path: Path):
    session = FakeSession()
    first = _collect(tmp_path, ["2026Q3"], session, markets=("sii",))
    assert first["status"] == "ok" and first["saved"] == 2 and len(session.calls) == 2
    again = _collect(tmp_path, ["2026Q3"], session, markets=("sii",))
    assert again["skipped"] == ["2026Q3:sii"] and len(session.calls) == 2           # 已有就不連線
    # refresh：重新下載，數字變了也不覆寫既有列，只補新出現的公司
    late = ["1101", "台泥", "1", "1", "100", "1", "1", "60", "1", "1", "1", "40", "0", "40", "10.00"]
    changed = FakeSession(pages={("balance", "2026Q3"): lambda m, q: balance_page(m, q, scale=2, extra=[late]),
                                 ("cashflow", "2026Q3"): lambda m, q: cash_page(m, q, symbols=("2002", "2845"))})
    third = _collect(tmp_path, ["2026Q3"], changed, markets=("sii",), refresh=True)
    assert third["saved"] == 1 and third["without_cashflow"] == {"2026Q3:sii": 1}
    db = StockDB.open(root=tmp_path)
    try:
        rows = {r["symbol"]: dict(r) for r in db.conn.execute("SELECT * FROM quarterly_balance")}
        assert rows["2002"]["total_assets"] == 682438.0 and rows["2002"]["operating_cash_flow"] == 17978.0
        assert rows["2002"]["source_record_id"] and rows["2002"]["cashflow_source_record_id"]
        assert rows["1101"]["operating_cash_flow"] is None and rows["1101"]["cashflow_source_record_id"] == ""
        sources = sorted({r[0] for r in db.conn.execute("SELECT source FROM source_documents")})
        assert sources == ["quarterly_balance_history_sii", "quarterly_cashflow_history_sii"]
    finally:
        db.close()


def test_one_failed_market_writes_nothing_for_it(tmp_path: Path):
    session = FakeSession(fail={("cashflow", "otc")})
    out = _collect(tmp_path, ["2026Q3"], session)
    assert out["status"] == "partial" and out["saved_by"] == {"2026Q3:sii": 2}
    assert out["errors"][0]["market"] == "otc"
    db = StockDB.open(root=tmp_path)
    try:                                           # 上櫃的資產負債表抓到了，但現金流量失敗 → 整個市場不寫
        assert db.conn.execute("SELECT COUNT(*) FROM quarterly_balance WHERE market='otc'").fetchone()[0] == 0
    finally:
        db.close()
    with pytest.raises(ValueError, match="不完整"):
        bs.collect_latest(tmp_path, today=dt.date(2026, 12, 10), session=FakeSession(fail={("cashflow", "otc")}),
                          delay_seconds=0, retries=0, sleep=lambda s: None)


def test_collect_latest_uses_the_latest_known_quarter(tmp_path: Path):
    session = FakeSession()
    out = bs.collect_latest(tmp_path, today=dt.date(2026, 11, 14), session=session, delay_seconds=0, retries=0,
                            sleep=lambda s: None)
    assert out["period"] == "2026Q2" and {c[2] for c in session.calls} == {"2026Q2"}     # Q3 要 11-15 才算知道
    out = bs.collect_latest(tmp_path, today=dt.date(2026, 11, 15), session=session, delay_seconds=0, retries=0,
                            sleep=lambda s: None)
    assert out["period"] == "2026Q3" and out["saved"] == 4


def test_snapshot_ttm_cash_flow_and_coverage(tmp_path: Path):
    pages = {("cashflow", "2026Q3"): lambda m, q: cash_page(m, q, operating="300"),
             ("cashflow", "2025Q4"): lambda m, q: cash_page(m, q, operating="1,000"),
             ("cashflow", "2025Q3"): lambda m, q: cash_page(m, q, operating="700")}
    _collect(tmp_path, ["2025Q3", "2025Q4", "2026Q3"], FakeSession(pages=pages), markets=("sii",))
    db = StockDB.open(root=tmp_path)
    try:
        snap = bs.snapshot(db, ["2002", "2845", "9999"], "2026Q3")
        assert set(snap) == {"2002", "2845"}
        assert snap["2002"]["bvps"] == 19.74 and snap["2002"]["operating_cash_flow_ttm"] == 600.0   # 300+1000−700
        assert snap["2845"]["statement_type"] == "financial"
        q4 = bs.snapshot(db, ["2002"], "2025Q4")["2002"]
        assert q4["operating_cash_flow_ttm"] == 1000.0                                        # Q4 累計就是全年
        db.conn.execute("DELETE FROM quarterly_balance WHERE period='2025Q4' AND symbol='2002'")
        short = bs.snapshot(db, ["2002"], "2026Q3")["2002"]
        assert short["operating_cash_flow_ttm"] is None and short["operating_cash_flow_missing"] == ["2025Q4"]
        cov = bs.coverage(db, ["2002", "2845", "9999"], ["2025Q3", "2025Q4", "2026Q3"])
        assert cov["complete"] == 1 and cov["partial"] == {"2002": 2} and cov["none"] == ["9999"]
    finally:
        db.close()


def test_freshness_validate_and_daily_step(tmp_path: Path, monkeypatch):
    from bot import daily_collection as collection
    from bot import data_freshness as fresh
    from bot.validate_sources import check_balance_sheet
    tz = dt.timezone(dt.timedelta(hours=8))
    (tmp_path / "data").mkdir()
    StockDB.open(root=tmp_path).close()
    now = dt.datetime(2026, 12, 10, 18, tzinfo=tz)
    assert fresh._balance_sheet(tmp_path, now)["status"] == "warn"
    assert check_balance_sheet(tmp_path).error == "還沒有資料"
    _collect(tmp_path, ["2026Q2"], FakeSession(), markets=("sii",))
    assert "應該已有 2026Q3" in fresh._balance_sheet(tmp_path, now)["detail"]
    _collect(tmp_path, ["2026Q3"], FakeSession(), markets=("sii",))
    assert fresh._balance_sheet(tmp_path, now)["status"] == "ok"
    result = check_balance_sheet(tmp_path)
    assert result.ok and result.rows == 2 and result.details == {"broken_equation": 0, "without_cashflow": 0}
    seen = []
    monkeypatch.setattr(bs, "collect_latest", lambda root: seen.append(root) or {"status": "ok"})
    assert "balance_sheet" in collection.ONCE_A_DAY
    assert collection.collect_balance_sheet(tmp_path) == {"status": "ok"} and seen == [tmp_path]
