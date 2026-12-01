"""Stage 6: outcome research (observations, GeckoTerminal candles, exit replay) and the review report."""

import json

import httpx
import pytest

from memebot.cli import main
from memebot.config import ConfigError, HttpConfig, config_from_dict
from memebot.db import Database
from memebot.http import HttpClient, HttpError
from memebot.research import (
    Candle, GeckoTerminal, NoCandles, ResearchTracker, compute_outcome, normalize_reason, parse_candles,
    reason_label,
)
from memebot.review import review_report

from fakes import NOW, FakeClock, FakeDex, good_pair, new_mint
from test_stage5_e2e import list_coin, make_env, scan, tick

STEP = 300
DAY = 86400.0
EXIT = config_from_dict({}).exit


async def _nosleep(_):
    return None


def path(prices, start=NOW, step=STEP):
    """Candles whose close follows `prices`; each opens at the previous close (no gaps)."""
    out, prev = [], prices[0]
    for i, p in enumerate(prices):
        out.append(Candle(int(start + i * step), prev, max(prev, p), min(prev, p), p))
        prev = p
    return out


def outcome(candles, horizon=DAY, cost=2.0, obs=NOW):
    return compute_outcome(obs, candles, EXIT, step_sec=STEP, horizon_sec=horizon, cost_pct=cost)


# ----------------------------------------------------------------------------- GeckoTerminal client

def test_parse_candles_sorts_and_drops_bad_rows():
    d = {"data": {"attributes": {"ohlcv_list": [
        [1300, 2, 3, 1, 2.5, 10], [1000, 1, 1.2, 0.9, 1.1, 5], ["x", 1, 1, 1, 1, 1], [1100, 0, 1, 1, 1, 1],
        [1200, 1, 0.5, 0.9, 1, 1], [1000, 1, 1.2, 0.9, 1.1, 5], [1250, 1, 2],
    ]}}}
    assert [c.ts for c in parse_candles(d)] == [1000, 1300]
    with pytest.raises(NoCandles):
        parse_candles({"errors": [{"title": "Not Found"}]})


async def test_geckoterminal_request_and_errors():
    seen = []

    def handler(request):
        seen.append(request)
        if "missing" in request.url.path:
            return httpx.Response(404, json={"errors": [{"status": "404"}]})
        if "down" in request.url.path:
            return httpx.Response(503)
        return httpx.Response(200, json={"data": {"attributes": {"ohlcv_list": [[1000, 1, 1, 1, 1, 1]]}}})

    http = HttpClient(HttpConfig(max_retries=1, default_rate_per_sec=1000, host_rate_limits={}),
                      transport=httpx.MockTransport(handler), sleep=_nosleep)
    g = GeckoTerminal(http)
    assert len(await g.candles("POOL1", 5000, 5, 2000)) == 1
    r = seen[0]
    assert r.url.path == "/api/v2/networks/solana/pools/POOL1/ohlcv/minute"
    assert dict(r.url.params) == {"aggregate": "5", "before_timestamp": "5000", "limit": "1000", "currency": "usd",
                                  "token": "base"}
    with pytest.raises(NoCandles):
        await g.candles("missing", 5000, 5, 10)
    with pytest.raises(HttpError):
        await g.candles("down", 5000, 5, 10)
    await http.aclose()


# ----------------------------------------------------------------------------- outcome maths + exit replay

def test_outcome_steady_pump_takes_profits_then_max_hold():
    # +200% over 4 hours, then flat until the 24 h max hold sells the rest
    prices = [1.0] + [1 + 2 * min(k, 48) / 48 for k in range(1, 289)]
    o = outcome(path(prices))
    assert o.ref_price == 1.0 and o.peak_pct == pytest.approx(200) and o.trough_pct == pytest.approx(0)
    assert o.ret_1h == pytest.approx((1 + 2 * 11 / 48 - 1) * 100) and o.ret_6h == pytest.approx(200)
    assert o.ret_24h == pytest.approx(200)
    # 40% sold at +50, 24% at +120, last 36% at +200 when max hold fires; minus 2% costs
    assert o.sim_pct == pytest.approx(0.4 * 50 + 0.24 * 120 + 0.36 * 200 - 2) and o.sim_reason == "max hold time"


