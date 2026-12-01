"""Performance report: win rate, PnL, best/worst trades, open positions, limits state."""

from __future__ import annotations

import time
from typing import Callable

from .db import Database, Position, utc_day, utc_day_start

SOL = 1_000_000_000


def _sol(lamports: int | float) -> str:
    return f"{lamports / SOL:+.4f} SOL"


def _pct(p: Position) -> float:
    cost = p.entry_cost_lamports
    return 100.0 * p.realized_pnl_lamports / cost if cost else 0.0


def mode_report(db: Database, mode: str, clock: Callable[[], float] = time.time) -> str:
    closed = db.closed_positions(mode)
    open_ = db.open_positions(mode)
    lines = [f"=== {mode.upper()} ==="]
    if not closed and not open_:
        lines.append("No trades yet.")
    wins = [p for p in closed if p.realized_pnl_lamports > 0]
    realized_total = db.realized_pnl_total(mode)
    realized_today = db.realized_pnl_since(mode, utc_day_start(clock()))
    if closed:
        lines.append(f"Closed positions: {len(closed)}   wins: {len(wins)}   win rate: {100 * len(wins) / len(closed):.1f}%")
        avg = sum(p.realized_pnl_lamports for p in closed) / len(closed)
        lines.append(f"Average PnL per closed position: {_sol(avg)}")
        best = max(closed, key=lambda p: p.realized_pnl_lamports)
        worst = min(closed, key=lambda p: p.realized_pnl_lamports)
        lines.append(f"Best:  {best.symbol or best.mint[:8]} {_sol(best.realized_pnl_lamports)} ({_pct(best):+.1f}%) - {best.exit_reason}")
        lines.append(f"Worst: {worst.symbol or worst.mint[:8]} {_sol(worst.realized_pnl_lamports)} ({_pct(worst):+.1f}%) - {worst.exit_reason}")
    lines.append(f"Realized PnL: total {_sol(realized_total)}   today (UTC) {_sol(realized_today)}")
    lines.append(f"Bought today (incl. fees): {db.buy_spend_since(mode, utc_day_start(clock())) / SOL:.4f} SOL")
    if open_:
        lines.append(f"Open positions ({len(open_)}):")
        for p in open_:
            gain = f"{p.last_gain_pct:+.1f}%" if p.last_gain_pct is not None else "n/a"
            age = (clock() - p.opened_at) / 60
            lines.append(f"  #{p.id} {p.symbol or '?'} {p.mint}  cost {p.cost_basis_remaining / SOL:.4f} SOL  "
                         f"now {gain}  peak {p.peak_gain_pct:+.1f}%  TP steps {p.tp_steps_done}  age {age:.0f} min")
    ks = db.get_state(f"kill_switch:{mode}")
    if isinstance(ks, dict) and ks.get("tripped"):
        lines.append(f"KILL SWITCH ACTIVE: {ks.get('reason')}  (run: memebot reset-kill-switch --mode {mode} --yes)")
    if mode in ("paper", "copy"):
        bal = db.get_state(f"{mode}_balance_lamports")
        if bal is not None:
            lines.append(f"{mode.capitalize()} wallet balance (fake money): {bal / SOL:.4f} SOL")
    if mode == "copy":
        stats = db.copy_wallet_stats()
        if stats:
            lines.append("By source wallet (closed copies):")
            for s in stats[:10]:
                lines.append(f"  {s['wallet'][:6]}..{s['wallet'][-4:]}: {s['copies']} copies, {s['closed'] or 0} closed, "
                             f"{(s['pnl_lamports'] or 0) / SOL:+.4f} SOL")
    return "\n".join(lines)


def full_report(db: Database, modes: list[str], clock: Callable[[], float] = time.time) -> str:
    parts = [mode_report(db, m, clock) for m in modes]
    day = utc_day(clock())
    x = db.x_spend_summary(day)
    lines = [f"X data today: ${x['cost']:.4f} over {x['requests']} requests, {x['posts']} posts"]
    claude = db.api_spend_on(day, "claude")
    if claude["calls"]:
        lines.append(f"Claude (AI shill check) today: ${claude['cost']:.4f} over {claude['calls']} checks")
    helius = db.api_spend_on(day, "helius")
    if helius["calls"]:
        lines.append(f"Helius today: {helius['units']:,} credits ({helius['calls']} coins checked)")
    parts.append("\n".join(lines))
    return "\n\n".join(parts)
