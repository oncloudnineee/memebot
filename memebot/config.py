"""Configuration: strategy settings from YAML, secrets from the environment.

Every section is a dataclass with safe defaults. Unknown keys are rejected so a
typo in config.yaml can never silently fall back to a default.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, fields, is_dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping, get_args, get_origin, get_type_hints

import yaml

LAMPORTS_PER_SOL = 1_000_000_000
LIVE_CONFIRM_PHRASE = "I_UNDERSTAND_THIS_CAN_LOSE_MONEY"
SOL_MINT = "So11111111111111111111111111111111111111112"


def sol_to_lamports(sol: float) -> int:
    return int((Decimal(str(sol)) * LAMPORTS_PER_SOL).to_integral_value())


def lamports_to_sol(lamports: int | float) -> float:
    return lamports / LAMPORTS_PER_SOL


class ConfigError(Exception):
    pass


class LiveGateError(Exception):
    """Raised when live trading is requested without every unlock in place."""


# --------------------------------------------------------------------------- sections


@dataclass
class LimitsConfig:
    max_trade_sol: float = 0.1
    min_trade_sol: float = 0.02
    max_daily_spend_sol: float = 0.5
    max_open_positions: int = 3
    max_total_exposure_sol: float = 0.3
    daily_loss_limit_sol: float = 0.2
    max_total_loss_sol: float = 0.5
    min_sol_reserve: float = 0.03
    # Estimated network/priority fees + token-account rent for one live buy. Counted
    # against the spend/exposure limits so fees can't push you over them.
    live_fee_estimate_sol: float = 0.003

    def lamports(self, name: str) -> int:
        return sol_to_lamports(getattr(self, name))


@dataclass
class XConfig:
    provider: str = "twitterapi_io"  # twitterapi_io | x_official
    daily_cap_usd: float = 4.0
    # X search ignores punctuation ("CA:" matches the word "ca"), so match links with url: instead.
    discovery_queries: list[str] = field(
        default_factory=lambda: [
            "url:pump.fun OR url:dexscreener.com OR url:gmgn.ai OR url:axiom.trade OR url:solscan.io "
            "OR url:birdeye.so OR ((CA OR contract) (pump OR solana OR sol) (gem OR launch OR ape OR moon OR send))"
        ]
    )
    discovery_max_pages: int = 2
    lookup_max_pages: int = 3
    # twitterapi.io: 15 credits ($0.00015) per returned tweet, minimum 15 credits per call.
    twitterapi_io_cost_per_post_usd: float = 0.00015
    twitterapi_io_min_cost_per_request_usd: float = 0.00015
    twitterapi_io_page_size: int = 20
    # Official X API v2 pay-per-use: $0.005 per post read, $0.010 per user read.
    x_official_cost_per_post_usd: float = 0.005
    x_official_cost_per_user_usd: float = 0.010
    x_official_max_results: int = 20


@dataclass
class DiscoveryConfig:
    interval_sec: int = 180
    max_candidates_per_scan: int = 25
    max_social_lookups_per_scan: int = 4
    rank_window_min: int = 30
    use_dexscreener_boosts: bool = True
    max_boost_candidates: int = 10
    max_dex_link_resolutions: int = 5


@dataclass
class SafetyConfig:
    max_risk_score_normalised: float = 35
    min_lp_locked_pct: float = 90
    max_top10_pct: float = 30
    max_single_holder_pct: float = 8
    honeypot_test_sol: float = 0.05
    max_roundtrip_loss_pct: float = 8
    max_buy_price_impact_pct: float = 3
    cache_ttl_sec: int = 600
    recheck_interval_sec: int = 600


@dataclass
class MarketConfig:
    min_liquidity_usd: float = 30_000
    min_mcap_usd: float = 150_000
    max_mcap_usd: float = 25_000_000
    min_pair_age_min: float = 30
    max_pair_age_days: float = 7
    min_volume_h1_usd: float = 40_000
    min_txns_h1: int = 150
    min_buy_sell_ratio_h1: float = 1.05
    max_buy_sell_ratio_h1: float = 3.0
    min_price_change_h1_pct: float = 0
    max_price_change_h1_pct: float = 250
    max_price_change_m5_pct: float = 35
    max_vol_liq_ratio_h1: float = 8


@dataclass
class SocialConfig:
    window_min: int = 60
    accel_recent_min: int = 15
    quality_min_followers: int = 1000
    quality_min_account_age_days: int = 180
    spam_dup_text_count: int = 3
    spam_min_account_age_days: int = 30
    spam_min_followers: int = 20
    spam_max_cashtags: int = 5
    spam_max_contract_addresses: int = 3
    max_spam_ratio: float = 0.45
    max_single_author_share: float = 0.30
    min_distinct_authors: float = 8
    min_quality_authors: int = 2
    cashtag_weight: float = 0.5
    min_ticker_len: int = 3
    slowdown_accel_ratio: float = 0.7
    slowdown_multiplier: float = 0.5
    generic_tickers: list[str] = field(
        default_factory=lambda: [
            "SOL", "AI", "DOG", "PEPE", "CAT", "BTC", "ETH", "USDC", "USDT", "BONK", "WIF",
            "MEME", "PUMP", "MOON", "TRUMP", "ELON", "INU", "DOGE", "FROG", "BASED", "GM",
            "WAGMI", "APE", "BULL", "BEAR", "CHAD", "COIN", "TOKEN", "GEM", "SHIB", "BABY",
        ]
    )


@dataclass
class EntryConfig:
    min_social_score: float = 60
    min_market_score: float = 55
    min_combined_score: float = 68
    social_weight: float = 0.55
    confirmations_required: int = 2
    confirmation_window_sec: int = 600
    rebuy_cooldown_hours: float = 24
    slippage_bps: int = 300


@dataclass
class TakeProfitStep:
    gain_pct: float
    sell_fraction: float


@dataclass
class ExitConfig:
    check_interval_sec: int = 20
    stop_loss_pct: float = -25
    take_profit_steps: list[TakeProfitStep] = field(
        default_factory=lambda: [
            TakeProfitStep(50, 0.40),
            TakeProfitStep(120, 0.40),
            TakeProfitStep(300, 0.50),
        ]
    )
    breakeven_after_first_tp: bool = True
    trailing_activate_pct: float = 30
    trailing_drawdown_pct: float = 22
    stale_after_min: float = 45
    stale_min_gain_pct: float = 8
    max_hold_hours: float = 24
    slippage_bps: int = 500
    emergency_slippage_bps: int = 1500
    max_slippage_bps: int = 4000  # urgent sells that keep failing escalate up to this
    gap_emergency_pct: float = 15  # stop already this many points past its trigger = crash: emergency slippage
    emergency_liquidity_drop_pct: float = 35
    emergency_sell_buy_ratio_m5: float = 3
    social_fade_exit: bool = False
    social_fade_score: float = 25
    social_fade_check_min: float = 15
    sell_retries: int = 3
    retry_delay_sec: float = 2.0


@dataclass
class PaperConfig:
    starting_balance_sol: float = 1.0
    simulated_fee_lamports: int = 100_000  # network + priority fee per simulated swap
    extra_slippage_bps: int = 50  # pessimism vs. the quote, applied on every fill


@dataclass
class ResearchConfig:
    """Outcome tracking for `memebot review`: what happened after every coin the bot looked at."""
    enabled: bool = True
    observe_every_hours: float = 6  # one observation per coin per stage per this many hours
    horizon_hours: float = 24  # follow each observation for this long
    candle_minutes: int = 5  # GeckoTerminal candle size: 1, 5 or 15
    fetch_interval_sec: int = 60
    fetch_batch: int = 20
    fetch_rate_per_sec: float = 0.08  # keyless GeckoTerminal allows ~5-6 calls/min per IP (measured)
    max_fetch_attempts: int = 3
    sim_cost_pct: float = 2.0  # fees + slippage deducted from every replayed trade
    store_candles: bool = True  # keep each observation's 24 h of candles for the strategy lab
    candle_retention_days: float = 45
    enrich_safety: bool = True  # RugCheck coins the market filters rejected, so the lab knows their safety
    enrich_batch: int = 8  # per minute


@dataclass
class TelegramConfig:
    enabled: bool = False
    notify_rejections_min_combined: float = 60
    daily_summary_hour_utc: int = 0


@dataclass
class StorageConfig:
    db_path: str = "/data/memebot.db"


@dataclass
class HttpConfig:
    timeout_sec: float = 15.0
    connect_timeout_sec: float = 5.0
    max_retries: int = 3
    backoff_base_sec: float = 1.0
    backoff_max_sec: float = 30.0
    default_rate_per_sec: float = 2.0
    # Read timeouts for slower APIs (seconds); other hosts use timeout_sec.
    host_timeouts_sec: dict[str, float] = field(default_factory=lambda: {"api.twitterapi.io": 30.0})
    host_rate_limits: dict[str, float] = field(
        default_factory=lambda: {
            "api.dexscreener.com": 4.0,
            "api.rugcheck.xyz": 2.0,
            "api.jup.ag": 0.9,  # free key = 1 req/s; keyless = 0.5 req/s (auto-applied)
            "api.twitterapi.io": 1.0,
            "api.x.com": 0.5,
            "api.telegram.org": 1.0,
        }
    )


@dataclass
class ApisConfig:
    twitterapi_io_base: str = "https://api.twitterapi.io"
    x_official_base: str = "https://api.x.com"
    dexscreener_base: str = "https://api.dexscreener.com"
    rugcheck_base: str = "https://api.rugcheck.xyz"
    jupiter_base: str = "https://api.jup.ag/swap/v2"
    geckoterminal_base: str = "https://api.geckoterminal.com/api/v2"
    jupiter_price_url: str = "https://lite-api.jup.ag/price/v3"
    helius_base: str = "https://api.helius.xyz"


@dataclass
class LoggingConfig:
    level: str = "INFO"
    json: bool = True
    # The bot also writes JSON-lines logs to a file so the history survives container rebuilds/redeploys.
    # "auto" = logs/memebot.log next to the database; "" turns the file off.
    file: str = "auto"
    file_max_mb: float = 20
    file_backups: int = 10  # rotated files kept: at most file_max_mb x (file_backups + 1) on disk


@dataclass
class AiConfig:
    """Claude reads the X posts about a coin and judges whether the buzz is organic or a coordinated push."""
    enabled: bool = False
    mode: str = "shadow"  # shadow = record the verdict only; filter = also reject coins at or above max_risk
    model: str = "claude-opus-5-5"
    effort: str = "low"
    max_tokens: int = 4000
    max_posts: int = 40
    reuse_min: float = 20  # a coin re-checked within this many minutes reuses its last verdict (no new call)
    timeout_sec: float = 45
    daily_cap_usd: float = 1.5
    max_risk: float = 70
    price_input_per_mtok: float = 4.0
    price_output_per_mtok: float = 20.0
    price_cache_write_per_mtok: float = 5.0
    price_cache_read_per_mtok: float = 0.2


@dataclass
class HeliusConfig:
    """Paid Solana data: who funded a coin's top holders (one team behind many wallets?) and live trade events."""
    enabled: bool = False
    mode: str = "shadow"  # shadow = record only; filter = also reject coins over the cluster/fresh limits
    top_holders: int = 12  # top holders (pools and lockers excluded) whose funding wallet is looked up
    reuse_min: float = 30  # a coin's holder analysis is reused for this long
    daily_credit_cap: int = 250_000  # Developer plan: 10M credits/month; a funded-by lookup costs 100
    funded_by_credits: int = 100
    max_cluster_pct: float = 20  # filter mode: reject if wallets sharing one funder hold more than this % of supply
    max_fresh_pct: float = 30  # filter mode: reject if wallets funded in the last day hold more than this %
    fresh_hours: float = 24
    stream_exits: bool = True  # live trade events on held coins trigger an immediate exit check
    stream_min_check_sec: float = 3  # ...at most this often per coin
    ping_sec: float = 30
    api_rate_per_sec: float = 8.0  # Wallet API allows 10/s on the Developer plan


