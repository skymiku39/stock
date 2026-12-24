import datetime as dt
import json
from types import SimpleNamespace

from bot import rss_archive


def _feed(name):
    return SimpleNamespace(name=name, url="https://example.test/" + name, region="tw", lang="zh", stance="")


def _xml(*entries):
    body = "".join(f"<item><title>{t}</title><link>{u}</link><pubDate>{p}</pubDate></item>" for t, u, p in entries)
    return f"<rss><channel>{body}</channel></rss>".encode()


def test_archive_accumulates_dedupes_skips_old_and_resumes_after_budget(tmp_path, monkeypatch):
    clock = [dt.datetime(2026, 11, 17, 10, tzinfo=dt.timezone(dt.timedelta(hours=8)))]
    monkeypatch.setattr(rss_archive, "now_tw", lambda: clock[0])
    feeds = [_feed("a"), _feed("b"), _feed("c")]
    today, old = "Tue, 17 Nov 2026 01:00:00 GMT", "Sun, 01 Nov 2026 01:00:00 GMT"
    pages = {"a": _xml(("A1", "https://x.test/1", today), ("舊聞", "https://x.test/old", old)),
             "b": None, "c": _xml(("C1", "https://x.test/3", today), ("重複", "https://x.test/1", today))}
    calls = []
    def loader(feed, **kw):
        calls.append(feed.name)
        content = pages[feed.name]
        return content, "doc-" + feed.name, "ok" if content else "unavailable: HTTP 503"
    # 預算 0：一個來源都不抓，但仍寫出檔案並保留游標。
    first = rss_archive.collect_rss_archive(tmp_path, feeds=feeds, budget=0, loader=loader, session=object())
    assert first["feeds_visited"] == 0 and first["status"] == "failed" and not calls
    done = rss_archive.collect_rss_archive(tmp_path, feeds=feeds, budget=60, loader=loader, session=object())
    assert calls == ["a", "b", "c"] and done["status"] == "ok"
    assert done["total_items"] == 2 and done["new_items"] == 2 and done["today_items"] == 2
    assert done["feeds_ok"] == 2 and done["feeds_failed"] == ["b"]
    saved = json.loads(rss_archive.archive_path(tmp_path, "2026-11-17").read_text(encoding="utf-8"))
    assert [i["title"] for i in saved["items"]] == ["A1", "C1"]
    assert saved["items"][0]["feed"] == "a" and saved["items"][0]["source_document_id"] == "doc-a"
    # 後續新文章併入既有清單；來源恢復後狀態更新。
    pages["b"] = _xml(("B1", "https://x.test/2", today))
    again = rss_archive.collect_rss_archive(tmp_path, feeds=feeds, budget=60, loader=loader, session=object())
    assert again["new_items"] == 1 and again["total_items"] == 3 and again["feeds_failed"] == []
    # 換日另開新檔。
    clock[0] += dt.timedelta(days=1)
    assert rss_archive.collect_rss_archive(tmp_path, feeds=feeds, budget=0, loader=loader,
                                           session=object())["date"] == "2026-11-18"


