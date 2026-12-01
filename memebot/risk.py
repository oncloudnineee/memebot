"""Hard spending limits, loss limits and the persistent kill switch.

Every buy goes through `evaluate_buy`. Sizes are clamped so that no configured
limit can be exceeded, and a buy is refused outright when the clamped size would
fall below min_trade_sol.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable

from .config import Config, sol_to_lamports
from .db import Database, Position, utc_day_start


@dataclass
class BuyDecision:
    allowed: bool
    size_lamports: int
    reasons: list[str] = field(default_factory=list)


class RiskManager:
    def __init__(self, db: Database, cfg: Config, mode: str, clock: Callable[[], float] = time.time):
        self.db = db
        self.cfg = cfg
        self.L = cfg.limits
        self.mode = mode
        self.clock = clock
        self.fee_estimate = (cfg.paper.simulated_fee_lamports if mode in ("paper", "copy")
                             else sol_to_lamports(cfg.limits.live_fee_estimate_sol))

    # ------------------------------------------------------------------ kill switch
    @property
    def _ks_key(self) -> str:
        return f"kill_switch:{self.mode}"

    def kill_switch(self) -> dict | None:
        state = self.db.get_state(self._ks_key)
        return state if isinstance(state, dict) and state.get("tripped") else None

    def trip_kill_switch(self, reason: str) -> None:
        self.db.set_state(self._ks_key, {"tripped": True, "reason": reason, "at": self.clock()})

    def reset_kill_switch(self) -> bool:
        """Clear the kill switch; realized losses up to now stop counting toward max_total_loss_sol."""
        was = self.kill_switch() is not None
        self.db.delete_state(self._ks_key)
        if was:
            self.db.set_state(self._baseline_key, self.db.realized_pnl_total(self.mode))
        return was

    @property
    def _baseline_key(self) -> str:
        return f"loss_baseline:{self.mode}"

    # ------------------------------------------------------------------ accounting
    def day_start(self) -> float:
        return utc_day_start(self.clock())

    @staticmethod
    def open_losses(positions: list[Position]) -> int:
        """Sum of mark-to-market losses on open positions (gains are ignored: conservative)."""
        total = 0
        for p in positions:
            value = p.last_value_lamports if p.last_value_lamports is not None else p.cost_basis_remaining
            total += min(0, value - p.cost_basis_remaining)
        return total

    def daily_pnl(self, positions: list[Position]) -> int:
        return self.db.realized_pnl_since(self.mode, self.day_start()) + self.open_losses(positions)

    def total_pnl(self, positions: list[Position]) -> int:
        """All-time realized PnL since the last kill-switch reset, plus open losses."""
        baseline = int(self.db.get_state(self._baseline_key, 0))
        return self.db.realized_pnl_total(self.mode) - baseline + self.open_losses(positions)

    @staticmethod
    def exposure(positions: list[Position]) -> int:
        return sum(p.cost_basis_remaining for p in positions)

    def spent_today(self) -> int:
        return self.db.buy_spend_since(self.mode, self.day_start())

    def check_loss_limits(self, positions: list[Position]) -> str | None:
        """Trip the permanent kill switch if the all-time loss limit is reached. Returns the reason if tripped now."""
        if self.kill_switch():
            return None
        total = self.total_pnl(positions)
        if total <= -self.L.lamports("max_total_loss_sol"):
            reason = f"total loss {total / 1e9:.4f} SOL reached max_total_loss_sol {self.L.max_total_loss_sol}"
            self.trip_kill_switch(reason)
            return reason
        return None

    def daily_loss_hit(self, positions: list[Position]) -> bool:
        return self.daily_pnl(positions) <= -self.L.lamports("daily_loss_limit_sol")

    # ------------------------------------------------------------------ sizing
    def size_for_conviction(self, combined: float, min_combined: float) -> int:
        lo, hi = self.L.lamports("min_trade_sol"), self.L.lamports("max_trade_sol")
        span = max(1e-9, 100 - min_combined)
        conviction = max(0.0, min(1.0, (combined - min_combined) / span))
        return int(lo + conviction * (hi - lo))

    def evaluate_buy(self, desired_lamports: int, wallet_balance: int, positions: list[Position],
                     x_cap_hit: bool = False) -> BuyDecision:
        reasons: list[str] = []
        tripped_now = self.check_loss_limits(positions)
        ks = self.kill_switch()
        if ks:
            reasons.append(f"kill switch active: {ks.get('reason')}" + (" (just tripped)" if tripped_now else ""))
        if self.daily_loss_hit(positions):
            reasons.append(f"daily loss limit {self.L.daily_loss_limit_sol} SOL reached")
        if x_cap_hit:
            reasons.append("X daily spend cap reached")
        if len(positions) >= self.L.max_open_positions:
            reasons.append(f"max open positions ({self.L.max_open_positions}) reached")

        fee = self.fee_estimate
        caps = {
            "max_trade_sol": self.L.lamports("max_trade_sol"),
            "max_daily_spend_sol": self.L.lamports("max_daily_spend_sol") - self.spent_today() - fee,
            "max_total_exposure_sol": self.L.lamports("max_total_exposure_sol") - self.exposure(positions) - fee,
            "min_sol_reserve (wallet balance)": wallet_balance - self.L.lamports("min_sol_reserve") - fee,
        }
        size = min(desired_lamports, *caps.values())
        if size < self.L.lamports("min_trade_sol"):
            binding = min(caps, key=lambda k: caps[k])
            if caps[binding] >= desired_lamports:
                binding = "desired size"
            reasons.append(f"trade size {max(size, 0) / 1e9:.4f} SOL < min_trade_sol (limited by {binding})")
        if reasons:
            return BuyDecision(False, 0, reasons)
        return BuyDecision(True, int(size), [])
