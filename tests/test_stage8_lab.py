"""Stage 8: full-feature recording, RugCheck enrichment, candle storage, and the strategy lab."""

import json
import random
import sqlite3

import pytest

from memebot.cli import main
from memebot.config import config_from_dict
from memebot.db import Database
from memebot.lab import EXIT_CHOICES, LADDERS, ExitParams, fast_replay, lab_report, run_lab
from memebot.research import (
    Candle, ResearchTracker, coin_features, pack_candles, replay_exits, rug_features, unpack_candles,
)

from fakes import NOW, FakeClock, good_pair, good_report, new_mint
from test_stage5_e2e import list_coin, make_env, scan
from test_stage6_research import FakeGecko, path

STEP = 300
DAY = 86400.0
CFG = config_from_dict({})


# ----------------------------------------------------------------------------- the fast replay is the real replay

def random_path(rng, n):
    price, out = 1.0, []
    for i in range(n):
        o = price
        price *= max(0.02, 1 + rng.gauss(0.002, 0.06) + (rng.random() < 0.03) * rng.choice([-0.6, 0.8]))
        hi, lo = max(o, price) * (1 + rng.random() * 0.05), min(o, price) * (1 - rng.random() * 0.05)
        out.append(Candle(int(NOW + (i + 1) * STEP), o, hi, lo, price))
    return out


def random_params(rng):
    ch = {k: rng.choice(v) for k, v in EXIT_CHOICES.items()}
    return ExitParams(ch["stop_loss_pct"], tuple(LADDERS[ch["ladder"]]), ch["ladder"], ch["trailing_activate_pct"],
                      ch["trailing_drawdown_pct"], ch["stale_after_min"], ch["stale_min_gain_pct"], ch["max_hold_hours"],
                      ch["breakeven_after_first_tp"])


def test_fast_replay_matches_decide_exit_replay():
    rng = random.Random(1)
    for i in range(400):
        candles = random_path(rng, rng.randint(1, 288))
        p = ExitParams.from_config(CFG.exit) if i % 5 == 0 else random_params(rng)
        fast = fast_replay(1.0, NOW, candles, STEP, p)
        real = replay_exits(1.0, NOW, candles, p.to_config(CFG.exit), STEP)
        assert fast[0] == pytest.approx(real[0], abs=1e-9), (i, p)
        assert fast[1] == real[1], (i, p)


# ----------------------------------------------------------------------------- recording

def test_candles_pack_roundtrip():
    c = [Candle(int(NOW) + 300 * i, 1.0 + i, 1.5 + i, 0.5 + i, 1.2 + i) for i in range(5)]
    ref, back = unpack_candles(pack_candles(c, NOW + 0.7, 2.0))
    assert ref == 2.0 and [x.ts for x in back] == [x.ts for x in c]
    assert back[3].high == pytest.approx(c[3].high, rel=1e-5)
    assert len(pack_candles(path([1.0 + i / 100 for i in range(290)]), NOW, 1.0)) < 6000


def test_rug_features_split_thresholds_from_hard_failures():
    f = rug_features(["top 10 holders own 41.0% > 30%", "freeze authority NOT revoked"],
                     {"risk_score": 12, "top10_pct": 41.0, "lp_locked_pct": 100, "max_holder_pct": 5})
    assert f["rug_hard_fail"] and f["rug_hard_reasons"] == ["freeze authority NOT revoked"] and f["top10_pct"] == 41.0
    ok = rug_features(["one holder owns 9.0% > 8%", "round-trip loss 12.0% > 8% (possible honeypot/tax)"],
                      {"risk_score": 1, "roundtrip_loss_pct": 12.0})
    assert not ok["rug_hard_fail"] and ok["honeypot_fail"] and ok["roundtrip_loss_pct"] == 12.0


