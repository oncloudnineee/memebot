#!/usr/bin/env python3
"""Print the dashboard's data as one JSON line: the bot's numbers + container health from docker.

Runs on the server with the system python3 (standard library only); the laptop dashboard calls:
    ssh memebot "cd memebot && python3 deploy/dashboard_data.py"
Read-only: it never changes the bot, and it never prints secrets.
"""

import json
import os
import subprocess
import sys
import time
from collections import Counter

os.chdir(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from logs import LOG_DIR, read_log  # noqa: E402  (deploy/logs.py)


def run(args, timeout=90):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(args, 1, "", type(exc).__name__)


def container_state():
    p = run(["docker", "compose", "ps", "--all", "--format", "json", "memebot"], timeout=30)
    for line in p.stdout.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        for item in d if isinstance(d, list) else [d]:
            if isinstance(item, dict):
                return {"state": item.get("State"), "status": item.get("Status"), "health": item.get("Health")}
    return {"state": "unknown", "status": (p.stderr or "docker compose ps failed").strip()[:200]}


def _log_records(hours):
    """(source, records): the persistent log file if the bot writes one, otherwise docker's (since last restart)."""
    records = [d for _line, d in read_log(LOG_DIR, time.time() - hours * 3600)]
    if records:
        return "file", records
    p = run(["docker", "compose", "logs", "--since", f"{hours}h", "--no-log-prefix", "memebot"])
    out = []
    for line in p.stdout.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict):
            out.append(d)
    return "docker", out


def log_health(hours=24):
    source, records = _log_records(hours)
    levels, events = Counter(), Counter()
    problems, started = [], None
    for d in records:
        level, event = str(d.get("level", "")), str(d.get("event", ""))
        levels[level] += 1
        events[event] += 1
        if event == "bot_started":
            started = d.get("ts")
        if level in ("warning", "error", "critical"):
            detail = d.get("error") or d.get("reason") or d.get("message") or ""
            problems.append({"ts": d.get("ts"), "level": level, "event": event, "detail": str(detail)[:160]})
    return {
        "hours": hours,
        "warnings": levels["warning"],
        "errors": levels["error"] + levels["critical"],
        "events": dict(events.most_common(80)),
        "recent_problems": problems[-12:],
        "last_started": started,
        "restarts": events["bot_started"],
        "source": source,
    }


def main():
    out = {"collected_at": time.time(), "container": container_state(), "logs": log_health()}
    p = run(["docker", "compose", "run", "--rm", "-T", "memebot", "dashboard-data"], timeout=120)
    bot = None
    for line in reversed(p.stdout.splitlines()):  # the JSON is the last line; ignore anything else
        if line.startswith("{"):
            try:
                bot = json.loads(line)
                break
            except ValueError:
                continue
    out["bot"] = bot
    if bot is None:
        out["bot_error"] = (p.stderr or p.stdout or "no output").strip()[-400:]
    sys.stdout.write(json.dumps(out, separators=(",", ":")).replace("<", "\\u003c") + "\n")


if __name__ == "__main__":
    main()
