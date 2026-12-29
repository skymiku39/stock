"""通知完整性：漏跑、漏發的檢查，待補送匣，每日工作總表。"""
import datetime as dt
import hashlib
import json
from types import SimpleNamespace

import pytest

from bot import health_notify, notify_audit as audit, notify_outbox as outbox, watchdog_notify
from bot.config import Settings
from bot.discord_notify import DiscordNotifier

TZ = dt.timezone(dt.timedelta(hours=8))
DAY = "2026-12-24"                     # 星期四


def at(clock, day=DAY):
    return dt.datetime.fromisoformat(f"{day}T{clock}:00+08:00")


def cfg(**kw):
    base = dict(discord_bot_token="t", discord_user_id="1", discord_channel_ids="9", discord_channel_system="5",
                discord_channel_collection="6", discord_channel_analysis="7", scheduler_daily_all_enabled=True,
                scheduler_company_interval_min=1440)
    return Settings(_env_file=None, **{**base, **kw})


def write(root, rel, value):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def log(root, job, clock, code=0, day=DAY):
    path = root / "log" / f"scheduler_{job}_{day.replace('-', '')}_{clock.replace(':', '')}00.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x\n" + ("" if code is None else f"# exit_code: {code}\n"), encoding="utf-8")


@pytest.fixture
def healthy(tmp_path):
    """所有工作都有動靜、今天都跑過、通知都送到的一天。"""
    now = at("23:50")
    jobs = {}
    for job in audit.enabled_jobs(tmp_path, cfg()):
        jobs[job.name] = {"state": "succeeded", "started_at": now.isoformat(), "finished_at": now.isoformat()}
        log(tmp_path, job.name, "09:00")
    write(tmp_path, "data/scheduler_status.json",
          {"heartbeat_at": now.isoformat(), "config": {"started_at": at("08:00", "2026-12-23").isoformat()}, "jobs": jobs})
    write(tmp_path, f"data/overnight_brief/{DAY}.json",
          {"date": DAY, "runs": [{"slot": "morning"}], "notified_at": f"{DAY}T08:00:02+08:00", "notify_results": {"discord": "ok"}})
    folder = f"data/daily_research/{DAY}"
    write(tmp_path, f"{folder}/collection_notify.json", {"complete": f"{DAY}T03:10:00+08:00"})
    write(tmp_path, f"{folder}/notify.json", {"sent_at": f"{DAY}T03:48:00+08:00", "results": {"discord": "ok"}})
    return tmp_path


def patch(root, rel, change):
    value = json.loads((root / rel).read_text(encoding="utf-8"))
    change(value)
    write(root, rel, value)


def drop(root, job):
    for path in (root / "log").glob(f"scheduler_{job}_2*.log"):
        path.unlink()


def test_a_complete_day_reports_nothing(healthy):
    assert audit.find_problems(healthy, cfg(), at("23:50")) == {}


def test_missed_windows_idle_jobs_and_unsent_notices_are_found(healthy):
    drop(healthy, "market_reference")
    drop(healthy, "quote_stream")
    drop(healthy, "smile_mood_log")                      # 不能被 smile_mood_log_update 的日誌蓋過去
    log(healthy, "smile_mood_log", "09:30", 4)
    (healthy / "config").mkdir()
    (healthy / "config/quote_stream.json").write_text("{}")
    patch(healthy, "data/scheduler_status.json", lambda s: (
        s["jobs"].update(quote_stream={"state": "succeeded"}),
        s["jobs"]["daily_inputs"].update(started_at=at("20:00").isoformat(), finished_at=at("20:01").isoformat())))
    (healthy / f"data/daily_research/{DAY}/collection_notify.json").unlink()
    found = audit.find_problems(healthy, cfg(), at("23:50"))
    assert set(found) == {f"notify:{DAY}:{k}" for k in (
        "job:market_reference", "job:quote_stream", "job:smile_mood_log", "job:daily_inputs", "notice:collection")}
    assert "沒有執行（時段 18:00～23:00）" in found[f"notify:{DAY}:job:market_reference"]
    # 時段還沒結束：不算；過了午夜到凌晨兩點仍看得到前一天的
    assert f"notify:{DAY}:job:market_reference" not in audit.find_problems(healthy, cfg(), at("22:00"))
    assert f"notify:{DAY}:job:market_reference" in audit.find_problems(healthy, cfg(), at("01:00", "2026-12-25"))


