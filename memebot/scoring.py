"""Market score (DexScreener) and social score (X posts), each 0-100."""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from .clients.dexscreener import PairInfo
from .clients.x import Post
from .config import MarketConfig, SocialConfig
from .mints import extract_cashtags, extract_mints


def _clamp(x: float) -> float:
    return max(0.0, min(1.0, x))


def _lin(x: float, lo: float, hi: float) -> float:
    return _clamp((x - lo) / (hi - lo))


def _log(x: float, lo: float, hi: float) -> float:
    if x <= 0:
        return 0.0
    return _clamp((math.log10(x) - math.log10(lo)) / (math.log10(hi) - math.log10(lo)))


# =========================================================================== market


@dataclass
class MarketVerdict:
    ok: bool
    score: float
    reasons: list[str]
    metrics: dict[str, Any] = field(default_factory=dict)


def _h1_change_quality(x: float) -> float:
    if x < 0:
        return 0.0
    if x < 10:
        return 0.4 + 0.06 * x
    if x <= 100:
        return 1.0
    if x <= 250:
        return 1.0 - 0.6 * (x - 100) / 150
    return 0.0


def _vol_liq_quality(r: float) -> float:
    if r <= 1:
        return r
    if r <= 8:
        return 1.0
    if r <= 25:
        return 1.0 - 0.8 * (r - 8) / 17
    return 0.0


def _m5_quality(x: float) -> float:
    if x < -5:
        return 0.0
    if x < 0:
        return 0.3
    if x <= 15:
        return 1.0
    return _clamp(1.0 - (x - 15) / 20)


def evaluate_market(pair: PairInfo | None, cfg: MarketConfig, now: float) -> MarketVerdict:
    if pair is None:
        return MarketVerdict(False, 0.0, ["no DexScreener pair with this coin as the base token"])
    reasons: list[str] = []
    mcap = pair.market_cap if pair.market_cap is not None else pair.fdv
    age_min = (now * 1000 - pair.pair_created_ms) / 60000 if pair.pair_created_ms else None
    txns = (pair.buys_h1 + pair.sells_h1) if pair.buys_h1 is not None and pair.sells_h1 is not None else None
    ratio = None
    if txns is not None:
        ratio = pair.buys_h1 / pair.sells_h1 if pair.sells_h1 else float(pair.buys_h1)
    vol_liq = pair.volume_h1 / pair.liquidity_usd if pair.volume_h1 is not None and pair.liquidity_usd else None

    m = {
        "liquidity_usd": pair.liquidity_usd, "mcap_usd": mcap, "pair_age_min": round(age_min, 1) if age_min else age_min,
        "volume_h1_usd": pair.volume_h1, "txns_h1": txns, "buy_sell_ratio_h1": round(ratio, 3) if ratio is not None else None,
        "change_h1_pct": pair.change_h1, "change_m5_pct": pair.change_m5,
        "vol_liq_ratio_h1": round(vol_liq, 2) if vol_liq is not None else None,
        "dex": pair.dex_id, "pair": pair.pair_address,
    }
    missing = [k for k in ("liquidity_usd", "mcap_usd", "pair_age_min", "volume_h1_usd", "txns_h1",
                           "change_h1_pct", "change_m5_pct", "vol_liq_ratio_h1") if m[k] is None]
    if missing:
        return MarketVerdict(False, 0.0, [f"market data missing: {', '.join(missing)}"], m)

    liq, vol = pair.liquidity_usd, pair.volume_h1
    ch1, ch5 = pair.change_h1, pair.change_m5
    if liq < cfg.min_liquidity_usd:
        reasons.append(f"liquidity ${liq:,.0f} < ${cfg.min_liquidity_usd:,.0f}")
    if mcap < cfg.min_mcap_usd:
        reasons.append(f"market cap ${mcap:,.0f} < ${cfg.min_mcap_usd:,.0f}")
    if mcap > cfg.max_mcap_usd:
        reasons.append(f"market cap ${mcap:,.0f} > ${cfg.max_mcap_usd:,.0f}")
    if age_min < cfg.min_pair_age_min:
        reasons.append(f"pair age {age_min:.0f} min < {cfg.min_pair_age_min:g} min")
    if age_min > cfg.max_pair_age_days * 1440:
        reasons.append(f"pair age {age_min / 1440:.1f} days > {cfg.max_pair_age_days:g} days")
    if vol < cfg.min_volume_h1_usd:
        reasons.append(f"1h volume ${vol:,.0f} < ${cfg.min_volume_h1_usd:,.0f}")
    if txns < cfg.min_txns_h1:
        reasons.append(f"1h transactions {txns} < {cfg.min_txns_h1}")
    if ratio < cfg.min_buy_sell_ratio_h1:
        reasons.append(f"1h buy/sell ratio {ratio:.2f} < {cfg.min_buy_sell_ratio_h1:g}")
    if ratio > cfg.max_buy_sell_ratio_h1:
        reasons.append(f"1h buy/sell ratio {ratio:.2f} > {cfg.max_buy_sell_ratio_h1:g} (one-sided pump?)")
    if ch1 < cfg.min_price_change_h1_pct:
        reasons.append(f"1h price change {ch1:+.1f}% < {cfg.min_price_change_h1_pct:+g}%")
    if ch1 > cfg.max_price_change_h1_pct:
        reasons.append(f"1h price change {ch1:+.1f}% > {cfg.max_price_change_h1_pct:+g}%")
    if ch5 > cfg.max_price_change_m5_pct:
        reasons.append(f"5m price change {ch5:+.1f}% > {cfg.max_price_change_m5_pct:+g}% (vertical candle)")
    if vol_liq > cfg.max_vol_liq_ratio_h1:
        reasons.append(f"1h volume/liquidity {vol_liq:.1f} > {cfg.max_vol_liq_ratio_h1:g} (wash trading?)")

    score = (
        15 * _log(liq, 30_000, 500_000)
        + 20 * _log(vol, 40_000, 1_000_000)
        + 15 * _log(txns, 150, 3_000)
        + 20 * _lin(ratio, 1.0, 2.0)
        + 15 * _h1_change_quality(ch1)
        + 10 * _vol_liq_quality(vol_liq)
        + 5 * _m5_quality(ch5)
    )
    return MarketVerdict(not reasons, round(score, 1), reasons, m)


