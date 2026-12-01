"""Strategy lab (`memebot lab`): test thousands of rule variations on recorded coins, against a coin flip.

Every coin the bot looks at is recorded with its numbers (liquidity, volume, holders, ...) and, a day
later, 24 h of price candles. The lab replays variations of the market and safety filters and of the
exit rules on that history:

* an *idea* is a set of filter thresholds plus exit settings;
* its *result* is the average replayed return of the coins it would have bought (one buy per coin per day);
* the *coin flip* is buying random coins from the same list, with the same exit settings;
* ideas are chosen on the older 70% of days and must still beat the coin flip on the newest 30%,
  which they never saw. Most won't: with thousands of ideas, some look good by luck alone.

Not tested: the X/social checks (paid, so only run on a few coins) and the honeypot test for coins the
market filters rejected (it needs live quotes). Coins that stopped trading after being seen count as -100%.
Replays are pessimistic (stops fill at the candle low) and can't model rugs that can't be sold.
"""

from __future__ import annotations

import json
import math
import random
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Sequence

import numpy as np

from .config import Config, ExitConfig, TakeProfitStep
from .db import Database
from .research import Candle, unpack_candles

# (config key, config section, feature, rule kind, loosest..tightest range for random ideas, log-scale sampling)
FILTER_RULES: list[tuple[str, str, str, str, float, float, bool]] = [
    ("min_liquidity_usd", "market", "liquidity_usd", "min", 5_000, 200_000, True),
    ("min_mcap_usd", "market", "mcap_usd", "min", 20_000, 1_000_000, True),
    ("max_mcap_usd", "market", "mcap_usd", "max", 1_000_000, 100_000_000, True),
    ("min_pair_age_min", "market", "pair_age_min", "min", 0, 360, False),
    ("max_pair_age_days", "market", "pair_age_days", "max", 0.5, 30, True),
    ("min_volume_h1_usd", "market", "volume_h1_usd", "min", 3_000, 300_000, True),
    ("min_txns_h1", "market", "txns_h1", "min", 20, 2_000, True),
    ("min_buy_sell_ratio_h1", "market", "buy_sell_ratio_h1", "min", 0.7, 1.6, False),
    ("max_buy_sell_ratio_h1", "market", "buy_sell_ratio_h1", "max", 2, 20, True),
    ("min_price_change_h1_pct", "market", "change_h1_pct", "min", -60, 60, False),
    ("max_price_change_h1_pct", "market", "change_h1_pct", "max", 20, 1_000, True),
    ("max_price_change_m5_pct", "market", "change_m5_pct", "max", 5, 150, True),
    ("max_vol_liq_ratio_h1", "market", "vol_liq_ratio_h1", "max", 2, 100, True),
    ("max_risk_score_normalised", "safety", "risk_score", "max", 5, 90, False),
    ("min_lp_locked_pct", "safety", "lp_locked_pct", "min", 0, 100, False),
    ("max_top10_pct", "safety", "top10_pct", "max", 10, 70, False),
    ("max_single_holder_pct", "safety", "max_holder_pct", "max", 2, 25, False),
]

LADDERS: dict[str, list[tuple[float, float]]] = {
    "quick": [(25, 0.5), (60, 0.5), (150, 0.5)],
    "standard": [(50, 0.4), (120, 0.4), (300, 0.5)],
    "patient": [(100, 0.33), (250, 0.5), (600, 0.5)],
    "none": [],
}
EXIT_CHOICES: dict[str, list[Any]] = {
    "stop_loss_pct": [-10, -15, -20, -25, -30, -40, -50],
    "ladder": list(LADDERS),
    "trailing_activate_pct": [15, 20, 30, 50, 80],
    "trailing_drawdown_pct": [10, 15, 22, 30, 40],
    "stale_after_min": [20, 30, 45, 90, 180, 1440],
    "stale_min_gain_pct": [3, 8, 15],
    "max_hold_hours": [2, 6, 12, 24],
    "breakeven_after_first_tp": [True, False],
}
DEAD_RETURN_PCT = -100.0
MIN_TRAIN, MIN_TEST = 15, 6  # coins an idea must buy to be judged
MIN_EPISODES = 150


