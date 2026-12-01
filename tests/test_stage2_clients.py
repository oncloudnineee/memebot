"""Stage 2: API client parsing (all HTTP mocked), X spend cap, transaction signing."""

import base64
import json
import time

import httpx
import pytest
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import MessageV0, to_bytes_versioned
from solders.pubkey import Pubkey
from solders.signature import Signature
from solders.transaction import VersionedTransaction

from memebot.clients.dexscreener import DexScreener, parse_pair, pick_main_pair
from memebot.clients.jupiter import Jupiter, NoRoute, OrderError, parse_quote
from memebot.clients.rugcheck import RugCheck
from memebot.clients.x import (
    TwitterApiIoClient, XBudgetExceeded, XOfficialClient, XSpendGuard, parse_x_date,
)
from memebot.config import HttpConfig, XConfig
from memebot.db import Database
from memebot.http import HttpClient
from memebot.wallet import SolanaRpc, WalletError, generate_wallet, keypair_from_secret, sign_transaction_b64

BONK = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
SOL = "So11111111111111111111111111111111111111112"


async def _nosleep(_):
    return None


def make_http(handler):
    cfg = HttpConfig(max_retries=1, default_rate_per_sec=1000, host_rate_limits={})
    return HttpClient(cfg, transport=httpx.MockTransport(handler), sleep=_nosleep)


# ----------------------------------------------------------------------------- X

def tw(i, author="a1", followers=5000, text=None):
    return {
        "type": "tweet", "id": str(i), "url": f"https://x.com/u/status/{i}",
        "text": text or f"CA: {BONK} moon", "retweetCount": 3, "replyCount": 2, "likeCount": 10,
        "quoteCount": 1, "viewCount": 500,
        "createdAt": time.strftime("%a %b %d %H:%M:%S +0000 %Y", time.gmtime(time.time() - 60)),
        "entities": {"urls": [{"display_url": "pump.fun/x", "expanded_url": f"https://pump.fun/coin/{BONK}", "url": "https://t.co/x"}]},
        "author": {"type": "user", "userName": author, "id": f"id_{author}", "followers": followers,
                   "createdAt": "Wed Dec 19 20:20:32 +0000 2007"},
    }


def test_parse_x_dates():
    assert parse_x_date("Tue Dec 10 07:00:30 +0000 2024") == pytest.approx(1733814030)
    assert parse_x_date("2024-12-10T07:00:30.000Z") == pytest.approx(1733814030)
    assert parse_x_date("garbage") is None and parse_x_date(None) is None


async def test_twitterapi_io_parses_pages_and_records_cost():
    seen_params = []

    def handler(req):
        assert req.headers["X-API-Key"] == "k"
        seen_params.append(dict(req.url.params))
        if req.url.params["cursor"] == "":
            return httpx.Response(200, json={"tweets": [tw(1), tw(2, "a2"), {"bad": 1}], "has_next_page": True, "next_cursor": "c2"})
        return httpx.Response(200, json={"tweets": [], "has_next_page": False, "next_cursor": ""})

    db = Database(":memory:")
    guard = XSpendGuard(db, 4.0, "twitterapi_io")
    c = TwitterApiIoClient(make_http(handler), XConfig(), guard, "https://api.twitterapi.io", "k")
    posts = await c.search("pump.fun", time.time() - 600, 3, "discovery")
    assert [p.id for p in posts] == ["1", "2"]
    p = posts[0]
    assert p.author.followers == 5000 and p.likes == 10 and p.reposts == 3
    assert p.urls == [f"https://pump.fun/coin/{BONK}"] and p.author.created_at < 1.3e9
    assert "since_time:" in seen_params[0]["query"] and seen_params[0]["queryType"] == "Latest"
    # page 1: 3 tweets returned * $0.00015 ; page 2: 0 tweets but the $0.00015 minimum applies
    assert guard.spent_today() == pytest.approx(3 * 0.00015 + 0.00015)


async def test_x_cap_blocks_requests_before_they_are_sent():
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(200, json={"tweets": [], "has_next_page": False})

    db = Database(":memory:")
    guard = XSpendGuard(db, 1.0, "twitterapi_io")
    guard.record("test", 1, 0, 0, 0.999)  # $0.999 already spent; a full page could cost $0.003
    c = TwitterApiIoClient(make_http(handler), XConfig(), guard, "https://api.twitterapi.io", "k")
    with pytest.raises(XBudgetExceeded):
        await c.search("q", time.time(), 1, "discovery")
    assert calls == [] and not guard.cap_hit()
    guard.record("test", 1, 0, 0, 0.01)
    assert guard.cap_hit()