def test_failed_paused_unloaded_and_weekend_jobs_are_not_missing(healthy):
    for name in ("market_reference", "smile_mood_log", "overnight_brief"):
        drop(healthy, name)
    patch(healthy, "data/scheduler_status.json", lambda s: (
        s["jobs"].pop("market_reference"),                       # 排程器還沒載入的新工作
        s["jobs"]["smile_mood_log"].update(state="failed"),      # 失敗由系統異常通知發
        s["jobs"]["overnight_brief"].update(state="running")))
    assert audit.missing_jobs(healthy, cfg(), at("23:50")) == {}
    # 排程器已經用目前的程式啟動過：從來沒跑過的新工作就是漏跑
    (healthy / "x.py").write_text("")
    empty = hashlib.sha256(b"").hexdigest()
    patch(healthy, "data/scheduler_status.json",
          lambda s: s.update(runtime={"files": {"x.py": empty}, "loaded": {"x.py": empty}}))
    assert set(audit.missing_jobs(healthy, cfg(), at("23:50"))) == {"market_reference"}
    assert not [k for k in audit.missing_jobs(healthy, cfg(), at("23:50", "2026-12-26")) if "mood" in k]
    # 今天時段開始之後才載入的新工作：今天跑不到是預期中的，總表列在新工作；跑過的舊工作仍算漏跑
    patch(healthy, "data/scheduler_status.json", lambda s: s["config"].update(started_at=at("19:00").isoformat()))
    assert audit.missing_jobs(healthy, cfg(), at("23:50")) == {}
    assert "才會開始 1 個：加權指數與當沖名單" in audit.report_text(healthy, cfg(), dt.date.fromisoformat(DAY), at("23:50"))
    patch(healthy, "data/scheduler_status.json", lambda s: s["jobs"].update(market_reference={"state": "succeeded"}))
    assert set(audit.missing_jobs(healthy, cfg(), at("23:50"))) == {"market_reference"}


def test_paused_research_counts_its_pause_notice_and_a_just_started_scheduler_is_given_time(healthy):
    write(healthy, "data/research_paused.json", {"reason": "省費用"})
    folder = f"data/daily_research/{DAY}"
    (healthy / folder / "notify.json").unlink()
    key = f"notify:{DAY}:notice:research"
    assert key in audit.find_problems(healthy, cfg(), at("13:00"))
    patch(healthy, "data/scheduler_status.json", lambda s: s["config"].update(started_at=at("12:30").isoformat()))
    assert key not in audit.find_problems(healthy, cfg(), at("13:00"))
    write(healthy, f"{folder}/paused_notify.json", {"paused": f"{DAY}T15:45:08+08:00"})
    assert key not in audit.find_problems(healthy, cfg(), at("23:50"))


def test_health_notify_announces_a_missed_notice_then_drops_it_the_next_day(healthy, monkeypatch):
    monkeypatch.setattr(health_notify, "check_data_freshness", lambda root, **kw: {"checks": []})
    monkeypatch.setattr(health_notify, "_stale_jobs", lambda *a: [])
    (healthy / f"data/daily_research/{DAY}/collection_notify.json").unlink()
    sent = []
    channel = SimpleNamespace(enabled=True, send_plain=lambda text: sent.append(text) or True)
    off = SimpleNamespace(enabled=False)
    for now in (at("23:00"), at("23:15"), at("23:30")):
        health_notify.run(healthy, settings=cfg(), telegram=off, discord=channel, now=now)
    assert len(sent) == 1 and "該發卻沒發的通知：資料抓取結果" in sent[0]
    monkeypatch.setattr(audit, "find_problems", lambda *a: {})
    health_notify.run(healthy, settings=cfg(), telegram=off, discord=channel, now=at("08:00", "2026-12-25"))
    assert len(sent) == 1                                 # 跨日不會誤報「系統恢復」
    monkeypatch.setattr(audit, "find_problems", lambda *a: 1 / 0)
    health_notify.run(healthy, settings=cfg(), telegram=off, discord=channel, now=at("08:15", "2026-12-25"))


# ---- 待補送匣 ----

class Session:
    """假的 Discord：down 裡的頻道回 status。"""

    def __init__(self, down=(), status=500):
        self.down, self.status, self.posts = set(down), status, []

    def post(self, url, json=None, **kw):
        channel = url.split("/channels/")[-1].split("/")[0]
        bad = channel in self.down
        if not bad:
            self.posts.append((channel, (json or {}).get("content", "")))
        return SimpleNamespace(ok=not bad, status_code=self.status if bad else 200, json=lambda: {"id": "dm"}, text="")


def notifier(root, session, **kw):
    return DiscordNotifier("t", "", session=session, sleep=lambda s: None, channel_ids="5,6", root=root, **kw)


