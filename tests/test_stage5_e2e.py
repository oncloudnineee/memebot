"""Stage 5: end-to-end simulations of the whole bot (every external API faked) + CLI checks."""

import asyncio
from types import SimpleNamespace

import pytest

from memebot.cli import main
from memebot.clients.x import Post, XSpendGuard
from memebot.config import config_from_dict
from memebot.db import Database
from memebot.engine import Bot
from memebot.executor import PaperExecutor, TradeFailed
from memebot.notify import RecordingNotifier
from memebot.report import full_report

from fakes import NOW, FakeClock, FakeDex, FakeJupiter, FakeRug, FakeX, author, good_pair, good_report, make_posts, new_mint

SOL = 1_000_000_000


async def nosleep(_):
    return None


def make_env(overrides=None, db=None, clock=None, cap=4.0):
    cfg = config_from_dict({"storage": {"db_path": ":memory:"}, "x": {"daily_cap_usd": cap}, **(overrides or {})})
    clock = clock or FakeClock()
    db = db or Database(":memory:", clock)
    guard = XSpendGuard(db, cfg.x.daily_cap_usd, "fake", clock)
    env = SimpleNamespace(cfg=cfg, db=db, clock=clock, guard=guard, x=FakeX(guard, cost_per_call=0.001),
                          dex=FakeDex(), rug=FakeRug(), jup=FakeJupiter(), notifier=RecordingNotifier())
    env.ex = PaperExecutor(db, env.jup, cfg)
    env.bot = build_bot(env)
    return env


def build_bot(env, executor=None):
    return Bot(env.cfg, env.db, x=env.x, x_guard=env.guard, dex=env.dex, rug=env.rug, jup=env.jup,
               executor=executor or env.ex, notifier=env.notifier, clock=env.clock, sleep=nosleep)


def list_coin(env, mint, price=100.0, symbol="WOJAK"):
    env.dex.pairs[mint] = good_pair(mint, NOW, symbol=symbol)
    env.rug.reports[mint] = good_report(mint, symbol)
    env.jup.prices[mint] = price


def buzz(env, *mints):
    now = env.clock()
    env.x.discovery_posts = [p for m in mints for p in make_posts(m, now, prefix=f"d{m[:4]}")]
    for m in mints:
        env.x.by_term[m] = make_posts(m, now)


async def scan(env, *mints, advance=180):
    buzz(env, *mints)
    s = await env.bot.scan_once()
    env.clock.advance(advance)
    return s


async def tick(env, price=None, mint=None, advance=20):
    env.clock.advance(advance)
    if price is not None:
        env.jup.prices[mint] = price
    await env.bot.manage_positions_once()


def sides(env):
    return [(t["side"], t["reason"]) for t in env.db.trades("paper")]


# =========================================================================== simulation 1: pump then dump

async def test_sim_pump_then_dump_partial_profit_then_trailing_stop():
    env = make_env()
    mint = new_mint()
    list_coin(env, mint)

    s1 = await scan(env, mint)
    assert s1["passed"] == 1 and s1["bought"] == []  # first pass is only confirmation 1/2
    s2 = await scan(env, mint)
    assert s2["bought"] == [mint]
    pos = env.db.open_positions("paper")[0]
    assert int(0.02 * SOL) <= pos.entry_sol_lamports <= int(0.1 * SOL)

    await tick(env, 160, mint)  # +59%: first take-profit sells 40%, stop moves to break-even
    p = env.db.get_position(pos.id)
    assert p.tp_steps_done == 1 and p.stop_pct == 0 and p.status == "open"
    assert p.tokens_remaining == pytest.approx(pos.tokens_initial * 0.6, abs=2)  # integer atomic units

    await tick(env, 200, mint)  # +99%: below the +120% step, new peak
    assert env.db.get_position(pos.id).peak_gain_pct > 95

    await tick(env, 150, mint)  # falls >22% from the peak: trailing stop sells the rest
    p = env.db.get_position(pos.id)
    assert p.status == "closed" and "trailing stop" in p.exit_reason
    trades = sides(env)
    assert [s for s, _ in trades] == ["buy", "sell", "sell"]
    assert "take-profit step 1" in trades[1][1] and "trailing stop" in trades[2][1]
    assert p.realized_pnl_lamports > 0
    assert any(m.startswith("[PAPER] BUY") for m in env.notifier.messages)
    assert sum("SELL" in m for m in env.notifier.messages) == 2
    report = full_report(env.db, ["paper"], env.clock)
    assert "win rate: 100.0%" in report
    # paper wallet reconciles with the trade log
    total_out = sum(t["sol_lamports"] - t["fee_lamports"] for t in env.db.trades("paper") if t["side"] == "sell")
    total_in = sum(t["sol_lamports"] + t["fee_lamports"] for t in env.db.trades("paper") if t["side"] == "buy")
    assert await env.ex.sol_balance() == SOL - total_in + total_out


