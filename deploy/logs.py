#!/usr/bin/env python3
"""Print the bot's log lines from the last N hours, oldest first, from data/logs (survives redeploys).

    python3 deploy/logs.py --hours 168                       # the last week
    python3 deploy/logs.py --hours 24 | grep '"event": "sell"'

Standard library only, so it runs with the server's own python3. Read-only.
"""

import argparse
import glob
import json
import os
import sys
from datetime import datetime, timezone

LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "logs")
BASE = "memebot.log"


def log_files(log_dir):
    """Rotated files oldest first (memebot.log.10 ... memebot.log.1), then the live file."""
    base = os.path.join(log_dir, BASE)
    rotated = []
    for p in glob.glob(base + ".*"):
        suffix = p.rsplit(".", 1)[1]
        if suffix.isdigit():
            rotated.append((int(suffix), p))
    files = [p for _n, p in sorted(rotated, reverse=True)]
    if os.path.exists(base):
        files.append(base)
    return files


def _ts(value):
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def read_log(log_dir, since_ts):
    """Yield (raw line, parsed dict) for JSON log lines at or after since_ts, oldest first."""
    for path in log_files(log_dir):
        try:
            if os.path.getmtime(path) < since_ts:
                continue  # every line in it is older
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.rstrip("\n")
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(d, dict):
                        continue
                    ts = _ts(d.get("ts"))
                    if ts is not None and ts >= since_ts:
                        yield line, d
        except OSError:
            continue


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--dir", default=LOG_DIR)
    args = ap.parse_args(argv)
    import time

    since = time.time() - args.hours * 3600
    n = 0
    try:
        for line, _d in read_log(args.dir, since):
            sys.stdout.write(line + "\n")
            n += 1
    except BrokenPipeError:  # e.g. piped into `head`
        return 0
    if n == 0 and not log_files(args.dir):
        print(f"No log file in {os.path.abspath(args.dir)} yet (the bot creates it when it starts).", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