def test_partial_delivery_is_queued_and_only_the_missing_channel_gets_it_later(tmp_path):
    session = Session(down={"6"})
    n = notifier(tmp_path, session)
    assert n.send_plain("系統異常｜10:20\n內容")
    assert [item["targets"] for item in outbox.pending(tmp_path)] == [[["channel", "6"]]]
    later = audit.now_tw() + dt.timedelta(minutes=15)
    assert outbox.flush(tmp_path, n, later) == 0 and len(outbox.pending(tmp_path)) == 1
    session.down.clear()
    assert outbox.flush(tmp_path, n, later) == 1 and outbox.pending(tmp_path) == []
    assert [c for c, _ in session.posts] == ["5", "6"] and "補送，原訂" in session.posts[-1][1]
    rows = [json.loads(line) for path in (tmp_path / outbox.SENT_REL).glob("*.jsonl")
            for line in path.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["text"] == "系統異常｜10:20\n內容" and rows[0]["missed"] == [["channel", "6"]]


def test_total_failure_is_left_to_the_caller_and_old_items_are_given_up(tmp_path):
    n = notifier(tmp_path, Session(down={"5", "6"}))
    assert not n.send_plain("x") and outbox.pending(tmp_path) == []
    n.queue_all("x")
    now = audit.now_tw() + dt.timedelta(hours=outbox.GIVE_UP_HOURS, minutes=1)
    due = dt.datetime.fromisoformat(outbox.pending(tmp_path)[0]["due"])
    outbox.flush(tmp_path, n, now)
    assert outbox.pending(tmp_path) == [] and len(outbox.given_up(tmp_path, due.date())) == 1


@pytest.mark.parametrize("status", [500, 403])
def test_background_send_survives_in_the_outbox(tmp_path, status):
    session = Session(down={"6"}, status=status)
    n = notifier(tmp_path, session)
    n._send_with_resend("盯盤提醒", audit.now_tw())
    assert [item["targets"] for item in outbox.pending(tmp_path)] == [[["channel", "6"]]]
    assert outbox.flush(tmp_path, n, audit.now_tw()) == 0 and len(outbox.pending(tmp_path)) == 1   # 還沒到時間
    # 行程內就補送成功的不留
    other, waits = tmp_path / "b", []
    recovering = Session(down={"6"})
    m = notifier(other, recovering)
    m._sleep = lambda s: (waits.append(s), recovering.down.clear() if s >= 30 else None)
    m._send_with_resend("盯盤提醒", audit.now_tw())
    assert outbox.pending(other) == [] and [c for c, _ in recovering.posts] == ["5", "6"]


def test_embed_partial_failure_queues_the_text_version(tmp_path):
    n = notifier(tmp_path, Session(down={"6"}))
    assert n.send_embed({"title": "隔夜重點"}, fallback_text="完整文字")
    assert outbox.pending(tmp_path)[0]["text"] == "完整文字"


def test_discord_failure_is_queued_when_telegram_already_delivered(tmp_path):
    import logging
    n = notifier(tmp_path, Session(down={"5", "6"}))
    telegram = SimpleNamespace(enabled=True, send_plain=lambda t: True)
    assert health_notify._deliver("異常", [telegram, n], logging.getLogger("t"))
    assert len(outbox.pending(tmp_path)) == 1
    services = {"scheduler": {"status": "recovering", "reason": "x", "action": "start"}}
    watchdog_notify.run(tmp_path, services, settings=cfg(), telegram=telegram, discord=n, now=at("10:00"))
    assert len(outbox.pending(tmp_path)) == 2


# ---- 隔夜重點補送、總表、看門狗 ----

def test_overnight_brief_missing_on_discord_is_resent_once(healthy, monkeypatch):
    from bot import overnight_brief_rich as rich
    monkeypatch.setattr(rich, "detail_text", lambda brief, followup: "重點內容")
    rel, sent = f"data/overnight_brief/{DAY}.json", []
    channel = SimpleNamespace(send_plain=lambda text: sent.append(text) or True)
    assert not audit.repair_overnight(healthy, cfg(), at("09:30"), channel)
    patch(healthy, rel, lambda b: b["notify_results"].update(discord="failed"))
    assert not audit.repair_overnight(healthy, cfg(), at("08:40"), channel)     # 08:50 那次會補
    assert audit.repair_overnight(healthy, cfg(), at("09:30"), channel)
    assert not audit.repair_overnight(healthy, cfg(), at("09:45"), channel)
    assert sent == ["（補送，原訂 08:00）\n重點內容"]


def test_daily_report_lists_every_job_and_is_sent_once(healthy):
    drop(healthy, "history_fetch")
    drop(healthy, "macro")
    for clock, code in (("09:10", None), ("09:20", 0)):
        log(healthy, "material_news", clock, code)
    log(healthy, "company", "13:00", 1)
    write(healthy, "data/research_paused.json", {"reason": "省費用"})
    patch(healthy, "data/scheduler_status.json", lambda s: (
        s["jobs"]["company"].update(state="failed", error="exit_code=1：boom"), s["jobs"].pop("macro")))
    sent, ok = [], [False]
    channel = SimpleNamespace(enabled=True, send_plain=lambda text: sent.append(text) or ok[0])
    args = (healthy, cfg())
    assert audit.send_daily_report(*args, at("21:00"), channel) == "" and sent == []
    assert audit.send_daily_report(*args, at("23:30"), channel) == ""          # 沒送成：下一輪再送
    ok[0] = True
    text = audit.send_daily_report(*args, at("23:45"), channel)
    assert text and audit.send_daily_report(*args, at("23:59"), channel) == "" and len(sent) == 2
    assert "2 個工作有問題" in text.splitlines()[0]
    assert "失敗，還沒恢復：\n- 公司資料（最後 13:00 沒有成功：exit_code=1：boom）" in text
    assert "沒有執行：\n- 歷史股價" in text and "暫停中 1 個：每日研究（省費用）" in text
    assert "重大訊息（盤中）（2 次，中斷或失敗 1 次，最後 09:20 成功）" in text and "重啟排程器後才會開始 1 個：總經資料" in text
    assert "美股隔夜重點 08:00、資料抓取結果 03:10、每日研究結果 03:48" in text
    for job in audit.enabled_jobs(healthy, cfg()):
        assert audit.label(job.name) in text and job.name in audit.LABELS
    assert len(text) <= audit.MAX_CHARS


def test_report_missed_last_night_is_sent_the_next_day(tmp_path):
    channel = SimpleNamespace(enabled=True, send_plain=lambda text: True)
    morning = at("08:00", "2026-12-25")
    assert audit.send_daily_report(tmp_path, cfg(), morning, channel) == ""    # 剛啟用：不補昨天
    write(tmp_path, audit.STATE_REL, {"date": "2026-12-23"})
    assert audit.send_daily_report(tmp_path, cfg(), morning, channel).splitlines()[0].endswith("（補送）")
    assert audit.send_daily_report(tmp_path, cfg(), morning, channel) == ""


def test_watchdog_reports_a_dead_health_check(tmp_path):
    services = {"scheduler": {"status": "healthy"}}
    now = at("12:00")
    assert watchdog_notify.health_service(tmp_path, services, now, cfg()) is None
    write(tmp_path, health_notify.STATE_REL, {"checked_at": at("11:50").isoformat()})
    assert watchdog_notify.health_service(tmp_path, services, now, cfg())["status"] == "healthy"
    write(tmp_path, health_notify.STATE_REL, {"checked_at": at("10:00").isoformat()})
    assert watchdog_notify.health_service(tmp_path, services, now, cfg())["status"] == "stopped"
    assert watchdog_notify.health_service(tmp_path, services, now, cfg(scheduler_health_notify_enabled=False)) is None
    assert watchdog_notify.health_service(tmp_path, {"scheduler": {"status": "recovering"}}, now, cfg()) is None
    write(tmp_path, "data/scheduler_status.json", {"config": {"started_at": at("11:55").isoformat()}})
    assert watchdog_notify.health_service(tmp_path, services, now, cfg()) is None


def sent_rows(root, *rows, day=DAY):
    path = root / outbox.SENT_REL / f"{day}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps({"at": f"{day}T{clock}:09+08:00", "delivered": 2, "missed": missed, "text": text},
                                       ensure_ascii=False) + "\n" for clock, text, missed in rows), encoding="utf-8")