async def test_sim_dump_hits_stop_loss():
    env = make_env()
    mint = new_mint()
    list_coin(env, mint)
    await scan(env, mint)
    await scan(env, mint)
    await tick(env, 70, mint)  # -30%
    p = env.db.closed_positions("paper")[0]
    assert "stop-loss" in p.exit_reason and p.realized_pnl_lamports < 0


# =========================================================================== simulation 2: rugs are never bought

async def test_sim_rugs_never_bought():
    env = make_env()
    live_mint, honeypot, taxed = new_mint(), new_mint(), new_mint()
    for m in (live_mint, honeypot, taxed):
        list_coin(env, m)
    env.rug.reports[live_mint]["mintAuthority"] = "MintAuthorityStillLive1111111111111111111"
    env.jup.no_sell.add(honeypot)
    env.jup.sell_tax_pct[taxed] = 20
    for _ in range(5):
        await scan(env, live_mint, honeypot, taxed)
    assert env.db.open_positions("paper") == [] and env.db.trades("paper") == []
    assert await env.ex.sol_balance() == SOL
    rows = env.db._all("SELECT mint, reasons FROM signals WHERE stage='safety'")
    by_mint = {r["mint"]: r["reasons"] for r in rows}
    assert "mint authority NOT revoked" in by_mint[live_mint]
    assert "no sell route" in by_mint[honeypot]
    assert "round-trip loss" in by_mint[taxed]
    # the paid X lookup is never spent on a coin that failed safety
    looked_up = [q for q, purpose in env.x.calls if purpose == "lookup"]
    assert looked_up == []


async def test_sim_coin_that_turns_unsafe_while_held_is_emergency_sold():
    env = make_env()
    mint = new_mint()
    list_coin(env, mint)
    await scan(env, mint)
    await scan(env, mint)
    env.rug.reports[mint]["freezeAuthority"] = "FreezeAuthorityTurnedOn111111111111111111"
    await tick(env, 110, mint, advance=601)  # re-check after 10 minutes
    p = env.db.closed_positions("paper")[0]
    assert "EMERGENCY: safety re-check failed" in p.exit_reason


async def test_sim_liquidity_pull_triggers_emergency_exit_with_emergency_slippage():
    env = make_env()
    slips = []
    real_sell = env.ex.sell

    async def spy(mint, amount, slippage):
        slips.append(slippage)
        return await real_sell(mint, amount, slippage)

    env.ex.sell = spy
    mint = new_mint()
    list_coin(env, mint)
    await scan(env, mint)
    await scan(env, mint)
    env.dex.pairs[mint] = good_pair(mint, NOW, liquidity_usd=60_000.0)  # -50%
    await tick(env, 100, mint)
    assert "liquidity down" in env.db.closed_positions("paper")[0].exit_reason
    assert slips == [1500]


# =========================================================================== simulation 3: limits & kill switch