def test_old_database_gets_new_columns(tmp_path):
    p = str(tmp_path / "old.db")
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE observations (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, mode TEXT NOT NULL, "
                "ts REAL NOT NULL, mint TEXT NOT NULL, symbol TEXT, pool TEXT, stage TEXT NOT NULL, passed INTEGER, "
                "reasons TEXT, price_usd REAL, social REAL, market REAL, combined REAL, ref_id INTEGER, "
                "status TEXT NOT NULL DEFAULT 'pending', fetch_attempts INTEGER NOT NULL DEFAULT 0, note TEXT, "
                "ref_price REAL, peak_pct REAL, trough_pct REAL, ret_1h REAL, ret_6h REAL, ret_24h REAL, sim_pct REAL, "
                "sim_reason TEXT)")
    con.execute("INSERT INTO observations(kind, mode, ts, mint, stage) VALUES('candidate', 'live', 1, 'm', 'market')")
    con.commit()
    con.close()
    db = Database(p)
    db.update_observation(1, features={"liquidity_usd": 5.0}, enriched=1)
    row = db.observations_since(0, status=None)[0]
    assert json.loads(row["features"]) == {"liquidity_usd": 5.0} and row["enriched"] == 1


def research_env():
    env = make_env()
    env.gecko = FakeGecko()
    env.research = ResearchTracker(env.db, env.cfg, env.gecko, env.dex, env.clock, rug=env.rug)
    env.bot.research = env.research
    return env


async def test_bot_records_full_features_and_enriches_market_rejects():
    env = research_env()
    good, thin = new_mint(), new_mint()
    list_coin(env, good)
    list_coin(env, thin)
    env.dex.pairs[thin] = good_pair(thin, liquidity_usd=5_000.0)
    await scan(env, good, thin)
    rows = {(r["mint"], r["stage"]): r for r in env.db.observations_since(0, status=None)}
    market = json.loads(rows[(thin, "market")]["features"])
    assert market["liquidity_usd"] == 5_000.0 and market["txns_h1"] == 1000 and market["pair_age_days"] > 0
    assert "risk_score" not in market and rows[(thin, "market")]["enriched"] == 0
    social = json.loads(rows[(good, "confirming")]["features"])
    assert social["rug_checked"] and social["risk_score"] is not None and social["honeypot_checked"]
    assert social["distinct_authors"] >= 8 and social["combined"] is not None and not social["rug_hard_fail"]

    assert await env.research.enrich_once() == 1  # the market reject gets its RugCheck numbers
    enriched = json.loads(env.db.observations_since(0, status=None)[0]["features"])
    row = [r for r in env.db.observations_since(0, status=None) if r["mint"] == thin][0]
    enriched = json.loads(row["features"])
    assert row["enriched"] == 1 and enriched["rug_checked"] and enriched["rug_source"] == "research"
    assert await env.research.enrich_once() == 0  # done once


async def test_completed_observations_store_candles_and_prune():
    clock = FakeClock()
    cfg = config_from_dict({})
    db = Database(":memory:", clock)
    gecko = FakeGecko()
    t = ResearchTracker(db, cfg, gecko, None, clock)
    gecko.series["P"] = path([1.0] + [1.0 + k / 100 for k in range(1, 289)])
    oid = t.observe(kind="candidate", mode="live", mint=new_mint(), stage="market", pool="P", now=NOW,
                    features={"liquidity_usd": 1.0})
    clock.t = NOW + DAY + 700
    assert await t.fetch_due_once() == {"done": 1}
    assert len(db.lab_rows(0)) == 1
    clock.t = NOW + 50 * DAY
    t._last_prune = 0
    await t.fetch_due_once()
    assert db.lab_rows(0) == [] and oid


# ----------------------------------------------------------------------------- the lab

def features(liq, **kw):
    f = {"liquidity_usd": liq, "mcap_usd": 2_000_000, "pair_age_min": 600, "pair_age_days": 600 / 1440,
         "volume_h1_usd": 120_000, "txns_h1": 600, "buy_sell_ratio_h1": 1.3, "change_h1_pct": 20, "change_m5_pct": 3,
         "vol_liq_ratio_h1": 2.5, "risk_score": 10, "lp_locked_pct": 100, "top10_pct": 20, "max_holder_pct": 4,
         "rug_checked": True, "rug_hard_fail": False}
    f.update(kw)
    return f


def add_coin(db, ts, feats, prices):
    oid = db.add_observation(kind="candidate", mode="live", ts=ts, mint=new_mint(), stage="market", pool="P",
                             status="done", features=feats)
    candles = path(prices, start=ts)
    db.update_observation(oid, ref_price=prices[0])
    db.save_candles(oid, pack_candles(candles, ts, prices[0]))


