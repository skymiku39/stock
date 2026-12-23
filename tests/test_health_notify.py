import datetime as dt
import json
from pathlib import Path

import pytest

from bot import health_notify as hn
from bot.config import Settings
from bot.utils import now_tw


class Chan:
    def __init__(self, enabled=True, ok=True, boom=False):
        self.enabled, self.ok, self.boom, self.sent = enabled, ok, boom, []

    def send_plain(self, text):
        if self.boom:
            raise RuntimeError("down")
        self.sent.append(text)
        return self.ok


NOW = now_tw().replace(hour=10, minute=5, second=0, microsecond=0)


@pytest.fixture
def checks(monkeypatch):
    """假的資料新鮮度檢查：測試直接改這個清單。"""
    items: list = []
    monkeypatch.setattr(hn, "check_data_freshness", lambda root, **kw: {"checks": list(items)})
    return items


def _check(name, status="fail", detail="沒有任何資料"):
    return {"name": name, "status": status, "detail": detail}


def _jobs(root: Path, jobs: dict):
    path = root / "data/scheduler_status.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"jobs": jobs}, ensure_ascii=False), encoding="utf-8")


def _failed(state="failed", at=NOW, error="boom"):
    return {"state": state, "finished_at": at.isoformat(), "error": error}


def _run(root, tg, dc, hours=0.0, **kw):
    return hn.run(root, settings=Settings(_env_file=None), telegram=tg, discord=dc,
                  now=NOW + dt.timedelta(hours=hours), **kw)


def _saved(root: Path):
    return json.loads((root / hn.STATE_REL).read_text(encoding="utf-8"))["problems"]


def test_announced_on_second_sighting_only_once_and_reminded_after_a_day(tmp_path, checks):
    checks.append(_check("新聞（鉅亨）"))
    tg, dc = Chan(), Chan()
    assert _run(tmp_path, tg, dc) == "" and not tg.sent
    assert _saved(tmp_path)["check:新聞（鉅亨）"]["notified_at"] == ""
    text = _run(tmp_path, tg, dc, 0.25)
    assert text.splitlines()[:3] == ["系統異常｜10:20", "新異常：", "- 新聞（鉅亨）：沒有任何資料"]
    assert text.endswith("明細：python -m bot.data_freshness 或儀表板。")
    assert tg.sent == dc.sent == [text]
    assert _run(tmp_path, tg, dc, 0.5) == "" and _run(tmp_path, tg, dc, 24) == ""
    reminder = _run(tmp_path, tg, dc, 24.25)
    assert "仍未解決（超過 24 小時）：\n- 新聞（鉅亨）" in reminder and "新異常" not in reminder
    assert _run(tmp_path, tg, dc, 24.5) == "" and len(tg.sent) == 2


def test_recovery_is_sent_once_and_removed(tmp_path, checks):
    checks.append(_check("日 K"))
    tg, dc = Chan(), Chan()
    _run(tmp_path, tg, dc)
    _run(tmp_path, tg, dc, 0.25)
    checks.clear()
    text = _run(tmp_path, tg, dc, 0.5)
    assert text.startswith("系統恢復｜10:35\n已恢復：\n- 日 K：")
    assert _saved(tmp_path) == {} and _run(tmp_path, tg, dc, 0.75) == "" and len(tg.sent) == 2


def test_problem_gone_before_notification_is_silent(tmp_path, checks):
    checks.append(_check("日 K"))
    tg, dc = Chan(), Chan()
    _run(tmp_path, tg, dc)
    checks.clear()
    assert _run(tmp_path, tg, dc, 0.25) == "" and _saved(tmp_path) == {} and not tg.sent


@pytest.mark.parametrize("tg,dc", [(Chan(ok=False), Chan(boom=True)),
                                   (Chan(enabled=False), Chan(enabled=False))])