def test_daily_report_shows_alerts_sent_that_day_even_after_they_recovered(healthy):
    settings, day, now = cfg(), dt.date.fromisoformat(DAY), at("23:50")
    assert audit.report_text(healthy, settings, day, now).splitlines()[0].endswith("｜全部正常")
    sent_rows(healthy, ("08:00", "美股隔夜重點｜12-24（四）\nx", []),
              ("15:23", "系統異常｜15:23\n新異常：\n- 日 K 落後：2884\n- 新聞落後\n明細：x", []),
              ("15:38", "系統恢復｜15:38\n已恢復：\n- 日 K 落後：2884", []),
              ("15:45", "資料抓取｜2026-12-24\nx", []), ("15:45", "每日研究｜2026-12-24｜暫停中\n原因：x", []),
              ("16:00", "（補送，原訂 13:00）\n微笑盯盤 2330：跌破月線", []), ("03:48", "每日研究｜2026-12-24｜全部完成", []))
    text = audit.report_text(healthy, settings, day, now)
    assert text.splitlines()[0] == "每日工作總表｜2026-12-24｜目前正常，今天發過 1 則異常"
    assert ("今天發過的異常與恢復：\n- 15:23 系統異常：日 K 落後：2884（共 2 項）\n- 15:38 系統恢復：日 K 落後：2884\n"
            "今天的其他通知：每日研究｜2026-12-24｜暫停中 15:45、微笑盯盤 2330：跌破月線 16:00\n") in text
    sent_rows(healthy, *((f"{9 + i // 2:02d}:{i % 2 * 30:02d}", f"系統異常｜x\n新異常：\n- 第{i}項", []) for i in range(12)))
    text = audit.report_text(healthy, settings, day, now)
    assert "更早還有 4 則" in text and "第11項" in text and "第3項" not in text and len(text) <= audit.MAX_CHARS


