"""休市日微笑盯盤直接結束：不登入券商，也不查交易所報價。"""
import datetime as dt
import json

import pytest

from bot import smile_watch


@pytest.mark.parametrize("day, watched", [(25, False), (28, True)])
def test_config_mode_ends_on_market_holidays(tmp_path, monkeypatch, day, watched):
    config = tmp_path / "config"
    config.mkdir()
    (config / "market_holidays.json").write_text(json.dumps({"closed": ["2026-12-25"]}), encoding="utf-8")
    (config / "smile_watch.json").write_text("{}", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(smile_watch, "now_tw", lambda: dt.datetime(2026, 12, day, 9, 5))
    monkeypatch.setattr(smile_watch, "load_targets", lambda path: [object()])
    calls = []
    monkeypatch.setattr(smile_watch, "_watch", lambda *a: calls.append(1) or 0)
    assert smile_watch.main(["--config", "config/smile_watch.json", "--out-dir", str(tmp_path / "out")]) == 0
    assert bool(calls) is watched
