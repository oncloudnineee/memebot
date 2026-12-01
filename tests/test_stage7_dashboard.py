"""Stage 7: dashboard data export (equity snapshots, collect(), the CLI command, HTML-safe JSON)."""

import json

import httpx
import pytest

from memebot.cli import main
from memebot.config import HttpConfig, SOL_MINT
from memebot.dashboard import collect, sol_price_usd, to_json
from memebot.http import HttpClient

from fakes import NOW, good_pair, new_mint
from test_stage5_e2e import list_coin, make_env, scan, tick

SOL = 1_000_000_000


async def _nosleep(_):
    return None


async def test_equity_snapshot_is_hourly():
    env = make_env()
    await env.bot.daily_tasks_once()
    env.clock.advance(1800)
    await env.bot.daily_tasks_once()  # < 1 h later: skipped
    env.clock.advance(1900)
    await env.bot.daily_tasks_once()
    rows = env.db.equity_since("paper", 0)
    assert len(rows) == 2 and rows[0]["wallet_lamports"] == SOL and rows[0]["positions_lamports"] == 0


async def test_collect_has_trades_positions_funnel_and_research():
    env = make_env()
    winner, held, thin = new_mint(), new_mint(), new_mint()
    list_coin(env, winner, symbol="WIN")
    list_coin(env, held, symbol="</script><b>x")  # coin names are untrusted text
    list_coin(env, thin)
    env.dex.pairs[thin] = good_pair(thin, liquidity_usd=5_000.0)
    await scan(env, winner, held, thin)
    await scan(env, winner, held, thin)
    assert len(env.db.open_positions("paper")) == 2
    await tick(env, 160, winner)  # +59%: take-profit 1 on WIN
    await tick(env, 150, winner)
    await tick(env, 110, winner)  # falls from its peak: trailing stop closes it
    await env.bot.daily_tasks_once()
    env.db.record_x_spend(ts=env.clock(), provider="fake", purpose="discovery", requests=3, posts=40, users=0,
                          cost_usd=0.25)

    d = collect(env.db, env.cfg, now=env.clock(), wallet={"sol": 0.9}, sol_usd=75.0)
    paper = d["modes"]["paper"]
    assert d["mode"] == "paper" and d["sol_usd"] == 75.0 and d["limits"]["max_trade_sol"] == 0.1
    assert len(paper["closed"]) == 1 and paper["closed"][0]["symbol"] == "WIN" and paper["closed"][0]["pnl_sol"] > 0
    assert "trailing stop" in paper["closed"][0]["exit_reason"]
    assert [o["symbol"] for o in paper["open"]] == ["</script><b>x"]
    assert len(paper["sells"]) == 2 and paper["totals"]["wins"] == 1 and len(paper["daily_pnl"]) == 1
    assert paper["risk"]["open_count"] == 1 and paper["risk"]["spent_today_sol"] > 0 and paper["equity"]
    assert d["modes"]["live"]["closed"] == []
    funnel = dict(d["activity"]["funnel"])
    assert funnel["Coins looked at"] == 3 and funnel["Passed market filters"] == 2 and funnel["Bought"] == 2
    assert any(r.startswith("market: liquidity # < #") for r, _ in d["activity"]["reasons"])
    fake_x_spend = env.db.x_spend_on(d["x"]["days"][-1][0]) - 0.25  # the fake X client's own searches
    assert d["x"]["days"][-1][1] == pytest.approx(0.25 + fake_x_spend, abs=1e-4) and len(d["x"]["days"]) == 14

    text = to_json(d)
    assert "<" not in text and json.loads(text)["modes"]["paper"]["open"][0]["symbol"] == "</script><b>x"


async def test_sol_price_parsing():
    def handler(request):
        assert request.url.params["ids"] == SOL_MINT
        return httpx.Response(200, json={SOL_MINT: {"usdPrice": 73.5}})

    http = HttpClient(HttpConfig(default_rate_per_sec=1000, host_rate_limits={}),
                      transport=httpx.MockTransport(handler), sleep=_nosleep)
    assert await sol_price_usd(http, "https://lite-api.jup.ag/price/v3") == 73.5
    await http.aclose()
    bad = HttpClient(HttpConfig(max_retries=0, default_rate_per_sec=1000, host_rate_limits={}),
                     transport=httpx.MockTransport(lambda r: httpx.Response(500)), sleep=_nosleep)
    assert await sol_price_usd(bad, "https://lite-api.jup.ag/price/v3") is None
    await bad.aclose()


def test_cli_dashboard_data_prints_only_json(tmp_path, monkeypatch, capsys):
    async def fake_price(http, url):
        return 70.0

    monkeypatch.setattr("memebot.dashboard.sol_price_usd", fake_price)
    p = tmp_path / "config.yaml"
    p.write_text(f"storage:\n  db_path: {(tmp_path / 'bot.db').as_posix()}\n", encoding="utf-8")
    assert main(["--config", str(p), "--env-file", "", "dashboard-data"]) == 0
    out = capsys.readouterr().out.strip()
    d = json.loads(out)
    assert d["wallet"] == {"mode": "paper", "sol": 1.0, "simulated": True} and d["sol_usd"] == 70.0
    assert "\n" not in out