@dataclass
class CopyConfig:
    """Wallet copier, PAPER ONLY: follow wallets that bought early into several past winners, copy their buys
    (after our own safety checks) with fake money at real prices, and sell when they sell."""
    enabled: bool = False
    max_wallets: int = 15
    extra_wallets: list[str] = field(default_factory=list)  # wallets you want followed regardless of mining
    mine_days: float = 10  # look for winners among coins recorded in this many days
    mine_every_hours: float = 24
    mine_window_before_min: float = 20  # "early" = bought within this long before the bot saw the coin...
    mine_window_after_min: float = 10  # ...or this long after
    mine_max_pages: int = 5  # 100 trades per page, 10 Helius credits each
    mine_max_coins: int = 60  # per group (winners / losers)
    winner_peak_pct: float = 100  # a winner peaked at least this much within 24 h
    loser_trough_pct: float = -60  # a loser fell at least this much (and never rose 20%)
    min_winners: int = 3  # a wallet must have bought at least this many different winners early
    min_hit_rate: float = 0.65  # winners / (winners + losers): half the sample coins are winners, so 50% = luck
    max_coin_share: float = 0.3  # wallets in more than this share of all coins are bots: skip
    min_source_sol: float = 0.1  # ignore buys smaller than this (tests, dust)
    trade_sol: float = 0.05  # paper size per copy
    max_open: int = 5
    starting_balance_sol: float = 2.0
    min_liquidity_usd: float = 20_000
    mirror_sell_fraction: float = 0.5  # the source wallet sold at least this share of its tokens: we sell all
    check_interval_sec: float = 30  # exit checks on copy positions (kept slower to spare the Jupiter rate limit)
    max_signals_per_day: int = 80