async def test_sim_daily_loss_limit_blocks_buys_until_next_utc_day():
    env = make_env()
    env.db.record_trade(position_id=None, mode="paper", mint="old", side="sell", ts=NOW - 60, sol_lamports=0,
                        token_amount=0, pnl_lamports=-int(0.2 * SOL))
    mint = new_mint()
    list_coin(env, mint)
    await scan(env, mint)
    await scan(env, mint)
    assert env.db.open_positions("paper") == []
    risk_rows = env.db._all("SELECT reasons FROM signals WHERE stage='risk'")
    assert risk_rows and "daily loss limit" in risk_rows[0]["reasons"]
    env.clock.advance(17 * 3600)  # past 00:00 UTC
    await scan(env, mint)
    await scan(env, mint)
    assert len(env.db.open_positions("paper")) == 1


async def test_sim_kill_switch_blocks_buys_survives_restart_and_resets():
    env = make_env()
    env.db.record_trade(position_id=None, mode="paper", mint="old", side="sell", ts=NOW - 3 * 86400,
                        sol_lamports=0, token_amount=0, pnl_lamports=-int(0.5 * SOL))
    mint = new_mint()
    list_coin(env, mint)
    await scan(env, mint)
    assert env.bot.risk.kill_switch() is not None
    assert any("KILL SWITCH TRIPPED" in m for m in env.notifier.messages)
    assert env.x.calls == []  # nothing spent while the kill switch is on
    env.bot = build_bot(env)  # restart
    await scan(env, mint)
    await scan(env, mint)
    assert env.db.open_positions("paper") == [] and env.x.calls == []
    assert env.bot.risk.reset_kill_switch()
    await scan(env, mint)
    await scan(env, mint)
    assert len(env.db.open_positions("paper")) == 1


async def test_sim_daily_spend_limit_blocks_buys():
    env = make_env({"limits": {"max_daily_spend_sol": 0.1, "max_trade_sol": 0.1, "min_trade_sol": 0.02}})
    env.db.record_trade(position_id=None, mode="paper", mint="x", side="buy", ts=NOW - 60,
                        sol_lamports=int(0.085 * SOL), token_amount=1)
    mint = new_mint()
    list_coin(env, mint)
    await scan(env, mint)
    await scan(env, mint)
    assert env.db.open_positions("paper") == []
    assert "max_daily_spend_sol" in env.db._all("SELECT reasons FROM signals WHERE stage='risk'")[0]["reasons"]


async def test_sim_max_open_positions_and_exposure():
    env = make_env({"limits": {"max_open_positions": 2}})
    a, b, c = new_mint(), new_mint(), new_mint()
    for m in (a, b, c):
        list_coin(env, m)
    for _ in range(3):
        await scan(env, a, b, c)
    held = env.db.open_positions("paper")
    assert len(held) == 2
    assert sum(p.cost_basis_remaining for p in held) <= int(0.3 * SOL)


async def test_sim_x_cap_stops_x_reads_and_new_trades_but_still_manages_positions():
    env = make_env()
    mint = new_mint()
    list_coin(env, mint)
    await scan(env, mint)
    await scan(env, mint)
    assert len(env.db.open_positions("paper")) == 1
    env.guard.record("test", 1, 0, 0, 4.0)  # cap reached
    calls_before = len(env.x.calls)
    other = new_mint()
    list_coin(env, other)
    await scan(env, other)
    await scan(env, other)
    assert len(env.x.calls) == calls_before
    assert len(env.db.open_positions("paper")) == 1
    assert sum("X data cap reached" in m for m in env.notifier.messages) == 1
    await tick(env, 60, mint)  # exits still work
    assert env.db.open_positions("paper") == []


# =========================================================================== entry rules

async def test_confirmations_must_be_consecutive_and_within_10_minutes():
    env = make_env()
    mint = new_mint()
    list_coin(env, mint)
    await scan(env, mint, advance=11 * 60)
    await scan(env, mint, advance=180)  # too far apart: counts as 1 again
    assert env.db.open_positions("paper") == []
    await scan(env, mint)
    assert len(env.db.open_positions("paper")) == 1


async def test_no_rebuy_within_24h_of_exit():
    env = make_env()
    mint = new_mint()
    list_coin(env, mint)
    await scan(env, mint)
    await scan(env, mint)
    await tick(env, 70, mint)  # stopped out
    for _ in range(3):
        await scan(env, mint)
    assert env.db.open_positions("paper") == []
    env.clock.advance(24 * 3600)
    await scan(env, mint)
    await scan(env, mint)
    assert len(env.db.open_positions("paper")) == 1