def test_disabled_feeds_are_not_fetched_or_counted_as_failed(tmp_path, monkeypatch):
    from bot import web_search as ws

    now = dt.datetime(2026, 12, 11, 10, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    monkeypatch.setattr(rss_archive, "now_tw", lambda: now)
    refused = {"guardian_business", "guardian_world", "euronews_business"}
    disabled = refused | {"nasdaq_markets", "politico_eu"}
    assert set(ws.DISABLED_RSS_FEEDS) == disabled
    assert all("2026-12-11" in ws.DISABLED_RSS_FEEDS[n] and "403" in ws.DISABLED_RSS_FEEDS[n] for n in refused)
    assert "2026-12-23" in ws.DISABLED_RSS_FEEDS["nasdaq_markets"] and "逾時" in ws.DISABLED_RSS_FEEDS["nasdaq_markets"]
    assert "2026-12-24" in ws.DISABLED_RSS_FEEDS["politico_eu"] and "403" in ws.DISABLED_RSS_FEEDS["politico_eu"]
    kept = {f.name: f for f in ws.ALL_RSS_FEEDS if f.name in disabled}      # 設定保留，方便日後恢復
    assert set(kept) == disabled
    assert all(not f.enabled and f.disabled_reason and f.url.startswith("https://") for f in kept.values())
    assert not disabled & {f.name for f in ws.RSS_FEEDS}
    assert all(f.enabled for f in ws.RSS_FEEDS) and len(ws.RSS_FEEDS) == len(ws.ALL_RSS_FEEDS) - len(disabled)

    # 昨天的存檔還記著它們長期失敗；今天的存檔與摘要不應再把它們算成失敗。
    rss_archive.archive_path(tmp_path, "2026-12-10").parent.mkdir(parents=True)
    rss_archive.archive_path(tmp_path, "2026-12-10").write_text(json.dumps({
        "date": "2026-12-10", "failing_since": {"guardian_world": "2026-11-02", "b": "2026-12-09"}}),
        encoding="utf-8")
    feeds = [ws.Feed("a", "https://example.test/a", "tw", "zh"), ws.Feed("b", "https://example.test/b", "tw", "zh"),
             kept["guardian_world"]]
    calls = []

    def loader(feed, **kw):
        calls.append(feed.name)
        return (_xml(("A1", "https://x.test/1", "")), "", "ok") if feed.name == "a" else (None, "", "unavailable: HTTP 503")

    out = rss_archive.collect_rss_archive(tmp_path, feeds=feeds, budget=60, loader=loader, session=object())
    assert calls == ["a", "b"]
    assert out["feeds_total"] == 2 and out["feeds_failed"] == ["b"]
    assert out["failing_since"] == {"b": "2026-12-09"}


def test_unparseable_feed_is_reported_without_losing_others(tmp_path, monkeypatch):
    monkeypatch.setattr(rss_archive, "now_tw", lambda: dt.datetime(2026, 11, 17, 10, tzinfo=dt.timezone(dt.timedelta(hours=8))))
    pages = {"bad": b"<html>not a feed", "ok": _xml(("T", "https://x.test/t", ""))}
    out = rss_archive.collect_rss_archive(tmp_path, feeds=[_feed("bad"), _feed("ok")], budget=60, session=object(),
                                          loader=lambda feed, **kw: (pages[feed.name], "", "ok"))
    assert out["total_items"] == 1 and out["feeds_failed"] == ["bad"]


def test_items_are_tagged_with_tracked_tickers_without_matching_bare_numbers(tmp_path, monkeypatch):
    from bot import company_info
    from bot.stock_db import StockDB, StockInfo
    monkeypatch.setattr(rss_archive, "now_tw", lambda: dt.datetime(2026, 11, 17, 10, tzinfo=dt.timezone(dt.timedelta(hours=8))))
    monkeypatch.setattr(company_info, "english_name_for", lambda symbol, root=None: {"2330": "TSMC"}.get(symbol, ""))
    db = StockDB.open(root=tmp_path)
    try:
        db.upsert_stock_info(StockInfo("2330", "台灣積體電路製造", short_name="台積電"))
        db.upsert_stock_info(StockInfo("2303", "聯華電子", short_name="聯電"))
    finally:
        db.close()
    zh = SimpleNamespace(name="zh", url="https://example.test/zh", region="tw", lang="zh", stance="")
    en = SimpleNamespace(name="en", url="https://example.test/en", region="us", lang="en", stance="")
    pages = {"zh": _xml(("台積電法說優於預期", "https://x.test/a", ""), ("外資買超 2330 億元", "https://x.test/b", ""),
                        ("晶圓雙雄 (2303) 同步走高", "https://x.test/c", "")),
             "en": _xml(("TSMC raises capex", "https://x.test/d", ""), ("Chipmakers slide", "https://x.test/e", ""))}
    out = rss_archive.collect_rss_archive(tmp_path, feeds=[zh, en], budget=60, session=object(), tracked=["2330", "2303"],
                                          loader=lambda feed, **kw: (pages[feed.name], "", "ok"))
    saved = json.loads(rss_archive.archive_path(tmp_path, "2026-11-17").read_text(encoding="utf-8"))
    tags = {i["url"][-1]: i["related_tickers"] for i in saved["items"]}
    assert tags == {"a": ["2330"], "b": [], "c": ["2303"], "d": ["2330"], "e": []}
    assert out["tagged_items"] == 3 and out["top_tickers"] == [["2330", 2], ["2303", 1]]



def test_feed_with_unescaped_ampersand_is_repaired_outside_cdata():
    # 鉅亨 2026-12-22：屬性裡的「FSK L&S」讓整份 RSS 解析失敗，一則新聞擋掉全部 52 則。
    from bot.web_search import parse_feed_items
    feed = (
        '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
        '<item><title><![CDATA[SK Networks收購FSK L&S 鴻海出清持股]]></title>'
        '<link>https://news.cnyes.com/news/id/1?a=1&amp;b=2</link>'
        '<enclosure caption="FSK L&S 資料照" url="https://example.com/a.jpg"/>'
        '<description>AT&T &lt;b&gt; &#38; R&D</description></item>'
        '</channel></rss>').encode("utf-8")
    items = parse_feed_items(feed)
    assert len(items) == 1
    assert items[0]["title"] == "SK Networks收購FSK L&S 鴻海出清持股"
    assert items[0]["url"] == "https://news.cnyes.com/news/id/1?a=1&b=2"
    assert "AT&T" in items[0]["desc"] and "R&D" in items[0]["desc"]


def test_feed_broken_for_other_reasons_still_raises():
    import xml.etree.ElementTree as ET
    import pytest
    from bot.web_search import parse_feed_items
    with pytest.raises(ET.ParseError):
        parse_feed_items(b"<rss><channel><item><title>x</title></channel></rss>")
    with pytest.raises(ET.ParseError):
        parse_feed_items(b"<rss><channel><item><title>A & B</titl></item></channel></rss>")


def test_feed_with_illegal_control_character_is_repaired():
    # 自由時報政治 2026-12-23：一則新聞的內文夾了 0x08（倒退鍵），XML 不允許，整份解析失敗。
    from bot.web_search import parse_feed_items
    feed = (
        '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
        '<item><title><![CDATA[新書發表會]]></title><link>https://news.ltn.com.tw/news/politics/1</link>'
        '<description><![CDATA[先後主持行政、\x08立法兩院 A&B]]></description></item>'
        '<item><title>第二則\ttab 保留</title><link>https://news.ltn.com.tw/news/politics/2</link></item>'
        '</channel></rss>').encode("utf-8")
    items = parse_feed_items(feed)
    assert [item["url"][-1] for item in items] == ["1", "2"]
    assert items[0]["desc"] == "先後主持行政、立法兩院 A&B"
    assert "tab 保留" in items[1]["title"]


def test_years_and_common_english_words_are_not_tickers(tmp_path, monkeypatch):
    from bot import company_info
    from bot.news_fetcher import _extract_tickers
    from bot.stock_db import StockDB, StockInfo
    monkeypatch.setattr(company_info, "english_name_for", lambda symbol, root=None: {"8112": "Supreme"}.get(symbol, ""))
    db = StockDB.open(root=tmp_path)
    try:
        db.upsert_stock_info(StockInfo("2027", "大成不銹鋼", short_name="大成鋼"))
        db.upsert_stock_info(StockInfo("8112", "至上電子", short_name="至上"))
    finally:
        db.close()
    tag = rss_archive.build_tagger(tmp_path, ["2027", "8112"])
    assert tag("zh", "明年 (2027) 展望") == [] and tag("en", "Supreme Court ruling") == []
    assert tag("zh", "(2027-TW) 法說") == ["2027"] and tag("zh", "大成鋼(2027)獲利") == ["2027"]
    assert tag("en", "Supreme (8112) sales") == ["8112"]
    assert _extract_tickers("明年 (2027) 展望") == []
    assert _extract_tickers("大成鋼(2027-TW)、台積電(2330)") == ["2027", "2330"]