@dataclass
class Config:
    mode: str = "paper"  # paper | live
    limits: LimitsConfig = field(default_factory=LimitsConfig)
    x: XConfig = field(default_factory=XConfig)
    discovery: DiscoveryConfig = field(default_factory=DiscoveryConfig)
    safety: SafetyConfig = field(default_factory=SafetyConfig)
    market: MarketConfig = field(default_factory=MarketConfig)
    social: SocialConfig = field(default_factory=SocialConfig)
    entry: EntryConfig = field(default_factory=EntryConfig)
    exit: ExitConfig = field(default_factory=ExitConfig)
    paper: PaperConfig = field(default_factory=PaperConfig)
    research: ResearchConfig = field(default_factory=ResearchConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    http: HttpConfig = field(default_factory=HttpConfig)
    apis: ApisConfig = field(default_factory=ApisConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    ai: AiConfig = field(default_factory=AiConfig)
    helius: HeliusConfig = field(default_factory=HeliusConfig)
    copy: CopyConfig = field(default_factory=CopyConfig)


# --------------------------------------------------------------------------- building


def _coerce(value: Any, typ: Any, path: str, errors: list[str]) -> Any:
    origin = get_origin(typ)
    if is_dataclass(typ):
        if not isinstance(value, Mapping):
            errors.append(f"{path}: expected a mapping")
            return typ()
        return _build(typ, value, path, errors)
    if origin is list:
        (inner,) = get_args(typ)
        if not isinstance(value, list):
            errors.append(f"{path}: expected a list")
            return []
        return [_coerce(v, inner, f"{path}[{i}]", errors) for i, v in enumerate(value)]
    if origin is dict:
        _, vtyp = get_args(typ)
        if not isinstance(value, Mapping):
            errors.append(f"{path}: expected a mapping")
            return {}
        return {str(k): _coerce(v, vtyp, f"{path}.{k}", errors) for k, v in value.items()}
    if typ is bool:
        if not isinstance(value, bool):
            errors.append(f"{path}: expected true/false")
        return bool(value)
    if typ is int:
        if isinstance(value, bool) or not isinstance(value, int):
            if isinstance(value, float) and value.is_integer():
                return int(value)
            errors.append(f"{path}: expected an integer")
            return 0
        return value
    if typ is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            errors.append(f"{path}: expected a number")
            return 0.0
        return float(value)
    if typ is str:
        if not isinstance(value, str):
            errors.append(f"{path}: expected a string")
            return str(value)
        return value
    return value


def _build(cls: type, data: Mapping[str, Any], path: str, errors: list[str]) -> Any:
    hints = get_type_hints(cls)
    known = {f.name for f in fields(cls)}
    kwargs: dict[str, Any] = {}
    for key, value in data.items():
        if key not in known:
            errors.append(f"{path}.{key}: unknown setting" if path else f"{key}: unknown setting")
            continue
        kwargs[key] = _coerce(value, hints[key], f"{path}.{key}" if path else key, errors)
    try:
        return cls(**kwargs)
    except TypeError as exc:  # missing required fields (TakeProfitStep)
        errors.append(f"{path}: {exc}")
        return None


def validate(cfg: Config) -> list[str]:
    e: list[str] = []
    L = cfg.limits
    if cfg.mode not in ("paper", "live"):
        e.append("mode must be 'paper' or 'live'")
    for name in ("max_trade_sol", "min_trade_sol", "max_daily_spend_sol", "max_total_exposure_sol",
                 "daily_loss_limit_sol", "max_total_loss_sol"):
        if getattr(L, name) <= 0:
            e.append(f"limits.{name} must be > 0")
    if L.min_sol_reserve < 0 or L.live_fee_estimate_sol < 0:
        e.append("limits.min_sol_reserve and limits.live_fee_estimate_sol must be >= 0")
    if L.min_trade_sol > L.max_trade_sol:
        e.append("limits.min_trade_sol must be <= limits.max_trade_sol")
    if L.max_trade_sol > L.max_daily_spend_sol:
        e.append("limits.max_trade_sol must be <= limits.max_daily_spend_sol")
    if L.max_trade_sol > L.max_total_exposure_sol:
        e.append("limits.max_trade_sol must be <= limits.max_total_exposure_sol")
    if L.max_open_positions < 1:
        e.append("limits.max_open_positions must be >= 1")
    if cfg.x.provider not in ("twitterapi_io", "x_official"):
        e.append("x.provider must be 'twitterapi_io' or 'x_official'")
    if cfg.x.daily_cap_usd < 0:
        e.append("x.daily_cap_usd must be >= 0")
    if not cfg.x.discovery_queries:
        e.append("x.discovery_queries must contain at least one query")
    if not 0 <= cfg.entry.social_weight <= 1:
        e.append("entry.social_weight must be between 0 and 1")
    if cfg.entry.confirmations_required < 1:
        e.append("entry.confirmations_required must be >= 1")
    if cfg.exit.stop_loss_pct >= 0:
        e.append("exit.stop_loss_pct must be negative (e.g. -25)")
    if not cfg.exit.emergency_slippage_bps <= cfg.exit.max_slippage_bps <= 9000:
        e.append("exit.max_slippage_bps must be between exit.emergency_slippage_bps and 9000")
    if cfg.exit.gap_emergency_pct <= 0:
        e.append("exit.gap_emergency_pct must be > 0")
    if cfg.market.max_buy_sell_ratio_h1 <= cfg.market.min_buy_sell_ratio_h1:
        e.append("market.max_buy_sell_ratio_h1 must be > market.min_buy_sell_ratio_h1")
    steps = cfg.exit.take_profit_steps
    if any(s is None for s in steps):
        e.append("exit.take_profit_steps entries need gain_pct and sell_fraction")
    else:
        gains = [s.gain_pct for s in steps]
        if gains != sorted(gains) or len(set(gains)) != len(gains):
            e.append("exit.take_profit_steps must be in strictly increasing gain_pct order")
        for s in steps:
            if not 0 < s.sell_fraction <= 1:
                e.append("exit.take_profit_steps sell_fraction must be in (0, 1]")
            if s.gain_pct <= 0:
                e.append("exit.take_profit_steps gain_pct must be > 0")
    if not 0 < cfg.exit.trailing_drawdown_pct < 100:
        e.append("exit.trailing_drawdown_pct must be between 0 and 100")
    if cfg.exit.sell_retries < 0:
        e.append("exit.sell_retries must be >= 0")
    r = cfg.research
    if r.candle_minutes not in (1, 5, 15):
        e.append("research.candle_minutes must be 1, 5 or 15")
    elif not 0 < r.horizon_hours * 60 / r.candle_minutes <= 990:
        e.append("research.horizon_hours must be > 0 and span at most 990 candles")
    if (r.observe_every_hours < 0 or r.fetch_batch < 1 or r.fetch_rate_per_sec <= 0 or r.max_fetch_attempts < 1
            or r.enrich_batch < 0 or r.candle_retention_days <= 0):
        e.append("research: observe_every_hours >= 0, fetch_batch >= 1, fetch_rate_per_sec > 0, "
                 "max_fetch_attempts >= 1, enrich_batch >= 0, candle_retention_days > 0")
    if cfg.logging.file_max_mb <= 0 or cfg.logging.file_backups < 0:
        e.append("logging.file_max_mb must be > 0 and logging.file_backups >= 0")
    a, h = cfg.ai, cfg.helius
    if a.mode not in ("shadow", "filter") or h.mode not in ("shadow", "filter"):
        e.append("ai.mode and helius.mode must be 'shadow' or 'filter'")
    if a.effort not in ("low", "medium", "high", "xhigh", "max"):
        e.append("ai.effort must be low, medium, high, xhigh or max")
    if a.max_tokens < 1000 or a.max_posts < 1 or a.timeout_sec <= 0 or a.daily_cap_usd < 0 or not 0 < a.max_risk <= 100:
        e.append("ai: max_tokens >= 1000, max_posts >= 1, timeout_sec > 0, daily_cap_usd >= 0, max_risk in (0, 100]")
    if h.top_holders < 1 or h.daily_credit_cap < 0 or h.stream_min_check_sec <= 0 or h.ping_sec <= 0:
        e.append("helius: top_holders >= 1, daily_credit_cap >= 0, stream_min_check_sec > 0, ping_sec > 0")
    c = cfg.copy
    if (c.max_wallets < 1 or c.min_winners < 1 or not 0 < c.min_hit_rate <= 1 or c.trade_sol <= 0 or c.max_open < 1
            or c.starting_balance_sol <= 0 or not 0 < c.mirror_sell_fraction <= 1 or c.check_interval_sec <= 0
            or c.mine_max_pages < 1 or c.mine_every_hours <= 0):
        e.append("copy: max_wallets/min_winners/max_open/mine_max_pages >= 1, min_hit_rate and mirror_sell_fraction "
                 "in (0, 1], trade_sol/starting_balance_sol/check_interval_sec/mine_every_hours > 0")
    if c.enabled and not cfg.helius.enabled:
        e.append("copy.enabled needs helius.enabled (wallets are watched through the Helius stream)")
    if not 0 <= cfg.telegram.daily_summary_hour_utc <= 23:
        e.append("telegram.daily_summary_hour_utc must be 0-23")
    return e


def log_file_path(cfg: Config) -> str | None:
    """Where the bot's log file goes ("auto" = logs/memebot.log beside the database), or None for no file."""
    f = cfg.logging.file.strip()
    if not f:
        return None
    if f == "auto":
        if cfg.storage.db_path == ":memory:":
            return None
        return str(Path(cfg.storage.db_path).parent / "logs" / "memebot.log")
    return f


def config_from_dict(data: Mapping[str, Any] | None) -> Config:
    errors: list[str] = []
    cfg = _build(Config, data or {}, "", errors)
    errors.extend(validate(cfg))
    if errors:
        raise ConfigError("Invalid config:\n  - " + "\n  - ".join(errors))
    return cfg


def load_config(path: str | os.PathLike[str]) -> Config:
    p = Path(path)
    if not p.exists():
        raise ConfigError(f"Config file not found: {p} (copy config.example.yaml to config.yaml)")
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Could not parse {p}: {exc}") from None
    if data is not None and not isinstance(data, Mapping):
        raise ConfigError(f"{p} must contain a YAML mapping at the top level")
    return config_from_dict(data)


# --------------------------------------------------------------------------- secrets


@dataclass
class Secrets:
    twitterapi_io_key: str | None = None
    x_bearer_token: str | None = None
    jupiter_api_key: str | None = None
    solana_rpc_url: str = "https://api.mainnet-beta.solana.com"
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    live_confirm: str | None = None
    has_private_key: bool = False
    anthropic_api_key: str | None = None
    helius_api_key: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Secrets":
        env = os.environ if env is None else env

        def get(name: str) -> str | None:
            v = env.get(name, "").strip()
            return v or None

        return cls(
            twitterapi_io_key=get("TWITTERAPI_IO_KEY"),
            x_bearer_token=get("X_BEARER_TOKEN"),
            jupiter_api_key=get("JUPITER_API_KEY"),
            solana_rpc_url=get("SOLANA_RPC_URL") or "https://api.mainnet-beta.solana.com",
            telegram_bot_token=get("TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=get("TELEGRAM_CHAT_ID"),
            live_confirm=get("LIVE_TRADING_CONFIRM"),
            has_private_key=bool(get("SOLANA_PRIVATE_KEY")),
            anthropic_api_key=get("ANTHROPIC_API_KEY"),
            helius_api_key=get("HELIUS_API_KEY"),
        )


def check_live_gate(cfg: Config, secrets: Secrets) -> None:
    """Raise LiveGateError unless every live-trading unlock is present.

    Live mode needs BOTH `mode: live` in config.yaml AND the exact confirmation
    phrase in LIVE_TRADING_CONFIRM, plus a private key. Paper mode always passes.
    """
    if cfg.mode != "live":
        return
    problems = []
    if secrets.live_confirm != LIVE_CONFIRM_PHRASE:
        problems.append(f"LIVE_TRADING_CONFIRM must be set to exactly {LIVE_CONFIRM_PHRASE}")
    if not secrets.has_private_key:
        problems.append("SOLANA_PRIVATE_KEY is not set")
    if not secrets.jupiter_api_key:
        problems.append("JUPITER_API_KEY is not set (get a free key at https://portal.jup.ag)")
    if problems:
        raise LiveGateError(
            "Refusing to start in LIVE mode:\n  - " + "\n  - ".join(problems)
            + "\nSet mode: paper in config.yaml to run without real money."
        )
