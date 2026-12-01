"""Stage 3: every safety filter, honeypot test, market filters/score, spam detection and social score."""

import copy
from dataclasses import replace

import pytest

from memebot.clients.x import Author, Post
from memebot.config import MarketConfig, SafetyConfig, SocialConfig
from memebot.safety import SafetyChecker, evaluate_rugcheck, honeypot_test
from memebot.scoring import evaluate_market, evaluate_social, is_distinctive_ticker, spam_flags

from fakes import NOW, T22, FakeClock, FakeJupiter, FakeRug, author, good_pair, good_report, make_posts, new_mint

SC = SafetyConfig()


# =========================================================================== RugCheck filters

def reasons_for(report):
    return evaluate_rugcheck(report, SC)[0]


def test_good_report_passes_and_pool_vault_is_excluded():
    reasons, details = evaluate_rugcheck(good_report("M"), SC)
    assert reasons == []
    assert details["top10_pct"] == 20.0 and details["max_holder_pct"] == 2.0  # 45% vault excluded
    assert details["lp_locked_pct"] == 100


def mutate(**changes):
    r = good_report("M")
    for path, value in changes.items():
        node = r
        keys = path.split("__")
        for k in keys[:-1]:
            node = node[k]
        node[keys[-1]] = value
    return r


@pytest.mark.parametrize("changes, expected", [
    ({"rugged": True}, "RUGGED"),
    ({"score_normalised": 36}, "risk score 36 > 35"),
    ({"mintAuthority": "SomeAuthority111"}, "mint authority NOT revoked"),
    ({"token__mintAuthority": "SomeAuthority111", "mintAuthority": None}, "mint authority NOT revoked"),
    ({"freezeAuthority": "SomeAuthority111"}, "freeze authority NOT revoked"),
    ({"graphInsidersDetected": 12}, "insider network detected (12 wallets)"),
    ({"graphInsidersDetected": 0, "insiderNetworks": [{"id": "x", "size": 5}]}, "insider network detected (1 network(s))"),
    ({"risks": [{"name": "Freeze Authority still enabled", "level": "danger"}]}, "danger-level risks"),
    ({"transferFee": {"pct": 5}}, "transfer fee"),
    ({"tokenProgram": "SomethingElse1111111111111111111111111111111"}, "unknown token program"),
])
def test_each_rugcheck_filter_rejects(changes, expected):
    assert any(expected in r for r in reasons_for(mutate(**changes))), reasons_for(mutate(**changes))


def test_lp_locked_is_liquidity_weighted():
    r = good_report("M")
    r["markets"].append({"pubkey": "Pool2", "lp": {"lpLockedPct": 0, "baseUSD": 10_000.0, "quoteUSD": 10_000.0}})
    # (100*120k + 0*20k) / 140k = 85.7% < 90%
    assert any("LP locked/burned 85.7%" in x for x in reasons_for(r))
    r["markets"][1]["lp"].update(baseUSD=1000.0, quoteUSD=1000.0)  # 98.4% -> ok
    assert not any("LP locked" in x for x in reasons_for(r))


def test_top10_and_single_holder_limits():
    r = good_report("M")
    r["topHolders"][1]["pct"] = 9.0
    assert any("one holder owns 9.0%" in x for x in reasons_for(r))
    r = good_report("M")
    for h in r["topHolders"][1:]:
        h["pct"] = 3.5  # 10 x 3.5 = 35%
    assert any("top 10 holders own 35.0%" in x for x in reasons_for(r))


def test_known_amm_and_locker_accounts_excluded_from_holders():
    r = good_report("M")
    r["topHolders"].append({"address": "LockerTA", "owner": "LockerProg", "pct": 50.0})
    r["lockers"] = {"LockerX": {"tokenAccount": "LockerTA"}}
    r["topHolders"].append({"address": "acct", "owner": "SomeAmm", "pct": 50.0})
    r["knownAccounts"]["SomeAmm"] = {"name": "Meteora Pool", "type": "AMM"}
    assert reasons_for(r) == []
    r["knownAccounts"]["SomeAmm"]["type"] = "CREATOR"  # the creator is NOT excluded
    assert any("one holder owns 50.0%" in x for x in reasons_for(r))


