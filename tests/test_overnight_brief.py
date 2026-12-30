"""美股隔夜重點產生端：全部用 tmp_path 與假的行情／通知，不連網。"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace

from bot import overnight_brief as ob
from bot.config import Settings

TZ = dt.timezone(dt.timedelta(hours=8))


def _t(day: int, hour: int, minute: int = 0, month: int = 11) -> dt.datetime:
    return dt.datetime(2026, month, day, hour, minute, tzinfo=TZ)


def _item(title, ts, *, feed="f1", url=None, region="us", stance="", tickers=None, seen=None):
    return {"title": title, "url": url or f"http://x/{title}", "desc": "", "feed": feed,
            "published_at": ts.isoformat(), "region": region, "lang": "en", "stance": stance,
            "first_seen_at": (seen or ts).isoformat(), "related_tickers": tickers or []}


def _write_archive(root: Path, day: str, items: list, collected: str = "") -> None:
    path = root / "data" / "news" / f"rss_{day}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"collected_at": collected, "items": items}), encoding="utf-8")


def _q(symbol, name, pct, source_date="2026-11-23", **kw):
    return SimpleNamespace(symbol=symbol, name=name, price=100.0, pct_change=pct,
                           source_date=source_date, **kw)


def _snap(gspc_date="2026-11-23"):
    return SimpleNamespace(
        fetched_at="2026-11-24T07:59:00+08:00", usdtwd=32.1,
        indices={"^GSPC": _q("^GSPC", "S&P 500", 5.06, gspc_date),
                 "^IXIC": _q("^IXIC", "NASDAQ", 6.91),
                 "^SOX": _q("^SOX", "費半", 14.11),
                 "^TWII": _q("^TWII", "加權", 1.0)},
        stocks={"TSM": _q("TSM", "台積電 ADR", 3.2, parent_tw_ticker="2330")},
        adr_premiums=[SimpleNamespace(adr_symbol="TSM", tw_ticker="2330", premium_pct=1.5,
                                      temporal_status="aligned")])


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def send(self, text):
        self.sent.append(text)


def _brief(root, now, slot="morning", snap=None, notifier=None, **kw):
    loader = kw.pop("macro_loader", None) or (lambda: snap or _snap())
    return ob.build_brief(root, now=now, slot=slot, macro_loader=loader, notifier=notifier, **kw)


def test_window_start_weekdays():
    assert ob.window_start(_t(23, 8)) == _t(20, 21)   # 週一 -> 上週五
    assert ob.window_start(_t(24, 8)) == _t(23, 21)   # 週二 -> 週一
    assert ob.window_start(_t(21, 8)) == _t(20, 21)   # 週六 -> 週五
    assert ob.window_start(_t(22, 8)) == _t(20, 21)   # 週日 -> 週五


def test_only_us_non_official_and_dedup(tmp_path):
    from bot.web_search import OFFICIAL_STANCE
    now = _t(24, 8, 0)
    _write_archive(tmp_path, "2026-11-23", [
        _item("Apple launches product today", _t(23, 22)),
        _item("Apple launches product today", _t(23, 22)),  # 同 url 重複
        _item("Taiwan local story here", _t(23, 22), region="tw"),
        _item("Official statement posted", _t(23, 22), stance=OFFICIAL_STANCE),
        _item("Old story before window", _t(23, 20)),
    ])
    brief = _brief(tmp_path, now, notify=False)
    assert brief["news"]["items_in_window"] == 1
    assert [c["title"] for c in brief["news"]["candidates"]] == ["Apple launches product today"]


def test_same_story_grouped_and_ranked_first(tmp_path):
    now = _t(24, 8, 0)
    _write_archive(tmp_path, "2026-11-23", [
        _item("Gardening club meets weekly downtown", _t(23, 23), feed="a"),
        _item("Fed signals rate cut next month", _t(23, 22), feed="a"),
        _item("Fed signals rate cut next month, says Powell", _t(23, 23, 30), feed="b", url="u2"),
        _item("Fed signals a rate cut next month", _t(24, 1), feed="c", url="u3"),
    ])
    c = _brief(tmp_path, now, notify=False)["news"]["candidates"]
    assert len(c) == 2
    top = c[0]
    assert top["title"] == "Fed signals rate cut next month"  # 最早發布者為代表
    assert top["feeds"] == ["a", "b", "c"] and top["source_count"] == 3
    assert top["score"] == 2 * 3 + 1 and top["topics"] == ["聯準會與利率"]
    assert c[1]["score"] == 2


def test_topic_and_tickers_bonus(tmp_path):
    now = _t(24, 8, 0)
    _write_archive(tmp_path, "2026-11-23", [
        _item("Quiet bakery opens downtown", _t(23, 22)),
        _item("Nvidia unveils new chips", _t(23, 22, 5), tickers=["NVDA"]),
        _item("Taiwan weather turns rainy", _t(23, 22, 10)),
    ])
    c = {x["title"]: x for x in _brief(tmp_path, now, notify=False)["news"]["candidates"]}
    assert c["Quiet bakery opens downtown"]["score"] == 2
    assert c["Nvidia unveils new chips"]["score"] == 2 + 2 + 1
    assert c["Nvidia unveils new chips"]["related_tickers"] == ["NVDA"]
    assert c["Taiwan weather turns rainy"]["topics"] == ["台灣"]
    assert c["Taiwan weather turns rainy"]["score"] == 3


def test_gap_detection(tmp_path):
    now = _t(24, 8, 0, )
    now = now.replace(second=12)
    items = []
    for h in [21, 22, 23, 0, 1, 4, 5, 6, 7]:  # 02、03 點沒有任何項目
        ts = _t(23, h) if h >= 21 else _t(24, h)
        # 非美國項目也算數
        items.append(_item(f"story number {h} here", ts + dt.timedelta(minutes=5), region="tw"))
    _write_archive(tmp_path, "2026-11-23", [i for i in items if i["first_seen_at"] < "2026-11-24"])
    _write_archive(tmp_path, "2026-11-24", [i for i in items if i["first_seen_at"] >= "2026-11-24"])
    brief = _brief(tmp_path, now, notify=False)
    assert brief["news"]["gaps"] == [{"start": _t(24, 2).isoformat(), "end": _t(24, 4).isoformat()}]
    assert any("11-24 02:00～04:00 沒有收到任何新項目" in w for w in brief["warnings"])


def test_market_failure_still_writes(tmp_path):
    def boom():
        raise RuntimeError("no network")

    brief = _brief(tmp_path, _t(24, 8), macro_loader=boom, notify=False)
    assert brief["market"]["status"] == "unavailable"
    assert "RuntimeError" in brief["market"]["error"] and "no network" in brief["market"]["error"]
    assert any("行情" in w for w in brief["warnings"])
    assert brief["summary"]["status"] == "pending_model"
    assert (tmp_path / "data" / "overnight_brief" / "2026-11-24.json").exists()
    assert (tmp_path / "data" / "overnight_brief" / "latest.json").exists()
    assert any("沒有任何美國新聞" in w for w in brief["warnings"])  # 仍然寫檔


def test_market_section_and_date_mismatch(tmp_path):
    brief = _brief(tmp_path, _t(24, 8), notify=False)
    m = brief["market"]
    assert m["status"] == "ok" and m["usdtwd"] == 32.1
    assert [r["symbol"] for r in m["indices"]] == ["^GSPC", "^IXIC", "^SOX"]  # 不含 ^TWII
    assert m["stocks"][0]["parent_tw_ticker"] == "2330"
    assert m["adr_premiums"][0]["adr_symbol"] == "TSM"
    assert not any("美股行情的日期" in w for w in brief["warnings"])

    brief = _brief(tmp_path, _t(24, 8), snap=_snap("2026-11-20"), notify=False)
    assert any("美股行情的日期是 2026-11-20，不是預期的 2026-11-23" in w for w in brief["warnings"])


def test_second_run_accumulates_and_notifies_once(tmp_path):
    n = FakeNotifier()
    first = _brief(tmp_path, _t(24, 8, 0), notifier=n)
    assert len(n.sent) == 1 and first["notified_at"] == first["generated_at"]
    again = _brief(tmp_path, _t(24, 8, 5), notifier=n)
    assert len(n.sent) == 1
    assert again["notified_at"] == first["notified_at"]
    assert [r["slot"] for r in again["runs"]] == ["morning", "morning"]
    pre = _brief(tmp_path, _t(24, 8, 50), slot="preopen", notifier=n)
    assert [r["slot"] for r in pre["runs"]] == ["morning", "morning", "preopen"]
    assert len(n.sent) == 1


def test_preopen_and_no_notify_do_not_notify(tmp_path):
    n = FakeNotifier()
    _brief(tmp_path, _t(24, 8), notifier=n, notify=False)       # morning 有跑過（--no-notify）
    brief = _brief(tmp_path, _t(24, 8, 50), slot="preopen", notifier=n)
    assert n.sent == [] and brief["notified_at"] == ""          # preopen 不發新的通知
    _brief(tmp_path, _t(25, 8, 50), slot="preopen", notifier=n, notify=False)
    assert n.sent == []                                          # morning 沒跑，但 --no-notify


def test_preopen_sends_first_notice_when_morning_never_ran(tmp_path):
    _write_archive(tmp_path, "2026-11-23", [_item("Nvidia unveils new chips", _t(23, 22))])
    n, tg, dc = FakeNotifier(), FakeTelegram(), FakeDiscord()
    first = _brief(tmp_path, _t(24, 8, 50), slot="preopen", notifier=n, telegram_notifier=tg,
                   discord_notifier=dc, summarize=_ok_summary)
    # 和 morning 發的是同一種完整的一則：本機短版、Telegram 長文、Discord 卡片
    assert len(n.sent) == 1 and n.sent[0].split("\n")[0] == "美股隔夜重點（11-24）"
    assert len(tg.sent) == 1 and "📊 美股指數" in tg.sent[0] and "模型摘要補送" not in tg.sent[0]
    assert len(dc.embeds) == 1 and "模型摘要補送" not in dc.embeds[0]["embed"]["title"]
    assert first["notify_results"] == {"local": "ok", "telegram": "ok", "discord": "ok"}
    assert first["notified_at"] == first["generated_at"] == first["summary_notified_at"]
    again = _brief(tmp_path, _t(24, 9), slot="preopen", notifier=n, telegram_notifier=tg,
                   discord_notifier=dc, summarize=_ok_summary)
    assert len(n.sent) == 1 and len(tg.sent) == 1 and len(dc.embeds) == 1   # 同一天再跑不重發
    assert again["notified_at"] == first["notified_at"]
    late = _brief(tmp_path, _t(24, 9, 30), notifier=n, telegram_notifier=tg, discord_notifier=dc)
    assert len(n.sent) == 1 and len(tg.sent) == 1 and late["notified_at"] == first["notified_at"]


def test_preopen_first_notice_then_missed_channel_and_late_summary(tmp_path):
    _write_archive(tmp_path, "2026-11-23", [_item("Nvidia unveils new chips", _t(23, 22))])
    n, dc = FakeNotifier(), FakeDiscord()
    first = _brief(tmp_path, _t(24, 8, 50), slot="preopen", notifier=n,
                   telegram_notifier=FakeTelegram(ok=False), discord_notifier=dc)
    assert first["notify_results"] == {"local": "ok", "telegram": "failed", "discord": "ok"}
    assert first["notified_at"] and first["summary_notified_at"] == ""
    tg = FakeTelegram()
    late = _brief(tmp_path, _t(24, 9), slot="preopen", notifier=n, telegram_notifier=tg,
                  discord_notifier=dc, summarize=_ok_summary)
    # 之後走既有的補送：Telegram 補完整的一則，Discord 只補摘要，本機不重發
    assert len(n.sent) == 1
    assert len(tg.sent) == 1 and "📊 美股指數" in tg.sent[0] and "模型摘要補送" not in tg.sent[0]
    assert len(dc.embeds) == 2 and "模型摘要補送" in dc.embeds[1]["embed"]["title"]
    assert late["notified_at"] == first["notified_at"]


def test_preopen_does_not_send_first_notice_when_morning_ran(tmp_path):
    class Off(FakeNotifier):
        enabled = False

    # morning 跑過但沒有任何頻道可送（全部略過）：preopen 不能把自己當第一則
    first = _brief(tmp_path, _t(24, 8), notifier=Off(), telegram_notifier=FakeTelegram(enabled=False))
    assert first["notified_at"] == "" and "ok" not in first["notify_results"].values()
    n, tg = FakeNotifier(), FakeTelegram()
    late = _brief(tmp_path, _t(24, 8, 50), slot="preopen", notifier=n, telegram_notifier=tg)
    assert n.sent == [] and tg.sent == [] and late["notified_at"] == ""


def test_notification_text(tmp_path):
    n = FakeNotifier()
    _write_archive(tmp_path, "2026-11-23", [_item("Nvidia unveils new chips", _t(23, 22))])
    _brief(tmp_path, _t(24, 8), notifier=n)
    lines = n.sent[0].split("\n")
    assert lines[0] == "美股隔夜重點（11-24）"
    assert lines[1] == "S&P 500 +5.06%、NASDAQ +6.91%、費半 +14.11%、台積電 ADR +3.20%"
    assert lines[2] == "模型摘要尚未可用；候選新聞 1 則，詳見系統匣或儀表板"
    assert lines[3].startswith("注意：")  # 沒有存檔 collected_at 等警告

    n2 = FakeNotifier()
    def boom():
        raise RuntimeError("x")
    _brief(tmp_path / "other", _t(24, 8), macro_loader=boom, notifier=n2)
    assert n2.sent[0].split("\n")[1] == "行情暫時取不到"


def test_summarize_hook(tmp_path):
    ok = _brief(tmp_path, _t(24, 8), notify=False,
                summarize=lambda p: {"status": "ok", "points": ["重點一"], "model": "m",
                                     "generated_at": "t", "note": ""})
    assert ok["summary"]["points"] == ["重點一"]

    def bad(_):
        raise ValueError("quota")

    # 當天已有成功的摘要就沿用，不再呼叫模型
    kept = _brief(tmp_path, _t(24, 8, 50), slot="preopen", notify=False, summarize=bad)
    assert kept["summary"]["points"] == ["重點一"]

    failed = _brief(tmp_path / "other", _t(24, 8), notify=False, summarize=bad)
    assert failed["summary"]["status"] == "failed" and "quota" in failed["summary"]["note"]


def test_main_returns_2_on_error(tmp_path, monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(ob, "build_brief", boom)
    assert ob.main(["--root", str(tmp_path), "--slot", "morning", "--no-notify", "--no-collect"]) == 2


def test_scheduler_has_overnight_jobs(tmp_path):
    from bot.scheduler import Scheduler

    sch = Scheduler(Settings(symbols=["2330"], _env_file=None), project_root=tmp_path, dry_run=True)
    jobs = {j.name: j for j in sch.jobs}
    a, b = jobs["overnight_brief"], jobs["overnight_brief_update"]
    assert a.module == b.module == "bot.overnight_brief" and a.console_script == ""
    assert a.run_once_per_day and b.run_once_per_day and not a.market_hours_only
    assert a.extra_args == ["--root", str(tmp_path), "--slot", "morning"]
    assert b.extra_args == ["--root", str(tmp_path), "--slot", "preopen"]
    assert (a.window_start, a.window_end) == (dt.time(8, 0), dt.time(8, 49))
    assert (b.window_start, b.window_end) == (dt.time(8, 50), dt.time(10, 0))
    assert a.report_kind == "" and a.target_date_mode == ""


# ---- 第三階段：API 新聞接線（docs/free-sources/finnhub.md B1～B11） ----

SECRET = "SECRET-FINNHUB-KEY-123"


def _api(title, ts, *, source="finnhub", sym="NVDA", url=None, tickers=None):
    return {"title": title, "url": url or f"http://api/{title}", "desc": "", "summary": "",
            "published_at": ts.astimezone(dt.timezone.utc).isoformat(), "source": "Reuters",
            "feed": f"{source}:{sym}", "region": "us", "lang": "en",
            "us_tickers": tickers if tickers is not None else [sym]}


def _write_api(root: Path, source: str, day: str, items) -> Path:
    path = root / "data" / "news" / f"api_{source}_{day}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(items), encoding="utf-8")
    return path


def test_b1_read_api_news_generic_and_tolerant(tmp_path):
    _write_api(tmp_path, "finnhub", "2026-11-24", [_api("a", _t(24, 1)), "junk"])
    _write_api(tmp_path, "massive", "2026-11-23", [_api("b", _t(23, 22), source="massive")])
    _write_api(tmp_path, "marketaux", "2026-11-20", [_api("old", _t(20, 22))])  # 視窗外的日期
    (tmp_path / "data" / "news" / "api_fmp_2026-11-24.json").write_text("{bad", encoding="utf-8")
    _write_api(tmp_path, "x", "2026-11-24", {"not": "a list"})
    _write_archive(tmp_path, "2026-11-24", [_item("rss", _t(24, 1))])
    now = _t(24, 8)
    rows, sources = ob.read_api_news(tmp_path, ob.window_start(now), now)
    assert sorted(r["title"] for r in rows) == ["a", "b"]
    assert sources["finnhub"] == {"files": ["api_finnhub_2026-11-24.json"], "items": 1}
    assert sources["massive"]["items"] == 1
    assert sources["fmp"]["items"] == 0 and sources["x"]["items"] == 0
    assert "marketaux" not in sources and "rss" not in sources
    assert ob.read_api_news(tmp_path / "nope", ob.window_start(now), now) == ([], {})


def test_b2_api_merged_into_candidates_with_window_and_dedup(tmp_path):
    _write_archive(tmp_path, "2026-11-24", [_item("Fed holds rates steady", _t(24, 3), url="http://same")])
    _write_api(tmp_path, "finnhub", "2026-11-24", [
        _api("Nvidia unveils new chip", _t(24, 2)),
        _api("Fed holds rates steady dup", _t(24, 3), url="http://same"),   # 與 RSS 同 url
        _api("Ancient news", _t(22, 10)),                                    # 視窗外
    ])
    b = _brief(tmp_path, _t(24, 8), notify=False)
    titles = [c["title"] for c in b["news"]["candidates"]]
    assert "Nvidia unveils new chip" in titles and "Ancient news" not in titles
    assert "Fed holds rates steady" in titles and "Fed holds rates steady dup" not in titles
    assert b["news"]["items_in_window"] == 2
    assert b["news"]["rss_items_in_window"] == 1 and b["news"]["api_items_in_window"] == 1


def test_b3_gaps_only_from_rss(tmp_path):
    # RSS 只有 21 點一則，之後整晚沒有；API 每小時都有新聞也不能補掉缺口
    _write_archive(tmp_path, "2026-11-23", [_item("early", _t(23, 21, 10))])
    _write_api(tmp_path, "finnhub", "2026-11-24",
               [_api(f"api {h}", _t(24, h, 5)) for h in range(0, 7)])
    b = _brief(tmp_path, _t(24, 8), notify=False)
    assert b["news"]["gaps"] and b["news"]["gaps"][0]["start"].startswith("2026-11-23T22:00")
    assert b["news"]["api_items_in_window"] == 7


def test_b4_api_sources_status(tmp_path):
    _write_api(tmp_path, "finnhub", "2026-11-24", [_api("a", _t(24, 1)), _api("b", _t(24, 2))])
    _write_api(tmp_path, "massive", "2026-11-24", [_api("c", _t(24, 1), source="massive")])
    results = {"finnhub": {"status": "ok", "new_items": 2}, "marketaux": {"status": "skipped"}}
    b = _brief(tmp_path, _t(24, 8), notify=False, collect_results=results)
    src = b["news"]["api_sources"]
    assert src["finnhub"] == {"items_in_window": 2, "files": ["api_finnhub_2026-11-24.json"],
                              "collect": {"status": "ok", "new_items": 2}}
    assert src["massive"]["items_in_window"] == 1 and src["massive"]["collect"] is None
    assert src["marketaux"] == {"items_in_window": 0, "files": [], "collect": {"status": "skipped"}}
    assert not any("新聞收集" in w for w in b["warnings"])


def test_b5_candidate_us_tickers_union(tmp_path):
    _write_api(tmp_path, "finnhub", "2026-11-24", [
        _api("Nvidia AMD chip export curbs widen", _t(24, 1), tickers=["NVDA", "AMD"]),
        _api("Nvidia AMD chip export curbs widen further", _t(24, 2), sym="TSM", tickers=["TSM"]),
    ])
    b = _brief(tmp_path, _t(24, 8), notify=False)
    c = b["news"]["candidates"][0]
    assert c["us_tickers"] == ["AMD", "NVDA", "TSM"]
    assert c["feeds"] == ["finnhub:NVDA", "finnhub:TSM"]


def test_b13_source_count_by_publisher_for_api(tmp_path):
    same = [_api("Micron soars on record memory demand", _t(24, 1), sym="MU"),
            _api("Micron soars on record memory demand again", _t(24, 2), sym="AMD")]
    other = dict(_api("Micron soars on record memory demand today", _t(24, 3), sym="NVDA"),
                 source="Yahoo")
    _write_api(tmp_path, "finnhub", "2026-11-24", same + [other])
    _write_archive(tmp_path, "2026-11-24",
                   [_item("Micron soars on record memory demand rss", _t(24, 4), feed="rss1")])
    b = _brief(tmp_path, _t(24, 8), notify=False)
    c = b["news"]["candidates"][0]
    assert len(c["feeds"]) == 4                  # 顯示仍列出所有 feed
    assert c["source_count"] == 3                # Reuters、Yahoo、rss1
    assert c["score"] == 2 * 3 + 1               # 有主題（半導體：Micron）、無台股代號


def _fake_collect_writes(root, *, now):
    _write_api(Path(root), "finnhub", now.date().isoformat(), [_api("Collected story", _t(24, 6))])
    return {"status": "ok", "new_items": 1}


def _patch_main(monkeypatch, tmp_path, collectors):
    monkeypatch.setattr(ob, "API_NEWS_COLLECTORS", collectors)
    monkeypatch.setattr(ob, "now_tw", lambda: _t(24, 8))
    real = ob.build_brief

    seen = {}

    def wrapped(root, **kw):
        seen.update(kw)
        kw["summarize"] = None      # main 接上的模型摘要與走勢抓取都會連網，這裡換掉
        kw["trend_loader"] = lambda: {}
        return real(root, macro_loader=lambda: _snap(), **kw)

    monkeypatch.setattr(ob, "build_brief", wrapped)
    return seen


def test_main_wires_model_summary_and_trend(tmp_path, monkeypatch, capsys):
    from bot import overnight_brief_rich as rich

    seen = _patch_main(monkeypatch, tmp_path, {})
    assert ob.main(["--root", str(tmp_path), "--slot", "preopen", "--no-notify", "--no-collect"]) == 0
    assert callable(seen["summarize"]) and seen["trend_loader"] is rich.fetch_trend
    assert json.loads(capsys.readouterr().out)["summary"] == "pending_model"
    seen.clear()
    assert ob.main(["--root", str(tmp_path), "--slot", "preopen", "--no-notify", "--no-collect",
                    "--no-model"]) == 0
    assert seen["summarize"] is None


def test_b6_main_collects_before_brief(tmp_path, monkeypatch, capsys):
    _patch_main(monkeypatch, tmp_path, {"finnhub": _fake_collect_writes})
    assert ob.main(["--root", str(tmp_path), "--slot", "morning", "--no-notify"]) == 0
    brief = json.loads((tmp_path / "data" / "overnight_brief" / "latest.json").read_text(encoding="utf-8"))
    assert [c["title"] for c in brief["news"]["candidates"]] == ["Collected story"]
    assert brief["news"]["api_sources"]["finnhub"]["collect"] == {"status": "ok", "new_items": 1}
    printed = json.loads(capsys.readouterr().out)
    assert printed["api_items_in_window"] == 1
    assert printed["api_sources"] == {"finnhub": {"items_in_window": 1, "collect": "ok"}}


def test_b7_collect_failures_only_warn(tmp_path, monkeypatch, capsys):
    def boom(root, *, now):
        raise RuntimeError(f"connect failed token={SECRET}")

    collectors = {
        "finnhub": boom,
        "massive": lambda root, *, now: {"status": "error", "errors": {"news": "auth: 401"}},
        "fmp": lambda root, *, now: {"status": "partial", "errors": {"NVDA": "x"}},
        "marketaux": lambda root, *, now: {"status": "quota_exceeded", "errors": {"AAPL": "q"}},
        "other": lambda root, *, now: {"status": "skipped"},
    }
    _patch_main(monkeypatch, tmp_path, collectors)
    assert ob.main(["--root", str(tmp_path), "--slot", "morning", "--no-notify"]) == 0
    text = (tmp_path / "data" / "overnight_brief" / "latest.json").read_text(encoding="utf-8")
    brief = json.loads(text)
    warns = [w for w in brief["warnings"] if "新聞收集" in w]
    assert len(warns) == 4
    assert any(w.startswith("finnhub 新聞收集失敗") for w in warns)
    assert any(w.startswith("fmp 新聞收集部分失敗") for w in warns)
    assert any(w.startswith("marketaux 新聞收集用量已達上限") for w in warns)
    assert not any(w.startswith("other") for w in warns)
    assert brief["news"]["api_sources"]["finnhub"]["collect"]["status"] == "failed"
    # B11：金鑰不出現在 brief 與輸出
    assert SECRET not in text and SECRET not in capsys.readouterr().out


def test_b8_no_collect_skips_collectors(tmp_path, monkeypatch):
    called = []
    _patch_main(monkeypatch, tmp_path, {"finnhub": lambda root, *, now: called.append(1) or {}})
    assert ob.main(["--root", str(tmp_path), "--slot", "preopen", "--no-collect"]) == 0
    assert called == []
    brief = json.loads((tmp_path / "data" / "overnight_brief" / "latest.json").read_text(encoding="utf-8"))
    assert brief["news"]["api_sources"] == {}


def test_b9_default_finnhub_collector_skips_without_key(tmp_path, monkeypatch):
    from bot.free_sources import collect_finnhub as cf

    assert ob.API_NEWS_COLLECTORS["finnhub"] == "bot.free_sources.collect_finnhub"

    def no_net(*a, **k):
        raise AssertionError("不應連網")

    monkeypatch.setattr(cf.FinnhubClient, "_get", no_net)
    monkeypatch.setattr("bot.config.Settings", lambda: SimpleNamespace(finnhub_api_key=""))
    results = ob.run_api_collectors(tmp_path, _t(24, 8))
    assert results == {"finnhub": {"status": "skipped"}}
    assert not (tmp_path / "data").exists()


class FakeTelegram:
    def __init__(self, enabled=True, ok=True, boom=False):
        self.enabled = enabled
        self.ok = ok
        self.boom = boom
        self.sent = []

    def send_plain(self, text):
        if self.boom:
            raise RuntimeError("network down")
        self.sent.append(text)
        return self.ok


def test_telegram_gets_long_text_when_configured(tmp_path):
    n, tg = FakeNotifier(), FakeTelegram()
    brief = _brief(tmp_path, _t(24, 8), notifier=n, telegram_notifier=tg)
    assert len(tg.sent) == 1 and len(n.sent) == 1
    assert tg.sent[0].startswith("美股隔夜重點｜11-24（二）")
    assert "📊 美股指數" in tg.sent[0] and "S&P 500" in tg.sent[0]
    assert brief["notified_at"] == brief["generated_at"]
    _brief(tmp_path, _t(24, 8, 5), notifier=n, telegram_notifier=tg)  # 已通知過，不重送
    assert len(tg.sent) == 1


def test_telegram_skipped_when_not_configured(tmp_path):
    n, tg = FakeNotifier(), FakeTelegram(enabled=False)
    brief = _brief(tmp_path, _t(24, 8), notifier=n, telegram_notifier=tg)
    assert tg.sent == [] and len(n.sent) == 1 and brief["notified_at"]


def test_telegram_failure_does_not_affect_local_or_file(tmp_path):
    for tg in (FakeTelegram(boom=True), FakeTelegram(ok=False)):
        root = tmp_path / str(id(tg))
        n = FakeNotifier()
        brief = _brief(root, _t(24, 8), notifier=n, telegram_notifier=tg)
        assert len(n.sent) == 1 and brief["notified_at"] == brief["generated_at"]
        saved = json.loads((root / "data" / "overnight_brief" / "latest.json").read_text(encoding="utf-8"))
        assert saved["notified_at"] == brief["notified_at"]


def test_local_failure_does_not_block_telegram(tmp_path):
    class BadLocal:
        def send(self, text):
            raise OSError("no toast")

    tg = FakeTelegram()
    brief = _brief(tmp_path, _t(24, 8), notifier=BadLocal(), telegram_notifier=tg)
    assert len(tg.sent) == 1 and brief["notified_at"] == brief["generated_at"]


def test_both_channels_fail_leaves_notified_at_empty(tmp_path):
    class BadLocal:
        def send(self, text):
            raise OSError("x")

    brief = _brief(tmp_path, _t(24, 8), notifier=BadLocal(), telegram_notifier=FakeTelegram(ok=False))
    assert brief["notified_at"] == ""
    assert (tmp_path / "data" / "overnight_brief" / "latest.json").exists()


def test_telegram_not_sent_for_preopen_or_no_notify(tmp_path):
    tg = FakeTelegram()
    _brief(tmp_path, _t(24, 8), notifier=FakeNotifier(), telegram_notifier=tg, notify=False)
    _brief(tmp_path, _t(24, 8, 50), slot="preopen", notifier=FakeNotifier(), telegram_notifier=tg)
    _brief(tmp_path, _t(25, 8), notifier=FakeNotifier(), telegram_notifier=tg, notify=False)
    assert tg.sent == []


def test_discord_sent_alongside_and_isolated(tmp_path):
    n, tg, dc = FakeNotifier(), FakeTelegram(boom=True), FakeTelegram()
    brief = _brief(tmp_path, _t(24, 8), notifier=n, telegram_notifier=tg, discord_notifier=dc)
    assert len(dc.sent) == 1 and "📊 美股指數" in dc.sent[0] and brief["notified_at"]

    class BadLocal:
        def send(self, text):
            raise OSError("x")

    root = tmp_path / "only-discord"
    brief = _brief(root, _t(24, 8), notifier=BadLocal(), telegram_notifier=FakeTelegram(ok=False),
                   discord_notifier=FakeTelegram())
    assert brief["notified_at"] == brief["generated_at"]
    root = tmp_path / "discord-off"
    dc = FakeTelegram(enabled=False)
    _brief(root, _t(24, 8), notifier=FakeNotifier(), discord_notifier=dc)
    assert dc.sent == []


def _night_record(session_date="2026-11-23", closed=True):
    return {"status": "ok", "error": "", "fetched_at": "2026-11-24T08:00:00+08:00",
            "spot_close": 36000.0,
            "front": {"symbol_id": "TXFL6-M", "contract_month": "202612", "last": 38482.0,
                      "pct_change": -4.57, "low": 37730.0, "high": 40900.0,
                      "session_date": session_date, "closed": closed, "status": "TC"}}


def test_night_futures_in_brief_and_notification(tmp_path):
    n = FakeNotifier()
    brief = _brief(tmp_path, _t(24, 8), notifier=n, night_loader=_night_record)
    assert brief["night_futures"]["status"] == "ok"
    assert brief["night_futures"]["front"]["last"] == 38482.0
    assert not any("夜盤" in w for w in brief["warnings"])
    assert "台指期夜盤 38,482（-4.57%，低 37,730）" in n.sent[0].split("\n")


def test_night_futures_warnings_and_failure(tmp_path):
    brief = _brief(tmp_path, _t(24, 8), notify=False,
                   night_loader=lambda: _night_record("2026-11-20", closed=False))
    assert any("不是預期的 2026-11-23" in w for w in brief["warnings"])
    assert any("可能還沒收盤" in w for w in brief["warnings"])

    def boom():
        raise RuntimeError("taifex down")

    n = FakeNotifier()
    brief = _brief(tmp_path / "x", _t(24, 8), notifier=n, night_loader=boom)
    assert brief["night_futures"]["status"] == "error"
    assert any("台指期夜盤取不到" in w for w in brief["warnings"])
    assert not any(line.startswith("台指期夜盤 ") for line in n.sent[0].split("\n"))


def test_night_futures_skipped_when_macro_injected(tmp_path):
    brief = _brief(tmp_path, _t(24, 8), notify=False)
    assert brief["night_futures"]["status"] == "skipped"


class FakeDiscord:
    """有 send_embed 的 Discord 假通知器。"""

    def __init__(self, embed_ok=True):
        self.enabled = True
        self.embed_ok = embed_ok
        self.embeds = []
        self.plain = []

    def send_embed(self, embed, *, image=None, image_name="chart.png", content=""):
        self.embeds.append({"embed": embed, "image": image, "image_name": image_name})
        return self.embed_ok

    def send_plain(self, text):
        self.plain.append(text)
        return True


def _ok_summary(_brief_dict):
    return {"status": "ok", "headline": "科技股反彈", "outlook": "留意半導體",
            "points": [{"text": "輝達發表新晶片", "impact": "利多", "tw": ["2330"],
                        "urls": ["http://x/1"]}],
            "model": "m", "generated_at": "t", "note": ""}


def test_discord_embed_with_chart_and_fallback(tmp_path):
    _write_archive(tmp_path, "2026-11-23", [_item("Nvidia unveils new chips", _t(23, 22))])
    dc = FakeDiscord()
    trend = {"^GSPC": [{"date": f"2026-11-{d:02d}", "close": 100.0 + d} for d in range(2, 24)]}
    brief = _brief(tmp_path, _t(24, 8), notifier=FakeNotifier(), discord_notifier=dc,
                   trend_loader=lambda: trend)
    assert len(dc.embeds) == 1 and dc.plain == []
    sent = dc.embeds[0]
    assert sent["image"][:8] == b"\x89PNG\r\n\x1a\n" and sent["image_name"] == "overnight.png"
    assert sent["embed"]["image"] == {"url": "attachment://overnight.png"}
    names = [f["name"] for f in sent["embed"]["fields"]]
    assert "📊 美股指數" in names and any("焦點新聞" in n for n in names)
    assert any("模型摘要沒有產生" in n for n in names)
    assert (tmp_path / "data" / "overnight_brief" / "2026-11-24.png").exists()
    assert brief["market"]["trend"] == trend and brief["summary_notified_at"] == ""

    root = tmp_path / "embed-fails"
    dc = FakeDiscord(embed_ok=False)
    brief = _brief(root, _t(24, 8), notifier=FakeNotifier(), discord_notifier=dc)
    assert len(dc.plain) == 1 and brief["notified_at"]


def test_summary_followup_sent_once_when_summary_arrives_late(tmp_path):
    _write_archive(tmp_path, "2026-11-23", [_item("Nvidia unveils new chips", _t(23, 22))])
    n, tg, dc = FakeNotifier(), FakeTelegram(), FakeDiscord()

    def unavailable(_):
        return {"status": "unavailable", "points": [], "model": "", "generated_at": "",
                "note": "額度用完"}

    first = _brief(tmp_path, _t(24, 8), notifier=n, telegram_notifier=tg, discord_notifier=dc,
                   summarize=unavailable)
    assert first["notified_at"] and first["summary_notified_at"] == ""
    assert n.sent[0].split("\n")[2] == "模型摘要沒有產生：額度用完"
    assert "額度用完" in tg.sent[0]

    late = _brief(tmp_path, _t(24, 8, 50), slot="preopen", notifier=n, telegram_notifier=tg,
                  discord_notifier=dc, summarize=_ok_summary)
    assert late["summary_notified_at"] == late["generated_at"]
    assert len(n.sent) == 1                     # 本機通知不補送
    assert len(tg.sent) == 2 and "模型摘要補送" in tg.sent[1] and "輝達發表新晶片" in tg.sent[1]
    assert len(dc.embeds) == 2 and "模型摘要補送" in dc.embeds[1]["embed"]["title"]
    assert dc.embeds[1]["image"] is None

    again = _brief(tmp_path, _t(24, 9), slot="preopen", notifier=n, telegram_notifier=tg,
                   discord_notifier=dc, summarize=_ok_summary)
    assert len(tg.sent) == 2 and len(dc.embeds) == 2
    assert again["summary_notified_at"] == late["summary_notified_at"]


def test_summary_in_first_notice_needs_no_followup(tmp_path):
    _write_archive(tmp_path, "2026-11-23", [_item("Nvidia unveils new chips", _t(23, 22))])
    n, dc = FakeNotifier(), FakeDiscord()
    brief = _brief(tmp_path, _t(24, 8), notifier=n, discord_notifier=dc, summarize=_ok_summary)
    assert n.sent[0].split("\n")[2] == "科技股反彈"
    embed = dc.embeds[0]["embed"]
    assert "科技股反彈" in embed["description"] and "留意半導體" in embed["description"]
    points = next(f for f in embed["fields"] if "模型整理的重點" in f["name"])["value"]
    assert "🔴 利多 輝達發表新晶片" in points and "[來源1](http://x/1)" in points and "2330" in points
    assert brief["summary_notified_at"] == brief["generated_at"]
    _brief(tmp_path, _t(24, 8, 50), slot="preopen", notifier=n, discord_notifier=dc)
    assert len(dc.embeds) == 1


def test_notify_results_are_recorded_per_channel(tmp_path):
    n, tg, dc = FakeNotifier(), FakeTelegram(ok=False), FakeTelegram(enabled=False)
    brief = _brief(tmp_path, _t(24, 8), notifier=n, telegram_notifier=tg, discord_notifier=dc)
    assert brief["notify_results"] == {"local": "ok", "telegram": "failed", "discord": "skipped"}
    assert brief["notified_at"] == brief["generated_at"]          # 至少一個頻道送出就算通知過
    saved = json.loads((tmp_path / "data" / "overnight_brief" / "latest.json").read_text(encoding="utf-8"))
    assert saved["notify_results"]["telegram"] == "failed"


def test_failed_remote_channel_is_retried_once_in_a_later_slot(tmp_path):
    n, dc = FakeNotifier(), FakeTelegram()
    _brief(tmp_path, _t(24, 8), notifier=n, telegram_notifier=FakeTelegram(boom=True), discord_notifier=dc)
    assert len(n.sent) == 1 and len(dc.sent) == 1
    tg = FakeTelegram()
    brief = _brief(tmp_path, _t(24, 8, 50), slot="preopen", notifier=n, telegram_notifier=tg, discord_notifier=dc)
    assert len(tg.sent) == 1 and tg.sent[0].startswith("美股隔夜重點")     # 只補送早上失敗的 Telegram
    assert len(n.sent) == 1 and len(dc.sent) == 1                          # 本機與 Discord 不重送
    assert brief["notify_results"] == {"local": "ok", "telegram": "ok", "discord": "ok"}
    _brief(tmp_path, _t(24, 9), slot="preopen", notifier=n, telegram_notifier=tg, discord_notifier=dc)
    assert len(tg.sent) == 1                                               # 補送成功後不再送
    _brief(tmp_path / "quiet", _t(24, 8), notifier=n, telegram_notifier=FakeTelegram(ok=False), notify=True)
    again = FakeTelegram()
    _brief(tmp_path / "quiet", _t(24, 8, 50), slot="preopen", notifier=n, telegram_notifier=again, notify=False)
    assert again.sent == []                                                # --no-notify 時不補送


def test_disabled_local_notifier_is_recorded_as_skipped(tmp_path):
    class Off(FakeNotifier):
        enabled = False

    n = Off()
    brief = _brief(tmp_path, _t(24, 8), notifier=n, telegram_notifier=FakeTelegram(enabled=False))
    assert n.sent == [] and brief["notify_results"]["local"] == "skipped"
    assert brief["notified_at"] == ""           # 沒有任何頻道真的送出，不能記成已通知


def test_morning_total_failure_is_retried_in_a_later_slot(tmp_path):
    class Off(FakeNotifier):
        enabled = False

    first = _brief(tmp_path, _t(24, 8), notifier=Off(), telegram_notifier=FakeTelegram(ok=False),
                   discord_notifier=FakeTelegram(boom=True), summarize=_ok_summary)
    assert first["notified_at"] == "" and first["summary_notified_at"] == ""
    tg, dc = FakeTelegram(), FakeTelegram(ok=False)
    late = _brief(tmp_path, _t(24, 8, 50), slot="preopen", notifier=Off(), telegram_notifier=tg,
                  discord_notifier=dc, summarize=_ok_summary)
    assert len(tg.sent) == 1 and "📊 美股指數" in tg.sent[0] and "模型摘要補送" not in tg.sent[0]
    assert late["notify_results"] == {"local": "skipped", "telegram": "ok", "discord": "failed"}
    assert late["notified_at"] == late["generated_at"] == late["summary_notified_at"]
    again = _brief(tmp_path, _t(24, 9), slot="preopen", notifier=Off(), telegram_notifier=tg,
                   discord_notifier=dc, summarize=_ok_summary)
    assert len(tg.sent) == 1 and len(dc.sent) == 2     # 只再補 Discord；Telegram 不重送
    assert again["notified_at"] == late["notified_at"]


def test_followup_sends_full_notice_to_channel_that_missed_the_morning_one(tmp_path):
    _write_archive(tmp_path, "2026-11-23", [_item("Nvidia unveils new chips", _t(23, 22))])
    n, dc = FakeNotifier(), FakeDiscord()

    def unavailable(_):
        return {"status": "unavailable", "points": [], "model": "", "generated_at": "", "note": "額度用完"}

    _brief(tmp_path, _t(24, 8), notifier=n, telegram_notifier=FakeTelegram(boom=True),
           discord_notifier=dc, summarize=unavailable)
    tg = FakeTelegram()
    late = _brief(tmp_path, _t(24, 8, 50), slot="preopen", notifier=n, telegram_notifier=tg,
                  discord_notifier=dc, summarize=_ok_summary)
    # Telegram 早上沒收到：補完整的一則（含行情與摘要），不是只有摘要
    assert len(tg.sent) == 1 and "📊 美股指數" in tg.sent[0] and "輝達發表新晶片" in tg.sent[0]
    assert "模型摘要補送" not in tg.sent[0]
    # Discord 早上收到了：只補摘要
    assert len(dc.embeds) == 2 and "模型摘要補送" in dc.embeds[1]["embed"]["title"]
    assert late["notify_results"]["telegram"] == "ok"
    assert late["summary_notify_results"] == {"telegram": "ok", "discord": "ok"}
    assert late["summary_notified_at"] == late["generated_at"]
    _brief(tmp_path, _t(24, 9), slot="preopen", notifier=n, telegram_notifier=tg, discord_notifier=dc,
           summarize=_ok_summary)
    assert len(tg.sent) == 1 and len(dc.embeds) == 2


def _snap_with_notes(notes):
    snap = _snap()
    snap.notes = list(notes)
    return snap


def test_missing_quotes_add_a_warning_after_the_others(tmp_path):
    # 加權指數不在隔夜重點裡、匯率的 note 不是缺漏代號：都不算
    snap = _snap_with_notes(["index ^DJI 抓不到", "index ^TWII 抓不到", "stock UMC 抓不到",
                             "USDTWD unavailable；不使用估計匯率"])
    n, tg, dc = FakeNotifier(), FakeTelegram(), FakeDiscord()
    brief = _brief(tmp_path, _t(24, 8), snap=snap, notifier=n, telegram_notifier=tg, discord_notifier=dc,
                   night_loader=lambda: _night_record("2026-11-20", closed=False))
    assert brief["market"]["missing"] == ["道瓊工業", "聯電 ADR"]
    warning = brief["warnings"][-1]                     # 排在 RSS、夜盤等既有警告之後
    assert warning.startswith("美股行情缺少：道瓊工業、聯電 ADR") and len(brief["warnings"]) > 3
    assert "美股行情缺少" not in n.sent[0]               # 本機通知的「注意」仍是原本的第一則
    assert n.sent[0].split("\n")[-1] == f"注意：{brief['warnings'][0]}"
    assert "美股行情缺少：道瓊工業、聯電 ADR" in tg.sent[0]      # 長文與卡片的警告區看得到
    field = next(f for f in dc.embeds[0]["embed"]["fields"] if f["name"] == "⚠️ 注意")
    assert "美股行情缺少：道瓊工業、聯電 ADR" in field["value"]


def test_missing_quotes_warning_lists_first_few_and_total(tmp_path):
    notes = [f"stock {s} 抓不到" for s in ("NVDA", "AMD", "AAPL", "MSFT", "GOOGL", "META")]
    brief = _brief(tmp_path, _t(24, 8), snap=_snap_with_notes(notes), notify=False)
    assert any(w.startswith("美股行情缺少：NVIDIA、AMD、Apple、Microsoft 等 6 項") for w in brief["warnings"])
    clean = _brief(tmp_path / "clean", _t(24, 8), snap=_snap_with_notes([]), notify=False)
    assert clean["market"]["missing"] == [] and not any("美股行情缺少" in w for w in clean["warnings"])
    # 明明有抓到的代號（note 過期）不算缺漏
    got = _brief(tmp_path / "got", _t(24, 8), snap=_snap_with_notes(["stock TSM 抓不到"]), notify=False)
    assert got["market"]["missing"] == []


def test_quotes_from_an_older_session_are_not_mixed_into_the_brief(tmp_path):
    snap = _snap("2026-11-23")
    snap.indices["^GSPC"].source_date = "2026-11-20"
    market = _brief(tmp_path, _t(24, 8), snap=snap, notify=False)["market"]
    assert "^GSPC" not in [r["symbol"] for r in market["indices"]]
    assert snap.indices["^GSPC"].name in market["missing"]
    assert market["indices"] and market["stocks"]


def test_candidate_times_from_every_source_are_shown_in_taipei_time():
    ts = dt.datetime(2026, 12, 23, 18, 5, 21, tzinfo=dt.timezone.utc)
    from bot.overnight_brief import build_candidates
    [candidate] = build_candidates([(ts, {"title": "Tesla delivers", "url": "u", "published_at": "2026-12-23T18:05:21Z"})])
    assert candidate["published_at"] == "2026-12-24T02:05:21+08:00"


def _wrong_snap(**changes):
    snap = _snap()
    for symbol, value in changes.items():
        snap.stocks[symbol].pct_change = value
    return snap


def test_wrong_morning_numbers_are_corrected_once_and_the_summary_is_rewritten(tmp_path):
    tg, dc, calls = FakeTelegram(), FakeTelegram(), []

    def summarize(brief):
        tsm = next(r for r in brief["market"]["stocks"] if r["symbol"] == "TSM")["pct_change"]
        calls.append(tsm)
        return {"status": "ok", "headline": f"台積電 ADR {tsm:+.1f}%", "points": [{"text": "x"}]}

    kw = dict(notifier=FakeNotifier(), telegram_notifier=tg, discord_notifier=dc, summarize=summarize)
    _brief(tmp_path, _t(24, 8), snap=_wrong_snap(TSM=-2.29), **kw)
    dc.ok = False
    fixed = _brief(tmp_path, _t(24, 8, 50), slot="preopen", **kw)
    assert calls == [-2.29, 3.2] and fixed["summary"]["headline"] == "台積電 ADR +3.2%"
    assert "台積電 ADR：-2.29% → +3.20%" in tg.sent[-1] and tg.sent[-1].startswith("更正")
    assert fixed["correction"]["results"] == {"telegram": "ok", "discord": "failed"}
    dc.ok = True
    again = _brief(tmp_path, _t(24, 9), slot="preopen", **kw)      # 只補送失敗的頻道
    assert again["correction"]["results"] == {"telegram": "ok", "discord": "ok"}
    _brief(tmp_path, _t(24, 9, 30), slot="preopen", **kw)
    assert [sum(t.startswith("更正") for t in n.sent) for n in (tg, dc)] == [1, 2] and len(calls) == 2


def test_new_session_prices_are_not_reported_as_a_correction(tmp_path):
    tg = FakeTelegram()
    _brief(tmp_path, _t(24, 8), notifier=FakeNotifier(), telegram_notifier=tg)
    snap = _wrong_snap(TSM=-5.0)
    for quote in [*snap.indices.values(), *snap.stocks.values()]:
        quote.source_date = "2026-11-24"
    _brief(tmp_path, _t(24, 23), slot="preopen", snap=snap, notifier=FakeNotifier(), telegram_notifier=tg)
    assert not [t for t in tg.sent if t.startswith("更正")]


def test_collect_warning_says_why():
    from bot.problem_notes import explain
    text = ob._collect_warning("finnhub", {"status": "partial", "errors": {"NVDA": "network: timed out"}})
    assert text == "finnhub 新聞收集部分失敗：NVDA（連不上對方網站），隔夜重點只用已有的資料"
    assert "連不上對方網站" in explain(text)[0]
    assert "NVDA，" in ob._collect_warning("fmp", {"status": "partial", "errors": {"NVDA": "x"}})
