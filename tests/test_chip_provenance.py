import datetime as dt
import json
from unittest.mock import Mock

from bot import chips_fetcher as chips
from bot.source_registry import SourceRegistry


def test_tpex_repeated_headers_use_net_columns_and_correct_units():
    fields = ["代號", "名稱"] + ["買進股數", "賣出股數", "買賣超股數"] * 7 + ["三大法人買賣超股數合計"]
    table = {"fields": fields, "data": [["3081", "聯亞"] + [str(n * 1000) for n in range(2, 25)]]}
    row = chips._parse_tpex_insti(table)["3081"]
    assert (row.foreign_net, row.investment_trust_net, row.dealer_net) == (10, 13, 22)
    table["fields"][5] = "unexpected"
    assert chips._parse_tpex_insti(table) == {}


def test_tpex_margin_uses_today_not_previous_balance():
    table = {"fields": ["代號", "名稱", "前資餘額(張)", "資餘額", "前券餘額(張)", "券餘額"],
             "data": [["3081", "聯亞", "900", "123", "800", "45"]]}
    assert chips._parse_tpex_margin(table) == {"3081": (123, 45)}


def test_twse_margin_expands_groups_without_reading_market_totals():
    data = {"tables": [
        {"fields": ["項目", "今日餘額"], "data": [["融資", "99999"]]},
        {"fields": ["代號", "名稱", "前日餘額", "今日餘額", "前日餘額", "今日餘額"],
         "groups": [{"title": "股票", "span": 2}, {"title": "融資", "span": 2}, {"title": "融券", "span": 2}],
         "data": [["2330", "台積電", "100", "120", "200", "210"]]},
    ]}
    assert chips._parse_margin(data) == {"2330": (120, 210)}


def test_empty_tpex_cache_retries_but_read_only_does_not(tmp_path, monkeypatch):
    day = dt.date(2026, 10, 14)
    path = chips._cache_path("tpex_margin", day, tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"fields": ["代號"], "data": []}), encoding="utf-8")
    table = {"fields": ["代號"], "data": [["3081"]]}
    payload = json.dumps({"tables": [table]}).encode()
    session = Mock()
    session.get.return_value.status_code = 200
    session.get.return_value.content = payload
    session.get.return_value.json.return_value = {"tables": [table]}
    monkeypatch.setattr(chips.time, "sleep", lambda _: None)
    assert chips._fetch_tpex_chip("tpex_margin", day, root=tmp_path, session=session, cache_only=True) is None
    session.get.assert_not_called()
    assert chips._fetch_tpex_chip("tpex_margin", day, root=tmp_path, session=session) == table
    assert chips.cached_chip_source_document_ids([day], root=tmp_path)
    # A matching source/ref/date must not endorse altered cache contents.
    path.write_text(json.dumps({**table, "data": [["wrong"]]}), encoding="utf-8")
    assert chips.cached_chip_source_document_ids([day], root=tmp_path) == []


