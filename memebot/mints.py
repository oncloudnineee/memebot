"""Solana mint-address extraction from post text and links."""

from __future__ import annotations

import re

B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_INDEX = {c: i for i, c in enumerate(B58_ALPHABET)}
_B58 = "1-9A-HJ-NP-Za-km-z"

CANDIDATE_RE = re.compile(rf"(?<![{_B58}])[{_B58}]{{32,44}}(?![{_B58}])")
# DexScreener links carry a lower-cased *pair* (or token) id, e.g. dexscreener.com/solana/5zpyutju9ee...
DEX_LINK_RE = re.compile(r"dexscreener\.com/solana/([1-9A-Za-z]{32,44})", re.IGNORECASE)
CASHTAG_RE = re.compile(r"(?<![\w$])\$([A-Za-z][A-Za-z0-9_]{0,14})(?![\w])")

# Never treat these as tradable meme coins.
EXCLUDED_ADDRESSES = frozenset(
    {
        "So11111111111111111111111111111111111111112",  # wrapped SOL
        "So11111111111111111111111111111111111111111",
        "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
        "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
        "11111111111111111111111111111111",  # system program
        "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",  # SPL token
        "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",  # Token-2022
        "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL",  # associated token account
        "ComputeBudget111111111111111111111111111111",
        "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr",
        "Memo1UhkJRfHyvLMcVucJwxXeuD728EqVDDwQDxFMNo",
        "metaqbxxUerdq28cj1RbAWkYQm3ybzjb6a8bt518x1s",  # Metaplex metadata
        "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",  # pump.fun program
        "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA",  # PumpSwap AMM
        "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8",  # Raydium AMM v4
        "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C",  # Raydium CPMM
        "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK",  # Raydium CLMM
        "LanMV9sAd7wArD4vJFi2qDdfnVhFxYSUg6eADduJ3uj",  # Raydium LaunchLab
        "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc",  # Orca Whirlpool
        "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo",  # Meteora DLMM
        "Eo7WjKq67rjJQSZxS6z3YkapzY3eMj6Xy8X5EQVn5UaB",  # Meteora pools
        "cpamdpZCGKUy5JxQXB4dcpGPiikHawvSWAd6mEn1sGG",  # Meteora DAMM v2
        "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4",  # Jupiter v6
        "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN",  # JUP token
        "SysvarRent111111111111111111111111111111111",
        "SysvarC1ock11111111111111111111111111111111",
        "Stake11111111111111111111111111111111111111",
        "Vote111111111111111111111111111111111111111",
        "BPFLoaderUpgradeab1e11111111111111111111111",
    }
)


def b58decode(s: str) -> bytes:
    n = 0
    for ch in s:
        idx = _B58_INDEX.get(ch)
        if idx is None:
            raise ValueError("invalid base58 character")
        n = n * 58 + idx
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    leading = len(s) - len(s.lstrip("1"))
    return b"\x00" * leading + raw


def is_valid_pubkey(s: str) -> bool:
    if not 32 <= len(s) <= 44:
        return False
    try:
        return len(b58decode(s)) == 32
    except ValueError:
        return False


def is_candidate_mint(s: str) -> bool:
    return s not in EXCLUDED_ADDRESSES and is_valid_pubkey(s)


def extract_mints(text: str, urls: list[str] | tuple[str, ...] = ()) -> list[str]:
    """Return unique valid mint candidates (in order of appearance) from text + expanded URLs.

    DexScreener links are skipped here because they hold lower-cased pair ids; use
    `extract_dex_refs` and resolve them through the DexScreener API instead.
    """
    out: list[str] = []
    seen: set[str] = set()
    for blob in [text or "", *urls]:
        cleaned = DEX_LINK_RE.sub(" ", blob)
        for m in CANDIDATE_RE.findall(cleaned):
            if m not in seen and is_candidate_mint(m):
                seen.add(m)
                out.append(m)
    return out


def extract_dex_refs(text: str, urls: list[str] | tuple[str, ...] = ()) -> list[str]:
    refs: list[str] = []
    for blob in [text or "", *urls]:
        for ref in DEX_LINK_RE.findall(blob):
            if ref not in refs:
                refs.append(ref)
    return refs


def extract_cashtags(text: str) -> list[str]:
    out: list[str] = []
    for tag in CASHTAG_RE.findall(text or ""):
        t = tag.upper()
        if t not in out and not t.isdigit():
            out.append(t)
    return out