def test_resends_next_round_when_no_channel_delivers(tmp_path, checks, tg, dc):
    checks.append(_check("日 K"))
    good = Chan()
    _run(tmp_path, tg, dc)
    assert _run(tmp_path, tg, dc, 0.25)
    assert _saved(tmp_path)["check:日 K"]["notified_at"] == ""
    assert "新異常：" in _run(tmp_path, good, dc, 0.5) and len(good.sent) == 1
    notified = _saved(tmp_path)["check:日 K"]["notified_at"]
    # 恢復訊息沒送出：保留在狀態裡；同一輪第一次看到的項目照常寫入
    checks[:] = [_check("月營收")]
    assert "已恢復：" in _run(tmp_path, tg, dc, 0.75)
    assert _saved(tmp_path)["check:日 K"]["notified_at"] == notified
    assert _saved(tmp_path)["check:月營收"]["notified_at"] == ""
    text = _run(tmp_path, good, dc, 1.0)
    assert "已恢復：" in text and "新異常：" in text and set(_saved(tmp_path)) == {"check:月營收"}


def test_one_working_channel_is_enough(tmp_path, checks):
    checks.append(_check("日 K"))
    dc = Chan()
    _run(tmp_path, Chan(boom=True), dc)
    _run(tmp_path, Chan(boom=True), dc, 0.25)
    assert len(dc.sent) == 1 and _saved(tmp_path)["check:日 K"]["notified_at"]


def test_which_jobs_and_checks_count(tmp_path, checks):
    old = NOW - dt.timedelta(days=15)
    _jobs(tmp_path, {
        "macro": _failed(error="x" * 300),
        "company": _failed("timed_out"),
        "research": {"state": "succeeded", "finished_at": NOW.isoformat()},
        "retired": _failed(at=old),
        "retired_started": {"state": "failed", "started_at": old.isoformat()},
        "health_notify": _failed(),
    })
    checks.extend([_check("排程工作"), _check("日 K", "warn"), _check("月營收", "ok"),
                   _check("磁碟空間", "warn", "剩 10 GB"), _check("模型服務", "warn", "被擋"),
                   _check("籌碼", "fail", "y" * 500)])
    problems = hn.collect_problems(tmp_path, None, NOW)
    assert set(problems) == {"job:macro", "job:company", "check:磁碟空間", "check:模型服務", "check:籌碼"}
    assert problems["job:macro"] == "工作 macro：failed（" + "x" * 160 + "）"
    assert "timed_out" in problems["job:company"]
    assert problems["check:籌碼"] == "籌碼：" + "y" * 200


def test_long_message_is_truncated():
    current = {f"check:{i}": "z" * 200 for i in range(20)}
    text = hn.build_message(list(current), [], [], {}, current, NOW)
    assert len(text) <= hn.MAX_MESSAGE_CHARS
    assert text.splitlines()[-2:] == ["…（其餘見儀表板）", "明細：python -m bot.data_freshness 或儀表板。"]


def test_dry_run_prints_without_sending_or_writing(tmp_path, checks, capsys):
    state = tmp_path / hn.STATE_REL
    state.parent.mkdir(parents=True)
    before = json.dumps({"problems": {"check:日 K": {"first_seen": NOW.isoformat(), "text": "日 K",
                                                   "notified_at": ""}}}, ensure_ascii=False)
    state.write_text(before, encoding="utf-8")
    checks.append(_check("日 K"))
    assert hn.main(["--root", str(tmp_path), "--dry-run"]) == 0
    assert "新異常：" in capsys.readouterr().out
    assert state.read_text(encoding="utf-8") == before


def test_cli_exits_zero_on_errors(tmp_path, monkeypatch):
    def broken(root, **kw):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(hn, "check_data_freshness", broken)
    assert hn.main(["--root", str(tmp_path)]) == 0
    assert not (tmp_path / hn.STATE_REL).exists()
    assert "database is locked" in next((tmp_path / "log").glob("health-notify_*.log")).read_text(encoding="utf-8")


def test_scheduler_job(tmp_path):
    from bot.scheduler import Scheduler

    def job(**overrides):
        sch = Scheduler(Settings(_env_file=None, **overrides), project_root=tmp_path, dry_run=True)
        return next((j for j in sch.jobs if j.name == "health_notify"), None)

    found = job(scheduler_health_notify_interval_min=20)
    assert found.module == "bot.health_notify" and found.interval_min == 20
    assert found.market_hours_only is False and found.extra_args == ["--root", str(tmp_path)]
    assert job(scheduler_health_notify_enabled=False) is None
    with pytest.raises(ValueError):
        Settings(_env_file=None, scheduler_health_notify_interval_min=4)