@dataclass(frozen=True)
class ExitParams:
    stop_loss_pct: float
    steps: tuple[tuple[float, float], ...]
    ladder: str
    trailing_activate_pct: float
    trailing_drawdown_pct: float
    stale_after_min: float
    stale_min_gain_pct: float
    max_hold_hours: float
    breakeven_after_first_tp: bool

    @classmethod
    def from_config(cls, e: ExitConfig) -> "ExitParams":
        return cls(e.stop_loss_pct, tuple((s.gain_pct, s.sell_fraction) for s in e.take_profit_steps), "current",
                   e.trailing_activate_pct, e.trailing_drawdown_pct, e.stale_after_min, e.stale_min_gain_pct,
                   e.max_hold_hours, e.breakeven_after_first_tp)

    def to_config(self, base: ExitConfig) -> ExitConfig:
        return replace(base, stop_loss_pct=self.stop_loss_pct,
                       take_profit_steps=[TakeProfitStep(g, f) for g, f in self.steps],
                       trailing_activate_pct=self.trailing_activate_pct, trailing_drawdown_pct=self.trailing_drawdown_pct,
                       stale_after_min=self.stale_after_min, stale_min_gain_pct=self.stale_min_gain_pct,
                       max_hold_hours=self.max_hold_hours, breakeven_after_first_tp=self.breakeven_after_first_tp)


def fast_replay(ref: float, start_ts: float, candles: Sequence[Candle], step_sec: int, p: ExitParams) -> tuple[float, str]:
    """Same rules and fills as research.replay_exits (decide_exit), inlined to replay thousands of variants quickly."""
    stop, tp_done, peak, remaining, realized = p.stop_loss_pct, 0, 0.0, 1.0, 0.0
    steps, n_steps = p.steps, len(p.steps)
    max_hold_min = p.max_hold_hours * 60
    trail_act, keep_floor = p.trailing_activate_pct, 1 - p.trailing_drawdown_pct / 100
    for c in candles:
        mid = c.ts + step_sec / 2
        for t, price in ((c.ts, c.open), (mid, c.low), (mid, c.high), (c.ts + step_sec, c.close)):
            g = (price / ref - 1) * 100
            age_min = (t - start_ts) / 60
            if age_min >= max_hold_min:
                return realized + remaining * g, "max hold time"
            if g <= stop:
                return realized + remaining * g, "stop-loss" if stop < 0 else "break-even stop"
            pk = peak if peak > g else g
            if pk >= trail_act and 1 + g / 100 <= (1 + pk / 100) * keep_floor:
                return realized + remaining * g, "trailing stop"
            k, keep = tp_done, 1.0
            while k < n_steps and g >= steps[k][0]:
                keep *= 1 - steps[k][1]
                k += 1
            if k > tp_done:
                fill = min(g, steps[tp_done][0])
                frac = remaining if 1 - keep >= 0.999 else remaining * (1 - keep)
                realized += frac * fill
                remaining -= frac
                if p.breakeven_after_first_tp:
                    stop = max(stop, 0.0)
                tp_done = k
                if remaining <= 1e-9:
                    return realized, f"take-profit step {k}"
            elif age_min >= p.stale_after_min and g < p.stale_min_gain_pct:
                return realized + remaining * g, "stale"
            if g > peak:
                peak = g
    last = (candles[-1].close / ref - 1) * 100 if candles else 0.0
    return realized + remaining * last, "still held when trading data ended"


# ----------------------------------------------------------------------------- data

@dataclass
class LabCoin:
    ts: float
    mint: str
    symbol: str | None
    features: dict[str, Any]
    ref: float = 0.0
    after: list[Candle] = field(default_factory=list)
    dead: bool = False


def load_coins(db: Database, since_ts: float, horizon_sec: float) -> tuple[list[LabCoin], dict[str, int]]:
    coins: list[LabCoin] = []
    counts = {"recorded": 0, "dead": 0}
    for r in db.lab_rows(since_ts):
        counts["recorded"] += 1
        try:
            ref, candles = unpack_candles(r["candles"])
            feats = json.loads(r["features"])
        except (ValueError, TypeError, KeyError):
            continue
        after = [c for c in candles if r["ts"] < c.ts <= r["ts"] + horizon_sec]
        if after and ref > 0:
            coins.append(LabCoin(r["ts"], r["mint"], r["symbol"], feats, ref, after))
    for r in db.lab_dead_rows(since_ts):
        counts["recorded"] += 1
        counts["dead"] += 1
        try:
            coins.append(LabCoin(r["ts"], r["mint"], r["symbol"], json.loads(r["features"]), dead=True))
        except (ValueError, TypeError):
            continue
    coins.sort(key=lambda c: c.ts)
    return coins, counts


