"""DexScreener (free): token pairs, latest boosts, pair-id resolution."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..config import SOL_MINT
from ..http import HttpClient
from ..mints import is_candidate_mint

QUOTE_MINTS = {
    SOL_MINT,
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
}


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v)
        except ValueError:
            return None
    return None


def _ival(v: Any) -> int | None:
    n = _num(v)
    return int(n) if n is not None else None


@dataclass
class PairInfo:
    chain_id: str
    pair_address: str
    dex_id: str | None
    base_address: str
    base_symbol: str | None
    base_name: str | None
    quote_address: str | None
    price_usd: float | None
    price_native: float | None
    liquidity_usd: float | None
    fdv: float | None
    market_cap: float | None
    pair_created_ms: int | None
    buys_m5: int | None
    sells_m5: int | None
    buys_h1: int | None
    sells_h1: int | None
    volume_m5: float | None
    volume_h1: float | None
    volume_h24: float | None
    change_m5: float | None
    change_h1: float | None
    change_h24: float | None


def parse_pair(d: Any) -> PairInfo | None:
    if not isinstance(d, dict):
        return None
    base = d.get("baseToken") if isinstance(d.get("baseToken"), dict) else None
    if not base or not isinstance(base.get("address"), str) or not isinstance(d.get("pairAddress"), str):
        return None
    quote = d.get("quoteToken") if isinstance(d.get("quoteToken"), dict) else {}
    txns = d.get("txns") if isinstance(d.get("txns"), dict) else {}
    m5 = txns.get("m5") if isinstance(txns.get("m5"), dict) else {}
    h1 = txns.get("h1") if isinstance(txns.get("h1"), dict) else {}
    vol = d.get("volume") if isinstance(d.get("volume"), dict) else {}
    chg = d.get("priceChange") if isinstance(d.get("priceChange"), dict) else {}
    liq = d.get("liquidity") if isinstance(d.get("liquidity"), dict) else {}
    return PairInfo(
        chain_id=str(d.get("chainId") or ""),
        pair_address=d["pairAddress"],
        dex_id=d.get("dexId") if isinstance(d.get("dexId"), str) else None,
        base_address=base["address"],
        base_symbol=base.get("symbol") if isinstance(base.get("symbol"), str) else None,
        base_name=base.get("name") if isinstance(base.get("name"), str) else None,
        quote_address=quote.get("address") if isinstance(quote.get("address"), str) else None,
        price_usd=_num(d.get("priceUsd")),
        price_native=_num(d.get("priceNative")),
        liquidity_usd=_num(liq.get("usd")),
        fdv=_num(d.get("fdv")),
        market_cap=_num(d.get("marketCap")),
        pair_created_ms=_ival(d.get("pairCreatedAt")),
        buys_m5=_ival(m5.get("buys")),
        sells_m5=_ival(m5.get("sells")),
        buys_h1=_ival(h1.get("buys")),
        sells_h1=_ival(h1.get("sells")),
        volume_m5=_num(vol.get("m5")),
        volume_h1=_num(vol.get("h1")),
        volume_h24=_num(vol.get("h24")),
        change_m5=_num(chg.get("m5")),
        change_h1=_num(chg.get("h1")),
        change_h24=_num(chg.get("h24")),
    )


def pick_main_pair(mint: str, pairs: list[PairInfo]) -> PairInfo | None:
    """The deepest Solana pool where the coin is the base token."""
    own = [p for p in pairs if p.chain_id == "solana" and p.base_address == mint]
    if not own:
        return None
    return max(own, key=lambda p: p.liquidity_usd or 0.0)


class DexScreener:
    BATCH = 30

    def __init__(self, http: HttpClient, base_url: str = "https://api.dexscreener.com"):
        self.http = http
        self.base = base_url.rstrip("/")

    async def token_pairs(self, mints: list[str]) -> dict[str, list[PairInfo]]:
        out: dict[str, list[PairInfo]] = {m: [] for m in mints}
        for i in range(0, len(mints), self.BATCH):
            chunk = mints[i : i + self.BATCH]
            data = await self.http.get_json(f"{self.base}/tokens/v1/solana/{','.join(chunk)}", label="dexscreener tokens")
            items = data if isinstance(data, list) else (data.get("pairs") if isinstance(data, dict) else None) or []
            for item in items:
                p = parse_pair(item)
                if p and p.base_address in out:
                    out[p.base_address].append(p)
        return out

    async def best_pairs(self, mints: list[str]) -> dict[str, PairInfo | None]:
        pairs = await self.token_pairs(mints)
        return {m: pick_main_pair(m, ps) for m, ps in pairs.items()}

    async def latest_boosts(self) -> list[str]:
        data = await self.http.get_json(f"{self.base}/token-boosts/latest/v1", label="dexscreener boosts")
        items = data if isinstance(data, list) else [data] if isinstance(data, dict) else []
        out: list[str] = []
        for it in items:
            if not isinstance(it, dict) or it.get("chainId") != "solana":
                continue
            addr = it.get("tokenAddress")
            if isinstance(addr, str) and is_candidate_mint(addr) and addr not in out:
                out.append(addr)
        return out

    async def resolve_ref(self, ref: str) -> str | None:
        """Turn an id from a dexscreener.com/solana/<id> link (often a lower-cased pair) into a mint."""
        data = await self.http.get_json(f"{self.base}/latest/dex/pairs/solana/{ref}", label="dexscreener pairs")
        raw: list[Any] = []
        if isinstance(data, dict):
            if isinstance(data.get("pairs"), list):
                raw = data["pairs"]
            elif isinstance(data.get("pair"), dict):
                raw = [data["pair"]]
        for item in raw:
            p = parse_pair(item)
            if not p:
                continue
            if p.base_address in QUOTE_MINTS and p.quote_address and is_candidate_mint(p.quote_address):
                return p.quote_address
            if is_candidate_mint(p.base_address):
                return p.base_address
        # Not a pair id: maybe a lower-cased token address.
        data = await self.http.get_json(f"{self.base}/tokens/v1/solana/{ref}", label="dexscreener tokens")
        for item in data if isinstance(data, list) else []:
            p = parse_pair(item)
            if p and p.base_address.lower() == ref.lower() and is_candidate_mint(p.base_address):
                return p.base_address
        return None