@pytest.mark.parametrize("state", ["running", "busy", "interrupted", "blocked"])
def test_notified_job_is_not_recovered_while_its_outcome_is_unknown(tmp_path, checks, state):
    tg, dc = Chan(), Chan()
    _jobs(tmp_path, {"research": _failed(error="database is locked")})
    _run(tmp_path, tg, dc)
    assert "工作 research：failed（database is locked）" in _run(tmp_path, tg, dc, 0.25)
    _jobs(tmp_path, {"research": {"state": state, "started_at": NOW.isoformat()}})  # 例如重試中
    assert _run(tmp_path, tg, dc, 0.5) == "" and len(tg.sent) == 1
    assert _saved(tmp_path)["job:research"]["text"].endswith("（database is locked）")
    _jobs(tmp_path, {"research": _failed(error="又失敗")})  # 重試又失敗：已通知過，不重複
    assert _run(tmp_path, tg, dc, 0.75) == "" and len(tg.sent) == 1


@pytest.mark.parametrize("state", ["succeeded", "partial", "waiting"])
def test_notified_job_recovers_once_it_makes_progress(tmp_path, checks, state):
    tg, dc = Chan(), Chan()
    _jobs(tmp_path, {"research": _failed()})
    _run(tmp_path, tg, dc)
    _run(tmp_path, tg, dc, 0.25)
    _jobs(tmp_path, {"research": {"state": state, "finished_at": NOW.isoformat()}})
    assert _run(tmp_path, tg, dc, 0.5).startswith("系統恢復｜")
    assert _saved(tmp_path) == {}


def test_job_that_retries_before_being_announced_stays_silent(tmp_path, checks):
    tg, dc = Chan(), Chan()
    _jobs(tmp_path, {"macro": _failed()})
    _run(tmp_path, tg, dc)
    _jobs(tmp_path, {"macro": {"state": "running", "started_at": NOW.isoformat()}})
    assert _run(tmp_path, tg, dc, 0.25) == "" and _saved(tmp_path) == {}
    _jobs(tmp_path, {"macro": {"state": "succeeded", "finished_at": NOW.isoformat()}})
    assert _run(tmp_path, tg, dc, 0.5) == "" and not tg.sent


def test_notified_job_removed_from_status_file_counts_as_recovered(tmp_path, checks):
    tg, dc = Chan(), Chan()
    _jobs(tmp_path, {"macro": _failed()})
    _run(tmp_path, tg, dc)
    _run(tmp_path, tg, dc, 0.25)
    _jobs(tmp_path, {})
    assert "已恢復" in _run(tmp_path, tg, dc, 0.5)


def test_check_is_not_recovered_in_a_round_where_a_check_itself_crashed(tmp_path, checks):
    tg, dc = Chan(), Chan()
    checks.append(_check("日 K"))
    _run(tmp_path, tg, dc)
    _run(tmp_path, tg, dc, 0.25)
    checks[:] = [_check("檢查失敗", detail="OperationalError: database is locked")]
    assert _run(tmp_path, tg, dc, 0.5) == ""  # 日 K 那項沒跑出結果，不當成恢復；檢查失敗第一次看到不發
    assert "check:日 K" in _saved(tmp_path)
    checks.clear()
    text = _run(tmp_path, tg, dc, 0.75)
    assert "已恢復：\n- 日 K：" in text and "檢查失敗" not in text


def test_default_discord_only_messages_the_owner(tmp_path, checks, monkeypatch):
    from bot.discord_notify import DiscordNotifier

    used = []
    monkeypatch.setattr(DiscordNotifier, "send_plain", lambda self, text: used.append(self) or True)
    settings = Settings(_env_file=None, discord_bot_token="T", discord_user_id="42,43",
                        discord_channel_ids="700")
    checks.append(_check("日 K"))
    for hours in (0.0, 0.25):
        hn.run(tmp_path, settings=settings, telegram=Chan(), now=NOW + dt.timedelta(hours=hours))
    assert [(n.user_ids, n.channel_ids) for n in used] == [(["42"], [])]