def test_insider_flagged_holder_rejects():
    r = good_report("M")
    r["topHolders"][2]["insider"] = True
    assert any("insiders" in x for x in reasons_for(r))


@pytest.mark.parametrize("ext, expected", [
    ({"transferFeeConfig": {"newerTransferFee": {"transferFeeBasisPoints": 300}}}, "transfer fee"),
    ({"transfer_hook": {"programId": "HookProgram1111111111111111111111111111111"}}, "transfer hook"),
    ({"permanentDelegate": {"delegate": "Delegate111111111111111111111111111111111"}}, "permanent delegate"),
    ({"pausableConfig": {"authority": "Pauser11111111111111111111111111111111111", "paused": False}}, "pausable"),
    ({"nonTransferable": True}, "non-transferable"),
    ({"defaultAccountState": {"state": "frozen"}}, "frozen by default"),
])
def test_token_2022_dangerous_extensions(ext, expected):
    r = good_report("M")
    r["tokenProgram"] = T22
    r["token_extensions"] = ext
    assert any(expected in x for x in reasons_for(r))


LIVE_PUMP_T22_EXTENSIONS = {  # shape captured from a live RugCheck report (pump.fun Token-2022 coin)
    "nonTransferable": False, "transferFeeConfig": None, "defaultAccountState": None, "permanentDelegate": None,
    "metadataPointer": {"authority": None, "metadataAddress": "M"}, "groupPointer": None,
    "groupMemberPointer": None, "tokenMetadata": {"authority": None, "mint": "M", "name": "X", "symbol": "X",
                                                  "uri": "https://x", "additionalMetadata": {}},
    "mintCloseAuthority": None, "confidentialTransferMint": None, "interestBearingConfig": None,
    "transferHook": None, "confidentialTransferFeeConfig": None, "tokenGroup": None, "tokenGroupMember": None,
    "scaledUiAmountConfig": None, "pausableConfig": None,
}


def test_token_2022_live_shape_with_no_dangerous_extensions_passes():
    r = good_report("M")
    r["tokenProgram"] = T22
    r["token_extensions"] = LIVE_PUMP_T22_EXTENSIONS
    assert reasons_for(r) == []


def test_token_2022_harmless_or_missing_extensions():
    r = good_report("M")
    r["tokenProgram"] = T22
    r["token_extensions"] = {"transferFeeConfig": {"newerTransferFee": {"transferFeeBasisPoints": 0}},
                             "metadataPointer": {"authority": "x"}}
    assert reasons_for(r) == []
    del r["token_extensions"]
    assert any("Token-2022 extension data missing" in x for x in reasons_for(r))


@pytest.mark.parametrize("field", ["rugged", "score_normalised", "markets", "topHolders", "tokenProgram", "risks"])
def test_missing_safety_field_means_unsafe(field):
    r = good_report("M")
    del r[field]
    assert reasons_for(r), f"missing {field} should reject"


def test_missing_authority_and_insider_fields_mean_unsafe():
    r = good_report("M")
    del r["mintAuthority"], r["token"]["mintAuthority"]
    assert any("mint authority field missing" in x for x in reasons_for(r))
    r = good_report("M")
    del r["graphInsidersDetected"], r["insiderNetworks"]
    assert any("insider network data missing" in x for x in reasons_for(r))
    r = good_report("M")
    del r["markets"][0]["lp"]["lpLockedPct"]
    assert any("LP lock data missing" in x for x in reasons_for(r))
    r = good_report("M")
    del r["topHolders"][3]["pct"]
    assert any("missing pct" in x for x in reasons_for(r))
    assert reasons_for(None) == ["rugcheck: no report"]


# =========================================================================== honeypot

async def test_honeypot_passes_on_clean_roundtrip():
    jup = FakeJupiter()
    jup.prices["M"] = 1000.0
    reasons, details = await honeypot_test(jup, "M", SC)
    assert reasons == [] and details["roundtrip_loss_pct"] < 1


