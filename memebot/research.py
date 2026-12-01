"""Outcome research: what happened to every coin the bot looked at, and after every sell.

Each evaluated coin (once per coin per stage every few hours) and every sell is stored as an
observation. When 24 hours have passed, its 5-minute price candles are fetched from GeckoTerminal
(free, no key) and the observation gets: the peak and trough over those 24 h, the return after
1 / 6 / 24 h, and what the bot's own exit rules would have made buying at that moment (a
deliberately pessimistic replay). `memebot review` turns these into a report showing which
filters block coins that went on to pump and which exits sell too early.

Research never trades and never holds up trading: every error is logged and skipped.
"""

from __future__ import annotations

import json
import logging
import re
import time
import zlib
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from .config import Config, ExitConfig
from .db import Database
from .exits import ExitDecision, PositionView, Snapshot, decide_exit
from .http import HttpClient, HttpError
from .logutil import log_event
from .safety import evaluate_rugcheck

log = logging.getLogger("memebot.research")

SETTLE_SEC = 600  # wait this long after the horizon so the last candles are final
ENRICH_WINDOW_SEC = 900  # RugCheck data for market-rejected coins is only useful if fetched promptly
PRUNE_EVERY_SEC = 6 * 3600


class NoCandles(Exception):
    """GeckoTerminal has no price history for this pool."""


@dataclass
class Candle:
    ts: int  # candle start, unix seconds
    open: float
    high: float
    low: float
    close: float


def parse_candles(d: Any) -> list[Candle]:
    try:
        rows = d["data"]["attributes"]["ohlcv_list"]
    except (KeyError, TypeError):
        raise NoCandles("unexpected GeckoTerminal response") from None
    out: dict[int, Candle] = {}
    for r in rows if isinstance(rows, list) else []:
        try:
            ts, o, h, lo, c = int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])
        except (TypeError, ValueError, IndexError):
            continue
        if min(o, h, lo, c) <= 0 or h < lo:
            continue
        out[ts] = Candle(ts, o, h, lo, c)
    return [out[t] for t in sorted(out)]


class GeckoTerminal:
    def __init__(self, http: HttpClient, base_url: str = "https://api.geckoterminal.com/api/v2"):
        self.http = http
        self.base = base_url.rstrip("/")

    async def candles(self, pool: str, before_ts: int, minutes: int, limit: int) -> list[Candle]:
        """`limit` candles of `minutes` each, ending before `before_ts`, oldest first, priced in USD."""
        try:
            data = await self.http.get_json(
                f"{self.base}/networks/solana/pools/{pool}/ohlcv/minute",
                params={"aggregate": minutes, "before_timestamp": int(before_ts), "limit": min(int(limit), 1000),
                        "currency": "usd", "token": "base"},
                label="geckoterminal ohlcv",
            )
        except HttpError as exc:
            if exc.status in (400, 404):
                raise NoCandles(f"HTTP {exc.status}") from None
            raise
        return parse_candles(data)


# ----------------------------------------------------------------------------- outcome maths

@dataclass
class Outcome:
    ref_price: float
    peak_pct: float
    trough_pct: float
    ret_1h: float | None
    ret_6h: float | None
    ret_24h: float | None
    sim_pct: float
    sim_reason: str


def _pct(price: float, ref: float) -> float:
    return (price / ref - 1) * 100


def replay_exits(ref: float, start_ts: float, after: Sequence[Candle], cfg: ExitConfig, step_sec: int) -> tuple[float, str]:
    """Return % the exit rules would have made on a buy at `ref` (before costs), and the final exit reason.

    Pessimistic on purpose: each candle is walked open -> low -> high -> close, stops fill at the price
    that triggered them (the candle low), take-profits fill at their threshold, not at the high.
    Emergency exits need live liquidity/flow data and are not replayed.
    """
    view = PositionView(start_ts, cfg.stop_loss_pct, 0, 0.0, None)
    remaining, realized = 1.0, 0.0
    for c in after:
        mid = c.ts + step_sec / 2
        for t, price in ((c.ts, c.open), (mid, c.low), (mid, c.high), (c.ts + step_sec, c.close)):
            gain = _pct(price, ref)
            d: ExitDecision = decide_exit(view, Snapshot(gain_pct=gain), cfg, t)
            if d.sell:
                fill = gain
                if d.reason.startswith("take-profit"):
                    fill = min(gain, cfg.take_profit_steps[view.tp_steps_done].gain_pct)
                frac = remaining if d.full else remaining * d.sell_fraction
                realized += frac * fill
                remaining -= frac
                if d.new_stop_pct is not None:
                    view.stop_pct = d.new_stop_pct
                if d.new_tp_steps_done is not None:
                    view.tp_steps_done = d.new_tp_steps_done
                if remaining <= 1e-9:
                    return realized, reason_label(d.reason)
            view.peak_gain_pct = max(view.peak_gain_pct, gain)
    last = _pct(after[-1].close, ref) if after else 0.0
    return realized + remaining * last, "still held when trading data ended"


