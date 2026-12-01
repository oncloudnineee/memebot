"""Stage 1: config, live gate, mint extraction, HTTP client, storage."""

import json
from pathlib import Path

import httpx
import pytest
from solders.keypair import Keypair

from memebot.config import (
    LIVE_CONFIRM_PHRASE, ConfigError, Config, LiveGateError, Secrets, check_live_gate,
    config_from_dict, load_config, sol_to_lamports,
)
from memebot.db import Database, utc_day, utc_day_start
from memebot.http import HttpClient, HttpError
from memebot.mints import (
    b58decode, extract_cashtags, extract_dex_refs, extract_mints, is_valid_pubkey,
)
from memebot.config import HttpConfig

ROOT = Path(__file__).resolve().parents[1]
BONK = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
PUMP_MINT = "9k2nqjUrSh9p2ZBnWxNE3QRWYiLocrWZfoDm3Vdxpump"


# ----------------------------------------------------------------------------- config

def test_example_config_loads_and_matches_defaults():
    cfg = load_config(ROOT / "config.example.yaml")
    assert cfg.mode == "paper"
    assert cfg.limits.max_trade_sol == 0.1
    assert cfg.exit.take_profit_steps[0].gain_pct == 50
    assert cfg.exit.take_profit_steps[2].sell_fraction == 0.5
    # every setting in the example mirrors the code default (the example documents the defaults)
    defaults = Config()
    for section in ("limits", "x", "discovery", "safety", "market", "social", "entry", "exit", "paper", "research"):
        assert getattr(cfg, section) == getattr(defaults, section), section


def test_unknown_key_is_rejected():
    with pytest.raises(ConfigError, match="max_trade_soll"):
        config_from_dict({"limits": {"max_trade_soll": 1}})


def test_inconsistent_limits_rejected():
    with pytest.raises(ConfigError, match="min_trade_sol"):
        config_from_dict({"limits": {"min_trade_sol": 0.5, "max_trade_sol": 0.1}})
    with pytest.raises(ConfigError, match="max_total_exposure_sol"):
        config_from_dict({"limits": {"max_trade_sol": 0.4}})


def test_bad_mode_rejected():
    with pytest.raises(ConfigError, match="mode"):
        config_from_dict({"mode": "yolo"})


def test_sol_to_lamports_exact():
    assert sol_to_lamports(0.1) == 100_000_000
    assert sol_to_lamports(0.03) == 30_000_000


def test_paper_mode_needs_no_unlock():
    check_live_gate(config_from_dict({"mode": "paper"}), Secrets())


@pytest.mark.parametrize(
    "env",
    [
        {},  # nothing
        {"SOLANA_PRIVATE_KEY": "x" * 40, "JUPITER_API_KEY": "k"},  # no confirmation phrase
        {"LIVE_TRADING_CONFIRM": "yes", "SOLANA_PRIVATE_KEY": "x" * 40, "JUPITER_API_KEY": "k"},  # wrong phrase
        {"LIVE_TRADING_CONFIRM": LIVE_CONFIRM_PHRASE, "JUPITER_API_KEY": "k"},  # no key
    ],
)
def test_live_mode_refuses_without_all_unlocks(env):
    cfg = config_from_dict({"mode": "live"})
    with pytest.raises(LiveGateError):
        check_live_gate(cfg, Secrets.from_env(env))


def test_live_mode_passes_with_all_unlocks():
    cfg = config_from_dict({"mode": "live"})
    env = {"LIVE_TRADING_CONFIRM": LIVE_CONFIRM_PHRASE, "SOLANA_PRIVATE_KEY": "x" * 40, "JUPITER_API_KEY": "k"}
    check_live_gate(cfg, Secrets.from_env(env))


def test_live_config_without_env_never_passes_even_if_phrase_in_config_file():
    # The phrase must come from the environment; a config key for it does not exist.
    with pytest.raises(ConfigError):
        config_from_dict({"mode": "live", "live_trading_confirm": LIVE_CONFIRM_PHRASE})


# ----------------------------------------------------------------------------- mints

def test_b58_roundtrip_with_solders():
    for _ in range(20):
        pk = Keypair().pubkey()
        assert b58decode(str(pk)) == bytes(pk)
    assert is_valid_pubkey(BONK)
    assert is_valid_pubkey(PUMP_MINT)


def test_extract_from_text_variants():
    text = f"🚀 New gem CA: {BONK} go go. Also {PUMP_MINT}!!"
    assert extract_mints(text) == [BONK, PUMP_MINT]


def test_extract_from_pump_fun_and_other_links():
    urls = [f"https://pump.fun/coin/{PUMP_MINT}", f"https://birdeye.so/token/{BONK}?chain=solana"]
    assert extract_mints("look at this", urls) == [PUMP_MINT, BONK]


def test_extract_skips_sol_usdc_usdt_and_programs():
    text = (
        "So11111111111111111111111111111111111111112 EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v "
        "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA "
        "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P 11111111111111111111111111111111"
    )
    assert extract_mints(text) == []


def test_extract_rejects_invalid_base58_and_wrong_length():
    assert extract_mints("0OIl" + BONK[4:]) == []  # 0, O, I, l are not base58
    assert extract_mints(BONK + "zz") == []  # 46 chars is too long
    assert extract_mints("z" * 44) == []  # decodes to more than 32 bytes
    assert extract_mints("z" * 32) == []  # decodes to only 24 bytes


def test_extract_dedupes_and_ignores_embedded_substrings():
    assert extract_mints(f"{BONK} {BONK} x{BONK}x") == [BONK]


