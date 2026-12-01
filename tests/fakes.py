"""In-memory fakes for every external API, plus builders for good/bad coins."""

from __future__ import annotations

import copy
from dataclasses import replace

from solders.keypair import Keypair

from memebot.clients.dexscreener import PairInfo
from memebot.clients.jupiter import NoRoute, Quote
from memebot.clients.x import Author, Post, XSpendGuard
from memebot.config import SOL_MINT
from memebot.http import HttpError

NOW = 1_800_000_000.0  # fixed "current time" for deterministic tests
SPL = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
T22 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"


def new_mint() -> str:
    return str(Keypair().pubkey())


class FakeClock:
    def __init__(self, t: float = NOW):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


# ----------------------------------------------------------------------------- RugCheck

def good_report(mint: str, symbol: str = "WOJAK") -> dict:
    holders = [
        # the pool vault holds 45%: must be excluded from concentration checks
        {"address": "VaultB", "owner": "PoolAuthority", "pct": 45.0, "insider": False},
    ] + [
        {"address": f"holder{i}", "owner": f"owner{i}", "pct": 2.0, "insider": False} for i in range(12)
    ]
    return {
        "mint": mint,
        "tokenProgram": SPL,
        "token": {"mintAuthority": None, "freezeAuthority": None, "supply": 10**15, "decimals": 6},
        "token_extensions": None,
        "tokenMeta": {"name": "Wojak Coin", "symbol": symbol, "mutable": False},
        "topHolders": holders,
        "mintAuthority": None,
        "freezeAuthority": None,
        "risks": [{"name": "Low amount of LP Providers", "value": "", "description": "", "score": 400, "level": "warn"}],
        "score": 401,
        "score_normalised": 10,
        "markets": [{
            "pubkey": "Pool1", "marketType": "pump_fun_amm", "mintA": mint, "mintB": SOL_MINT,
            "liquidityA": "VaultA", "liquidityB": "VaultB",
            "liquidityAAccount": {"owner": "PoolAuthority"}, "liquidityBAccount": {"owner": "PoolAuthority"},
            "lp": {"lpLockedPct": 100, "baseUSD": 60000.0, "quoteUSD": 60000.0},
        }],
        "knownAccounts": {"Pool1": {"name": "PumpSwap", "type": "AMM"}},
        "lockers": {},
        "rugged": False,
        "transferFee": {"pct": 0, "maxAmount": 0, "authority": "11111111111111111111111111111111"},
        "graphInsidersDetected": 0,
        "insiderNetworks": None,
        "totalHolders": 3000,
    }


class FakeRug:
    def __init__(self):
        self.reports: dict[str, dict] = {}
        self.calls: list[str] = []
        self.down = False

    async def report(self, mint: str) -> dict:
        self.calls.append(mint)
        if self.down:
            raise HttpError("rugcheck report", 503)
        if mint not in self.reports:
            raise HttpError("rugcheck report", 404, "not found")
        return copy.deepcopy(self.reports[mint])


# ----------------------------------------------------------------------------- Jupiter

class FakeJupiter:
    """Constant-price market: lamports per atomic token unit, optional impact/tax/no-route."""

    def __init__(self):
        self.prices: dict[str, float] = {}
        self.impact: dict[str, float] = {}
        self.sell_tax_pct: dict[str, float] = {}
        self.no_sell: set[str] = set()
        self.calls: list[tuple[str, str, int]] = []
        self.down = False

    async def quote(self, input_mint: str, output_mint: str, amount: int, slippage_bps: int | None = None) -> Quote:
        self.calls.append((input_mint, output_mint, amount))
        if self.down:
            raise HttpError("jupiter order", 503)
        if input_mint == SOL_MINT:
            mint = output_mint
            if mint not in self.prices:
                raise NoRoute("no buy route")
            out = int(amount / self.prices[mint])
        else:
            mint = input_mint
            if mint in self.no_sell or mint not in self.prices:
                raise NoRoute("no sell route")
            out = int(amount * self.prices[mint] * (1 - self.sell_tax_pct.get(mint, 0) / 100))
        if out <= 0:
            raise NoRoute("zero out")
        return Quote(input_mint, output_mint, amount, out, None, self.impact.get(mint, 0.3), slippage_bps,
                     "req", None, "metis", False, {})