def test_outcome_crash_stops_out_at_the_candle_low():
    c = [Candle(int(NOW), 1, 1, 1, 1), Candle(int(NOW + STEP), 1.0, 1.0, 0.6, 0.65)]
    o = outcome(c)
    assert o.sim_reason == "stop-loss" and o.sim_pct == pytest.approx(-40 - 2) and o.trough_pct == pytest.approx(-40)


def test_outcome_flat_coin_goes_stale():
    o = outcome(path([1.0] * 30))
    assert o.sim_reason == "stale" and o.sim_pct == pytest.approx(-2)


def test_outcome_trailing_stop_after_pump_fades():
    prices = [1.0, 1.2, 1.4, 1.4, 1.05]  # peaks at +40% (trailing armed at +30%), then -25% from the peak
    o = outcome(path(prices))
    assert o.sim_reason == "trailing stop" and o.sim_pct == pytest.approx(5 - 2)


def test_outcome_without_trades_after_observation_is_none():
    assert outcome([Candle(int(NOW - STEP), 1, 1, 1, 1)]) is None
    o = outcome(path([1.0, 1.1, 1.2]), horizon=3600)
    assert o.ret_1h is not None and o.ret_6h is None and o.ret_24h is None


def test_reason_normalisation():
    assert normalize_reason("liquidity $12,345 < $30,000") == "liquidity # < #"
    assert normalize_reason("1h price change +12.3% > +250%") == "1h price change # > #"
    assert normalize_reason("market data missing: liquidity_usd, vol_liq_ratio_h1") == \
        "market data missing: liquidity_usd, vol_liq_ratio_h1"
    assert normalize_reason("pair age 26 min < 30 min") == normalize_reason("pair age 3 min < 30 min")
    assert reason_label("trailing stop (peak +91.8%, now +48.5%)") == "trailing stop"
    assert reason_label("take-profit step 2 (+120%, now +131.0%)") == "take-profit step 2"
    assert reason_label("stale: 46 min and only +3.1%") == "stale"
    assert reason_label("max hold time 24h") == "max hold time"
    assert reason_label("EMERGENCY: liquidity down 41% since entry") == "EMERGENCY: liquidity down # since entry"


def test_research_config_validation():
    with pytest.raises(ConfigError, match="candle_minutes"):
        config_from_dict({"research": {"candle_minutes": 3}})
    with pytest.raises(ConfigError, match="990 candles"):
        config_from_dict({"research": {"candle_minutes": 1, "horizon_hours": 24}})


# ----------------------------------------------------------------------------- tracker

class FakeGecko:
    def __init__(self):
        self.series: dict[str, list[Candle]] = {}
        self.errors: dict[str, Exception] = {}
        self.calls: list[tuple] = []

    async def candles(self, pool, before_ts, minutes, limit):
        self.calls.append((pool, before_ts, minutes, limit))
        if pool in self.errors:
            raise self.errors[pool]
        if pool not in self.series:
            raise NoCandles("HTTP 404")
        return [c for c in self.series[pool] if c.ts < before_ts][-limit:]


def tracker(clock=None, overrides=None):
    clock = clock or FakeClock()
    cfg = config_from_dict(overrides or {})
    db = Database(":memory:", clock)
    gecko, dex = FakeGecko(), FakeDex()
    return ResearchTracker(db, cfg, gecko, dex, clock), db, gecko, dex, clock


def test_observe_dedupes_per_coin_and_stage():
    t, db, *_ = tracker()
    m = new_mint()
    kw = dict(kind="candidate", mode="paper", mint=m, pool="P")
    assert t.observe(stage="market", reasons=["liquidity $1 < $2"], **kw)
    assert t.observe(stage="market", now=NOW + 3600, **kw) is None  # same stage within 6 h
    assert t.observe(stage="safety", now=NOW + 3600, **kw)  # a new stage is new information
    assert t.observe(stage="market", now=NOW + 7 * 3600, **kw)
    assert t.observe(kind="candidate", mode="paper", mint=new_mint(), stage="market", pool=None) is None
    assert t.observe(kind="exit", mode="live", mint=m, stage="stop-loss", ref_id=1)  # exits: no pool needed
    assert t.observe(kind="exit", mode="live", mint=m, stage="stop-loss", ref_id=1)  # and never deduped
    rows = db.observations_since(0, status=None)
    assert len(rows) == 5 and json.loads(rows[0]["reasons"]) == ["liquidity $1 < $2"]
    off, db2, *_ = tracker(overrides={"research": {"enabled": False}})
    assert off.observe(kind="candidate", mode="paper", mint=m, stage="market", pool="P") is None