async def test_x_official_parses_includes_and_costs_users():
    def handler(req):
        assert req.headers["Authorization"] == "Bearer tok"
        assert "-is:retweet" in req.url.params["query"]
        return httpx.Response(200, json={
            "data": [
                {"id": "10", "text": f"{BONK} up only", "author_id": "u1", "created_at": "2026-11-17T10:00:00.000Z",
                 "public_metrics": {"like_count": 4, "repost_count": 2, "reply_count": 1, "quote_count": 0},
                 "entities": {"urls": [{"expanded_url": "https://pump.fun"}]}},
                {"id": "11", "text": "x", "author_id": "u2", "created_at": "2026-11-17T10:01:00.000Z",
                 "public_metrics": {"like_count": 1, "retweet_count": 5}},
            ],
            "includes": {"users": [
                {"id": "u1", "username": "alice", "created_at": "2015-01-01T00:00:00.000Z", "public_metrics": {"followers_count": 2500}},
                {"id": "u2", "username": "bob", "created_at": "2026-11-01T00:00:00.000Z", "public_metrics": {"followers_count": 3}},
            ]},
            "meta": {"result_count": 2},
        })

    db = Database(":memory:")
    guard = XSpendGuard(db, 4.0, "x_official")
    c = XOfficialClient(make_http(handler), XConfig(), guard, "https://api.x.com", "tok")
    posts = await c.search("q", time.time() - 600, 2, "lookup")
    assert [p.author.username for p in posts] == ["alice", "bob"]
    assert posts[0].reposts == 2 and posts[1].reposts == 5 and posts[0].author.followers == 2500
    assert guard.spent_today() == pytest.approx(2 * 0.005 + 2 * 0.010)


async def test_x_official_switches_fields_param_on_400():
    calls = []

    def handler(req):
        calls.append(dict(req.url.params))
        if "tweet.fields" in req.url.params:
            return httpx.Response(400, json={"errors": [{"message": "The query parameter [tweet.fields] is not one of [...]"}]})
        return httpx.Response(200, json={"data": [], "meta": {"result_count": 0}})

    db = Database(":memory:")
    c = XOfficialClient(make_http(handler), XConfig(), XSpendGuard(db, 4.0, "x_official"), "https://api.x.com", "tok")
    assert await c.search("q", time.time(), 1, "lookup") == []
    assert "post.fields" in calls[-1] and c.fields_param == "post.fields"


# ----------------------------------------------------------------------------- DexScreener

DEX_PAIR = {
    "chainId": "solana", "dexId": "orca", "url": "https://dexscreener.com/solana/5zpy",
    "pairAddress": "5zpyutJu9ee6jFymDGoK7F6S5Kczqtc9FomP3ueKuyA9", "labels": ["wp"],
    "baseToken": {"address": BONK, "name": "Bonk", "symbol": "Bonk"},
    "quoteToken": {"address": SOL, "name": "Wrapped SOL", "symbol": "SOL"},
    "priceNative": "0.00000003250", "priceUsd": "0.000002360",
    "txns": {"m5": {"buys": 13, "sells": 8}, "h1": {"buys": 129, "sells": 158}, "h6": {"buys": 601, "sells": 1236}, "h24": {"buys": 4029, "sells": 7301}},
    "volume": {"h24": 189014.92, "h6": 26897.54, "h1": 4796.49, "m5": 489.85},
    "priceChange": {"m5": 0.15, "h1": -0.83, "h6": -1.17, "h24": 2.33},
    "liquidity": {"usd": 232268.92, "base": 64736047742, "quote": 1094.7671},
    "fdv": 209716833, "marketCap": 207667627, "pairCreatedAt": 1671980424000,
}


def test_parse_live_shaped_dex_pair():
    p = parse_pair(DEX_PAIR)
    assert p.base_address == BONK and p.liquidity_usd == 232268.92 and p.buys_h1 == 129
    assert p.pair_created_ms == 1671980424000 and p.price_usd == pytest.approx(2.36e-6)
    assert parse_pair({"chainId": "solana"}) is None