@pytest.mark.parametrize("setup, expected", [
    (lambda j: j.no_sell.add("M"), "no sell route"),
    (lambda j: j.sell_tax_pct.__setitem__("M", 10), "round-trip loss 10.0% > 8%"),
    (lambda j: j.impact.__setitem__("M", 3.5), "buy price impact 3.50% > 3%"),
    (lambda j: j.impact.__setitem__("M", None), "buy price impact missing"),
    (lambda j: j.prices.pop("M"), "no buy route"),
])
async def test_honeypot_rejections(setup, expected):
    jup = FakeJupiter()
    jup.prices["M"] = 1000.0
    setup(jup)
    reasons, _ = await honeypot_test(jup, "M", SC)
    assert any(expected in r for r in reasons), reasons


async def test_safety_checker_caches_for_ttl_and_never_caches_errors():
    clock = FakeClock()
    rug, jup = FakeRug(), FakeJupiter()
    mint = new_mint()
    rug.reports[mint] = good_report(mint)
    jup.prices[mint] = 1000.0
    chk = SafetyChecker(rug, jup, SC, clock)
    assert (await chk.check(mint)).ok
    await chk.check(mint)
    assert len(rug.calls) == 1  # cached
    clock.advance(SC.cache_ttl_sec + 1)
    await chk.check(mint)
    assert len(rug.calls) == 2
    rug.down = True
    clock.advance(SC.cache_ttl_sec + 1)
    v = await chk.check(mint)
    assert not v.ok and v.error
    rug.down = False
    assert (await chk.check(mint)).ok  # error was not cached


async def test_safety_checker_skips_honeypot_when_rugcheck_fails_unless_full():
    rug, jup = FakeRug(), FakeJupiter()
    mint = new_mint()
    rug.reports[mint] = good_report(mint)
    rug.reports[mint]["mintAuthority"] = "Live111"
    jup.prices[mint] = 1000.0
    chk = SafetyChecker(rug, jup, SC, FakeClock())
    assert not (await chk.check(mint)).ok and jup.calls == []
    v = await chk.check(mint, use_cache=False, full=True)
    assert "roundtrip_loss_pct" in v.details


# =========================================================================== market

MC = MarketConfig()


def test_good_market_passes_with_high_score():
    v = evaluate_market(good_pair("M"), MC, NOW)
    assert v.ok and 55 <= v.score <= 100, v


@pytest.mark.parametrize("change, expected", [
    ({"liquidity_usd": 29_000.0}, "liquidity"),
    ({"market_cap": 140_000.0}, "market cap $140,000 <"),
    ({"market_cap": 26_000_000.0}, "market cap $26,000,000 >"),
    ({"pair_created_ms": int((NOW - 20 * 60) * 1000)}, "pair age 20 min"),
    ({"pair_created_ms": int((NOW - 8 * 86400) * 1000)}, "pair age 8.0 days"),
    ({"volume_h1": 39_000.0}, "1h volume"),
    ({"buys_h1": 70, "sells_h1": 60}, "1h transactions 130"),
    ({"buys_h1": 500, "sells_h1": 500}, "buy/sell ratio 1.00"),
    ({"change_h1": -1.0}, "1h price change -1.0%"),
    ({"change_h1": 260.0}, "1h price change +260.0%"),
    ({"change_m5": 36.0}, "vertical candle"),
    ({"volume_h1": 3_100_000.0}, "wash trading"),
    ({"volume_h1": 1_300_000.0}, "volume/liquidity 10.8 > 8"),
    ({"buys_h1": 900, "sells_h1": 200}, "buy/sell ratio 4.50 > 3 (one-sided pump?)"),
])
def test_each_market_filter(change, expected):
    v = evaluate_market(good_pair("M", **change), MC, NOW)
    assert not v.ok and any(expected in r for r in v.reasons), v.reasons


def test_market_uses_fdv_when_mcap_missing_and_rejects_missing_data():
    assert evaluate_market(good_pair("M", market_cap=None), MC, NOW).ok
    v = evaluate_market(good_pair("M", market_cap=None, fdv=None), MC, NOW)
    assert not v.ok and "mcap_usd" in v.reasons[0]
    assert not evaluate_market(good_pair("M", change_m5=None), MC, NOW).ok
    assert not evaluate_market(None, MC, NOW).ok


def test_market_score_rewards_stronger_markets():
    weak = evaluate_market(good_pair("M", volume_h1=45_000.0, buys_h1=90, sells_h1=80, liquidity_usd=35_000.0), MC, NOW)
    strong = evaluate_market(good_pair("M"), MC, NOW)
    assert weak.ok and strong.score > weak.score