async def test_fetch_due_completes_resolves_and_gives_up():
    t, db, gecko, dex, clock = tracker()
    pump = [1.0] + [1 + 2 * min(k, 48) / 48 for k in range(1, 289)]
    gecko.series["P1"] = path(pump)
    a, b, c, d = new_mint(), new_mint(), new_mint(), new_mint()
    t.observe(kind="candidate", mode="paper", mint=a, stage="safety", pool="P1", now=NOW)
    t.observe(kind="exit", mode="live", mint=b, stage="trailing stop", now=NOW)  # pool resolved later
    dex.pairs[b] = good_pair(b, pair_address="P1")
    t.observe(kind="exit", mode="live", mint=c, stage="stop-loss", now=NOW)  # no pool anywhere
    t.observe(kind="candidate", mode="paper", mint=d, stage="market", pool="DOWN", now=NOW)
    gecko.errors["DOWN"] = HttpError("geckoterminal ohlcv", 503)

    clock.t = NOW + 3600  # nothing is due before its 24 h are over
    assert await t.fetch_due_once() == {}
    clock.t = NOW + DAY + 700
    assert await t.fetch_due_once() == {"done": 2, "nodata": 1, "error": 1}
    rows = {r["mint"]: r for r in db.observations_since(0, status=None)}
    assert rows[a]["status"] == "done" and rows[a]["peak_pct"] == pytest.approx(200) and rows[a]["sim_pct"] > 100
    assert rows[b]["status"] == "done" and rows[b]["pool"] == "P1"
    assert rows[c]["status"] == "nodata" and "no DexScreener pool" in rows[c]["note"]
    assert rows[d]["status"] == "pending" and rows[d]["fetch_attempts"] == 1
    pool, before, minutes, limit = gecko.calls[0]
    assert pool == "P1" and before == int(NOW + DAY + STEP) and minutes == 5 and limit == 292
    await t.fetch_due_once()
    await t.fetch_due_once()
    assert db.observations_since(0, status="nodata")[-1]["mint"] == d  # gave up after 3 attempts


# ----------------------------------------------------------------------------- engine integration

def research_env():
    env = make_env()
    env.gecko = FakeGecko()
    env.research = ResearchTracker(env.db, env.cfg, env.gecko, env.dex, env.clock)
    env.bot.research = env.research
    return env


async def test_bot_records_candidates_buys_and_exits():
    env = research_env()
    good, thin = new_mint(), new_mint()
    list_coin(env, good)
    list_coin(env, thin)
    env.dex.pairs[thin] = good_pair(thin, liquidity_usd=5_000.0)
    await scan(env, good, thin)
    await scan(env, good, thin)
    pos = env.db.open_positions("paper")[0]
    await tick(env, 70, good)  # -30%: stop-loss
    rows = env.db.observations_since(0, status=None)
    got = [(r["mint"], r["kind"], r["stage"]) for r in rows]
    assert (good, "candidate", "confirming") in got and (good, "candidate", "bought") in got
    assert (thin, "candidate", "market") in got and got.count((thin, "candidate", "market")) == 1  # deduped
    assert (good, "exit", "stop-loss") in got
    bought = next(r for r in rows if r["stage"] == "bought")
    assert bought["ref_id"] == pos.id and bought["pool"] == f"pair-{good[:6]}" and bought["combined"] is not None


async def test_research_failure_never_blocks_trading():
    env = research_env()

    def boom(**kw):
        raise RuntimeError("disk full")

    env.research.observe = boom
    m = new_mint()
    list_coin(env, m)
    await scan(env, m)
    assert (await scan(env, m))["bought"] == [m]
    await tick(env, 70, m)
    assert env.db.closed_positions("paper")


# ----------------------------------------------------------------------------- review report

def add_done(db, stage, sim, peak, ret24, reasons=(), kind="candidate", ts=NOW, mode="paper", trough=-10.0):
    oid = db.add_observation(kind=kind, mode=mode, ts=ts, mint=new_mint(), stage=stage, pool="P",
                             reasons=list(reasons), status="done")
    db.update_observation(oid, sim_pct=sim, peak_pct=peak, trough_pct=trough, ret_1h=ret24 / 2, ret_24h=ret24)