def test_a_chat_bot_that_lost_discord_is_reported_until_it_is_back(healthy):
    now, settings, status = at("12:00"), cfg(), "data/discord_chat/status.json"

    def job(state, started):
        patch(healthy, "data/scheduler_status.json", lambda s: s["jobs"].update(
            discord_chat={"state": state, "started_at": at(started).isoformat()}))
    job("running", "08:00")
    assert audit.chat_problem(healthy, now) == ""                                # 舊版沒有狀態檔：不亂報
    write(healthy, status, {"online": True, "beat_at": at("11:44").isoformat()})
    assert "12-24 11:44 起沒有連上 Discord" in audit.chat_problem(healthy, now)
    assert audit.find_problems(healthy, settings, now)[f"notify:{DAY}:chat"]
    write(healthy, status, {"online": True, "beat_at": at("11:55").isoformat()})
    assert audit.chat_problem(healthy, now) == ""
    write(healthy, status, {"online": False, "beat_at": at("09:00").isoformat()})
    job("running", "11:50")                                                      # 剛重新啟動：給它時間
    assert audit.chat_problem(healthy, now) == ""
    job("succeeded", "08:00")                                                    # 沒在跑：別的檢查會說
    assert audit.chat_problem(healthy, now) == ""


def test_report_opened_early_in_the_day_does_not_call_waiting_work_a_failure(healthy):
    """總表按鈕隨時能點：剛跨日時，還沒輪到的工作與還沒到期限的通知不能說成沒有執行、沒有送達。"""
    now, day = at("02:21", "2026-12-25"), dt.date(2026, 12, 25)
    patch(healthy, "data/scheduler_status.json", lambda s: [job.update(
        last_success_at=at("00:40", "2026-12-25").isoformat()) for job in s["jobs"].values()])
    write(healthy, "config/market_holidays.json", {"closed": ["2026-12-25"]})
    text = audit.report_text(healthy, cfg(), day, now)
    assert text.splitlines()[0] == "每日工作總表｜2026-12-25｜全部正常" and "今天台股休市。" in text
    assert "沒有執行" not in text and "沒有送達" not in text and "美股隔夜重點 還沒送（09:10 前）" in text
    assert "盤中時段才執行" in text and "當日輸入（上次成功 12-25 00:40）" in text
    text = audit.report_text(healthy, cfg(), day, at("21:30", "2026-12-25"))
    assert "沒有執行：" in text and "則通知沒送達" in text.splitlines()[0]


def test_a_settled_paper_day_without_its_result_notice_is_reported(healthy):
    settings = cfg(scheduler_daytrade_paper_enabled=True, discord_channel_intraday="8")
    key = f"notify:{DAY}:notice:daytrade_paper"
    assert key not in audit.find_problems(healthy, settings, at("15:00"))        # 沒結算（休市）就不該有通知
    write(healthy, f"data/daytrade_paper/{DAY}/records.json", {"date": DAY})
    assert key not in audit.find_problems(healthy, settings, at("13:50"))        # 還沒到期限
    assert "當沖模擬盤每日結果" in audit.find_problems(healthy, settings, at("15:00"))[key]
    assert key not in audit.find_problems(healthy, cfg(discord_channel_intraday="8"), at("15:00"))   # 沒啟用
    write(healthy, f"data/daytrade_paper/{DAY}/notify.json", {"result": f"{DAY}T13:40:20+08:00"})
    assert key not in audit.find_problems(healthy, settings, at("15:00"))
