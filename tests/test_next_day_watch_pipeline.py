from __future__ import annotations

import datetime as dt
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import bot.next_day_watch_pipeline as pipeline


def test_catalyst_events_includes_recent_wwdc_supply_chain(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "data" / "calendar" / "global_tech_events.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({
            "entries": [{
                "date": "2026-06-08",
                "end_date": "2026-06-12",
                "title": "WWDC 2026 Keynote",
                "event_type": "keynote",
                "organizer": "AAPL",
                "canonical_key": "wwdc-2026-keynote",
                "enabled": True,
                "tickers": ["2317", "2330"],
            }],
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        pipeline,
        "now_tw",
        lambda: dt.datetime(2026, 6, 9, 18, 0, tzinfo=dt.timezone(dt.timedelta(hours=8))),
    )
    monkeypatch.setattr(
        "bot.conference_calendar.load_calendar",
        lambda _root: [],
    )
    monkeypatch.setattr(
        "bot.global_event_calendar.ensure_global_events_fresh",
        lambda **_kwargs: None,
    )
    target = dt.date(2026, 6, 10)
    events = pipeline._catalyst_events(target, tmp_path, logging.getLogger("test"))
    tickers = {e["ticker"] for e in events}
    assert "2317" in tickers
    assert any(e.get("event") == "全球科技" for e in events)


def test_events_to_event_focus_preserves_rule_events_without_llm() -> None:
    focus = pipeline._events_to_event_focus([
        {"ticker": "2330", "name": "台積電", "event": "法說會", "event_time": "上午"},
        {"ticker": "2317", "name": "鴻海", "event": "法說會", "event_time": "上午"},
        {"ticker": "2330", "name": "台積電", "event": "全球科技", "event_time": "明日", "title": "GTC"},
    ])

    assert len(focus) == 2
    assert focus[0]["event"] == "法說會"
    assert {row["ticker"] for row in focus[0]["tickers"]} == {"2330", "2317"}
    assert focus[1]["title"] == "GTC"


