"""Who is behind a coin's top holders? (Helius "funded-by" lookups)

Rugs like GTE and TWORBIT look healthy on paper: no single wallet holds much. But when many of the top
wallets were all first funded by the same wallet, it's one team spread across many wallets, ready to dump at
once. Brand-new wallets (first funded in the last day) holding a large share is the same warning.

Each wallet's first funder never changes, so lookups are cached in the database for good. Exchange hot
wallets fund thousands of unrelated people, so funders Helius labels (named exchanges, programs, ...) don't
count as a cluster. Credits are metered in api_spend and capped per UTC day.
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from .config import HeliusConfig
from .db import Database, utc_day
from .http import HttpError
from .logutil import log_event

log = logging.getLogger(__name__)

_ENTITY_TYPES = ("exchange", "cex", "bridge", "program", "protocol", "market", "dex", "validator")


@dataclass
class HolderReport:
    holders: int  # top holders considered
    checked: int  # ...whose funder is known
    cluster_pct: float  # % of supply held by the biggest group of top holders sharing one (unlabelled) funder
    cluster_wallets: int
    fresh_pct: float  # % of supply held by top holders first funded within fresh_hours
    creator_pct: float  # % of supply held by the creator or by wallets the creator funded
    credits: int = 0
    reused: bool = False
    notes: list[str] = field(default_factory=list)

    def features(self) -> dict[str, Any]:
        return {"holders_checked": self.checked, "cluster_pct": round(self.cluster_pct, 2),
                "cluster_wallets": self.cluster_wallets, "fresh_pct": round(self.fresh_pct, 2),
                "creator_pct": round(self.creator_pct, 2)}

    def reasons(self, cfg: HeliusConfig) -> list[str]:
        out = []
        if self.cluster_pct > cfg.max_cluster_pct:
            out.append(f"{self.cluster_wallets} top holders funded by one wallet hold {self.cluster_pct:.1f}% "
                       f"> {cfg.max_cluster_pct:g}% (bundle?)")
        if self.fresh_pct > cfg.max_fresh_pct:
            out.append(f"wallets funded in the last {cfg.fresh_hours:g}h hold {self.fresh_pct:.1f}% "
                       f"> {cfg.max_fresh_pct:g}%")
        return out


def _is_entity(info: dict[str, Any]) -> bool:
    if info.get("funder_name"):
        return True
    t = str(info.get("funder_type") or "").lower()
    return any(k in t for k in _ENTITY_TYPES)


def _seconds(ts: Any) -> float | None:
    if not isinstance(ts, (int, float)) or ts <= 0:
        return None
    return ts / 1000 if ts > 1e12 else float(ts)


class HolderAnalyzer:
    def __init__(self, cfg: HeliusConfig, helius: Any, db: Database, clock: Callable[[], float] = time.time):
        self.cfg = cfg
        self.helius = helius
        self.db = db
        self.clock = clock
        self._recent: dict[str, tuple[float, HolderReport]] = {}

    def credits_today(self) -> int:
        return int(self.db.api_spend_on(utc_day(self.clock()), "helius")["units"])

    async def _funder(self, wallet: str, now: float, budget: list[int]) -> dict[str, Any] | None:
        cached = self.db.get_wallet_funder(wallet)
        if cached is not None:
            return cached
        if budget[0] < self.cfg.funded_by_credits:
            return None
        try:
            data = await self.helius.funded_by(wallet)
        except HttpError as exc:
            log_event(log, "helius_funded_by_failed", logging.WARNING, wallet=wallet, status=exc.status,
                      error=str(exc)[:200])
            if exc.status in (401, 403):
                budget[0] = 0  # wrong plan or key: stop for this coin instead of failing 12 times
            return None
        budget[0] -= self.cfg.funded_by_credits
        info = {"funder": data.get("funder") if isinstance(data.get("funder"), str) else None,
                "funder_name": data.get("funderName") if isinstance(data.get("funderName"), str) else None,
                "funder_type": data.get("funderType") if isinstance(data.get("funderType"), str) else None,
                "funded_at": _seconds(data.get("timestamp")),
                "amount": data.get("amount") if isinstance(data.get("amount"), (int, float)) else None}
        self.db.save_wallet_funder(wallet, fetched_at=now, **info)
        return info

    async def analyze(self, mint: str, owners: Sequence[tuple[str, float]], creator: str | None = None
                      ) -> HolderReport | None:
        """owners: (wallet, % of supply) for the top holders, pools and lockers already removed. Never raises."""
        now = self.clock()
        hit = self._recent.get(mint)
        if hit and now - hit[0] < self.cfg.reuse_min * 60:
            r = hit[1]
            return HolderReport(r.holders, r.checked, r.cluster_pct, r.cluster_wallets, r.fresh_pct, r.creator_pct,
                                0, True, r.notes)
        top = [(w, float(p)) for w, p in owners if isinstance(w, str) and isinstance(p, (int, float))]
        top = top[: self.cfg.top_holders]
        if not top:
            return None
        budget = [max(0, self.cfg.daily_credit_cap - self.credits_today())]
        start_budget = budget[0]
        groups: dict[str, list[float]] = defaultdict(lambda: [0.0, 0])
        fresh = creator_pct = 0.0
        checked = 0
        notes: list[str] = []
        try:
            for wallet, pct in top:
                if creator and wallet == creator:
                    creator_pct += pct
                info = await self._funder(wallet, now, budget)
                if info is None:
                    continue
                checked += 1
                funder = info.get("funder")
                if funder and not _is_entity(info):
                    g = groups[funder]
                    g[0] += pct
                    g[1] += 1
                if creator and funder == creator and wallet != creator:
                    creator_pct += pct
                funded_at = info.get("funded_at")
                if funded_at and now - funded_at < self.cfg.fresh_hours * 3600:
                    fresh += pct
        except Exception:  # research-grade data: never let it break a scan
            log.exception("holder_analysis_error", extra={"fields": {"mint": mint}})
        spent = start_budget - budget[0]
        if spent:
            self.db.record_api_spend(ts=now, service="helius", purpose="funded_by", units=spent, note=mint)
        if checked < len(top):
            notes.append(f"funder known for {checked} of {len(top)} holders")
        shared = [g for g in groups.values() if g[1] >= 2]
        big = max(shared, key=lambda g: g[0]) if shared else [0.0, 0]
        report = HolderReport(len(top), checked, big[0], int(big[1]), fresh, creator_pct, spent, False, notes)
        if checked:
            self._recent[mint] = (now, report)
        return report