# =========================================================================== social

SO = SocialConfig()


def test_spam_flags_each_rule():
    good = author(1)
    posts = [
        Post("d1", "same shill text", NOW, author(2)), Post("d2", "Same  shill TEXT", NOW, author(3)),
        Post("d3", "same shill text https://t.co/x", NOW, author(4)),
        Post("n", "fresh account", NOW, author(5, age_days=10)),
        Post("f", "tiny account", NOW, author(6, followers=5)),
        Post("c", "$AAA $BBB $CCC $DDD $EEE go", NOW, good),
        Post("ca", f"{new_mint()} {new_mint()} {new_mint()}", NOW, good),
        Post("ok", "a normal post", NOW, good),
        Post("unk", "unknown age", NOW, Author("x", "x", 5000, None)),
    ]
    f = spam_flags(posts, SO, NOW)
    assert all("duplicate text" in f[i] for i in ("d1", "d2", "d3"))
    assert f["n"] == ["new account"] and f["f"] == ["few followers"]
    assert f["c"] == ["cashtag shill"] and f["ca"] == ["many contract addresses"]
    assert "ok" not in f and f["unk"] == ["new account"]


def test_strong_buzz_scores_high():
    mint = new_mint()
    v = evaluate_social(mint, make_posts(mint), [], SO, NOW)
    assert v.ok and v.score >= 60, v


def test_hard_reject_few_authors_and_few_quality():
    mint = new_mint()
    v = evaluate_social(mint, make_posts(mint, n_authors=7, n_quality=7), [], SO, NOW)
    assert not v.ok and v.score == 0 and any("distinct authors" in r for r in v.reasons)
    v = evaluate_social(mint, make_posts(mint, n_authors=30, n_quality=1), [], SO, NOW)
    assert not v.ok and any("quality authors" in r for r in v.reasons)


def test_hard_reject_spam_ratio():
    mint = new_mint()
    posts = make_posts(mint, n_authors=20)
    bots = [Post(f"bot{i}", f"bot {i} {mint}", NOW - 120, author(100 + i, followers=3, prefix="b")) for i in range(20)]
    v = evaluate_social(mint, posts + bots, [], SO, NOW)
    assert not v.ok and any("spam ratio 50%" in r for r in v.reasons)


def test_hard_reject_single_account_dominates():
    mint = new_mint()
    posts = make_posts(mint, n_authors=20)
    loud = author(999)
    posts += [Post(f"loud{i}", f"again {i} {mint}", NOW - 100 - i, loud) for i in range(10)]  # 10/30 = 33%
    v = evaluate_social(mint, posts, [], SO, NOW)
    assert not v.ok and any("one account wrote 33%" in r for r in v.reasons)


def test_cashtag_only_posts_count_half():
    mint = new_mint()
    ca = make_posts(mint, n_authors=6, n_quality=6)
    tag = make_posts(mint, n_authors=4, n_quality=0, text="loving $WOJAK today ({i})", prefix="t")
    v = evaluate_social(mint, ca, tag, SO, NOW)
    assert v.metrics["distinct_authors"] == 8.0  # 6 + 4 * 0.5
    assert v.ok


def test_posts_outside_window_and_reposts_ignored():
    mint = new_mint()
    old = make_posts(mint, now=NOW - 3 * 3600)
    reposts = [replace(p, is_repost=True) for p in make_posts(mint, prefix="r")]
    v = evaluate_social(mint, old + reposts, [], SO, NOW)
    assert not v.ok and v.metrics["posts"] == 0


def test_slowing_buzz_is_cut_heavily():
    mint = new_mint()
    fast = evaluate_social(mint, make_posts(mint, recent_share=0.5), [], SO, NOW)
    slow = evaluate_social(mint, make_posts(mint, recent_share=0.1), [], SO, NOW)
    assert slow.metrics["accel_ratio"] < 0.7
    assert slow.score < fast.score * 0.5 and slow.notes


def test_generic_tickers_skipped():
    assert is_distinctive_ticker("WOJAK", SO)
    for t in ("SOL", "ai", "$PEPE", "DOG", "AB", "1234", "WO-JAK", None):
        assert not is_distinctive_ticker(t, SO), t