def test_main_pair_is_deepest_with_coin_as_base():
    deep = parse_pair({**DEX_PAIR, "pairAddress": "P2", "liquidity": {"usd": 1e6}})
    as_quote = parse_pair({**DEX_PAIR, "pairAddress": "P3", "liquidity": {"usd": 9e9},
                           "baseToken": {"address": SOL}, "quoteToken": {"address": BONK}})
    assert pick_main_pair(BONK, [parse_pair(DEX_PAIR), deep, as_quote]).pair_address == "P2"
    assert pick_main_pair(BONK, [as_quote]) is None


async def test_dexscreener_batches_and_boosts():
    paths = []

    def handler(req):
        paths.append(req.url.path)
        if req.url.path.startswith("/tokens/v1/solana/"):
            return httpx.Response(200, json=[DEX_PAIR])
        if req.url.path == "/token-boosts/latest/v1":
            return httpx.Response(200, json=[
                {"chainId": "solana", "tokenAddress": BONK, "amount": 10},
                {"chainId": "solana", "tokenAddress": BONK, "amount": 20},
                {"chainId": "base", "tokenAddress": "0xabc"},
                {"chainId": "solana"},
            ])
        if req.url.path.startswith("/latest/dex/pairs/solana/"):
            return httpx.Response(200, json={"schemaVersion": "1.0.0", "pairs": [DEX_PAIR], "pair": DEX_PAIR})
        return httpx.Response(404)

    d = DexScreener(make_http(handler))
    mints = [str(Keypair().pubkey()) for _ in range(31)] + [BONK]
    best = await d.best_pairs(mints)
    assert best[BONK].dex_id == "orca" and best[mints[0]] is None
    assert sum(p.startswith("/tokens/v1/") for p in paths) == 2  # 32 mints -> 2 batches of <=30
    assert await d.latest_boosts() == [BONK]
    assert await d.resolve_ref("5zpyutju9ee6jfymdgok7f6s5kczqtc9fomp3uekuya9") == BONK


# ----------------------------------------------------------------------------- RugCheck

async def test_rugcheck_returns_dict():
    def handler(req):
        assert req.url.path == f"/v1/tokens/{BONK}/report"
        return httpx.Response(200, json={"mint": BONK, "rugged": False})

    assert (await RugCheck(make_http(handler)).report(BONK))["rugged"] is False


# ----------------------------------------------------------------------------- Jupiter

JUP_ORDER = {
    "swapType": "aggregator+rfq", "inAmount": "50000000", "outAmount": "153656978728",
    "otherAmountThreshold": "149047269366", "swapMode": "ExactIn", "slippageBps": 300,
    "priceImpactPct": "0.0008566694912053327", "routePlan": [], "feeBps": 10,
    "transaction": None, "gasless": False, "taker": None, "inputMint": SOL, "outputMint": BONK,
    "router": "metis", "requestId": "01a1e8f7", "priceImpact": 0.08566694912053327, "mode": "manual",
}


def test_parse_live_shaped_quote():
    q = parse_quote(JUP_ORDER)
    assert q.out_amount == 153656978728 and q.in_amount == 50_000_000
    assert q.price_impact_pct == pytest.approx(0.0857, abs=1e-3)
    assert q.transaction is None and q.request_id == "01a1e8f7"
    legacy = {k: v for k, v in JUP_ORDER.items() if k != "priceImpact"}
    assert parse_quote(legacy).price_impact_pct == pytest.approx(0.0857, abs=1e-3)
    neg = {**JUP_ORDER, "priceImpact": -2.5}
    assert parse_quote(neg).price_impact_pct == 2.5
    assert parse_quote({k: v for k, v in JUP_ORDER.items() if k not in ("priceImpact", "priceImpactPct")}).price_impact_pct is None


async def test_jupiter_no_route_and_order_errors():
    def handler(req):
        p = req.url.params
        if p["outputMint"] == "BAD":
            return httpx.Response(400, json={"error": "No routes found"})
        if p.get("taker"):
            return httpx.Response(200, json={**JUP_ORDER, "transaction": "", "errorCode": 1, "errorMessage": "Insufficient funds"})
        if p["outputMint"] == "ZERO":
            return httpx.Response(200, json={**JUP_ORDER, "outAmount": "0"})
        assert req.headers["x-api-key"] == "key"
        return httpx.Response(200, json=JUP_ORDER)

    j = Jupiter(make_http(handler), api_key="key")
    assert (await j.quote(SOL, BONK, 50_000_000)).out_amount > 0
    with pytest.raises(NoRoute):
        await j.quote(SOL, "BAD", 1)
    with pytest.raises(NoRoute):
        await j.quote(SOL, "ZERO", 1)
    with pytest.raises(OrderError, match="Insufficient funds"):
        await j.order(SOL, BONK, 1, taker="me", slippage_bps=100)