def compute_outcome(obs_ts: float, candles: Sequence[Candle], exit_cfg: ExitConfig, *, step_sec: int,
                    horizon_sec: float, cost_pct: float) -> Outcome | None:
    """None when the coin did not trade after the observation (nothing to learn)."""
    window = [c for c in candles if c.ts <= obs_ts + horizon_sec]
    before = [c for c in window if c.ts <= obs_ts]
    after = [c for c in window if c.ts > obs_ts]
    if not after:
        return None
    ref = before[-1].close if before else after[0].open

    def ret_at(hours: float) -> float | None:
        if hours * 3600 > horizon_sec:
            return None
        cutoff = obs_ts + hours * 3600
        last = ref
        for c in after:
            if c.ts + step_sec <= cutoff:
                last = c.close
        return _pct(last, ref)

    sim, why = replay_exits(ref, obs_ts, after, exit_cfg, step_sec)
    return Outcome(
        ref_price=ref,
        peak_pct=_pct(max(c.high for c in after), ref),
        trough_pct=_pct(min(c.low for c in after), ref),
        ret_1h=ret_at(1), ret_6h=ret_at(6), ret_24h=ret_at(24),
        sim_pct=sim - cost_pct, sim_reason=why,
    )


# ----------------------------------------------------------------------------- labels

_NUMBER = re.compile(r"(?<![\w.])[-+]?\$?\d[\d,]*(?:\.\d+)?%?(?![\w])")


def normalize_reason(reason: str) -> str:
    """'liquidity $12,345 < $30,000' -> 'liquidity # < #', so the same rule groups together."""
    return re.sub(r"\s+", " ", _NUMBER.sub("#", reason)).strip()


def reason_label(reason: str) -> str:
    """Exit reason without the numbers: 'trailing stop (peak +91.8%, now +48.5%)' -> 'trailing stop'."""
    r = re.sub(r"\s*\(.*$", "", (reason or "").strip())
    if r.startswith("stale"):
        return "stale"
    if r.startswith("max hold"):
        return "max hold time"
    if r.startswith("take-profit step"):
        return r  # the step number matters
    return normalize_reason(r) or "unknown"


# ----------------------------------------------------------------------------- features & candle storage

_RUG_THRESHOLD_PREFIXES = ("rugcheck: risk score", "LP locked/burned", "top 10 holders own", "one holder owns")
_HONEYPOT_PREFIXES = ("HONEYPOT", "round-trip loss", "buy price impact", "honeypot test")


def _number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def rug_features(reasons: Sequence[str], details: dict[str, Any]) -> dict[str, Any]:
    """Safety numbers the lab can re-threshold, plus the failures it must always respect."""
    hard = [r for r in reasons if not r.startswith(_RUG_THRESHOLD_PREFIXES) and not r.startswith(_HONEYPOT_PREFIXES)]
    f: dict[str, Any] = {"rug_checked": True, "rug_hard_fail": bool(hard), "rug_hard_reasons": hard[:6]}
    for k in ("risk_score", "lp_locked_pct", "top10_pct", "max_holder_pct", "total_holders", "creator_tokens"):
        if _number(details.get(k)):
            f[k] = details[k]
    honeypot = [r for r in reasons if r.startswith(_HONEYPOT_PREFIXES)]
    if honeypot or "roundtrip_loss_pct" in details:
        f["honeypot_checked"] = True
        f["honeypot_fail"] = bool(honeypot)
        for k in ("roundtrip_loss_pct", "buy_price_impact_pct"):
            if _number(details.get(k)):
                f[k] = details[k]
    return f


def coin_features(pair: Any = None, mv: Any = None, sv: Any = None, so: Any = None,
                  combined: float | None = None, holders: Any = None, ai: Any = None) -> dict[str, Any]:
    """Everything the bot knew about a coin when it judged it, so any rule can be re-tested later."""
    f: dict[str, Any] = {}
    if mv is not None:
        for k, v in (getattr(mv, "metrics", None) or {}).items():
            if _number(v):
                f[k] = v
        f["market_score"] = mv.score
        if _number(f.get("pair_age_min")):
            f["pair_age_days"] = round(f["pair_age_min"] / 1440, 4)
    if pair is not None:
        f["dex"] = pair.dex_id
        for k in ("buys_m5", "sells_m5", "volume_m5", "volume_h24", "change_h24", "fdv", "price_usd"):
            v = getattr(pair, k, None)
            if _number(v):
                f[k] = v
    if sv is not None and not getattr(sv, "error", False):
        f.update(rug_features(sv.reasons, sv.details))
    if so is not None:
        f["social_score"] = so.score
        for k in ("posts", "clean_posts", "spam_ratio", "top_author_share", "distinct_authors", "quality_authors",
                  "reach", "engagement", "accel_ratio"):
            if _number(so.metrics.get(k)):
                f[k] = so.metrics[k]
    if combined is not None:
        f["combined"] = combined
    if holders is not None:
        for k, v in holders.features().items():
            f[k] = v
    if ai is not None:
        f["ai_risk"] = ai.risk
        f["ai_verdict"] = ai.verdict
    return f