def test_run_next_day_watch_scans_llm_discovered_candidates(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        pipeline,
        "now_tw",
        lambda: dt.datetime(2026, 6, 2, 18, 0, tzinfo=dt.timezone(dt.timedelta(hours=8))),
    )
    monkeypatch.setattr(pipeline, "fetch_today_news", lambda **_kwargs: [])
    monkeypatch.setattr(pipeline, "news_to_compact_text", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(pipeline, "fetch_macro_snapshot", lambda **_kwargs: object())
    monkeypatch.setattr(pipeline, "macro_to_dict", lambda _snap: {"adr_premiums": []})
    monkeypatch.setattr(pipeline, "_macro_summary_text", lambda _macro: "macro")
    monkeypatch.setattr(pipeline, "_catalyst_events", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(pipeline, "_watchlist_tickers", lambda _root: [])
    monkeypatch.setattr(pipeline, "_consensus_tickers_today", lambda _root: [])
    monkeypatch.setattr(
        "bot.conference_calendar.ensure_calendar_fresh",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "bot.global_event_calendar.ensure_global_events_fresh",
        lambda *_args, **_kwargs: None,
    )

    scan_calls: list[list[str]] = []

    def fake_scan(tickers, **_kwargs):
        pool = list(tickers)
        scan_calls.append(pool)
        if "2301" not in pool:
            return {}
        return {
            "2301": {
                "close": 120.0,
                "pct_1d": 4.2,
                "vol_ratio": 2.1,
                "strength_score": 82.0,
                "foreign_net": 1300.0,
                "investment_trust_net": 200.0,
            }
        }

    monkeypatch.setattr(pipeline, "_scan_today_strength", fake_scan)

    class FakeGeminiClient:
        enabled = True

        def __init__(self, **_kwargs) -> None:
            pass

    monkeypatch.setattr(pipeline, "GeminiClient", FakeGeminiClient)

    def fake_gemini_call(prompt_id: str, **_kwargs):
        if prompt_id == "next_day_radar":
            return (
                json.dumps({
                    "market_tone": "risk_on",
                    "overall_brief": "brief",
                    "carry_themes": [{
                        "theme": "AI伺服器",
                        "heat": 5,
                        "candidate_tickers": [{
                            "ticker": "2301",
                            "name": "光寶科",
                            "entry_logic": "強勢承接",
                        }],
                    }],
                    "event_focus": [],
                    "strong_carry": [],
                }),
                {},
            )
        return ("brief md", {"prompt_id": prompt_id, "prompt_version": "test"})

    monkeypatch.setattr(pipeline, "gemini_call", fake_gemini_call)

    report = pipeline.run_next_day_watch(
        project_root=tmp_path,
        settings=SimpleNamespace(gemini_api_key="key", gemini_model="model"),
        force_refresh_technicals=False,
    )

    assert scan_calls == [[], ["2301"]]
    assert report.rankings[0].ticker == "2301"
    assert report.rankings[0].strength_score == 82.0
    assert report.rankings[0].today_pct_change == 4.2


def test_run_next_day_watch_keeps_rule_event_focus_when_llm_disabled(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        pipeline,
        "now_tw",
        lambda: dt.datetime(2026, 6, 2, 18, 0, tzinfo=dt.timezone(dt.timedelta(hours=8))),
    )
    monkeypatch.setattr(pipeline, "fetch_today_news", lambda **_kwargs: [])
    monkeypatch.setattr(pipeline, "news_to_compact_text", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(pipeline, "fetch_macro_snapshot", lambda **_kwargs: object())
    monkeypatch.setattr(pipeline, "macro_to_dict", lambda _snap: {"adr_premiums": []})
    monkeypatch.setattr(pipeline, "_macro_summary_text", lambda _macro: "macro")
    monkeypatch.setattr(
        pipeline,
        "_catalyst_events",
        lambda *_args, **_kwargs: [{
            "ticker": "2330",
            "name": "台積電",
            "event": "法說會",
            "event_time": "上午",
            "title": "",
        }],
    )
    monkeypatch.setattr(pipeline, "_watchlist_tickers", lambda _root: [])
    monkeypatch.setattr(pipeline, "_consensus_tickers_today", lambda _root: [])
    monkeypatch.setattr(
        pipeline,
        "_scan_today_strength",
        lambda *_args, **_kwargs: {
            "2330": {
                "close": 100.0,
                "pct_1d": 1.0,
                "vol_ratio": 1.2,
                "strength_score": 60.0,
            },
        },
    )
    monkeypatch.setattr(
        "bot.conference_calendar.ensure_calendar_fresh",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "bot.global_event_calendar.ensure_global_events_fresh",
        lambda *_args, **_kwargs: None,
    )

    class FakeGeminiClient:
        enabled = False

        def __init__(self, **_kwargs) -> None:
            pass

    monkeypatch.setattr(pipeline, "GeminiClient", FakeGeminiClient)

    report = pipeline.run_next_day_watch(
        project_root=tmp_path,
        settings=SimpleNamespace(gemini_api_key="", gemini_model="model"),
        force_refresh_technicals=False,
    )

    assert report.catalyst_count == 1
    assert report.event_focus[0]["tickers"][0]["ticker"] == "2330"
    payload = json.loads((Path(report.output_dir) / "report.json").read_text(encoding="utf-8"))
    assert payload["event_focus"][0]["event"] == "法說會"


def test_run_next_day_watch_mirrors_report_files(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        pipeline,
        "now_tw",
        lambda: dt.datetime(2026, 6, 2, 18, 0, tzinfo=dt.timezone(dt.timedelta(hours=8))),
    )
    monkeypatch.setattr(pipeline, "fetch_today_news", lambda **_kwargs: [])
    monkeypatch.setattr(pipeline, "news_to_compact_text", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(pipeline, "fetch_macro_snapshot", lambda **_kwargs: object())
    monkeypatch.setattr(pipeline, "macro_to_dict", lambda _snap: {"adr_premiums": []})
    monkeypatch.setattr(pipeline, "_macro_summary_text", lambda _macro: "macro")
    monkeypatch.setattr(pipeline, "_catalyst_events", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(pipeline, "_watchlist_tickers", lambda _root: [])
    monkeypatch.setattr(pipeline, "_consensus_tickers_today", lambda _root: [])
    monkeypatch.setattr(pipeline, "_scan_today_strength", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(
        "bot.conference_calendar.ensure_calendar_fresh",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "bot.global_event_calendar.ensure_global_events_fresh",
        lambda *_args, **_kwargs: None,
    )

    class FakeGeminiClient:
        enabled = False

        def __init__(self, **_kwargs) -> None:
            pass

    monkeypatch.setattr(pipeline, "GeminiClient", FakeGeminiClient)
    mirrored: list = []
    monkeypatch.setattr(
        pipeline,
        "mirror_file_to_cloud",
        lambda path, *, root=None: mirrored.append(Path(path)) or True,
    )

    pipeline.run_next_day_watch(
        project_root=tmp_path,
        settings=SimpleNamespace(gemini_api_key="", gemini_model="model"),
        force_refresh_technicals=False,
    )

    assert any(p.name == "report.json" for p in mirrored)


def test_paused_model_is_recorded_as_error_and_rule_based_report_is_still_written(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        pipeline,
        "now_tw",
        lambda: dt.datetime(2026, 6, 2, 18, 0, tzinfo=dt.timezone(dt.timedelta(hours=8))),
    )
    monkeypatch.setattr(pipeline, "fetch_today_news", lambda **_kwargs: [])
    monkeypatch.setattr(pipeline, "news_to_compact_text", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(pipeline, "fetch_macro_snapshot", lambda **_kwargs: object())
    monkeypatch.setattr(pipeline, "macro_to_dict", lambda _snap: {"adr_premiums": []})
    monkeypatch.setattr(pipeline, "_macro_summary_text", lambda _macro: "macro")
    monkeypatch.setattr(pipeline, "_catalyst_events", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(pipeline, "_watchlist_tickers", lambda _root: [("2330", "台積電")])
    monkeypatch.setattr(pipeline, "_consensus_tickers_today", lambda _root: [])
    monkeypatch.setattr(pipeline, "_scan_today_strength", lambda tickers, **_kwargs: {
        t: {"ticker": t, "name": "台積電", "strength_score": 70.0, "pct_change": 2.0} for t in tickers})
    monkeypatch.setattr("bot.conference_calendar.ensure_calendar_fresh", lambda *_a, **_k: None)
    monkeypatch.setattr("bot.global_event_calendar.ensure_global_events_fresh", lambda *_a, **_k: None)
    monkeypatch.setattr(pipeline, "mirror_file_to_cloud", lambda path, *, root=None: True)

    class FakeGeminiClient:
        enabled = True

        def __init__(self, **_kwargs) -> None:
            pass

    monkeypatch.setattr(pipeline, "GeminiClient", FakeGeminiClient)
    calls: list = []

    def paused(prompt_id: str, **kwargs):
        calls.append((prompt_id, kwargs.get("root")))
        return None, {"error": "model quota unavailable", "deferred": True, "error_kind": "quota"}

    monkeypatch.setattr(pipeline, "gemini_call", paused)
    # 目標日那個月的行事曆月檔存在（存的是空清單＝確實沒有法說會）
    month_file = tmp_path / "data" / "calendar" / "conferences_2026-06.json"
    month_file.parent.mkdir(parents=True)
    month_file.write_text('{"entries": []}', encoding="utf-8")
    report = pipeline.run_next_day_watch(
        project_root=tmp_path,
        settings=SimpleNamespace(gemini_api_key="key", gemini_model="model"),
        force_refresh_technicals=False,
    )

    # prompt 與呼叫紀錄都要跟著 --root，不是目前工作目錄
    assert calls == [("next_day_radar", tmp_path), ("next_day_brief", tmp_path)]
    assert [e.split("：")[0] for e in report.errors] == [
        "next_day_radar: 模型沒有回覆（模型暫停中，這次沒有送出",
        "next_day_brief: 模型沒有回覆（模型暫停中，這次沒有送出",
    ]
    assert report.brief_md == "" and [r.ticker for r in report.rankings] == ["2330"]
    out = tmp_path / "data" / "next_day_watch" / report.target_date
    assert (out / "report.json").exists() and not (out / "next_day_brief.md").exists()

    # 輸出被 max_tokens 截斷：radar（JSON）解析失敗要寫明是截斷；brief（純文字）照存但附警告並記進 errors
    def truncated(prompt_id: str, **kwargs):
        meta = {"prompt_id": prompt_id, "prompt_version": "1", "truncated": True, "stop_reason": "max_tokens"}
        return ('{"market_tone": "bull", "carry_the' if prompt_id == "next_day_radar" else "明日觀察前半段"), meta

    monkeypatch.setattr(pipeline, "gemini_call", truncated)
    report = pipeline.run_next_day_watch(
        project_root=tmp_path,
        settings=SimpleNamespace(gemini_api_key="key", gemini_model="model"),
        force_refresh_technicals=False,
    )
    warning = "模型輸出因長度上限被截斷，內容不完整"
    assert report.errors == [f"next_day_radar: {warning}，無法解析成 JSON", f"next_day_brief: {warning}"]
    assert report.brief_md.startswith("明日觀察前半段") and warning in report.brief_md
    assert warning in (out / "next_day_brief.md").read_text(encoding="utf-8")
    assert json.loads((out / "report.json").read_text(encoding="utf-8"))["errors"] == report.errors

    # 沒有截斷時不加警告
    def complete(prompt_id: str, **kwargs):
        return ('{"market_tone": "bull"}' if prompt_id == "next_day_radar" else "明日觀察"), {"prompt_id": prompt_id}

    monkeypatch.setattr(pipeline, "gemini_call", complete)
    report = pipeline.run_next_day_watch(
        project_root=tmp_path,
        settings=SimpleNamespace(gemini_api_key="key", gemini_model="model"),
        force_refresh_technicals=False,
    )
    assert report.errors == [] and report.brief_md == "明日觀察"

    # 月檔不存在＝行事曆資料未取得：要記成錯誤並寫進給模型的事件說明，不能當成「當天沒有法說會」
    month_file.unlink()
    prompts: list = []

    def capture(prompt_id: str, **kwargs):
        prompts.append(str(kwargs))
        return None, {"error": "model quota unavailable", "deferred": True, "error_kind": "quota"}

    monkeypatch.setattr(pipeline, "gemini_call", capture)
    report = pipeline.run_next_day_watch(
        project_root=tmp_path,
        settings=SimpleNamespace(gemini_api_key="key", gemini_model="model"),
        force_refresh_technicals=False,
    )
    assert report.errors[0].startswith("calendar: ") and "2026-06 的資料未取得" in report.errors[0]
    assert "2026-06 的資料未取得" in prompts[0]