def _current_value(cfg: Config, section: str, key: str) -> float:
    return float(getattr(cfg.market if section == "market" else cfg.safety, key))


def _bounds(cfg: Config) -> list[tuple[float, float]]:
    """Search range per rule, widened to include the current setting."""
    out = []
    for key, section, _f, _kind, lo, hi, _log in FILTER_RULES:
        cur = _current_value(cfg, section, key)
        out.append((min(lo, cur), max(hi, cur)))
    return out


# ----------------------------------------------------------------------------- statistics

@dataclass
class Split:
    rows: np.ndarray  # indices into the pool belonging to this split
    episode: np.ndarray  # episode id per pool row (whole pool)
    mask: np.ndarray  # bool per pool row: in this split


def _first_per_episode(idx: np.ndarray, episode: np.ndarray) -> np.ndarray:
    if idx.size == 0:
        return idx
    _, first = np.unique(episode[idx], return_index=True)
    return idx[np.sort(first)]


def _stats(values: np.ndarray, base: np.ndarray) -> dict[str, Any]:
    k, n = int(values.size), int(base.size)
    if k == 0 or n == 0:
        return {"n": k, "avg": None, "win": None, "coinflip": float(base.mean()) if n else None, "p": None}
    mean, mu = float(values.mean()), float(base.mean())
    sd = float(base.std())
    if k >= n or sd == 0:
        z = 0.0
    else:
        z = (mean - mu) / (sd / math.sqrt(k) * math.sqrt((n - k) / (n - 1)))
    return {"n": k, "avg": mean, "win": float((values > 0).mean() * 100), "coinflip": mu,
            "p": 0.5 * math.erfc(z / math.sqrt(2)), "z": z}


# ----------------------------------------------------------------------------- the lab

def _nice(v: float) -> float:
    if v == 0:
        return 0.0
    mag = 10 ** (math.floor(math.log10(abs(v))) - 1)
    return round(v / mag) * mag


def _fmt(v: float) -> str:
    return f"{v:,.0f}" if abs(v) >= 100 else f"{v:g}"


