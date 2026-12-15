import json
from pathlib import Path

from bot import daily_research as daily
from bot import research_notify as rn


class Chan:
    def __init__(self, enabled=True, ok=True, boom=False):
        self.enabled, self.ok, self.boom, self.sent = enabled, ok, boom, []

    def send_plain(self, text):
        if self.boom:
            raise RuntimeError("down")
        self.sent.append(text)
        return self.ok


def _state(**kw):
    base = {"date": "2026-12-10", "requested": 10, "completed": 0, "research_completed": 0, "excluded": [],
            "pending": [f"T{i}" for i in range(10)], "complete": False, "model_blocked": False, "error": "",
            "collection_complete": True, "official_complete": True, "daily_inputs": {"complete": True}}
    return {**base, **kw}


def _saved(root: Path):
    return json.loads((root / "data/daily_research/2026-12-10/notify.json").read_text(encoding="utf-8"))


def test_text_for_each_kind():
    blocked = rn.summary_text(_state(model_blocked=True, error="Model blocked 10 symbols: unsupported"))
    assert "模型無法使用" in blocked and "原因：Model blocked 10 symbols" in blocked and "待完成：" not in blocked
    partial = rn.summary_text(_state(completed=7, research_completed=5, pending=["A", "B", "C"],
                                     official_complete=False))
    assert "部分完成" in partial and "完成 7 / 10 檔" in partial and "待完成：A、B、C" in partial
    assert "資料缺口：官方財務" in partial
    done = rn.summary_text(_state(completed=10, research_completed=10, pending=[], complete=True))
    assert "全部完成" in done and "不是買賣建議" in done and "資料缺口" not in done


def test_sends_once_per_level_and_only_when_better(tmp_path: Path):
    tg, dc = Chan(), Chan()
    blocked = _state(model_blocked=True, error="x")
    assert rn.notify(tmp_path, blocked, telegram=tg, discord=dc)["kind"] == "blocked"
    assert rn.notify(tmp_path, blocked, telegram=tg, discord=dc) is None          # 同一級不重送
    partial = _state(completed=4, pending=["A"])
    assert rn.notify(tmp_path, partial, telegram=tg, discord=dc)["results"] == {"telegram": "ok", "discord": "ok"}
    assert rn.notify(tmp_path, _state(completed=6, pending=["A"]), telegram=tg, discord=dc) is None
    done = _state(completed=10, pending=[], complete=True)
    assert rn.notify(tmp_path, done, telegram=tg, discord=dc)["kind"] == "complete"
    assert rn.notify(tmp_path, partial, telegram=tg, discord=dc) is None          # 變差也不送
    assert len(tg.sent) == len(dc.sent) == 3 and _saved(tmp_path)["kind"] == "complete"
    assert rn.notify(tmp_path, {**blocked, "date": "2026-12-11"}, telegram=tg, discord=dc)   # 隔天重新開始


def test_one_channel_failing_does_not_stop_the_other(tmp_path: Path):
    tg, dc = Chan(boom=True), Chan()
    record = rn.notify(tmp_path, _state(completed=3), telegram=tg, discord=dc)
    assert record["results"] == {"telegram": "failed", "discord": "ok"} and len(dc.sent) == 1
    assert _saved(tmp_path)["results"]["telegram"] == "failed"
    assert "沒送出的頻道：telegram" in (tmp_path / "log").glob("*.log").__next__().read_text(encoding="utf-8")


def test_nothing_recorded_when_no_channel_delivers(tmp_path: Path):
    record = rn.notify(tmp_path, _state(completed=3), telegram=Chan(ok=False), discord=Chan(enabled=False))
    assert record["results"] == {"telegram": "failed", "discord": "skipped"}
    assert not (tmp_path / "data/daily_research/2026-12-10/notify.json").exists()
    tg = Chan()
    assert rn.notify(tmp_path, _state(completed=3), telegram=tg, discord=Chan(enabled=False)) and len(tg.sent) == 1