async def test_weak_social_never_buys():
    env = make_env()
    mint = new_mint()
    list_coin(env, mint)
    for _ in range(3):
        env.x.discovery_posts = make_posts(mint, env.clock(), prefix="d")
        env.x.by_term[mint] = make_posts(mint, env.clock(), n_authors=6, n_quality=6)
        await env.bot.scan_once()
        env.clock.advance(180)
    assert env.db.open_positions("paper") == []


async def test_dexscreener_links_are_resolved_to_mints():
    env = make_env()
    mint = new_mint()
    list_coin(env, mint)
    ref = new_mint().lower()  # dexscreener links carry lower-cased pair ids
    env.dex.refs[ref] = mint
    for _ in range(2):
        now = env.clock()
        env.x.discovery_posts = [Post(f"p{i}-{now}", "chart", now - 10, author(i),
                                      urls=[f"https://dexscreener.com/solana/{ref}"])
                                 for i in range(5)]
        env.x.by_term[mint] = make_posts(mint, now)
        await env.bot.scan_once()
        env.clock.advance(180)
    assert len(env.db.open_positions("paper")) == 1


# =========================================================================== exits: retries, restart, stale

class FlakyExecutor(PaperExecutor):
    def __init__(self, *a, fails=0, **kw):
        super().__init__(*a, **kw)
        self.fails = fails
        self.sell_calls = 0

    async def sell(self, mint, token_amount, slippage_bps):
        self.sell_calls += 1
        if self.fails > 0:
            self.fails -= 1
            raise TradeFailed("simulated failure")
        return await super().sell(mint, token_amount, slippage_bps)


async def test_sell_retried_up_to_3_times_with_fresh_quotes():
    env = make_env()
    ex = FlakyExecutor(env.db, env.jup, env.cfg, fails=3)
    env.bot = build_bot(env, ex)
    mint = new_mint()
    list_coin(env, mint)
    await scan(env, mint)
    await scan(env, mint)
    await tick(env, 70, mint)
    assert ex.sell_calls == 4 and env.db.open_positions("paper") == []


async def test_sell_gives_up_after_retries_and_tries_again_next_check():
    env = make_env()
    ex = FlakyExecutor(env.db, env.jup, env.cfg, fails=5)
    env.bot = build_bot(env, ex)
    mint = new_mint()
    list_coin(env, mint)
    await scan(env, mint)
    await scan(env, mint)
    await tick(env, 70, mint)
    p = env.db.open_positions("paper")[0]
    assert ex.sell_calls == 4 and p.sell_failures == 1
    assert any("SELL FAILED" in m for m in env.notifier.messages)
    await tick(env, 70, mint)
    assert env.db.open_positions("paper") == []


class RecordingExecutor(FlakyExecutor):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.slippages = []

    async def sell(self, mint, token_amount, slippage_bps):
        self.slippages.append(slippage_bps)
        return await super().sell(mint, token_amount, slippage_bps)


async def bought(env, ex):
    env.bot = build_bot(env, ex)
    mint = new_mint()
    list_coin(env, mint)
    await scan(env, mint)
    await scan(env, mint)
    assert len(env.db.open_positions("paper")) == 1
    return mint


async def test_failing_stop_loss_sells_escalate_slippage():
    env = make_env()
    ex = RecordingExecutor(env.db, env.jup, env.cfg, fails=3)
    mint = await bought(env, ex)
    await tick(env, 70, mint)  # -30%: an ordinary stop-loss
    assert ex.slippages == [500, 1500, 3000, 4000]  # capped at exit.max_slippage_bps
    assert env.db.open_positions("paper") == []


async def test_stop_loss_after_a_crash_starts_with_emergency_slippage():
    env = make_env()
    ex = RecordingExecutor(env.db, env.jup, env.cfg, fails=1)
    mint = await bought(env, ex)
    await tick(env, 30, mint)  # -70%: crashed straight through the -25% stop between two checks
    assert ex.slippages == [1500, 3000]
    assert env.db.open_positions("paper") == []