PUMP = [1.0] + [1 + min(k, 12) / 12 for k in range(1, 100)]  # +100% within an hour, then holds
DUMP = [1.0] + [max(0.3, 1 - k / 20) for k in range(1, 100)]  # steady slide to -70%


def test_lab_finds_a_planted_edge_and_reports_it():
    clock = FakeClock(NOW + 21 * DAY)
    db = Database(":memory:", clock)
    rng = random.Random(3)
    for i in range(420):  # 20 days of coins; deep-liquidity coins pump, thin ones (still >= 30k) dump
        liq = rng.choice([35_000, 45_000, 60_000, 90_000, 150_000])
        good = liq >= 80_000
        add_coin(db, NOW + i * 4100, features(liq), PUMP if (good or rng.random() < 0.1) else DUMP)
    r = run_lab(db, CFG, days=30, ideas=600, exit_variants=6, seed=2, clock=clock)
    assert r["status"] == "ok" and r["data"]["pool"] == 420 and r["data"]["episodes"] == 420
    assert r["survivors"], lab_report(r)
    best = r["survivors"][0]
    filters = [c for c in best["changes"] if not c.startswith("exit.")]
    assert len(filters) == 1 and filters[0].startswith("market.min_liquidity_usd: 30,000 -> "), best["changes"]
    raised_to = float(filters[0].split("-> ")[1].replace(",", ""))
    assert 60_000 < raised_to <= 90_000  # the planted edge: only coins with >= 90k liquidity pump
    assert best["test"]["avg"] > r["current"]["test"]["avg"] + 20 and best["test"]["p"] < 0.1
    assert len({tuple(s["changes"]) for s in r["survivors"]}) == len(r["survivors"])  # no duplicates
    text = lab_report(r)
    assert "Ideas that held up" in text and "min_liquidity_usd" in text
    assert json.loads(json.dumps(db.get_state("lab:last")))["status"] == "ok"


def test_lab_finds_nothing_in_pure_noise():
    clock = FakeClock(NOW + 21 * DAY)
    db = Database(":memory:", clock)
    rng = random.Random(5)
    for i in range(420):  # outcomes have nothing to do with any feature
        add_coin(db, NOW + i * 4100, features(rng.choice([35_000, 45_000, 60_000, 90_000, 150_000]),
                                              top10_pct=rng.uniform(10, 30), txns_h1=rng.randint(200, 1500)),
                 PUMP if rng.random() < 0.4 else DUMP)
    r = run_lab(db, CFG, days=30, ideas=600, exit_variants=6, seed=2, clock=clock)
    filter_survivors = [s for s in r["survivors"] if any(not c.startswith("exit.") for c in s["changes"])]
    assert len(filter_survivors) <= 1, lab_report(r)  # luck can fool a few, but not many


def test_lab_counts_dead_coins_and_skips_unknown_safety():
    clock = FakeClock(NOW + 3 * DAY)
    db = Database(":memory:", clock)
    add_coin(db, NOW, features(50_000), PUMP)
    add_coin(db, NOW + 60, features(50_000, rug_checked=False), PUMP)
    add_coin(db, NOW + 120, features(50_000, rug_hard_fail=True), PUMP)
    db.add_observation(kind="candidate", mode="live", ts=NOW + 180, mint=new_mint(), stage="market", status="nodata",
                       note="no trades after the observation", features=features(50_000))
    r = run_lab(db, CFG, days=30, clock=clock)
    d = r["data"]
    assert r["status"] == "insufficient" and d["dead"] == 1 and d["pool"] == 2
    assert d["no_safety_data"] == 1 and d["hard_safety_fail"] == 1
    assert "Not enough data yet" in lab_report(r)


def test_cli_lab_runs_on_empty_db(tmp_path, capsys):
    p = tmp_path / "config.yaml"
    p.write_text(f"storage:\n  db_path: {(tmp_path / 'bot.db').as_posix()}\n", encoding="utf-8")
    assert main(["--config", str(p), "--env-file", "", "lab", "--ideas", "10"]) == 0
    assert "STRATEGY LAB" in capsys.readouterr().out