def pack_candles(candles: Sequence[Candle], obs_ts: float, ref: float) -> bytes:
    t0 = int(obs_ts)
    rows = [[c.ts - t0, *(float(f"{x / ref:.6g}") for x in (c.open, c.high, c.low, c.close))] for c in candles]
    return zlib.compress(json.dumps({"ref": ref, "t0": t0, "c": rows}, separators=(",", ":")).encode(), 6)


def unpack_candles(blob: bytes) -> tuple[float, list[Candle]]:
    d = json.loads(zlib.decompress(blob))
    ref, t0 = float(d["ref"]), int(d["t0"])
    return ref, [Candle(t0 + int(r[0]), r[1] * ref, r[2] * ref, r[3] * ref, r[4] * ref) for r in d["c"]]


# ----------------------------------------------------------------------------- tracker

class ResearchTracker:
    def __init__(self, db: Database, cfg: Config, gecko: Any, dex: Any, clock: Callable[[], float] = time.time,
                 rug: Any = None):
        self.db = db
        self.cfg = cfg
        self.rc = cfg.research
        self.gecko = gecko
        self.dex = dex
        self.rug = rug
        self.clock = clock
        self._last_prune = 0.0

    def observe(self, *, kind: str, mode: str, mint: str, stage: str, symbol: str | None = None,
                pool: str | None = None, passed: bool | None = None, reasons: Sequence[str] = (),
                price_usd: float | None = None, social: float | None = None, market: float | None = None,
                combined: float | None = None, ref_id: int | None = None, now: float | None = None,
                features: dict[str, Any] | None = None) -> int | None:
        if not self.rc.enabled:
            return None
        now = self.clock() if now is None else now
        if kind == "candidate":
            if not pool:
                return None  # no market data for this coin: nothing to follow
            last = self.db.last_observation_ts(mint, kind, stage)
            if last is not None and now - last < self.rc.observe_every_hours * 3600:
                return None
        return self.db.add_observation(
            kind=kind, mode=mode, ts=now, mint=mint, symbol=symbol, pool=pool, stage=stage,
            passed=None if passed is None else int(passed), reasons=list(reasons), price_usd=price_usd,
            social=social, market=market, combined=combined, ref_id=ref_id, features=features,
        )

    async def enrich_once(self) -> int:
        """RugCheck (only: free, no Jupiter quotes) for coins the market filters rejected, while still fresh."""
        if not (self.rc.enabled and self.rc.enrich_safety and self.rug is not None):
            return 0
        done = 0
        for row in self.db.observations_to_enrich(self.clock() - ENRICH_WINDOW_SEC, self.rc.enrich_batch):
            try:
                reasons, details = evaluate_rugcheck(await self.rug.report(row["mint"]), self.cfg.safety)
                feats = json.loads(row["features"] or "{}")
                feats.update(rug_features(reasons, details))
                feats["rug_source"] = "research"
                self.db.update_observation(row["id"], features=feats, enriched=1)
                done += 1
            except HttpError:
                self.db.update_observation(row["id"], enriched=2)
            except Exception:
                self.db.update_observation(row["id"], enriched=2)
                log.exception("research_enrich_error", extra={"fields": {"observation_id": row["id"]}})
        return done

    async def fetch_due_once(self) -> dict[str, int]:
        """Complete observations whose 24 h are over. Returns counts by result."""
        stats: Counter[str] = Counter()
        if not self.rc.enabled:
            return dict(stats)
        horizon = self.rc.horizon_hours * 3600
        now = self.clock()
        if now - self._last_prune >= PRUNE_EVERY_SEC:
            self._last_prune = now
            self.db.prune_candles(now - self.rc.candle_retention_days * 86400)
        due = self.db.due_observations(now - horizon - SETTLE_SEC, self.rc.fetch_batch)
        for row in due:
            try:
                stats[await self._complete(row, horizon)] += 1
            except HttpError as exc:  # API trouble: try again later, give up after a few attempts
                attempts = int(row["fetch_attempts"]) + 1
                give_up = attempts >= self.rc.max_fetch_attempts
                self.db.update_observation(row["id"], fetch_attempts=attempts,
                                           **({"status": "nodata", "note": f"fetch failed: {exc}"} if give_up else {}))
                stats["error"] += 1
            except Exception as exc:  # never let research break the bot
                self.db.update_observation(row["id"], status="nodata", note=f"error: {type(exc).__name__}")
                log.exception("research_observation_error", extra={"fields": {"observation_id": row["id"]}})
                stats["error"] += 1
        if due:
            log_event(log, "research_fetched", **dict(stats))
        return dict(stats)

    async def _complete(self, row: Any, horizon: float) -> str:
        pool = row["pool"]
        if not pool:
            pair = (await self.dex.best_pairs([row["mint"]])).get(row["mint"])
            pool = pair.pair_address if pair else None
            if not pool:
                self.db.update_observation(row["id"], status="nodata", note="no DexScreener pool")
                return "nodata"
            self.db.update_observation(row["id"], pool=pool)
        step = self.rc.candle_minutes * 60
        limit = int(horizon // step) + 4
        try:
            candles = await self.gecko.candles(pool, int(row["ts"] + horizon + step), self.rc.candle_minutes, limit)
        except NoCandles as exc:
            self.db.update_observation(row["id"], status="nodata", note=f"no candles: {exc}")
            return "nodata"
        out = compute_outcome(row["ts"], candles, self.cfg.exit, step_sec=step, horizon_sec=horizon,
                              cost_pct=self.rc.sim_cost_pct)
        if out is None:
            self.db.update_observation(row["id"], status="nodata", note="no trades after the observation")
            return "nodata"
        self.db.update_observation(
            row["id"], status="done", ref_price=out.ref_price, peak_pct=round(out.peak_pct, 2),
            trough_pct=round(out.trough_pct, 2), ret_1h=_r(out.ret_1h), ret_6h=_r(out.ret_6h),
            ret_24h=_r(out.ret_24h), sim_pct=round(out.sim_pct, 2), sim_reason=out.sim_reason,
        )
        if self.rc.store_candles:
            self.db.save_candles(row["id"], pack_candles(candles, row["ts"], out.ref_price))
        return "done"


def _r(v: float | None) -> float | None:
    return None if v is None else round(v, 2)


def backfill_from_history(db: Database, cfg: Config, since_ts: float, until_ts: float) -> int:
    """Turn the bot's existing signal and trade log into observations, so research starts with data.

    Pools are resolved from DexScreener when each observation is completed. History has no
    "unchecked" stage, and a passed signal is counted as "confirming". Safe to run twice.
    """
    every = cfg.research.observe_every_hours * 3600
    stage_of = {"market": "market", "safety": "safety", "risk": "not_bought"}
    last: dict[tuple[str, str], float] = {}
    added = 0
    for r in db.signals_between(since_ts, until_ts):
        try:
            reasons = [str(x) for x in json.loads(r["reasons"] or "[]")]
        except (TypeError, ValueError):
            reasons = []
        if r["stage"] == "market" and any("no DexScreener pair" in x for x in reasons):
            continue  # nothing to follow
        stage = stage_of.get(r["stage"]) or ("confirming" if r["passed"] else "social")
        key = (r["mint"], stage)
        prev = last.get(key)
        if prev is None:
            prev = db.last_observation_ts(r["mint"], "candidate", stage)
        if prev is not None and abs(r["ts"] - prev) < every:
            continue
        last[key] = r["ts"]
        db.add_observation(kind="candidate", mode="history", ts=r["ts"], mint=r["mint"], symbol=r["symbol"],
                           stage=stage, passed=r["passed"], reasons=reasons, social=r["social"], market=r["market"],
                           combined=r["combined"], note="backfilled")
        added += 1
    for mode in ("paper", "live"):
        for p in db.closed_positions(mode) + db.open_positions(mode):
            if since_ts <= p.opened_at <= until_ts and not db.observation_exists("candidate", p.mint, p.opened_at):
                db.add_observation(kind="candidate", mode=mode, ts=p.opened_at, mint=p.mint, symbol=p.symbol,
                                   stage="bought", passed=1, combined=p.entry_combined, ref_id=p.id, note="backfilled")
                added += 1
    for t in db.trades():
        if t["side"] == "sell" and since_ts <= t["ts"] <= until_ts and not db.observation_exists("exit", t["mint"], t["ts"]):
            db.add_observation(kind="exit", mode=t["mode"], ts=t["ts"], mint=t["mint"], stage=reason_label(t["reason"]),
                               reasons=[t["reason"] or ""], ref_id=t["position_id"], note="backfilled")
            added += 1
    return added