def run_lab(db: Database, cfg: Config, *, days: float = 30, ideas: int = 3000, exit_variants: int = 40,
            seed: int = 7, clock: Callable[[], float] = time.time) -> dict[str, Any]:
    now = clock()
    rc = cfg.research
    step = rc.candle_minutes * 60
    horizon = rc.horizon_hours * 3600
    rng = random.Random(seed)
    coins, counts = load_coins(db, now - days * 86400, horizon)
    bounds = _bounds(cfg)
    result: dict[str, Any] = {"generated_at": now, "days": days, "ideas": 0, "survivors": [], "status": "insufficient",
                              "data": dict(counts)}

    # ---- the pool: coins the bot could ever buy under some idea (full data, safety known, no hard fail)
    n_rules = len(FILTER_RULES)
    pool: list[LabCoin] = []
    for c in coins:
        f = c.features
        if any(not isinstance(f.get(rule[2]), (int, float)) for rule in FILTER_RULES[:12]):
            counts["no_market_data"] = counts.get("no_market_data", 0) + 1
            continue
        if not f.get("rug_checked"):
            counts["no_safety_data"] = counts.get("no_safety_data", 0) + 1
            continue
        if f.get("rug_hard_fail") or f.get("honeypot_fail"):
            counts["hard_safety_fail"] = counts.get("hard_safety_fail", 0) + 1
            continue
        loose_ok = True
        for (key, _s, feat, kind, *_r), (lo, hi) in zip(FILTER_RULES, bounds):
            v = f.get(feat)
            if isinstance(v, (int, float)) and ((kind == "min" and v < lo) or (kind == "max" and v > hi)):
                loose_ok = False
                break
        if not loose_ok:
            counts["outside_search_range"] = counts.get("outside_search_range", 0) + 1
            continue
        pool.append(c)
    result["data"] = dict(counts, pool=len(pool))

    # ---- episodes (same coin within 24 h = one buy at most) and the time split
    episode = np.zeros(len(pool), dtype=np.int64)
    starts: list[float] = []
    open_ep: dict[str, tuple[int, float]] = {}
    for i, c in enumerate(pool):
        ep = open_ep.get(c.mint)
        if ep is None or c.ts - ep[1] > 86400:
            ep = (len(starts), c.ts)
            open_ep[c.mint] = ep
            starts.append(c.ts)
        episode[i] = ep[0]
    n_ep = len(starts)
    result["data"]["episodes"] = n_ep
    if n_ep < MIN_EPISODES:
        result["message"] = (f"Not enough data yet: {n_ep} buyable coins recorded with full data, the lab needs at least "
                             f"{MIN_EPISODES} (about 1-2 weeks of recording).")
        db.set_state("lab:last", result)
        return result
    cut = sorted(starts)[int(n_ep * 0.7)]
    in_train = np.array([starts[e] < cut for e in episode])
    result["data"]["train_until"] = cut
    result["data"]["first_ts"], result["data"]["last_ts"] = pool[0].ts, pool[-1].ts

    # ---- features matrix and replay values per exit variant
    F = np.array([[c.features.get(rule[2], np.nan) if isinstance(c.features.get(rule[2]), (int, float)) else np.nan
                   for rule in FILTER_RULES] for c in pool], dtype=float)
    current_exit = ExitParams.from_config(cfg.exit)
    variants = [current_exit]
    seen = {current_exit}
    for _ in range(exit_variants * 5):
        if len(variants) > exit_variants:
            break
        ch = {k: rng.choice(v) for k, v in EXIT_CHOICES.items()}
        ep_ = ExitParams(ch["stop_loss_pct"], tuple(LADDERS[ch["ladder"]]), ch["ladder"], ch["trailing_activate_pct"],
                         ch["trailing_drawdown_pct"], ch["stale_after_min"], ch["stale_min_gain_pct"],
                         ch["max_hold_hours"], ch["breakeven_after_first_tp"])
        if ep_ not in seen:
            seen.add(ep_)
            variants.append(ep_)
    cost = rc.sim_cost_pct
    cache: dict[ExitParams, np.ndarray] = {}

    def values(p: ExitParams, idx: np.ndarray) -> np.ndarray:
        """Replay results (after costs) for pool rows `idx` under exit settings `p`; each computed once."""
        row = cache.get(p)
        if row is None:
            row = cache[p] = np.full(len(pool), np.nan)
        for i in idx[np.isnan(row[idx])]:
            c = pool[i]
            row[i] = DEAD_RETURN_PCT if c.dead else fast_replay(c.ref, c.ts, c.after, step, p)[0] - cost
        return row[idx]

    idx_all = np.arange(len(pool))
    base = {s: _first_per_episode(idx_all[in_train if s == "train" else ~in_train], episode) for s in ("train", "test")}
    kinds_min = np.array([rule[3] == "min" for rule in FILTER_RULES])
    current_th = np.array([_current_value(cfg, rule[1], rule[0]) for rule in FILTER_RULES])

    def evaluate(th: np.ndarray, p: ExitParams, split: str, full: bool = True) -> dict[str, Any]:
        lo = np.where(kinds_min, th, -np.inf)
        hi = np.where(kinds_min, np.inf, th)
        mask = np.all((F >= lo) & (F <= hi), axis=1) & (in_train if split == "train" else ~in_train)
        sel = _first_per_episode(np.flatnonzero(mask), episode)
        if not full:  # average only: no need to replay the whole coin-flip population
            v = values(p, sel)
            return {"n": int(v.size), "avg": float(v.mean()) if v.size else None}
        return _stats(values(p, sel), values(p, base[split]))

    result["current"] = {"train": evaluate(current_th, current_exit, "train"),
                         "test": evaluate(current_th, current_exit, "test")}

    # ---- the search
    def random_value(r: int) -> float:
        lo, hi = bounds[r]
        if FILTER_RULES[r][6] and lo > 0:
            v = math.exp(rng.uniform(math.log(lo), math.log(hi)))
        else:
            v = rng.uniform(lo, hi)
        return _nice(v)

    tried: list[tuple[float, np.ndarray, ExitParams, dict[str, Any]]] = []
    for _ in range(ideas):
        th = current_th.copy()
        if rng.random() < 0.5:
            for r in rng.sample(range(n_rules), rng.randint(1, 3)):
                th[r] = random_value(r)
        else:
            th = np.array([random_value(r) for r in range(n_rules)])
        p = current_exit if rng.random() < 0.5 else rng.choice(variants)
        st = evaluate(th, p, "train")
        if st["n"] >= MIN_TRAIN:
            tried.append((st.get("z", 0.0), th, p, st))
    result["ideas"] = ideas
    result["judged"] = len(tried)
    result["beat_coinflip_train"] = sum(1 for z, _t, _p, st in tried if st["p"] is not None and st["p"] < 0.05)

    exit_fields = ("stop_loss_pct", "trailing_activate_pct", "trailing_drawdown_pct", "stale_after_min",
                   "stale_min_gain_pct", "max_hold_hours", "breakeven_after_first_tp", "steps")

    def simplify(th: np.ndarray, p: ExitParams, best: dict[str, Any]) -> tuple[np.ndarray, ExitParams, dict[str, Any]]:
        """Undo every change (exit settings one by one, then filters) the train result doesn't depend on,
        so a survivor is its simplest form. Train days only: the test days stay unseen until the final check."""
        def no_worse(st: dict[str, Any]) -> bool:
            tol = max(1.0, 0.05 * abs(best["avg"]))
            return st["n"] >= MIN_TRAIN and st["avg"] is not None and st["avg"] >= best["avg"] - tol

        if p != current_exit:
            st = evaluate(th, current_exit, "train", full=False)
            if no_worse(st):
                p, best = current_exit, st
            else:
                for name in exit_fields:
                    if getattr(p, name) == getattr(current_exit, name):
                        continue
                    trial = replace(p, **{name: getattr(current_exit, name)})
                    if name == "steps":
                        trial = replace(trial, ladder="current")
                    st = evaluate(th, trial, "train", full=False)
                    if no_worse(st):
                        p, best = trial, st
        for r in sorted(range(n_rules), key=lambda r: abs(th[r] - current_th[r]) / (abs(current_th[r]) + 1)):
            if th[r] == current_th[r]:
                continue
            trial_th = th.copy()
            trial_th[r] = current_th[r]
            st = evaluate(trial_th, p, "train", full=False)
            if no_worse(st):
                th, best = trial_th, st
        return th, p, evaluate(th, p, "train")

    shortlist = sorted(tried, key=lambda t: -t[0])[:30]
    cur_test = result["current"]["test"]
    survivors = []
    seen_ideas: set[tuple] = set()
    for _z, th, p, st_train in shortlist:
        th, p, st_train = simplify(th, p, st_train)
        key = (tuple(np.round(th, 9)), p)
        if key in seen_ideas or (p == current_exit and np.allclose(th, current_th)):
            continue
        seen_ideas.add(key)
        st_test = evaluate(th, p, "test")
        bar = cur_test["avg"] if cur_test["avg"] is not None else st_test["coinflip"]
        if (st_test["n"] >= MIN_TEST and st_test["p"] is not None and st_test["p"] < 0.10
                and bar is not None and st_test["avg"] > bar):
            survivors.append({"changes": _describe(th, current_th, p, current_exit),
                              "train": _clean(st_train), "test": _clean(st_test)})
    survivors.sort(key=lambda s: (-(s["test"]["avg"] or 0), len(s["changes"])))
    distinct, shapes = [], set()
    for s in survivors:  # same settings changed and the same results = the same idea with a different number
        shape = (tuple(c.split(":")[0].split(" ->")[0] for c in s["changes"]), s["test"]["n"], s["test"]["avg"],
                 s["train"]["n"], s["train"]["avg"])
        if shape not in shapes:
            shapes.add(shape)
            distinct.append(s)
    result["shortlisted"] = len(seen_ideas)
    result["survivors"] = distinct[:10]
    result["status"] = "ok"
    result["current"] = {k: _clean(v) for k, v in result["current"].items()}
    db.set_state("lab:last", result)
    return result


