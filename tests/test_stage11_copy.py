"""Stage 11: the paper-only wallet copier - mining wallets, reading their trades, copying and mirroring exits."""

import asyncio
import json

import pytest

from memebot.config import SOL_MINT, ConfigError, config_from_dict
from memebot.copytrade import CopyEngine, WalletStream, early_buys, wallet_trades
from memebot.report import mode_report

from fakes import NOW, new_mint
from test_stage5_e2e import list_coin, make_env, nosleep


def swap(payer, pool, mint, sol, sell=False):
    tokens = {"fromUserAccount": pool, "toUserAccount": payer, "mint": mint, "rawTokenAmount": 10 ** 9, "decimals": 6}
    paid = {"fromUserAccount": payer, "toUserAccount": pool, "mint": SOL_MINT, "rawTokenAmount": int(sol * 1e9),
            "decimals": 9}
    if sell:
        tokens["fromUserAccount"], tokens["toUserAccount"] = payer, pool
        paid["fromUserAccount"], paid["toUserAccount"] = pool, payer
    return {"signature": "s", "parserStatus": "OK",
            "parsed": {"feePayer": payer, "error": None, "tokenTransfers": [tokens, paid], "nativeTransfers": []}}


def test_early_buys_reads_who_bought_from_the_pool():
    items = [swap("A", "POOL", "MINT", 0.5), swap("A", "POOL", "MINT", 0.25), swap("B", "POOL", "MINT", 1.0, sell=True),
             swap("C", "OTHERPOOL", "MINT", 2.0), {"parsed": {"feePayer": "D", "error": "failed"}}, {"bad": 1}]
    assert early_buys(items, "MINT", "POOL") == {"A": 0.75}


def notification(signer, pre_tokens, post_tokens, pre_sol, post_sol, mint="COIN", err=None):
    def bal(amount):
        return [{"accountIndex": 1, "owner": signer, "mint": mint, "uiTokenAmount": {"amount": str(amount)}}] if amount else []
    return {"signature": "sig", "slot": 1, "transaction": {
        "transaction": {"message": {"accountKeys": [{"pubkey": signer}, {"pubkey": "x"}]}},
        "meta": {"err": err, "preBalances": [pre_sol, 0], "postBalances": [post_sol, 0],
                 "preTokenBalances": bal(pre_tokens), "postTokenBalances": bal(post_tokens)}}}


def test_wallet_trades_reads_buys_and_sells_of_watched_signers():
    buy = wallet_trades(notification("W", 0, 500, 3_000_000_000, 2_000_000_000), {"W"})
    assert buy == [{"wallet": "W", "side": "buy", "mint": "COIN", "tokens": 500, "pre_tokens": 0, "sol": 1.0,
                    "signature": "sig"}]
    sell = wallet_trades(notification("W", 500, 100, 2_000_000_000, 2_800_000_000), {"W"})
    assert sell[0]["side"] == "sell" and sell[0]["tokens"] == 400 and sell[0]["pre_tokens"] == 500
    assert wallet_trades(notification("Z", 0, 500, 3, 2), {"W"}) == []  # not a followed wallet
    assert wallet_trades(notification("W", 0, 500, 3, 2, err={"x": 1}), {"W"}) == []  # failed transaction
    assert wallet_trades({"nonsense": True}, {"W"}) == []


def test_copier_needs_helius_and_is_off_by_default():
    assert not config_from_dict({}).copy.enabled
    with pytest.raises(ConfigError, match="copy.enabled needs helius.enabled"):
        config_from_dict({"copy": {"enabled": True}})


class FakeHelius:
    ws_url = "wss://example/?api-key=secret"

    def __init__(self, pools=None):
        self.pools = pools or {}
        self.calls = []

    async def transaction_history(self, address, *, time_gte, time_lte, limit=100, pagination_token=None):
        self.calls.append(address)
        return {"data": self.pools.get(address, [])}


def copy_env(pools=None, **copy):
    env = make_env({"helius": {"enabled": True}, "copy": {"enabled": True, **copy}})
    env.helius = FakeHelius(pools)
    env.copier = CopyEngine(env.cfg, env.db, dex=env.dex, rug=env.rug, jup=env.jup, helius=env.helius,
                            clock=env.clock, sleep=nosleep)
    return env


def record(env, mint, pool, peak, trough, hours_ago=30):
    oid = env.db.add_observation(kind="candidate", mode="paper", ts=NOW - hours_ago * 3600, mint=mint, pool=pool,
                                 stage="market", passed=False, reasons=["x"], status="pending")
    env.db.update_observation(oid, status="done", peak_pct=peak, trough_pct=trough)