# =========================================================================== social


@dataclass
class SocialVerdict:
    ok: bool
    score: float
    reasons: list[str]
    metrics: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    posts: list[Any] = field(default_factory=list, repr=False)  # the posts it was scored from (for the AI check)


_URL_RE = re.compile(r"https?://\S+")
_MENTION_RE = re.compile(r"@\w+")
_WS_RE = re.compile(r"\s+")


def normalize_text(text: str) -> str:
    t = _URL_RE.sub(" ", text.lower())
    t = _MENTION_RE.sub(" ", t)
    return _WS_RE.sub(" ", t).strip()


def is_distinctive_ticker(symbol: str | None, cfg: SocialConfig) -> bool:
    if not symbol:
        return False
    s = symbol.strip().lstrip("$").upper()
    if len(s) < cfg.min_ticker_len or not s.isalnum() or s.isdigit():
        return False
    return s not in {t.upper() for t in cfg.generic_tickers}


def spam_flags(posts: list[Post], cfg: SocialConfig, now: float) -> dict[str, list[str]]:
    counts = Counter(normalize_text(p.text) for p in posts)
    out: dict[str, list[str]] = {}
    for p in posts:
        flags: list[str] = []
        norm = normalize_text(p.text)
        if norm and counts[norm] >= cfg.spam_dup_text_count:
            flags.append("duplicate text")
        created = p.author.created_at
        if created is None or (now - created) / 86400 < cfg.spam_min_account_age_days:
            flags.append("new account")
        if p.author.followers is None or p.author.followers < cfg.spam_min_followers:
            flags.append("few followers")
        if len(extract_cashtags(p.text)) >= cfg.spam_max_cashtags:
            flags.append("cashtag shill")
        if len(extract_mints(p.text, p.urls)) >= cfg.spam_max_contract_addresses:
            flags.append("many contract addresses")
        if flags:
            out[p.id] = flags
    return out


def _mentions_mint(p: Post, mint: str) -> bool:
    return mint in p.text or any(mint in u for u in p.urls)


