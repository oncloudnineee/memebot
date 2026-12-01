"""Rug / safety filters. ANY failure rejects the coin, and so does any missing field."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .clients.jupiter import Jupiter, NoRoute
from .clients.rugcheck import RugCheck
from .config import SOL_MINT, SafetyConfig, sol_to_lamports
from .http import HttpError

log = logging.getLogger("memebot.safety")

SPL_TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
POOL_ACCOUNT_TYPES = {"AMM", "LOCKER", "POOL", "LP", "BONDING_CURVE", "VAULT"}
_MISSING = object()


@dataclass
class SafetyVerdict:
    mint: str
    ok: bool
    reasons: list[str]
    details: dict[str, Any] = field(default_factory=dict)
    checked_at: float = 0.0
    error: bool = False  # True = could not be checked (API down): never safe to buy, not a held-coin emergency


def _get(d: Any, key: str) -> Any:
    return d[key] if isinstance(d, dict) and key in d else _MISSING


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or v is _MISSING or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v)
        except ValueError:
            return None
    return None


def _pool_accounts(report: dict[str, Any]) -> set[str]:
    """Addresses of pools, pool vaults, pool authorities and lockers (excluded from holder concentration)."""
    out: set[str] = set()
    markets = report.get("markets")
    for m in markets if isinstance(markets, list) else []:
        if not isinstance(m, dict):
            continue
        for k in ("pubkey", "liquidityA", "liquidityB"):
            if isinstance(m.get(k), str):
                out.add(m[k])
        for k in ("liquidityAAccount", "liquidityBAccount"):
            acct = m.get(k)
            if isinstance(acct, dict) and isinstance(acct.get("owner"), str):
                out.add(acct["owner"])
    known = report.get("knownAccounts")
    if isinstance(known, dict):
        for addr, info in known.items():
            if isinstance(info, dict) and str(info.get("type", "")).upper() in POOL_ACCOUNT_TYPES:
                out.add(addr)
    lockers = report.get("lockers")
    if isinstance(lockers, dict):
        for addr, info in lockers.items():
            out.add(addr)
            if isinstance(info, dict) and isinstance(info.get("tokenAccount"), str):
                out.add(info["tokenAccount"])
    out.discard("11111111111111111111111111111111")
    return out


def _extension_problems(ext: Any) -> list[str]:
    """Inspect Token-2022 extensions (shape not documented, so walk it defensively)."""
    problems: list[str] = []

    def nonzero_bps(v: Any) -> bool | None:
        found = None
        if isinstance(v, dict):
            for k, x in v.items():
                kl = k.lower()
                if any(t in kl for t in ("basispoints", "bps", "pct", "fee")) and _num(x) is not None:
                    found = bool(found) or _num(x) > 0
                elif isinstance(x, (dict, list)):
                    sub = nonzero_bps(x)
                    if sub is not None:
                        found = bool(found) or sub
        elif isinstance(v, list):
            for x in v:
                sub = nonzero_bps(x)
                if sub is not None:
                    found = bool(found) or sub
        return found

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                kl = k.lower().replace("_", "")
                empty = v in (None, "", [], {}, "11111111111111111111111111111111")
                if "permanentdelegate" in kl and not empty:
                    problems.append("Token-2022 permanent delegate (someone can move your tokens)")
                elif "pausable" in kl and not empty:
                    problems.append("Token-2022 pausable (transfers can be frozen)")
                elif kl == "nontransferable" and v is True:
                    problems.append("Token-2022 non-transferable")
                elif "defaultaccountstate" in kl and not empty and ("frozen" in str(v).lower() or v == 2):
                    problems.append("Token-2022 accounts frozen by default")
                elif "transferhook" in kl and not empty:
                    if not (isinstance(v, dict) and all(x in (None, "", "11111111111111111111111111111111") for x in v.values())):
                        problems.append("Token-2022 transfer hook")
                elif "transferfee" in kl and not empty:
                    nz = nonzero_bps(v) if isinstance(v, (dict, list)) else (_num(v) or 0) > 0
                    if nz is None or nz:
                        problems.append("Token-2022 transfer fee")
                elif isinstance(v, (dict, list)):
                    walk(v)
        elif isinstance(node, list):
            for x in node:
                walk(x)

    walk(ext)
    return sorted(set(problems))


def evaluate_rugcheck(report: Any, cfg: SafetyConfig) -> tuple[list[str], dict[str, Any]]:
    reasons: list[str] = []
    details: dict[str, Any] = {}
    if not isinstance(report, dict):
        return ["rugcheck: no report"], details

    meta = report.get("tokenMeta") if isinstance(report.get("tokenMeta"), dict) else {}
    if isinstance(meta.get("symbol"), str):
        details["symbol"] = meta["symbol"]

    rugged = _get(report, "rugged")
    if not isinstance(rugged, bool):
        reasons.append("rugcheck: 'rugged' field missing")
    elif rugged:
        reasons.append("rugcheck: token is flagged as RUGGED")

    score = _num(_get(report, "score_normalised"))
    details["risk_score"] = score
    if score is None:
        reasons.append("rugcheck: normalised risk score missing")
    elif score > cfg.max_risk_score_normalised:
        reasons.append(f"rugcheck: risk score {score:g} > {cfg.max_risk_score_normalised:g}")

    token = report.get("token") if isinstance(report.get("token"), dict) else {}
    for key, label in (("mintAuthority", "mint authority"), ("freezeAuthority", "freeze authority")):
        values = [v for v in (_get(report, key), _get(token, key)) if v is not _MISSING]
        if not values:
            reasons.append(f"rugcheck: {label} field missing")
        elif any(v not in (None, "") for v in values):
            reasons.append(f"{label} NOT revoked")

    # LP locked / burned, weighted by each pool's liquidity
    markets = _get(report, "markets")
    if not isinstance(markets, list) or not markets:
        reasons.append("rugcheck: no market / LP data")
    else:
        weighted = total = 0.0
        missing = 0
        for m in markets:
            lp = m.get("lp") if isinstance(m, dict) else None
            pct = _num(lp.get("lpLockedPct")) if isinstance(lp, dict) else None
            if pct is None:
                missing += 1
                continue
            liq = (_num(lp.get("baseUSD")) or 0.0) + (_num(lp.get("quoteUSD")) or 0.0)
            weighted += pct * liq
            total += liq
        if missing:
            reasons.append(f"rugcheck: LP lock data missing for {missing} pool(s)")
        elif total <= 0:
            reasons.append("rugcheck: pools report no liquidity")
        else:
            lp_locked = weighted / total
            details["lp_locked_pct"] = round(lp_locked, 2)
            if lp_locked < cfg.min_lp_locked_pct:
                reasons.append(f"LP locked/burned {lp_locked:.1f}% < {cfg.min_lp_locked_pct:g}%")

    # Holder concentration, excluding pools/lockers
    holders = _get(report, "topHolders")
    if not isinstance(holders, list):
        reasons.append("rugcheck: top holders missing")
    else:
        pools = _pool_accounts(report)
        pcts: list[float] = []
        owners: list[tuple[str, float]] = []
        bad = 0
        insider_holders = 0
        for h in holders:
            if not isinstance(h, dict):
                bad += 1
                continue
            if h.get("address") in pools or h.get("owner") in pools:
                continue
            pct = _num(h.get("pct"))
            if pct is None:
                bad += 1
                continue
            pcts.append(pct)
            if isinstance(h.get("owner"), str):
                owners.append((h["owner"], pct))
            if h.get("insider") is True:
                insider_holders += 1
        if bad:
            reasons.append(f"rugcheck: {bad} holder record(s) missing pct")
        pcts.sort(reverse=True)
        top10 = sum(pcts[:10])
        single = pcts[0] if pcts else 0.0
        details["top10_pct"] = round(top10, 2)
        details["max_holder_pct"] = round(single, 2)
        details["holder_owners"] = sorted(owners, key=lambda t: -t[1])  # wallets, for the funding-cluster check
        if top10 > cfg.max_top10_pct:
            reasons.append(f"top 10 holders own {top10:.1f}% > {cfg.max_top10_pct:g}%")
        if single > cfg.max_single_holder_pct:
            reasons.append(f"one holder owns {single:.1f}% > {cfg.max_single_holder_pct:g}%")
        if insider_holders:
            reasons.append(f"{insider_holders} top holder(s) flagged as insiders")

    if isinstance(report.get("creator"), str):
        details["creator"] = report["creator"]
    if _num(report.get("totalHolders")) is not None:
        details["total_holders"] = _num(report.get("totalHolders"))
    ct = report.get("creatorTokens")
    details["creator_tokens"] = len(ct) if isinstance(ct, list) else 0

    gid = _get(report, "graphInsidersDetected")
    nets = _get(report, "insiderNetworks")
    if gid is _MISSING and nets is _MISSING:
        reasons.append("rugcheck: insider network data missing")
    else:
        n = _num(gid)
        if n is not None and n > 0:
            reasons.append(f"insider network detected ({int(n)} wallets)")
        elif isinstance(nets, list) and nets:
            reasons.append(f"insider network detected ({len(nets)} network(s))")

    program = _get(report, "tokenProgram")
    details["token_program"] = program if isinstance(program, str) else None
    if not isinstance(program, str):
        reasons.append("rugcheck: token program missing")
    elif program == TOKEN_2022_PROGRAM:
        ext = _get(report, "token_extensions")
        if ext is _MISSING:
            reasons.append("rugcheck: Token-2022 extension data missing")
        else:
            reasons.extend(_extension_problems(ext))
    elif program != SPL_TOKEN_PROGRAM:
        reasons.append(f"unknown token program {program}")

    tf = report.get("transferFee")
    if isinstance(tf, dict) and (_num(tf.get("pct")) or 0) > 0:
        reasons.append(f"transfer fee {tf.get('pct')}%")

    risks = _get(report, "risks")
    if not isinstance(risks, list):
        reasons.append("rugcheck: risk list missing")
    else:
        danger = [str(r.get("name") or "?") for r in risks
                  if isinstance(r, dict) and str(r.get("level", "")).lower() == "danger"]
        if danger:
            reasons.append("danger-level risks: " + ", ".join(danger))
        details["risks"] = [f"{r.get('level')}: {r.get('name')}" for r in risks if isinstance(r, dict)]

    return list(dict.fromkeys(reasons)), details


async def honeypot_test(jup: Jupiter, mint: str, cfg: SafetyConfig) -> tuple[list[str], dict[str, Any]]:
    """Quote a small buy, then quote selling those exact tokens back. HttpError propagates (= can't check)."""
    amount = sol_to_lamports(cfg.honeypot_test_sol)
    details: dict[str, Any] = {}
    try:
        buy = await jup.quote(SOL_MINT, mint, amount)
    except NoRoute:
        return ["honeypot test: no buy route"], details
    reasons: list[str] = []
    details["buy_price_impact_pct"] = buy.price_impact_pct
    if buy.price_impact_pct is None:
        reasons.append("honeypot test: buy price impact missing")
    elif buy.price_impact_pct > cfg.max_buy_price_impact_pct:
        reasons.append(f"buy price impact {buy.price_impact_pct:.2f}% > {cfg.max_buy_price_impact_pct:g}%")
    try:
        sell = await jup.quote(mint, SOL_MINT, buy.out_amount)
    except NoRoute:
        reasons.append("HONEYPOT: no sell route")
        return reasons, details
    loss = (1 - sell.out_amount / amount) * 100
    details["roundtrip_loss_pct"] = round(loss, 2)
    if loss > cfg.max_roundtrip_loss_pct:
        reasons.append(f"round-trip loss {loss:.1f}% > {cfg.max_roundtrip_loss_pct:g}% (possible honeypot/tax)")
    return reasons, details


class SafetyChecker:
    def __init__(self, rug: RugCheck, jup: Jupiter, cfg: SafetyConfig, clock: Callable[[], float] = time.time):
        self.rug = rug
        self.jup = jup
        self.cfg = cfg
        self.clock = clock
        self._cache: dict[str, SafetyVerdict] = {}

    async def check(self, mint: str, use_cache: bool = True, full: bool = False) -> SafetyVerdict:
        """full=True always runs the honeypot test (for the `check` command's complete verdict)."""
        now = self.clock()
        cached = self._cache.get(mint)
        if use_cache and cached and now - cached.checked_at < self.cfg.cache_ttl_sec:
            return cached
        try:
            report = await self.rug.report(mint)
        except HttpError as exc:
            return SafetyVerdict(mint, False, [f"rugcheck unavailable ({exc})"], {}, now, error=True)
        reasons, details = evaluate_rugcheck(report, self.cfg)
        if not reasons or full:
            try:
                hp_reasons, hp_details = await honeypot_test(self.jup, mint, self.cfg)
            except HttpError as exc:
                return SafetyVerdict(mint, False, reasons + [f"jupiter unavailable ({exc})"], details, now, error=True)
            reasons += hp_reasons
            details.update(hp_details)
        verdict = SafetyVerdict(mint, not reasons, reasons, details, now)
        self._cache[mint] = verdict
        return verdict
