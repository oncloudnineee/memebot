"""Data for the laptop dashboard (`memebot dashboard-data`): one JSON document with everything it shows.

Read-only: it never trades and never includes secrets. Only the wallet's public address is exported.
"""

from __future__ import annotations

import json
import time
from collections import defaultdict
from dataclasses import asdict
from typing import Any, Callable

from .config import SOL_MINT, Config
from .db import Database, Position, utc_day, utc_day_start
from .research import normalize_reason
from .review import STAGES, group_stats
from .risk import RiskManager

SOL = 1_000_000_000
DAY = 86400.0


def _sol(lamports: int | float | None) -> float | None:
    return None if lamports is None else round(lamports / SOL, 6)


def _closed_row(p: Position) -> dict[str, Any]:
    cost = p.entry_cost_lamports
    return {
        "id": p.id, "symbol": p.symbol, "mint": p.mint, "opened_at": p.opened_at, "closed_at": p.closed_at,
        "cost_sol": _sol(cost), "pnl_sol": _sol(p.realized_pnl_lamports),
        "pnl_pct": round(100.0 * p.realized_pnl_lamports / cost, 2) if cost else None,
        "exit_reason": p.exit_reason, "peak_pct": round(p.peak_gain_pct, 2),
        "hold_min": round(((p.closed_at or p.opened_at) - p.opened_at) / 60, 1),
    }


def _open_row(p: Position, now: float) -> dict[str, Any]:
    return {
        "id": p.id, "symbol": p.symbol, "mint": p.mint, "opened_at": p.opened_at,
        "cost_sol": _sol(p.cost_basis_remaining), "value_sol": _sol(p.last_value_lamports),
        "gain_pct": None if p.last_gain_pct is None else round(p.last_gain_pct, 2),
        "peak_pct": round(p.peak_gain_pct, 2), "tp_steps": p.tp_steps_done, "stop_pct": p.stop_pct,
        "realized_sol": _sol(p.realized_pnl_lamports), "age_min": round((now - p.opened_at) / 60, 1),
    }


def mode_data(db: Database, cfg: Config, mode: str, now: float) -> dict[str, Any]:
    risk = RiskManager(db, cfg, mode, lambda: now)
    open_ = db.open_positions(mode)
    closed = db.closed_positions(mode)
    sells = [t for t in db.trades(mode) if t["side"] == "sell" and t["pnl_lamports"] is not None]
    daily: dict[str, int] = defaultdict(int)
    for t in sells:
        daily[utc_day(t["ts"])] += t["pnl_lamports"]
    wins = [p for p in closed if p.realized_pnl_lamports > 0]
    ks = db.get_state(f"kill_switch:{mode}")
    return {
        "closed": [_closed_row(p) for p in sorted(closed, key=lambda p: p.closed_at or 0)],
        "open": [_open_row(p, now) for p in open_],
        "sells": [[t["ts"], _sol(t["pnl_lamports"]), t["reason"]] for t in sells],
        "daily_pnl": [[d, _sol(v)] for d, v in sorted(daily.items())],
        "totals": {
            "closed": len(closed), "wins": len(wins),
            "realized_sol": _sol(db.realized_pnl_total(mode)),
            "today_sol": _sol(db.realized_pnl_since(mode, utc_day_start(now))),
            "avg_win_pct": _avg([_closed_row(p)["pnl_pct"] for p in wins]),
            "avg_loss_pct": _avg([_closed_row(p)["pnl_pct"] for p in closed if p.realized_pnl_lamports <= 0]),
            "open_value_sol": _sol(sum(p.last_value_lamports or 0 for p in open_)),
        },
        "risk": {
            "spent_today_sol": _sol(risk.spent_today()),
            "exposure_sol": _sol(risk.exposure(open_)),
            "daily_pnl_sol": _sol(risk.daily_pnl(open_)),
            "total_pnl_sol": _sol(risk.total_pnl(open_)),
            "open_count": len(open_),
            "kill_switch": ks.get("reason") if isinstance(ks, dict) and ks.get("tripped") else None,
        },
        "equity": [[r["ts"], _sol(r["wallet_lamports"]), _sol(r["positions_lamports"])]
                   for r in db.equity_since(mode, now - 30 * DAY)],
        "paper_balance_sol": _sol(db.get_state("paper_balance_lamports")) if mode == "paper" else None,
    }


def _avg(values: list[float | None]) -> float | None:
    vals = [v for v in values if v is not None]
    return round(sum(vals) / len(vals), 2) if vals else None