async def test_jupiter_execute_not_retried_and_parsed():
    calls = []

    def handler(req):
        calls.append(json.loads(req.content))
        return httpx.Response(200, json={"status": "Success", "signature": "sig", "slot": "1", "code": 0,
                                          "totalInputAmount": "50000000", "totalOutputAmount": "1234",
                                          "inputAmountResult": "49950000", "outputAmountResult": "1240"})

    res = await Jupiter(make_http(handler)).execute("dHg=", "rid")
    assert res.ok and res.input_amount == 50_000_000 and res.output_amount == 1234
    assert calls == [{"signedTransaction": "dHg=", "requestId": "rid"}]


# ----------------------------------------------------------------------------- signing

def _two_signer_tx(first: Keypair, second: Keypair) -> str:
    ix = Instruction(Pubkey.from_string("MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr"), b"hi",
                     [AccountMeta(first.pubkey(), True, True), AccountMeta(second.pubkey(), True, False)])
    msg = MessageV0.try_compile(first.pubkey(), [ix], [], Hash.default())
    tx = VersionedTransaction.populate(msg, [Signature.default(), Signature.default()])
    return base64.b64encode(bytes(tx)).decode()


def test_sign_puts_our_signature_at_our_index_in_multi_signer_tx():
    payer, me = Keypair(), Keypair()  # someone else pays fees (gasless / market maker)
    signed = VersionedTransaction.from_bytes(base64.b64decode(sign_transaction_b64(_two_signer_tx(payer, me), me)))
    keys = list(signed.message.account_keys)
    idx = keys.index(me.pubkey())
    assert idx == 1
    assert signed.signatures[idx].verify(me.pubkey(), to_bytes_versioned(signed.message))
    assert signed.signatures[0] == Signature.default()  # the other party's slot is untouched


def test_sign_single_signer_and_refuses_foreign_tx():
    me, stranger = Keypair(), Keypair()
    tx_b64 = _two_signer_tx(me, Keypair())
    signed = VersionedTransaction.from_bytes(base64.b64decode(sign_transaction_b64(tx_b64, me)))
    assert signed.signatures[0].verify(me.pubkey(), to_bytes_versioned(signed.message))
    with pytest.raises(WalletError):
        sign_transaction_b64(tx_b64, stranger)


def test_keypair_loading_formats_and_no_leak():
    pub, secret = generate_wallet()
    assert str(keypair_from_secret(secret).pubkey()) == pub
    arr = json.dumps(list(bytes(keypair_from_secret(secret))))
    assert str(keypair_from_secret(arr).pubkey()) == pub
    with pytest.raises(WalletError) as ei:
        keypair_from_secret(secret[:-5])
    assert secret[:10] not in str(ei.value)


async def test_rpc_token_accounts_parse_amount_and_rent():
    owner = str(Keypair().pubkey())
    t22 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"

    def acc(pk, amount, lamports, program="TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"):
        return {"pubkey": pk, "account": {"owner": program, "lamports": lamports,
                                          "data": {"parsed": {"info": {"tokenAmount": {"amount": str(amount)}}}}}}

    def handler(request):
        body = json.loads(request.content)
        assert body["method"] == "getTokenAccountsByOwner" and body["params"][0] == owner
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"value": [
            acc("A1", 1500, 2_039_280), acc("A2", 0, 2_074_080, t22),
            {"pubkey": "broken", "account": {"owner": "x", "data": "not parsed"}}]}})

    http = make_http(handler)
    rpc = SolanaRpc(http, "https://rpc.example.com")
    assert await rpc.get_token_balance(owner, BONK) == 1500
    assert await rpc.token_account_lamports(owner, BONK) == 2_039_280 + 2_074_080
    assert [a["program"] for a in await rpc.token_accounts(owner, BONK)] == [
        "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", t22]
    await http.aclose()