def _clean(st: dict[str, Any]) -> dict[str, Any]:
    return {k: (round(v, 4) if isinstance(v, float) else v) for k, v in st.items() if k != "z"}


def _describe(th: np.ndarray, cur: np.ndarray, ex: ExitParams, cur_ex: ExitParams) -> list[str]:
    out = [f"{rule[1]}.{rule[0]}: {_fmt(c)} -> {_fmt(t)}"
           for rule, t, c in zip(FILTER_RULES, th, cur) if not math.isclose(t, c, rel_tol=1e-9, abs_tol=1e-9)]
    if ex != cur_ex:
        for name in ("stop_loss_pct", "trailing_activate_pct", "trailing_drawdown_pct", "stale_after_min",
                     "stale_min_gain_pct", "max_hold_hours", "breakeven_after_first_tp"):
            a, b = getattr(cur_ex, name), getattr(ex, name)
            if a != b:
                out.append(f"exit.{name}: {a} -> {b}")
        if ex.steps != cur_ex.steps:
            ladder = ", ".join(f"+{g:g}% sell {f:.0%}" for g, f in ex.steps) or "none (trailing stop only)"
            out.append(f"exit.take_profit_steps -> {ladder}")
    return out or ["(same as current)"]


# ----------------------------------------------------------------------------- report