async def test_mining_follows_wallets_early_into_several_winners():
    pools = {}
    coins = [("W1", "P1", 150, -10), ("W2", "P2", 300, -5), ("W3", "P3", 120, -20), ("L1", "Q1", 5, -80),
             ("L2", "Q2", 10, -90)]
    for mint, pool, *_ in coins:
        pools[pool] = [swap("BOT", pool, mint, 1.0)]  # in every coin: a bot, skipped
    pools["P1"] += [swap("SMART", "P1", "W1", 0.5), swap("LUCKY", "P1", "W1", 0.5), swap("DUST", "P1", "W1", 0.01)]
    pools["P2"] += [swap("SMART", "P2", "W2", 0.5), swap("DUST", "P2", "W2", 0.01)]
    pools["P3"] += [swap("SMART", "P3", "W3", 0.4)]
    pools["Q1"] += [swap("LUCKY", "Q1", "L1", 0.5), swap("MIXED", "Q1", "L1", 0.5)]
    pools["Q2"] += [swap("LUCKY", "Q2", "L2", 0.5)]
    env = copy_env(pools, extra_wallets=["MANUAL"], max_coin_share=0.8)
    for mint, pool, peak, trough in coins:
        record(env, mint, pool, peak, trough)
    summary = await env.copier.mine()
    followed = {w["wallet"]: w for w in env.db.active_copy_wallets()}
    assert set(followed) == {"SMART", "MANUAL"}
    assert followed["SMART"]["winners"] == 3 and followed["SMART"]["losers"] == 0
    assert summary["winner_coins"] == 3 and summary["loser_coins"] == 2
    assert summary["credits"] == 50 and env.db.api_spend_on("2026-11-17", "helius")["units"] in (0, 50)


async def test_copy_buy_runs_our_checks_and_uses_its_own_paper_book():
    env = copy_env()
    mint = new_mint()
    list_coin(env, mint)
    t = {"wallet": "SMART", "side": "buy", "mint": mint, "tokens": 1000, "pre_tokens": 0, "sol": 0.5}
    pid = await env.copier.copy_buy(t)
    assert pid and len(env.db.open_positions("copy")) == 1 and env.db.open_positions("paper") == []
    assert env.db.copy_links_for("SMART", mint)[0]["position_id"] == pid
    assert env.db.get_state("copy_balance_lamports") < 2_000_000_000
    assert await env.copier.copy_buy(t) is None  # already held
    assert "=== COPY ===" in mode_report(env.db, "copy", env.clock) and "SMART" not in mode_report(env.db, "paper", env.clock)


async def test_copy_buy_skips_coins_that_fail_our_checks():
    env = copy_env()
    mint = new_mint()
    list_coin(env, mint)
    env.dex.pairs[mint] = env.dex.pairs[mint].__class__(**{**env.dex.pairs[mint].__dict__, "volume_h1": 1_500_000.0})
    assert await env.copier.copy_buy({"wallet": "S", "side": "buy", "mint": mint, "tokens": 1, "pre_tokens": 0,
                                      "sol": 1.0}) is None
    rugged = new_mint()
    list_coin(env, rugged)
    env.rug.reports[rugged]["mintAuthority"] = "Live111"
    assert await env.copier.copy_buy({"wallet": "S", "side": "buy", "mint": rugged, "tokens": 1, "pre_tokens": 0,
                                      "sol": 1.0}) is None
    assert env.db.open_positions("copy") == []


async def test_daily_signal_cap():
    env = copy_env(max_signals_per_day=1)
    a, b = new_mint(), new_mint()
    list_coin(env, a)
    list_coin(env, b)
    assert await env.copier.copy_buy({"wallet": "S", "side": "buy", "mint": a, "tokens": 1, "pre_tokens": 0, "sol": 1})
    assert await env.copier.copy_buy({"wallet": "S", "side": "buy", "mint": b, "tokens": 1, "pre_tokens": 0,
                                      "sol": 1}) is None


async def test_mirror_exit_when_the_source_wallet_sells_most_of_it():
    env = copy_env()
    mint = new_mint()
    list_coin(env, mint)
    await env.copier.copy_buy({"wallet": "SMART", "side": "buy", "mint": mint, "tokens": 1000, "pre_tokens": 0,
                               "sol": 0.5})
    await env.copier.mirror_sell({"wallet": "SMART", "side": "sell", "mint": mint, "tokens": 300, "pre_tokens": 1000})
    assert len(env.db.open_positions("copy")) == 1  # sold 30%: not enough to follow
    await env.copier.mirror_sell({"wallet": "OTHER", "side": "sell", "mint": mint, "tokens": 900, "pre_tokens": 1000})
    assert len(env.db.open_positions("copy")) == 1  # someone else selling doesn't matter
    await env.copier.mirror_sell({"wallet": "SMART", "side": "sell", "mint": mint, "tokens": 600, "pre_tokens": 700})
    assert env.db.open_positions("copy") == []
    assert "mirror: source wallet sold 86%" in [t["reason"] for t in env.db.trades("copy")][-1]


def test_wallet_stream_subscribes_all_wallets_and_passes_trades_on():
    got = []
    s = WalletStream("wss://x", lambda: {"A", "B"}, got.append)
    s._pending = 101
    s.handle(json.dumps({"jsonrpc": "2.0", "id": 101, "result": 55}))
    s.handle(json.dumps({"method": "transactionNotification", "params": {"subscription": 55, "result": {"x": 1}}}))
    s.handle(json.dumps({"method": "transactionNotification", "params": {"subscription": 9, "result": {"x": 2}}}))
    assert got == [{"x": 1}]


async def test_wallet_stream_sends_one_subscription_for_the_list():
    stop = asyncio.Event()
    sent = []

    class Sock:
        async def send(self, raw):
            sent.append(json.loads(raw))
            stop.set()

        async def recv(self):
            await asyncio.sleep(0.01)
            raise asyncio.TimeoutError

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    s = WalletStream("wss://x", lambda: {"B", "A"}, lambda r: None, connect=lambda *a, **k: Sock())
    await asyncio.wait_for(s.run(stop), timeout=5)
    assert sent[0]["method"] == "transactionSubscribe"
    assert sent[0]["params"][0]["accountInclude"] == ["A", "B"]
    assert sent[0]["params"][1]["transactionDetails"] == "full"
