"""`memebot review`: what happened to the coins the bot looked at, grouped by where it stopped them.

Built from research observations (see research.py) whose 24 hours are complete. The "replay"
column is what the bot's own exit rules would have made buying at that moment, after a fixed
cost for fees and slippage. The replay is deliberately pessimistic, so compare groups with each
other rather than reading it as a forecast.
"""

from __future__ import annotations

import json
import statistics
import time
from collections import defaultdict
from typing import Any, Callable, Iterable, Sequence

from .db import Database
from .research import normalize_reason

STAGES = [
    ("market", "failed the market filters"),
    ("safety", "passed market, failed safety"),
    ("unchecked", "passed safety, no X lookup (per-scan limit)"),
    ("social", "failed social / score thresholds"),
    ("confirming", "passed once, waiting for the 2nd scan"),
    ("not_bought", "passed twice, blocked by risk limits or buy failed"),
    ("bought", "bought"),
]
MIN_SAMPLE = 20  # groups smaller than this are flagged as too small to act on
WINNER_SIM_PCT = 20.0  # a replay this good counts as a "missed winner"


def _reasons(row: Any) -> list[str]:
    try:
        v = json.loads(row["reasons"] or "[]")
        return [str(x) for x in v] if isinstance(v, list) else []
    except (TypeError, ValueError):
        return []


def _median(values: Iterable[float | None]) -> float | None:
    vals = [v for v in values if v is not None]
    return statistics.median(vals) if vals else None


def _share(rows: Sequence[Any], test: Callable[[Any], bool]) -> float | None:
    return 100.0 * sum(1 for r in rows if test(r)) / len(rows) if rows else None


def _fmt(v: float | None, signed: bool = True) -> str:
    if v is None:
        return "-"
    return f"{v:+.0f}%" if signed else f"{v:.0f}%"


def group_stats(rows: Sequence[Any]) -> dict[str, float | int | None]:
    sims = [r["sim_pct"] for r in rows if r["sim_pct"] is not None]
    return {
        "n": len(rows),
        "replay_avg": sum(sims) / len(sims) if sims else None,
        "replay_win": _share(rows, lambda r: (r["sim_pct"] or 0) > 0),
        "hit50": _share(rows, lambda r: (r["peak_pct"] or 0) >= 50),
        "hit100": _share(rows, lambda r: (r["peak_pct"] or 0) >= 100),
        "fell50": _share(rows, lambda r: (r["trough_pct"] or 0) <= -50),
        "median_1h": _median(r["ret_1h"] for r in rows),
        "median_24h": _median(r["ret_24h"] for r in rows),
    }


def _candidate_cols(rows: Sequence[Any]) -> list[str]:
    s = group_stats(rows)
    return [
        f"{len(rows)}{'*' if len(rows) < MIN_SAMPLE else ''}",
        _fmt(s["replay_avg"]),
        _fmt(s["replay_win"], signed=False),
        _fmt(s["hit50"], signed=False),
        _fmt(s["hit100"], signed=False),
        _fmt(s["fell50"], signed=False),
        _fmt(s["median_24h"]),
    ]


CAND_HEAD = ["coins", "replay avg", "replay win", "hit +50%", "hit +100%", "fell -50%", "24h median"]


def _table(head: list[str], rows: list[list[str]], first_width: int) -> list[str]:
    widths = [max(len(h), *(len(r[i + 1]) for r in rows)) if rows else len(h) for i, h in enumerate(head)]
    out = ["  " + "".ljust(first_width) + "  " + "  ".join(h.rjust(w) for h, w in zip(head, widths))]
    for r in rows:
        label = r[0] if len(r[0]) <= first_width else r[0][: first_width - 1] + "~"
        out.append("  " + label.ljust(first_width) + "  " + "  ".join(c.rjust(w) for c, w in zip(r[1:], widths)))
    return out