def activity(db: Database, now: float, hours: float = 24) -> dict[str, Any]:
    """What the bot looked at recently: a funnel of distinct coins by how far they got, and why it said no."""
    since = now - hours * 3600
    rows = db.signals_between(since, now)
    seen: set[str] = set()
    reached: dict[str, set[str]] = defaultdict(set)
    reasons: dict[str, set[str]] = defaultdict(set)
    scans: set[int] = set()
    for r in rows:
        m, stage = r["mint"], r["stage"]
        seen.add(m)
        if r["scan_id"] is not None:
            scans.add(r["scan_id"])
        if stage in ("safety", "signal", "risk"):
            reached["market"].add(m)
        if stage in ("signal", "risk"):
            reached["safety"].add(m)
        if (stage == "signal" and r["passed"]) or stage == "risk":
            reached["signal"].add(m)
        if not r["passed"]:
            try:
                why = json.loads(r["reasons"] or "[]")
            except ValueError:
                why = []
            for w in why if isinstance(why, list) else []:
                reasons[f"{stage}: {normalize_reason(str(w))}"].add(m)
    bought = {p.mint for mode in ("paper", "live") for p in db.open_positions(mode) + db.closed_positions(mode)
              if p.opened_at >= since}
    top = sorted(((k, len(v)) for k, v in reasons.items()), key=lambda kv: -kv[1])[:10]
    return {
        "hours": hours, "scans": len(scans),
        "funnel": [["Coins looked at", len(seen)], ["Passed market filters", len(reached["market"])],
                   ["Passed safety checks", len(reached["safety"])], ["Passed X / social checks", len(reached["signal"])],
                   ["Bought", len(bought)]],
        "reasons": [[k, n] for k, n in top],
        "last_scan_ts": max((r["ts"] for r in rows), default=None),
    }


def research_summary(db: Database, now: float, days: float = 7) -> dict[str, Any]:
    every = db.observations_since(now - days * DAY, status=None)
    status: dict[str, int] = defaultdict(int)
    for r in every:
        status[r["status"]] += 1
    done = [r for r in every if r["status"] == "done"]
    stages = []
    for key, desc in STAGES:
        rows = [r for r in done if r["kind"] == "candidate" and r["stage"] == key]
        if rows:
            stages.append({"stage": key, "label": desc, **_rounded(group_stats(rows))})
    exits_by: dict[str, list[Any]] = defaultdict(list)
    for r in done:
        if r["kind"] == "exit":
            exits_by[r["stage"]].append(r)
    exits = [{"exit": k, **_rounded(group_stats(v))} for k, v in sorted(exits_by.items(), key=lambda kv: -len(kv[1]))]
    return {"days": days, "status": dict(status), "stages": stages, "exits": exits}


def _rounded(d: dict[str, Any]) -> dict[str, Any]:
    return {k: (round(v, 2) if isinstance(v, float) else v) for k, v in d.items()}


def collect(db: Database, cfg: Config, *, now: float | None = None, wallet: dict[str, Any] | None = None,
            sol_usd: float | None = None, clock: Callable[[], float] = time.time) -> dict[str, Any]:
    now = clock() if now is None else now
    x_days = [utc_day(now - i * DAY) for i in range(13, -1, -1)]
    return {
        "version": 1,
        "generated_at": now,
        "mode": cfg.mode,
        "wallet": wallet or {},
        "sol_usd": sol_usd,
        "limits": asdict(cfg.limits),
        "exit_rules": {"stop_loss_pct": cfg.exit.stop_loss_pct,
                       "take_profit": [[s.gain_pct, s.sell_fraction] for s in cfg.exit.take_profit_steps],
                       "trailing_activate_pct": cfg.exit.trailing_activate_pct,
                       "trailing_drawdown_pct": cfg.exit.trailing_drawdown_pct,
                       "max_hold_hours": cfg.exit.max_hold_hours},
        "x": {"cap_usd": cfg.x.daily_cap_usd,
              "days": [[d, round(db.x_spend_on(d), 4)] for d in x_days]},
        "modes": {m: mode_data(db, cfg, m, now) for m in ("live", "paper")},
        "activity": activity(db, now),
        "research": research_summary(db, now),
        "lab": db.get_state("lab:last"),
    }


async def wallet_info(cfg: Config, secrets: Any, db: Database, http: Any) -> dict[str, Any]:
    """Public address + SOL balance (live), or the simulated balance (paper). Never includes the key."""
    from .wallet import SolanaRpc, load_keypair

    info: dict[str, Any] = {"mode": cfg.mode}
    if cfg.mode == "paper":
        bal = db.get_state("paper_balance_lamports")
        info["sol"] = _sol(bal) if bal is not None else cfg.paper.starting_balance_sol
        info["simulated"] = True
        return info
    if not secrets.has_private_key:
        return info
    address = str(load_keypair(scrub_env=True).pubkey())
    info["address"] = address
    try:
        info["sol"] = _sol(await SolanaRpc(http, secrets.solana_rpc_url).get_balance(address))
    except Exception as exc:
        info["error"] = type(exc).__name__
    return info


async def sol_price_usd(http: Any, url: str) -> float | None:
    try:
        d = await http.get_json(url, params={"ids": SOL_MINT}, label="jupiter price", retries=1)
        v = d.get(SOL_MINT, {}).get("usdPrice") if isinstance(d, dict) else None
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else None
    except Exception:
        return None


def to_json(data: dict[str, Any]) -> str:
    """JSON that is safe to embed inside an HTML <script> block (no '<', so no '</script>')."""
    return json.dumps(data, separators=(",", ":"), allow_nan=False).replace("<", "\\u003c")