def test_review_report_sections():
    clock = FakeClock(NOW + 2 * DAY)
    db = Database(":memory:", clock)
    assert "No completed observations yet" in review_report(db, 7, clock)
    for i in range(25):
        add_done(db, "market", 30.0 if i < 5 else -10.0, 120 if i < 5 else 10, -50, ["pair age 12 min < 30 min"])
    for _ in range(3):
        add_done(db, "safety", -20.0, 5, -80, ["top 10 holders own 41.0% > 30%", "LP locked/burned 0.0% < 90%"])
    add_done(db, "bought", 15.0, 60, 10)
    add_done(db, "trailing stop", 0, 80, 40, kind="exit", mode="live")
    db.add_observation(kind="candidate", mode="paper", ts=NOW + DAY, mint=new_mint(), stage="market", pool="P")
    add_done(db, "market", 99.0, 500, 400, ["x"], ts=NOW - 30 * DAY)  # outside the window
    text = review_report(db, 7, clock)
    assert "Observations: 30 complete, 1 still inside their 24 h" in text
    market_row = next(line for line in text.splitlines() if line.strip().startswith("market ("))
    assert market_row.split()[-7:] == ["25", "-2%", "20%", "20%", "20%", "0%", "-50%"]
    assert "[market] pair age # min < # min" in text  # single-reason table groups ages together
    assert "[safety] top 10" not in text.split("3. Missed")[0].split("2. Coins")[1]  # 2 reasons: not single
    assert "5 rejected coins replayed at +20% or better" in text and "   5  [market] pair age # min < # min" in text
    assert "trailing stop (live)" in text and "1*" in text


def test_cli_review_runs_on_empty_db(tmp_path, capsys):
    p = tmp_path / "config.yaml"
    p.write_text(f"storage:\n  db_path: {(tmp_path / 'bot.db').as_posix()}\n", encoding="utf-8")
    assert main(["--config", str(p), "--env-file", "", "review", "--days", "3"]) == 0
    assert "REVIEW: last 3 days" in capsys.readouterr().out


def test_backfill_from_history_is_deduped_and_idempotent():
    from memebot.research import backfill_from_history

    clock = FakeClock(NOW)
    db = Database(":memory:", clock)
    cfg = config_from_dict({})
    a, b, c = new_mint(), new_mint(), new_mint()
    for k in range(10):  # the same coin rejected every 3 minutes: one observation per 6 h
        db.record_signal(ts=NOW - 3600 + k * 180, scan_id=k, mint=a, symbol="A", stage="market", passed=False,
                         reasons=["pair age 5 min < 30 min"])
    db.record_signal(ts=NOW - 3600, scan_id=1, mint=b, symbol=None, stage="market", passed=False,
                     reasons=["no DexScreener pair with this coin as the base token"])
    db.record_signal(ts=NOW - 600, scan_id=2, mint=c, symbol="C", stage="signal", passed=True, social=70, market=60,
                     combined=66, reasons=["confirmation 1/2"])
    db.record_signal(ts=NOW - 400, scan_id=3, mint=c, symbol="C", stage="signal", passed=False, reasons=["x"])
    pid = db.open_position(mode="paper", mint=c, symbol="C", opened_at=NOW - 300, entry_sol_lamports=100,
                           entry_fee_lamports=1, tokens=10, stop_pct=-25, entry_liquidity_usd=1.0, entry_social=70,
                           entry_market=60, entry_combined=70)
    db.record_trade(position_id=pid, mode="paper", mint=c, side="sell", ts=NOW - 100, sol_lamports=150,
                    token_amount=10, pnl_lamports=49, reason="trailing stop (peak +91.8%, now +48.5%)")
    assert backfill_from_history(db, cfg, NOW - 7200, NOW) == 5
    assert backfill_from_history(db, cfg, NOW - 7200, NOW) == 0
    got = sorted((r["mint"] == a, r["kind"], r["stage"]) for r in db.observations_since(0, status=None))
    assert got == sorted([(True, "candidate", "market"), (False, "candidate", "confirming"),
                          (False, "candidate", "social"), (False, "candidate", "bought"), (False, "exit", "trailing stop")])
    assert all(r["status"] == "pending" and r["pool"] is None for r in db.observations_since(0, status=None))
