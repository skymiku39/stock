"""#62 集保戶股權分散表：解析、拒收、不重複寫入、摘要。不連網。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from bot import shareholding as sh
from bot.stock_db import StockDB

HEADER = "資料日期,證券代號,持股分級,人數,股數,占集保庫存數比例%"


def _levels(symbol, date="20261204", *, big=600_000, diff=0, drop=None):
    """15 級各 1,000 股，只有第 12、15 級較大；回傳 17 列。"""
    shares = {n: 1000 for n in range(1, 16)}
    shares[12] = big
    shares[15] = 2 * big
    total = sum(shares.values()) - diff
    rows = []
    for n in range(1, 18):
        if n == drop:
            continue
        value = shares.get(n, diff if n == 16 else total)
        rows.append(f"{date},{symbol}  ,{n},{n},{value},{100 * value / total:.2f}")
    return rows


def _csv(symbols=("2002", "2845"), date="20261204", **kw):
    lines = [HEADER]
    for s in symbols:
        lines += _levels(s, date, **kw.get(s, {}))
    return ("﻿" + "\n".join(lines) + "\n").encode("utf-8")


@pytest.fixture(autouse=True)
def _small(monkeypatch):
    monkeypatch.setattr(sh, "MIN_SYMBOLS", 1)


def test_parse_trims_symbol_and_checks_totals():
    parsed = sh.parse_csv(_csv())
    assert parsed["data_date"] == "2026-12-04" and parsed["rejected"] == []
    assert len(parsed["rows"]) == 34 and {r["symbol"] for r in parsed["rows"]} == {"2002", "2845"}


def test_symbol_with_bad_totals_or_missing_level_is_rejected_alone():
    content = _csv(("2002", "2845", "2603"), **{"2845": {"drop": 7}})
    lines = content.decode("utf-8-sig").splitlines()
    # 2603 的第 17 級改成不等於合計
    lines = [l.replace(l.split(",")[4], "1", 1) if l.startswith("20261204,2603  ,17,") else l for l in lines]
    parsed = sh.parse_csv("\n".join(lines).encode("utf-8"))
    assert {r["symbol"] for r in parsed["rows"]} == {"2002"}
    assert [r["symbol"] for r in parsed["rejected"]] == ["2603", "2845"]


def test_difference_level_is_subtracted():
    parsed = sh.parse_csv(_csv(("2002",), **{"2002": {"diff": 500}}))
    assert parsed["rejected"] == [] and len(parsed["rows"]) == 17


@pytest.mark.parametrize("content, message", [
    ("資料日期,代號,持股分級,人數,股數,占比\n".encode("utf-8"), "表頭"),
    (f"{HEADER}\n20261204,2002,1,1,1\n".encode("utf-8"), "欄數"),
    (f"{HEADER}\n20261204,2002,18,1,1,1.0\n".encode("utf-8"), "1～17"),
    (f"{HEADER}\n2026-12-04,2002,1,1,1,1.0\n".encode("utf-8"), "日期"),
    (f"{HEADER}\n20261204,2002,1,x,1,1.0\n".encode("utf-8"), "整數"),
])
def test_malformed_file_is_rejected(content, message):
    with pytest.raises(ValueError, match=message):
        sh.parse_csv(content)


def test_two_dates_or_too_few_symbols_rejected(monkeypatch):
    mixed = _csv(("2002",)) + "\n".join(_levels("2845", "20261127")).encode("utf-8")
    with pytest.raises(ValueError, match="只有一個"):
        sh.parse_csv(mixed)
    monkeypatch.setattr(sh, "MIN_SYMBOLS", 3)
    with pytest.raises(ValueError, match="不完整"):
        sh.parse_csv(_csv())


def test_collect_registers_once_and_does_not_duplicate(tmp_path: Path):
    calls = []

    def fetch(url):
        calls.append(url)
        return _csv()
    first = sh.collect(tmp_path, fetch=fetch)
    second = sh.collect(tmp_path, fetch=fetch)
    assert first["saved"] == 34 and first["readback"] == 34
    assert second["saved"] == 0 and len(calls) == 2
    db = StockDB.open(root=tmp_path)
    try:
        assert db.conn.execute("SELECT COUNT(*) FROM shareholding_distribution").fetchone()[0] == 34
        docs = db.conn.execute("SELECT source, as_of FROM source_documents").fetchall()
        assert [tuple(d) for d in docs] == [("tdcc_shareholding", "2026-12-04")]
        ids = {r[0] for r in db.conn.execute("SELECT source_record_id FROM shareholding_distribution")}
        assert ids == {first["source_record_id"]}
    finally:
        db.close()


def test_collect_rejects_malformed_without_registering(tmp_path: Path):
    with pytest.raises(ValueError):
        sh.collect(tmp_path, fetch=lambda url: b"<html>error</html>")
    db = StockDB.open(root=tmp_path)
    try:
        assert db.conn.execute("SELECT COUNT(*) FROM source_documents").fetchone()[0] == 0
    finally:
        db.close()


def test_import_cache_and_summary_with_change(tmp_path: Path):
    folder = tmp_path / "data/chip_distribution"
    folder.mkdir(parents=True)
    older = sh.parse_csv(_csv(("2002",), "20261127", **{"2002": {"big": 300_000}}))
    items = [dict(zip(sh.HEADER, [r["data_date"].replace("-", ""), r["symbol"], str(r["level"]),
                                  str(r["holders"]), str(r["shares"]), str(r["pct"])]))
             for r in older["rows"]]
    (folder / "raw_2026-11-28.json").write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
    assert sh.import_cache(tmp_path)[0]["saved"] == 17
    assert sh.import_cache(tmp_path)[0]["saved"] == 0
    sh.collect(tmp_path, fetch=lambda url: _csv(("2002",)))
    db = StockDB.open(root=tmp_path)
    try:
        item = sh.summary(db, "2002")
        total = 13 * 1000 + 600_000 + 1_200_000
        assert item["data_date"] == "2026-12-04" and item["prev_date"] == "2026-11-27"
        assert item["holders"] == 17 and item["shares"] == total
        assert item["pct_1000"] == round(100 * 1_200_000 / total, 4)
        assert item["pct_400"] == round(100 * 1_802_000 / total, 4)   # 12～15 級
        assert item["pct_1000_change"] > 0
        assert sh.summary(db, "2002", "2026-11-30")["data_date"] == "2026-11-27"
        assert sh.summary(db, "9999") is None
        out = sh.report(db, ["2002", "9999"])
        assert out["with_data"] == 1 and out["missing"] == ["9999"]
        assert out["distribution"]["holders"]["p50"] == 17
    finally:
        db.close()


def test_validate_sources_check(tmp_path: Path):
    from bot.validate_sources import check_shareholding
    assert check_shareholding(tmp_path).error == "還沒有資料"
    sh.collect(tmp_path, fetch=lambda url: _csv())
    result = check_shareholding(tmp_path)
    assert result.ok and result.rows == 2 and result.sample_date == "2026-12-04"


# ---- #62 後續：集保網站歷史回補 ----

def _web_page(date="2026-11-27", *, big=600_000, band15="1,000,001以上", total_shift=0, adjust=0, rows=None):
    roc = f"{int(date[:4]) - 1911}年{date[5:7]}月{date[8:10]}日"
    shares = {n: 1000 for n in range(1, 16)}
    shares[12], shares[15] = big, 2 * big
    total = sum(shares.values()) + adjust + total_shift
    if rows is None:
        rows = [(n, sh.WEB_BANDS[n - 1] if n < 15 else band15, n, shares[n], f"{100 * shares[n] / total:.2f}")
                for n in range(1, 16)]
        if adjust:
            rows.append((16, "差異數調整（說明4）", "", adjust, "-0.00"))
        rows.append((len(rows) + 1, "合　計", 120, total, "100.00"))
    fmt = (lambda v: f"{v:,}" if isinstance(v, int) else v)
    body = "".join(f"<tr><td>{a}</td><td>{b}</td><td>{fmt(c)}</td><td>{fmt(d)}</td><td>{e}</td></tr>"
                   for a, b, c, d, e in rows)
    return (f"<html><body><label>資料日期</label><span>資料日期：{roc}</span>"
            f"<table class='table'><tr><th>序</th></tr>{body}</table></body></html>")


NO_DATA = "<html><body><table class='table'><tr></tr><tr><td>查無此資料</td></tr></table></body></html>"


def test_parse_web_page_levels_and_total():
    rows = sh.parse_web_page(_web_page(), "2002", "2026-11-27")
    assert [r["level"] for r in rows] == list(range(1, 18))
    assert rows[15] == dict(rows[15], holders=0, shares=0)
    assert rows[-1]["holders"] == 120 and rows[-1]["shares"] == 13_000 + 1_800_000
    assert rows[14]["shares"] == 1_200_000 and {r["data_date"] for r in rows} == {"2026-11-27"}
    assert sh.parse_web_page(NO_DATA, "2002", "2026-11-27") is None
    # 差異數調整：網站寫 -998（加上去），存成開放資料的 +998（減掉）
    adjusted = sh.parse_web_page(_web_page(adjust=-998), "2002", "2026-11-27")
    assert adjusted[15]["level"] == 16 and adjusted[15]["shares"] == 998 and adjusted[15]["holders"] == 0
    assert adjusted[-1]["shares"] == 13_000 + 1_800_000 - 998


@pytest.mark.parametrize("page, message", [
    (_web_page("2026-11-20"), "頁面是 2026-11-20"),
    (_web_page(band15="1,000,001-9"), "級距"),
    (_web_page(total_shift=5), "≠ 合計"),
    ("<html><table class='table'><tr><td>1</td></tr></table></html>", "資料日期"),
])
def test_parse_web_page_rejects(page, message):
    with pytest.raises(ValueError, match=message):
        sh.parse_web_page(page, "2002", "2026-11-27")


class _FakeWeb:
    def __init__(self, pages, dates):
        self.pages, self._dates, self.calls = pages, dates, []

    def dates(self):
        return self._dates

    def query(self, symbol, day):
        self.calls.append((symbol, day))
        page = self.pages.get((symbol, day), NO_DATA)
        if isinstance(page, Exception):
            raise page
        return page


def test_backfill_web_saves_older_weeks_only_and_resumes(tmp_path: Path):
    sh.collect(tmp_path, fetch=lambda url: _csv(("2002", "2845")))        # 2026-12-04 全市場
    dates = ["2026-12-11", "2026-12-04", "2026-11-27", "2026-11-20"]       # 網站新到舊
    pages = {("2002", "2026-11-27"): _web_page("2026-11-27"),
             ("2002", "2026-11-20"): _web_page("2026-11-20", big=300_000),
             ("2845", "2026-11-27"): RuntimeError("timeout")}
    web = _FakeWeb(pages, dates)
    status = tmp_path / "status.json"
    out = sh.backfill_web(tmp_path, ["2002", "2845"], client=web, status_path=status)
    # 只查比最新全市場週（12-04）早的週，12-11 不查
    assert sorted(web.calls) == [("2002", "2026-11-20"), ("2002", "2026-11-27"),
                                 ("2845", "2026-11-20"), ("2845", "2026-11-27")]
    assert out["weeks_saved"] == 2 and out["rows_saved"] == 34 and out["no_data"] == 1
    assert out["error_count"] == 1 and out["errors"][0]["symbol"] == "2845"
    assert json.loads(status.read_text(encoding="utf-8"))["done"] == 2
    db = StockDB.open(root=tmp_path)
    try:
        levels = [r[0] for r in db.conn.execute(
            "SELECT level FROM shareholding_distribution WHERE symbol='2002' AND data_date='2026-11-27' "
            "AND quality_status='web' ORDER BY level")]
        assert levels == list(range(1, 18))
        docs = db.conn.execute("SELECT source FROM source_documents WHERE source=?", (sh.WEB_SOURCE,)).fetchall()
        assert len(docs) == 1
        item = sh.summary(db, "2002", "2026-11-30")
        assert item["data_date"] == "2026-11-27" and item["prev_date"] == "2026-11-20"
        assert item["pct_1000"] == round(100 * 1_200_000 / 1_813_000, 4)
    finally:
        db.close()
    # 重跑：已存的週不再查，失敗的週再查一次
    web2 = _FakeWeb({("2845", "2026-11-27"): _web_page("2026-11-27")}, dates)
    out2 = sh.backfill_web(tmp_path, ["2002", "2845"], client=web2)
    assert sorted(web2.calls) == [("2845", "2026-11-20"), ("2845", "2026-11-27")]
    assert out2["weeks_saved"] == 1 and out2["error_count"] == 0


def test_partial_web_week_does_not_block_full_market_collect(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(sh, "MIN_SYMBOLS", 2)
    sh.collect(tmp_path, fetch=lambda url: _csv(("2002", "2845")))
    web = _FakeWeb({("2002", "2026-11-27"): _web_page("2026-11-27")}, ["2026-12-04", "2026-11-27"])
    sh.backfill_web(tmp_path, ["2002"], client=web)
    db = StockDB.open(root=tmp_path)
    try:
        assert sh.stored_dates(db) == ["2026-12-04"]      # 只有 1 檔的 11-27 不算全市場週
    finally:
        db.close()
