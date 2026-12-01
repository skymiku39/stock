"""券商庫存查詢搬到獨立行程：序列化往返、子行程各種結束方式的處理。"""
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot import broker_query, smile_watch
from bot.lot_view import Lot, Sale
from bot.portfolio import BrokerPosition, BrokerPositionsSnapshot

SNAPSHOT = BrokerPositionsSnapshot(
    broker="shioaji", account="9A95-***1234", asof="2026-11-30T12:00:00+08:00", simulation=False,
    positions=[BrokerPosition("1514", 4, 78.01, 69.0, -37261.0, account="9A95-***1234")],
    share_positions=[BrokerPosition("0050", 100, 90.0, 95.7, 570.0)],
    lot_history={"1514": {
        "remaining": [Lot("2026-08-04", 1, 98540.0, "A1"), Lot("2026-11-03", 1, 80114.0)],
        "sales": [Sale("2026-11-23", 1, 68596.0, (Lot("2026-08-04", 1, 98540.0, "A0"),), "S1")]}},
    lot_history_error="")


def _fake_run(payload=None, returncode=0, raises=None, seen=None):
    def run(command, **kwargs):
        if seen is not None:
            seen.update(command=command, kwargs=kwargs)
        if raises is not None:
            raise raises
        if payload is not None:
            Path(command[command.index("--out") + 1]).write_text(payload, encoding="utf-8")
        return SimpleNamespace(returncode=returncode)
    return run


def test_snapshot_survives_json_round_trip():
    data = json.loads(json.dumps(broker_query.snapshot_to_dict(SNAPSHOT)))
    assert broker_query.snapshot_from_dict(data) == SNAPSHOT


def test_isolated_fetch_passes_flags_but_no_credentials(monkeypatch):
    seen = {}
    monkeypatch.setattr(broker_query.subprocess, "run", _fake_run(
        json.dumps(broker_query.snapshot_to_dict(SNAPSHOT)), seen=seen))
    settings = SimpleNamespace(simulation=False, api_key="KEY-SHOULD-NOT-LEAK",
                               secret_key="SECRET-SHOULD-NOT-LEAK")
    got = broker_query.fetch_positions_isolated(settings, lots_since={"1514": "2026-11-23"})
    assert got == SNAPSHOT
    command = seen["command"]
    assert command[:3] == [sys.executable, "-m", "bot.broker_query"]
    assert "--real" in command
    assert json.loads(command[command.index("--lots-since") + 1]) == {"1514": "2026-11-23"}
    assert not any("SHOULD-NOT-LEAK" in part for part in command)
    assert "env" not in seen["kwargs"]  # 金鑰由子行程自己讀 .env


def test_simulation_settings_do_not_ask_for_real_account(monkeypatch):
    seen = {}
    monkeypatch.setattr(broker_query.subprocess, "run", _fake_run(
        json.dumps(broker_query.snapshot_to_dict(SNAPSHOT)), seen=seen))
    broker_query.fetch_positions_isolated(SimpleNamespace(simulation=True))
    assert "--real" not in seen["command"] and "--lots-since" not in seen["command"]


def test_crash_after_writing_result_still_returns_positions(monkeypatch):
    warnings = []
    logger = SimpleNamespace(warning=lambda *args: warnings.append(args))
    monkeypatch.setattr(broker_query.subprocess, "run", _fake_run(
        json.dumps(broker_query.snapshot_to_dict(SNAPSHOT)), returncode=-1073741819))
    got = broker_query.fetch_positions_isolated(SimpleNamespace(simulation=False), logger=logger)
    assert got == SNAPSHOT
    assert warnings and "0xC0000005" in warnings[0][1:]


@pytest.mark.parametrize("run, expected", [
    (_fake_run(returncode=-1073741819), "沒有留下結果（結束碼 0xC0000005）"),
    (_fake_run("{not json"), "讀不懂"),
    (_fake_run('{"positions": [{"unknown": 1}]}'), "讀不懂"),
    (_fake_run(raises=subprocess.TimeoutExpired("x", 5)), "沒有結束"),
    (_fake_run(raises=OSError("boom")), "無法啟動"),
])
def test_child_failures_become_error_snapshots(monkeypatch, run, expected):
    monkeypatch.setattr(broker_query.subprocess, "run", run)
    got = broker_query.fetch_positions_isolated(SimpleNamespace(simulation=False), timeout_seconds=5)
    assert expected in got.error and got.positions == [] and got.simulation is False


def test_watch_treats_child_failure_as_query_failure(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(broker_query.subprocess, "run", _fake_run(returncode=1))
    settings = SimpleNamespace(model_copy=lambda update: SimpleNamespace(**update))
    with pytest.raises(RuntimeError, match="讀取券商庫存失敗"):
        smile_watch.fetch_real_holdings(settings, ["1514"])


def test_real_child_process_reports_missing_credentials(tmp_path):
    """真的啟動子行程（不連線）：沒有金鑰時，錯誤要經結果檔傳回來。"""
    env = {k: v for k, v in os.environ.items() if k.upper() not in {"API_KEY", "SECRET_KEY"}}
    env.update(API_KEY="", SECRET_KEY="")
    out = tmp_path / "snapshot.json"
    done = subprocess.run([sys.executable, "-m", "bot.broker_query", "--out", str(out), "--real"],
                          cwd=tmp_path, env=env, timeout=120, capture_output=True)
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    got = broker_query.snapshot_from_dict(json.loads(out.read_text(encoding="utf-8")))
    assert "API_KEY" in got.error and got.simulation is False and got.positions == []