def test_cli_notifies_after_a_run_unless_disabled(tmp_path: Path, monkeypatch):
    calls = []

    def fake_run(root, collect_only=False):
        day = root / "data/daily_research" / daily.now_tw().date().isoformat()
        day.mkdir(parents=True, exist_ok=True)
        (day / "status.json").write_text(json.dumps(
            {"date": day.name, "phase": "collected" if collect_only else "partial", "completed": 1}), encoding="utf-8")
        return 3

    monkeypatch.setattr(daily, "run_daily", fake_run)
    monkeypatch.setattr(rn, "notify", lambda root, state, **kw: calls.append(state["phase"]))
    assert daily.main(["--root", str(tmp_path)]) == 3 and calls == ["partial"]
    assert daily.main(["--root", str(tmp_path), "--no-notify"]) == 3 and calls == ["partial"]
    assert daily.main(["--root", str(tmp_path), "--collect-only"]) == 3 and calls == ["partial"]


def test_failed_channel_is_retried_alone_and_at_most_three_times(tmp_path: Path):
    tg, dc = Chan(ok=False), Chan()
    state = _state(completed=3)
    assert rn.notify(tmp_path, state, telegram=tg, discord=dc)["results"] == {"telegram": "failed", "discord": "ok"}
    for attempt in range(1, rn.MAX_RETRIES + 1):                      # 之後每一輪只補 Telegram
        record = rn.notify(tmp_path, _state(completed=3 + attempt), telegram=tg, discord=dc)
        assert record["retries"] == attempt and record["results"] == {"telegram": "failed", "discord": "ok"}
    assert rn.notify(tmp_path, state, telegram=tg, discord=dc) is None  # 補送次數用完就不再試
    assert len(tg.sent) == 1 + rn.MAX_RETRIES and len(dc.sent) == 1     # Discord 沒有被重送


def test_retry_success_stops_further_retries_and_worse_state_is_not_sent(tmp_path: Path):
    dc = Chan()
    rn.notify(tmp_path, _state(completed=3), telegram=Chan(boom=True), discord=dc)
    tg = Chan()
    assert rn.notify(tmp_path, _state(model_blocked=True), telegram=tg, discord=dc) is None  # 變差：不補送
    record = rn.notify(tmp_path, _state(completed=4), telegram=tg, discord=dc)
    assert record["results"] == {"telegram": "ok", "discord": "ok"} and "完成 4 / 10 檔" in tg.sent[0]
    assert _saved(tmp_path)["results"]["telegram"] == "ok"
    assert rn.notify(tmp_path, _state(completed=5), telegram=tg, discord=dc) is None
    assert len(tg.sent) == 1 and len(dc.sent) == 1


def test_corrupt_notify_record_does_not_block_sending(tmp_path: Path):
    path = tmp_path / "data/daily_research/2026-12-10/notify.json"
    path.parent.mkdir(parents=True)
    path.write_text("[1, 2]", encoding="utf-8")
    tg = Chan()
    assert rn.notify(tmp_path, _state(completed=3), telegram=tg, discord=Chan())["kind"] == "partial"
    assert len(tg.sent) == 1


def test_text_lists_symbols_stopped_by_the_daily_rejection_limit():
    text = rn.summary_text(_state(completed=8, pending=["A", "B"], rejected_capped=["A"]))
    assert rn.kind_of(_state(completed=8, rejected_capped=["A"])) == "partial"
    assert "其中 1 檔當天拒收已達上限，停到隔天：A" in text
    assert "拒收已達上限" not in rn.summary_text(_state(completed=8, pending=["A"]))


def test_text_lists_symbols_stopped_by_the_daily_failure_limit():
    text = rn.summary_text(_state(completed=8, pending=["A", "B"], failed_capped=["B"]))
    assert rn.kind_of(_state(completed=8, failed_capped=["B"])) == "partial"
    assert "其中 1 檔當天失敗（拒答、截斷或執行例外）已達上限，停到隔天：B" in text
    assert "拒收已達上限" not in text
    assert "已達上限" not in rn.summary_text(_state(completed=8, pending=["A"]))
