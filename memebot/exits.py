"""Exit rules (pure functions: no I/O, fully unit-testable).

`gain_pct` is always measured from a real Jupiter sell quote for the FULL remaining
position, against the remaining cost basis (entry cost incl. fees, pro rata).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .config import ExitConfig


@dataclass
class PositionView:
    opened_at: float
    stop_pct: float
    tp_steps_done: int
    peak_gain_pct: float
    entry_liquidity_usd: float | None


@dataclass
class Snapshot:
    gain_pct: float | None  # None when there is no sell route
    sell_route_ok: bool = True
    liquidity_usd: float | None = None
    buys_m5: int | None = None
    sells_m5: int | None = None
    change_m5: float | None = None
    safety_failed: bool = False
    safety_reasons: list[str] = field(default_factory=list)
    social_score: float | None = None


@dataclass
class ExitDecision:
    sell_fraction: float  # share of the REMAINING tokens to sell; 0 = hold
    reason: str
    emergency: bool = False
    new_stop_pct: float | None = None
    new_tp_steps_done: int | None = None
    urgent: bool = False  # protective exit (stop / trailing): if a sell fails, retry fast with more slippage

    @property
    def sell(self) -> bool:
        return self.sell_fraction > 0

    @property
    def full(self) -> bool:
        return self.sell_fraction >= 0.999


HOLD = ExitDecision(0.0, "hold")


def decide_exit(pos: PositionView, snap: Snapshot, cfg: ExitConfig, now: float) -> ExitDecision:
    # ---- emergencies (higher slippage, sell everything)
    if not snap.sell_route_ok or snap.gain_pct is None:
        return ExitDecision(1.0, "EMERGENCY: sell route disappeared", emergency=True)
    if snap.safety_failed:
        why = "; ".join(snap.safety_reasons[:3]) or "unknown"
        return ExitDecision(1.0, f"EMERGENCY: safety re-check failed ({why})", emergency=True)
    if pos.entry_liquidity_usd and snap.liquidity_usd is not None:
        drop = (1 - snap.liquidity_usd / pos.entry_liquidity_usd) * 100
        if drop >= cfg.emergency_liquidity_drop_pct:
            return ExitDecision(1.0, f"EMERGENCY: liquidity down {drop:.0f}% since entry", emergency=True)
    if snap.buys_m5 is not None and snap.sells_m5 is not None and snap.change_m5 is not None:
        if snap.change_m5 < 0 and snap.sells_m5 >= cfg.emergency_sell_buy_ratio_m5 * max(snap.buys_m5, 1):
            return ExitDecision(
                1.0, f"EMERGENCY: 5m sells {snap.sells_m5} vs buys {snap.buys_m5} while price falls", emergency=True
            )

    gain = snap.gain_pct
    age_min = (now - pos.opened_at) / 60

    if age_min >= cfg.max_hold_hours * 60:
        return ExitDecision(1.0, f"max hold time {cfg.max_hold_hours:g}h")

    # Protective exits are urgent. If the price already gapped far past the trigger between two checks
    # (a crash, not a drift), sell with emergency slippage from the first attempt.
    if gain <= pos.stop_pct:
        label = "stop-loss" if pos.stop_pct < 0 else "break-even stop"
        gapped = gain <= pos.stop_pct - cfg.gap_emergency_pct
        return ExitDecision(1.0, f"{label} ({gain:+.1f}% <= {pos.stop_pct:+g}%)", emergency=gapped, urgent=True)

    peak = max(pos.peak_gain_pct, gain)
    if peak >= cfg.trailing_activate_pct:
        floor = (1 + peak / 100) * (1 - cfg.trailing_drawdown_pct / 100)
        if 1 + gain / 100 <= floor:
            gapped = gain <= (floor - 1) * 100 - cfg.gap_emergency_pct
            return ExitDecision(1.0, f"trailing stop (peak {peak:+.1f}%, now {gain:+.1f}%)",
                                emergency=gapped, urgent=True)

    steps = cfg.take_profit_steps
    done = pos.tp_steps_done
    k = done
    keep = 1.0
    while k < len(steps) and gain >= steps[k].gain_pct:
        keep *= 1 - steps[k].sell_fraction
        k += 1
    if k > done:
        new_stop = max(pos.stop_pct, 0.0) if cfg.breakeven_after_first_tp else None
        return ExitDecision(1 - keep, f"take-profit step {k} (+{steps[k - 1].gain_pct:g}%, now {gain:+.1f}%)",
                            new_stop_pct=new_stop, new_tp_steps_done=k)

    if age_min >= cfg.stale_after_min and gain < cfg.stale_min_gain_pct:
        return ExitDecision(1.0, f"stale: {age_min:.0f} min and only {gain:+.1f}%")

    if cfg.social_fade_exit and snap.social_score is not None and gain > 0 and snap.social_score < cfg.social_fade_score:
        return ExitDecision(1.0, f"social fade (score {snap.social_score:.0f}) while in profit")

    return HOLD