def _pct(v: float | None, d: int = 1) -> str:
    return "-" if v is None else f"{v:+.{d}f}%"


def _line(st: dict[str, Any]) -> str:
    if not st or not st.get("n"):
        return "no coins"
    p = st.get("p")
    return (f"{st['n']} coins, avg {_pct(st['avg'])}, {st['win']:.0f}% won "
            f"(coin flip {_pct(st['coinflip'])}{'' if p is None else f', p={p:.2f}'})")


def lab_report(r: dict[str, Any]) -> str:
    d = r.get("data", {})
    lines = [f"=== STRATEGY LAB: last {r.get('days', 0):g} days ==="]
    lines.append(
        f"Recorded coins: {d.get('recorded', 0)} (of which {d.get('dead', 0)} stopped trading)  ->  buyable pool "
        f"{d.get('pool', 0)} | skipped: {d.get('no_market_data', 0)} missing market data, "
        f"{d.get('no_safety_data', 0)} no safety data, {d.get('hard_safety_fail', 0)} hard safety fails, "
        f"{d.get('outside_search_range', 0)} far outside every idea")
    if r.get("status") != "ok":
        lines.append(r.get("message", "Not enough data yet."))
        return "\n".join(lines)
    cut = time.strftime("%b %d", time.gmtime(d["train_until"]))
    lines += ["", f"Ideas chosen on coins seen before {cut} (train), then checked on coins seen after it (test).", "",
              "Current rules (market + safety filters, current exits):",
              f"  train: {_line(r['current']['train'])}",
              f"  test:  {_line(r['current']['test'])}", "",
              f"Ideas tested: {r['ideas']:,} ({r['judged']:,} bought enough coins to judge).",
              f"Beat a coin flip on the train days (p < 0.05): {r['beat_coinflip_train']:,}.",
              f"The best of those, simplified to the changes that matter ({r['shortlisted']} distinct ideas): "
              f"{len(r['survivors'])} still beat the coin flip AND the current rules on the unseen test days."]
    if r["survivors"]:
        lines += ["", "Ideas that held up (best first):"]
        for i, s in enumerate(r["survivors"], 1):
            lines.append(f" {i}. test: {_line(s['test'])}")
            lines.append(f"    train: {_line(s['train'])}")
            for ch in s["changes"]:
                lines.append(f"    - {ch}")
    else:
        lines += ["", "No idea held up on the unseen days: nothing here is worth changing the live rules for yet."]
    lines += ["", "Notes: X/social checks and the honeypot test aren't tested here. Coins that stopped trading count as "
                  "-100%. Replays are pessimistic and can't model unsellable rugs. A survivor is a candidate to watch, "
                  "not a proven edge: apply one change at a time and re-check next week."]
    return "\n".join(lines)