def test_chip_source_rejects_tampered_raw(tmp_path):
    day = dt.date(2026, 10, 14)
    data = {"fields": ["代號"], "data": [["2330"]]}
    path = chips._cache_path("qfii_daily", day, tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    with SourceRegistry(tmp_path) as registry:
        row = registry.capture_document("chips_twse_qfii_daily", json.dumps(data).encode(), source_ref="qfii_daily:2026-10-14")
        assert chips.cached_chip_source_document_ids([day], root=tmp_path) == [row.document_id]
        chips.resolve_source_document_path(tmp_path, row).write_bytes(b"{}")
    assert chips.cached_chip_source_document_ids([day], root=tmp_path) == []


def test_empty_summary_has_unknown_date(tmp_path, monkeypatch):
    monkeypatch.setattr(chips, "fetch_daily_chips", lambda *a, **kw: {})
    monkeypatch.setattr(chips, "_fetch_endpoint", lambda *a, **kw: None)
    summary = chips.build_chip_summary("2330", root=tmp_path)
    assert summary.source_date_status == "unknown"
    assert summary.source_document_ids == []
    data = chips.summary_to_dict(summary)
    assert data["foreign_net"] is None
    assert data["margin_buy_change_pct"] is None


def test_twse_dealer_header_without_share_suffix():
    row = chips._parse_t86({"fields": ["證券代號", "證券名稱", "外資及陸資買賣超股數(不含外資自營商)",
                          "投信買賣超股數", "自營商買賣超"],
                          "data": [["2330", "台積電", "2000", "3000", "-4000"]]})["2330"]
    assert row.dealer_net == -4
    assert "dealer_net" in row.available_fields


def test_raw_registration_failure_does_not_publish_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(chips, "_capture_chip_response", lambda **kw: False)
    session = Mock()
    session.get.return_value.status_code = 200
    session.get.return_value.content = b"{}"
    session.get.return_value.json.return_value = {"fields": ["代號"], "data": [["2330"]]}
    assert chips._fetch_endpoint("qfii_daily", dt.date(2026, 10, 14), root=tmp_path, session=session) is None
    assert not chips._cache_path("qfii_daily", dt.date(2026, 10, 14), tmp_path).exists()


def test_chip_summary_counts_market_days_and_missing_dates(monkeypatch):
    import datetime as dt
    from bot import chips_fetcher as chips

    open_day = dt.date(2026, 11, 13)
    row = chips.ChipDailyRow(ticker="2330")
    monkeypatch.setattr(chips, "fetch_daily_chips",
                        lambda d, **kw: {"2330": row} if d == open_day else {})
    monkeypatch.setattr(chips, "_fetch_endpoint", lambda *a, **kw: None)
    summary = chips.build_chip_summary("2330", end_date=dt.date(2026, 11, 17), days=3)
    assert summary.market_days == 1
    assert summary.market_missing_dates == ["2026-11-16", "2026-11-17"]
    assert len(summary.rows) == 1


def test_no_data_reply_is_not_cached_and_not_a_warning(tmp_path, caplog):
    import logging

    def reply(payload):
        session = Mock()
        session.get.return_value.status_code = 200
        session.get.return_value.content = b"{}"
        session.get.return_value.json.return_value = payload
        return session

    day = dt.date(2026, 12, 24)
    log = logging.getLogger("t-chips")
    with caplog.at_level(logging.INFO, logger="t-chips"):
        assert chips._fetch_endpoint("qfii_daily", day, root=tmp_path, logger=log, session=reply(
            {"stat": "查詢日期大於可查詢最大日期，請重新查詢!", "total": 0})) is None
    assert not chips._cache_path("qfii_daily", day, tmp_path).exists()
    assert [r.levelname for r in caplog.records] == ["INFO"] and "沒有資料" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="t-chips"):  # 過去的日期 stat 是 OK 卻沒有內容：格式異常，照舊警告
        assert chips._fetch_endpoint("margin_balance", dt.date(2026, 12, 22), root=tmp_path, logger=log,
                                     session=reply({"stat": "OK"})) is None
    assert [r.levelname for r in caplog.records] == ["WARNING"] and "拒絕快取" in caplog.text


def test_twse_dealer_total_is_not_the_foreign_dealer_column():
    """2026-12-23 官方 T86 的 2330：「外資自營商」整欄是 0，自營商合計是 437,845 股。"""
    fields = ["證券代號", "證券名稱", "外陸資買進股數(不含外資自營商)", "外陸資賣出股數(不含外資自營商)",
              "外陸資買賣超股數(不含外資自營商)", "外資自營商買進股數", "外資自營商賣出股數", "外資自營商買賣超股數",
              "投信買進股數", "投信賣出股數", "投信買賣超股數", "自營商買賣超股數", "自營商買進股數(自行買賣)",
              "自營商賣出股數(自行買賣)", "自營商買賣超股數(自行買賣)", "自營商買進股數(避險)", "自營商賣出股數(避險)",
              "自營商買賣超股數(避險)", "三大法人買賣超股數"]
    data = ["2330", "台積電          ", "12,051,404", "15,462,247", "-3,410,843", "0", "0", "0", "383,272", "450,000",
            "-66,728", "437,845", "126,788", "425,025", "-298,237", "962,150", "226,068", "736,082", "-3,039,726"]
    row = chips._parse_t86({"fields": fields, "data": [data]})["2330"]
    assert (row.foreign_net, row.investment_trust_net, row.dealer_net) == (-3410.843, -66.728, 437.845)


def test_absent_ticker_needs_every_source_file_of_the_past_days(tmp_path, monkeypatch):
    """2026-12-25：4192、8084 不在官方檔案裡；但上櫃檔案沒抓到時，仍要當成缺資料重試。"""
    now = dt.datetime(2026, 12, 25, 0, 35)
    monkeypatch.setattr(chips, "now_tw", lambda: now)
    monkeypatch.setattr(chips, "_fetch_endpoint", lambda *a, **kw: None)
    monkeypatch.setattr(chips, "fetch_daily_chips",
                        lambda d, **kw: {"2330": chips.ChipDailyRow(ticker="2330")} if d.day < 25 else {})
    for day in (23, 24):
        for name in ("qfii_daily", "margin_balance", "tpex_insti", "tpex_margin"):
            path = chips._cache_path(name, dt.date(2026, 12, day), tmp_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}", encoding="utf-8")

    def absent(ticker):
        return chips.build_chip_summary(ticker, end_date=now.date(), days=3, root=tmp_path).absent_from_sources

    assert absent("8084") and not absent("2330")
    chips._cache_path("tpex_insti", dt.date(2026, 12, 24), tmp_path).unlink()
    assert not absent("8084")