def test_dexscreener_links_become_refs_not_mints():
    url = "https://dexscreener.com/solana/5zpyutju9ee6jfymdgok7f6s5kczqtc9fomp3uekuya9"
    assert extract_mints("chart", [url]) == []
    assert extract_dex_refs("chart", [url]) == ["5zpyutju9ee6jfymdgok7f6s5kczqtc9fomp3uekuya9"]


def test_cashtags():
    assert extract_cashtags("buy $WOJAK and $wojak, not $5 or $1000x. $SOL") == ["WOJAK", "SOL"]


# ----------------------------------------------------------------------------- http

async def _noop_sleep(_):
    return None


def _client(handler, retries=3):
    cfg = HttpConfig(max_retries=retries, default_rate_per_sec=1000, host_rate_limits={})
    return HttpClient(cfg, transport=httpx.MockTransport(handler), sleep=_noop_sleep)


async def test_http_retries_429_then_succeeds():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(429, headers={"Retry-After": "1"})
        return httpx.Response(200, json={"ok": True})

    c = _client(handler)
    assert await c.get_json("https://api.example.com/x") == {"ok": True}
    assert len(calls) == 3
    await c.aclose()


async def test_http_retries_5xx_and_gives_up():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503, text="down")

    c = _client(handler, retries=2)
    with pytest.raises(HttpError) as ei:
        await c.get_json("https://api.example.com/x")
    assert ei.value.status == 503 and len(calls) == 3
    await c.aclose()


async def test_http_no_retry_on_4xx_and_body_kept():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(400, json={"error": "no route"})

    c = _client(handler)
    with pytest.raises(HttpError) as ei:
        await c.get_json("https://api.example.com/x")
    assert ei.value.status == 400 and "no route" in ei.value.body and len(calls) == 1
    await c.aclose()


async def test_http_retries_timeouts():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, json=[1])

    c = _client(handler)
    assert await c.get_json("https://api.example.com/x") == [1]
    await c.aclose()


async def test_http_error_message_never_contains_url_path():
    def handler(request):
        return httpx.Response(500)

    c = _client(handler, retries=0)
    with pytest.raises(HttpError) as ei:
        await c.request("POST", "https://api.telegram.org/botSECRET123456/sendMessage", label="telegram")
    assert "SECRET" not in str(ei.value)
    await c.aclose()


async def test_per_host_read_timeout():
    seen = {}

    def handler(request):
        seen[request.url.host] = request.extensions["timeout"]
        return httpx.Response(200, json={})

    cfg = HttpConfig(default_rate_per_sec=1000, host_rate_limits={})
    assert cfg.host_timeouts_sec == {"api.twitterapi.io": 30.0}
    c = HttpClient(cfg, transport=httpx.MockTransport(handler), sleep=_noop_sleep)
    await c.get_json("https://api.twitterapi.io/twitter/tweet/advanced_search")
    await c.get_json("https://api.dexscreener.com/tokens/v1/solana/x")
    assert seen["api.twitterapi.io"]["read"] == 30.0 and seen["api.twitterapi.io"]["connect"] == 5.0
    assert seen["api.dexscreener.com"]["read"] == 15.0
    assert load_config(ROOT / "config.example.yaml").http.host_timeouts_sec == cfg.host_timeouts_sec
    await c.aclose()


async def test_rate_limiter_spaces_requests():
    import time
    from memebot.http import RateLimiter

    rl = RateLimiter(20)  # 50 ms apart
    t0 = time.monotonic()
    for _ in range(4):
        await rl.acquire()
    assert time.monotonic() - t0 >= 0.14


# ----------------------------------------------------------------------------- storage

def test_db_state_and_positions(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    db.set_state("k", {"a": 1})
    assert db.get_state("k") == {"a": 1}
    pid = db.open_position(mode="paper", mint=BONK, symbol="BONK", opened_at=1000.0, entry_sol_lamports=100,
                           entry_fee_lamports=5, tokens=1000, stop_pct=-25, entry_liquidity_usd=1.0,
                           entry_social=70, entry_market=60, entry_combined=65)
    p = db.get_position(pid)
    assert p.cost_basis_remaining == 105 and p.tokens_remaining == 1000 and p.status == "open"
    assert db.holds("paper", BONK) and not db.holds("live", BONK)
    db.update_position(pid, status="closed", closed_at=2000.0)
    assert db.last_exit_time("paper", BONK) == 2000.0
    with pytest.raises(ValueError):
        db.update_position(pid, mint="evil")
    db.close()
    # survives restart
    db2 = Database(str(tmp_path / "t.db"))
    assert db2.get_position(pid).closed_at == 2000.0


def test_db_spend_and_pnl_windows(tmp_path):
    db = Database(":memory:")
    day0 = utc_day_start(1_700_000_000)
    db.record_trade(position_id=1, mode="paper", mint=BONK, side="buy", ts=day0 - 10, sol_lamports=50, token_amount=1, fee_lamports=1)
    db.record_trade(position_id=1, mode="paper", mint=BONK, side="buy", ts=day0 + 10, sol_lamports=70, token_amount=1, fee_lamports=2)
    db.record_trade(position_id=1, mode="paper", mint=BONK, side="sell", ts=day0 + 20, sol_lamports=30, token_amount=1, pnl_lamports=-40)
    db.record_trade(position_id=2, mode="live", mint=BONK, side="sell", ts=day0 + 20, sol_lamports=30, token_amount=1, pnl_lamports=-999)
    assert db.buy_spend_since("paper", day0) == 72
    assert db.realized_pnl_since("paper", day0) == -40
    assert db.realized_pnl_total("live") == -999
    db.record_x_spend(ts=day0 + 5, provider="twitterapi_io", purpose="discovery", requests=1, posts=20, users=0, cost_usd=0.003)
    assert db.x_spend_on(utc_day(day0 + 5)) == pytest.approx(0.003)
