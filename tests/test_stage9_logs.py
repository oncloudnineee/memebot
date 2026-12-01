"""Stage 9: logs written to a file that survives container rebuilds, and the reader the tools use."""

import importlib.util
import json
import logging
import os
import time
from pathlib import Path

import pytest

from memebot.config import ConfigError, config_from_dict, log_file_path
from memebot.logutil import log_event, register_secret, setup_logging

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("deploy_logs", ROOT / "deploy" / "logs.py")
logs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(logs)


@pytest.fixture
def restore_logging():
    root = logging.getLogger()
    old_handlers, old_level = root.handlers[:], root.level
    yield
    for h in root.handlers:
        if h not in old_handlers:
            h.close()
    root.handlers[:] = old_handlers
    root.setLevel(old_level)


def test_log_file_location():
    assert log_file_path(config_from_dict({"storage": {"db_path": "/data/memebot.db"}})) == str(
        Path("/data") / "logs" / "memebot.log")
    assert log_file_path(config_from_dict({"storage": {"db_path": ":memory:"}})) is None
    assert log_file_path(config_from_dict({"logging": {"file": ""}})) is None
    assert log_file_path(config_from_dict({"logging": {"file": "/tmp/x.log"}})) == "/tmp/x.log"
    with pytest.raises(ConfigError, match="file_max_mb"):
        config_from_dict({"logging": {"file_max_mb": 0}})


def test_bot_logs_go_to_a_rotating_json_file_with_secrets_redacted(tmp_path, restore_logging, capsys):
    path = tmp_path / "logs" / "memebot.log"
    register_secret("SUPERSECRETAPIKEY123")
    setup_logging("INFO", json_format=False, file=str(path), max_bytes=2000, backups=2)
    log = logging.getLogger("memebot.test")
    for i in range(60):
        log_event(log, "scan_done", scan_id=i, note="key SUPERSECRETAPIKEY123")
    for h in logging.getLogger().handlers:
        h.flush()
    files = sorted(p.name for p in path.parent.iterdir())
    assert files == ["memebot.log", "memebot.log.1", "memebot.log.2"]  # rotated, capped at 2 backups
    lines = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]
    assert lines and all(d["event"] == "scan_done" and d["note"] == "key ***" for d in lines)
    assert "SUPERSECRETAPIKEY123" not in capsys.readouterr().out  # console is redacted too


def test_unwritable_log_file_never_stops_the_bot(tmp_path, restore_logging, capsys):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    setup_logging("INFO", json_format=True, file=str(blocker / "memebot.log"))
    assert "cannot write the log file" in capsys.readouterr().err
    log_event(logging.getLogger("memebot.test"), "still_works")
    assert "still_works" in capsys.readouterr().out


def write(path, records, mtime):
    path.write_text("".join(json.dumps(r) + "\n" for r in records) + "not json\n", encoding="utf-8")
    os.utime(path, (mtime, mtime))


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def test_reader_orders_rotated_files_and_filters_by_time(tmp_path, capsys):
    now = time.time()
    write(tmp_path / "memebot.log.2", [{"ts": iso(now - 9 * 86400), "event": "ancient"}], now - 9 * 86400)
    write(tmp_path / "memebot.log.1", [{"ts": iso(now - 3 * 86400), "event": "old"},
                                       {"ts": iso(now - 3600), "event": "b"}], now - 3600)
    write(tmp_path / "memebot.log", [{"ts": iso(now - 60), "event": "c"}], now - 60)
    (tmp_path / "memebot.log.bak").write_text("{}\n")
    assert [d["event"] for _l, d in logs.read_log(str(tmp_path), now - 2 * 86400)] == ["b", "c"]
    assert [d["event"] for _l, d in logs.read_log(str(tmp_path), now - 30 * 86400)] == ["ancient", "old", "b", "c"]
    assert logs.main(["--hours", "2", "--dir", str(tmp_path)]) == 0
    assert [json.loads(x)["event"] for x in capsys.readouterr().out.splitlines()] == ["b", "c"]
    assert logs.main(["--dir", str(tmp_path / "missing")]) == 0
    assert "No log file" in capsys.readouterr().err