def review_report(db: Database, days: float = 7, clock: Callable[[], float] = time.time, top: int = 15) -> str:
    now = clock()
    since = now - days * 86400
    every = db.observations_since(since, status=None)
    done = [r for r in every if r["status"] == "done"]
    pending = sum(1 for r in every if r["status"] == "pending")
    nodata = sum(1 for r in every if r["status"] == "nodata")
    cands = [r for r in done if r["kind"] == "candidate"]
    exits = [r for r in done if r["kind"] == "exit"]

    lines = [f"=== REVIEW: last {days:g} days ===",
             f"Observations: {len(done)} complete, {pending} still inside their 24 h, {nodata} without price data."]
    if not done:
        lines.append("No completed observations yet: each one needs 24 hours of price history first.")
        return "\n".join(lines)

    # ---- 1. by stage
    by_stage: dict[str, list[Any]] = defaultdict(list)
    for r in cands:
        by_stage[r["stage"]].append(r)
    lines += ["", "1. Coins by where the bot stopped them (what they did over the next 24 h)"]
    table = [[f"{s} ({desc})", *_candidate_cols(by_stage[s])] for s, desc in STAGES if by_stage.get(s)]
    lines += _table(CAND_HEAD, table, 58)

    # ---- 2. single-reason rejections: what relaxing exactly one rule would have let through
    sole: dict[str, list[Any]] = defaultdict(list)
    for r in cands:
        rs = _reasons(r)
        if r["stage"] in ("market", "safety", "social") and len(rs) == 1:
            sole[f"[{r['stage']}] {normalize_reason(rs[0])}"].append(r)
    if sole:
        lines += ["", "2. Coins rejected for exactly ONE reason (what loosening that one rule would let in)"]
        ranked = sorted(sole.items(), key=lambda kv: -len(kv[1]))[:top]
        lines += _table(CAND_HEAD, [[k, *_candidate_cols(v)] for k, v in ranked], 58)

    # ---- 3. which reasons blocked the coins that did best
    winners = [r for r in cands if r["stage"] in ("market", "safety", "social") and (r["sim_pct"] or 0) >= WINNER_SIM_PCT]
    if winners:
        counts: dict[str, int] = defaultdict(int)
        for r in winners:
            for reason in {normalize_reason(x) for x in _reasons(r)}:
                counts[f"[{r['stage']}] {reason}"] += 1
        lines += ["", f"3. Missed winners: {len(winners)} rejected coins replayed at {WINNER_SIM_PCT:+.0f}% or better. "
                      "Reasons they were rejected:"]
        for reason, n in sorted(counts.items(), key=lambda kv: -kv[1])[:top]:
            lines.append(f"  {n:>4}  {reason}")

    # ---- 4. exits: did we sell too early or too late?
    if exits:
        by_label: dict[str, list[Any]] = defaultdict(list)
        for r in exits:
            by_label[f"{r['stage']} ({r['mode']})"].append(r)
        lines += ["", "4. Price after the bot sold (did it sell too early?)"]
        rows = []
        for label, rs in sorted(by_label.items(), key=lambda kv: -len(kv[1])):
            rows.append([label, f"{len(rs)}{'*' if len(rs) < MIN_SAMPLE else ''}",
                         _fmt(_median(r["ret_1h"] for r in rs)), _fmt(_median(r["ret_24h"] for r in rs)),
                         _fmt(_share(rs, lambda r: (r["peak_pct"] or 0) >= 50), signed=False),
                         _fmt(_share(rs, lambda r: (r["trough_pct"] or 0) <= -50), signed=False)])
        lines += _table(["sells", "1h after", "24h after", "rose +50%", "fell -50%"], rows, 40)

    # ---- 4b. paid checks (shadow mode): do high AI risk / holder clusters really come before crashes?
    paid_rows = []
    for r in cands:
        try:
            f = json.loads(r["features"]) if r["features"] else {}
        except (TypeError, ValueError):
            f = {}
        if "ai_risk" in f or "cluster_pct" in f:
            paid_rows.append((r, f))
    if paid_rows:
        lines += ["", "4b. Paid checks (Claude reading the X posts, Helius holder funding) vs what the coin did next"]
        buckets: dict[str, list[Any]] = defaultdict(list)
        for r, f in paid_rows:
            ai = f.get("ai_risk")
            if isinstance(ai, (int, float)):
                buckets["AI risk " + ("0-39 (organic)" if ai < 40 else "40-69 (mixed)" if ai < 70
                                      else "70-100 (coordinated)")].append(r)
            cl = f.get("cluster_pct")
            if isinstance(cl, (int, float)):
                buckets["holders funded by one wallet: " + ("none" if cl == 0 else "under 10%" if cl < 10
                                                           else "10-20%" if cl <= 20 else "over 20%")].append(r)
            fr = f.get("fresh_pct")
            if isinstance(fr, (int, float)):
                buckets["held by day-old wallets: " + ("under 10%" if fr < 10 else "10-30%" if fr <= 30
                                                       else "over 30%")].append(r)
        lines += _table(CAND_HEAD, [[k, *_candidate_cols(v)] for k, v in sorted(buckets.items())], 58)
        lines.append("  If 'coordinated' / 'over 20%' coins keep falling -50% far more often than the rest (groups of 20+),"
                     " switch that check from shadow to filter.")

    # ---- 5. actual results in the same window, for comparison with the replay
    lines += ["", "5. Actual closed trades in this window"]
    for mode in ("paper", "live", "copy"):
        closed = [p for p in db.closed_positions(mode) if (p.closed_at or 0) >= since]
        if closed:
            pcts = [100.0 * p.realized_pnl_lamports / p.entry_cost_lamports for p in closed if p.entry_cost_lamports]
            wins = sum(1 for p in closed if p.realized_pnl_lamports > 0)
            lines.append(f"  {mode}: {len(closed)} closed, {wins} won, average {sum(pcts) / len(pcts):+.1f}% per trade, "
                         f"total {sum(p.realized_pnl_lamports for p in closed) / 1e9:+.4f} SOL")
    if lines[-1].endswith("window"):
        lines.append("  none")

    lines += ["",
              "How to read this:",
              "  * = fewer than 20 coins: too few to change anything on.",
              "  replay = what the exit rules would have made buying then, minus research.sim_cost_pct (2% default) for",
              "  fees and slippage. Pessimistic: stops fill at the candle low, take-profits at their threshold;",
              "  rug pulls that can't be sold and failed sells are not modelled.",
              "  hit +50% / +100% = share of coins whose price peaked that high within 24 h of being looked at."]
    return "\n".join(lines)