# ----------------------------------------------------------------------------- DexScreener

def good_pair(mint: str, now: float = NOW, symbol: str = "WOJAK", **kw) -> PairInfo:
    p = PairInfo(
        chain_id="solana", pair_address=f"pair-{mint[:6]}", dex_id="pumpswap", base_address=mint,
        base_symbol=symbol, base_name="Wojak Coin", quote_address=SOL_MINT, price_usd=0.0012, price_native=0.00001,
        liquidity_usd=120_000.0, fdv=1_500_000.0, market_cap=1_500_000.0,
        pair_created_ms=int((now - 6 * 3600) * 1000), buys_m5=40, sells_m5=30, buys_h1=600, sells_h1=400,
        volume_m5=20_000.0, volume_h1=250_000.0, volume_h24=1_500_000.0, change_m5=3.0, change_h1=40.0,
        change_h24=120.0,
    )
    return replace(p, **kw)


class FakeDex:
    def __init__(self):
        self.pairs: dict[str, PairInfo] = {}
        self.boosts: list[str] = []
        self.refs: dict[str, str] = {}
        self.down = False

    async def best_pairs(self, mints: list[str]) -> dict[str, PairInfo | None]:
        if self.down:
            raise HttpError("dexscreener tokens", 503)
        return {m: self.pairs.get(m) for m in mints}

    async def latest_boosts(self) -> list[str]:
        return list(self.boosts)

    async def resolve_ref(self, ref: str) -> str | None:
        return self.refs.get(ref)


# ----------------------------------------------------------------------------- X

def author(i: int, followers: int = 5000, age_days: float = 900, now: float = NOW, prefix: str = "u") -> Author:
    return Author(id=f"{prefix}{i}", username=f"{prefix}{i}", followers=followers, created_at=now - age_days * 86400)


def make_posts(mint: str, now: float = NOW, n_authors: int = 40, n_quality: int = 10, recent_share: float = 0.5,
               text: str | None = None, prefix: str = "u") -> list[Post]:
    """Distinct authors posting the CA over the last hour; `recent_share` of posts in the last 15 min."""
    posts = []
    n_recent = int(n_authors * recent_share)
    for i in range(n_authors):
        followers = 5000 if i < n_quality else 300
        if i < n_recent:
            created = now - 60 - (i % 14) * 60  # last 15 min
        else:
            created = now - 16 * 60 - (i % 44) * 60  # 16..59 min ago
        posts.append(Post(
            id=f"{prefix}{mint[:6]}-{i}",
            text=text.format(i=i, mint=mint) if text else f"post {i}: really like this one, CA {mint}",
            created_at=created, author=author(i, followers, now=now, prefix=prefix), likes=20, reposts=5, replies=3,
            quotes=1, urls=[],
        ))
    return posts


class FakeX:
    provider = "fake"

    def __init__(self, guard: XSpendGuard | None = None, cost_per_call: float = 0.0):
        self.discovery_posts: list[Post] = []
        self.by_term: dict[str, list[Post]] = {}
        self.calls: list[tuple[str, str]] = []
        self.guard = guard
        self.cost_per_call = cost_per_call

    async def search(self, query: str, since_ts: float, max_pages: int, purpose: str) -> list[Post]:
        if self.guard is not None:
            self.guard.ensure(self.cost_per_call)
            self.guard.record(purpose, 1, 0, 0, self.cost_per_call)
        self.calls.append((query, purpose))
        if purpose == "discovery":
            return [p for p in self.discovery_posts if p.created_at is not None and p.created_at >= since_ts]
        for term, posts in self.by_term.items():
            if term in query:
                return [p for p in posts if p.created_at is not None and p.created_at >= since_ts]
        return []