async def test_failing_take_profit_sells_keep_normal_slippage():
    env = make_env()
    ex = RecordingExecutor(env.db, env.jup, env.cfg, fails=1)
    mint = await bought(env, ex)
    await tick(env, 160, mint)  # +60%: take-profit step 1 is no emergency
    assert ex.slippages == [500, 500]


async def test_restart_resumes_open_positions():
    env = make_env()
    mint = new_mint()
    list_coin(env, mint)
    await scan(env, mint)
    await scan(env, mint)
    env.bot = build_bot(env)  # process restart: new bot, same database
    await tick(env, 70, mint)
    assert env.db.closed_positions("paper")[0].exit_reason.startswith("stop-loss")


async def test_stale_exit_and_api_outage_is_not_an_emergency():
    env = make_env()
    mint = new_mint()
    list_coin(env, mint)
    await scan(env, mint)
    await scan(env, mint)
    env.jup.down = True
    await tick(env, 101, mint)
    assert len(env.db.open_positions("paper")) == 1  # outage: hold, don't panic-sell
    env.jup.down = False
    await tick(env, 101, mint, advance=46 * 60)
    assert "stale" in env.db.closed_positions("paper")[0].exit_reason


async def test_check_verdict_lists_reasons():
    env = make_env()
    good, bad = new_mint(), new_mint()
    list_coin(env, good)
    list_coin(env, bad)
    env.rug.reports[bad]["score_normalised"] = 80
    env.x.by_term[good] = make_posts(good, env.clock())
    v = await env.bot.evaluate_coin(good)
    assert v.passed and v.combined >= 68
    v = await env.bot.evaluate_coin(bad, with_social=False)
    assert not v.passed and any("risk score 80" in r for r in v.reasons)


async def test_run_shuts_down_cleanly_on_stop():
    env = make_env()
    stop = asyncio.Event()
    task = asyncio.create_task(env.bot.run(stop))
    await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(task, timeout=5)
    assert env.notifier.messages[0].startswith("[PAPER] Bot started") and env.notifier.messages[-1].endswith("Bot stopped.")


# =========================================================================== CLI

def write_cfg(tmp_path, mode="paper"):
    p = tmp_path / "config.yaml"
    p.write_text(f"mode: {mode}\nstorage:\n  db_path: {(tmp_path / 'bot.db').as_posix()}\n", encoding="utf-8")
    return str(p)


def test_cli_refuses_live_without_unlocks(tmp_path, monkeypatch, capsys):
    for var in ("LIVE_TRADING_CONFIRM", "SOLANA_PRIVATE_KEY", "JUPITER_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    assert main(["--config", write_cfg(tmp_path, "live"), "--env-file", "", "run"]) == 2
    assert "Refusing to start in LIVE mode" in capsys.readouterr().err


def test_cli_report_and_kill_switch_reset(tmp_path, capsys):
    cfg = write_cfg(tmp_path)
    assert main(["--config", cfg, "--env-file", "", "report"]) == 0
    assert "=== PAPER ===" in capsys.readouterr().out
    db = Database(str(tmp_path / "bot.db"))
    db.set_state("kill_switch:paper", {"tripped": True, "reason": "test"})
    db.close()
    assert main(["--config", cfg, "--env-file", "", "reset-kill-switch"]) == 1  # needs --yes
    assert main(["--config", cfg, "--env-file", "", "reset-kill-switch", "--yes"]) == 0
    db = Database(str(tmp_path / "bot.db"))
    assert db.get_state("kill_switch:paper") is None


def test_cli_new_wallet_and_bad_config(tmp_path, capsys):
    assert main(["new-wallet"]) == 0
    assert "Secret key" in capsys.readouterr().out
    bad = tmp_path / "bad.yaml"
    bad.write_text("limits:\n  max_trade_sol: oops\n", encoding="utf-8")
    assert main(["--config", str(bad), "--env-file", "", "report"]) == 2
    assert main(["--config", write_cfg(tmp_path), "--env-file", "", "check", "not-a-mint"]) == 2
