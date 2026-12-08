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