def evaluate_social(mint: str, ca_posts: list[Post], cashtag_posts: list[Post], cfg: SocialConfig,
                    now: float) -> SocialVerdict:
    start = now - cfg.window_min * 60
    weighted: dict[str, tuple[Post, float]] = {}

    def in_window(p: Post) -> bool:
        return p.created_at is not None and start <= p.created_at <= now + 60

    for p in ca_posts:
        if in_window(p) and not p.is_repost:
            weighted[p.id] = (p, 1.0)
    for p in cashtag_posts:
        if p.id not in weighted and in_window(p) and not p.is_repost:
            weighted[p.id] = (p, 1.0 if _mentions_mint(p, mint) else cfg.cashtag_weight)

    if not weighted:
        return SocialVerdict(False, 0.0, [f"no X posts in the last {cfg.window_min} min"], {"posts": 0})

    posts = [p for p, _ in weighted.values()]
    flags = spam_flags(posts, cfg, now)
    n = len(posts)
    spam_ratio = len(flags) / n
    per_author = Counter(p.author.id for p in posts)
    top_share = max(per_author.values()) / n

    clean = [(p, w) for p, w in weighted.values() if p.id not in flags]
    author_w: dict[str, float] = {}
    author_followers: dict[str, int] = {}
    quality: set[str] = set()
    for p, w in clean:
        author_w[p.author.id] = max(author_w.get(p.author.id, 0.0), w)
        author_followers[p.author.id] = p.author.followers or 0
        age_days = (now - p.author.created_at) / 86400 if p.author.created_at else 0
        if (p.author.followers or 0) >= cfg.quality_min_followers and age_days >= cfg.quality_min_account_age_days:
            quality.add(p.author.id)
    distinct = sum(author_w.values())
    reach = sum(author_followers[a] * w for a, w in author_w.items())
    engagement = sum(p.engagement * w for p, w in clean)

    recent_cut = now - cfg.accel_recent_min * 60
    recent = sum(w for p, w in clean if p.created_at >= recent_cut)
    earlier = sum(w for p, w in clean if p.created_at < recent_cut)
    earlier_minutes = max(1, cfg.window_min - cfg.accel_recent_min)
    rate_recent = recent / cfg.accel_recent_min
    rate_earlier = earlier / earlier_minutes
    accel = rate_recent / rate_earlier if rate_earlier > 0 else (3.0 if recent > 0 else 0.0)

    metrics = {
        "posts": n, "clean_posts": len(clean), "spam_ratio": round(spam_ratio, 3),
        "top_author_share": round(top_share, 3), "distinct_authors": round(distinct, 1),
        "quality_authors": len(quality), "reach": int(reach), "engagement": int(engagement),
        "accel_ratio": round(accel, 2),
        "spam_reasons": dict(Counter(f for fl in flags.values() for f in fl)),
    }

    reasons: list[str] = []
    if spam_ratio > cfg.max_spam_ratio:
        reasons.append(f"spam ratio {spam_ratio:.0%} > {cfg.max_spam_ratio:.0%}")
    if top_share > cfg.max_single_author_share:
        reasons.append(f"one account wrote {top_share:.0%} of posts > {cfg.max_single_author_share:.0%}")
    if distinct < cfg.min_distinct_authors:
        reasons.append(f"{distinct:g} distinct authors < {cfg.min_distinct_authors:g}")
    if len(quality) < cfg.min_quality_authors:
        reasons.append(f"{len(quality)} quality authors < {cfg.min_quality_authors}")

    raw = (
        30 * _log(distinct, 4, 60)
        + 20 * _lin(len(quality), 0, 10)
        + 15 * _log(reach, 5_000, 2_000_000)
        + 15 * _log(engagement, 20, 5_000)
        + 20 * _lin(accel, 0.5, 2.5)
    )
    raw *= 1 - 0.5 * spam_ratio
    notes: list[str] = []
    if accel < cfg.slowdown_accel_ratio:
        raw *= cfg.slowdown_multiplier
        notes.append(f"buzz slowing (accel {accel:.2f}): score x{cfg.slowdown_multiplier:g}")
    if reasons:
        raw = 0.0
    return SocialVerdict(not reasons, round(raw, 1), reasons, metrics, notes)
