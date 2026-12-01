"""Command line: run | check <mint> | report | review | lab | wallet | new-wallet | reset-kill-switch | ..."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import os
import signal
import sys
from pathlib import Path

from .config import ConfigError, LiveGateError, Secrets, check_live_gate, load_config, log_file_path
from .logutil import setup_logging

SOL = 1_000_000_000


def _load_env(path: str) -> None:
    if path and Path(path).exists():
        from dotenv import load_dotenv

        load_dotenv(path, override=False)


# ----------------------------------------------------------------------------- run

async def _run(cfg, secrets) -> int:
    from .app import build_services

    services = build_services(cfg, secrets)
    bot = services.bot()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):  # Windows
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
    try:
        await bot.run(stop)
    finally:
        await services.aclose()
    return 0


def cmd_run(cfg, secrets) -> int:
    try:
        check_live_gate(cfg, secrets)
    except LiveGateError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if cfg.mode == "live":
        print("*** LIVE MODE: this bot will trade REAL money from your wallet. ***", file=sys.stderr)
        print("*** Use a fresh wallet holding only money you can afford to lose. ***", file=sys.stderr)
    else:
        print("Paper mode: simulated trades priced with real Jupiter quotes. No wallet is used.", file=sys.stderr)
    if not (secrets.twitterapi_io_key if cfg.x.provider == "twitterapi_io" else secrets.x_bearer_token):
        print(f"WARNING: no X API key for provider '{cfg.x.provider}': the bot cannot discover or score coins.",
              file=sys.stderr)
    return asyncio.run(_run(cfg, secrets))


# ----------------------------------------------------------------------------- check

def _fmt_reasons(reasons: list[str]) -> str:
    return "\n".join(f"    - {r}" for r in reasons) if reasons else "    (none)"


async def _check(cfg, secrets, mint: str, with_social: bool) -> int:
    from .app import build_services
    from .mints import is_valid_pubkey

    if not is_valid_pubkey(mint):
        print(f"{mint} is not a valid Solana address", file=sys.stderr)
        return 2
    # `check` only evaluates: build it in paper mode so it never loads the wallet or the live executor.
    services = build_services(dataclasses.replace(cfg, mode="paper"), secrets, notifications=False)
    try:
        bot = services.bot()
        spent_before = services.x_guard.spent_today()
        v = await bot.evaluate_coin(mint, full=True, with_social=with_social)
        spent = services.x_guard.spent_today() - spent_before
    finally:
        await services.aclose()

    print(f"Coin: {v.symbol or '?'}  {mint}")
    print(f"VERDICT: {'PASS - would be a buy candidate (still needs 2 confirming scans + risk limits)' if v.passed else 'REJECT'}")
    m = v.market
    print(f"\nMarket score: {m.score:.1f} / 100  ({'ok' if m.ok else 'FAIL'})")
    for k, val in m.metrics.items():
        print(f"    {k}: {val}")
    print("  reasons:\n" + _fmt_reasons(m.reasons))
    if v.safety:
        s = v.safety
        print(f"\nSafety: {'ok' if s.ok else 'FAIL'}{' (could not check)' if s.error else ''}")
        for k, val in s.details.items():
            if k == "holder_owners":
                print(f"    holder_owners: {len(val)} wallets (pools and lockers excluded)")
            elif k != "risks":
                print(f"    {k}: {val}")
        for r in s.details.get("risks", []):
            print(f"    rugcheck risk -> {r}")
        print("  reasons:\n" + _fmt_reasons(s.reasons))
    if v.social:
        so = v.social
        print(f"\nSocial score: {so.score:.1f} / 100  ({'ok' if so.ok else 'FAIL'})")
        for k, val in so.metrics.items():
            print(f"    {k}: {val}")
        for n in so.notes:
            print(f"    note: {n}")
        print("  reasons:\n" + _fmt_reasons(so.reasons))
    elif not with_social:
        print("\nSocial: skipped (--no-social)")
    if v.combined is not None:
        print(f"\nCombined score: {v.combined:.1f} (needs >= {cfg.entry.min_combined_score:g})")
    if v.holders is not None:
        h = v.holders
        print(f"\nHolder funding (Helius, {cfg.helius.mode} mode): {h.checked} of {h.holders} top holders looked up, "
              f"{h.credits} credits{' (reused)' if h.reused else ''}")
        print(f"    biggest group funded by one wallet: {h.cluster_wallets} wallets holding {h.cluster_pct:.1f}%")
        print(f"    held by wallets first funded in the last {cfg.helius.fresh_hours:g}h: {h.fresh_pct:.1f}%")
        print(f"    held by the creator or wallets it funded: {h.creator_pct:.1f}%")
        for n in h.notes:
            print(f"    note: {n}")
    elif cfg.helius.enabled:
        print("\nHolder funding (Helius): not available (no key, or the lookup failed: see the log)")
    if v.ai is not None:
        a = v.ai
        print(f"\nAI shill check ({a.model or cfg.ai.model}, {cfg.ai.mode} mode): risk {a.risk:.0f}/100 - {a.verdict}"
              f"  (cost ${a.cost_usd:.4f}{', reused' if a.reused else ''})")
        for f in a.red_flags:
            print(f"    red flag: {f}")
        if a.reason:
            print(f"    {a.reason}")
    elif cfg.ai.enabled and v.social is not None:
        print("\nAI shill check: no verdict (no posts, no key, daily cap reached, or the call failed: see the log)")
    print(f"\nX data spent on this check: ${spent:.4f}")
    return 0 if v.passed else 1


# ----------------------------------------------------------------------------- report / wallet / kill switch

def cmd_report(cfg, mode: str | None) -> int:
    from .db import Database
    from .report import full_report

    modes = ["paper", "live", "copy"] if mode == "all" else [mode or cfg.mode]
    db = Database(cfg.storage.db_path)
    try:
        print(full_report(db, modes))
    finally:
        db.close()
    return 0


def cmd_review(cfg, days: float) -> int:
    from .db import Database
    from .review import review_report

    db = Database(cfg.storage.db_path)
    try:
        print(review_report(db, days))
    finally:
        db.close()
    return 0


def cmd_backfill(cfg, hours: float) -> int:
    import time

    from .db import Database
    from .research import backfill_from_history

    db = Database(cfg.storage.db_path)
    try:
        now = time.time()
        n = backfill_from_history(db, cfg, now - hours * 3600, now)
    finally:
        db.close()
    print(f"Added {n} observations from the last {hours:g} hours of history. The running bot fetches their "
          f"price history once each is {cfg.research.horizon_hours:g} h old; then see: memebot review")
    return 0


async def _dashboard_data(cfg, secrets) -> int:
    from .dashboard import collect, sol_price_usd, to_json, wallet_info
    from .db import Database
    from .http import HttpClient

    db = Database(cfg.storage.db_path)
    http = HttpClient(cfg.http)
    try:
        wallet = await wallet_info(cfg, secrets, db, http)
        price = await sol_price_usd(http, cfg.apis.jupiter_price_url)
        print(to_json(collect(db, cfg, wallet=wallet, sol_usd=price)))
    finally:
        await http.aclose()
        db.close()
    return 0


def cmd_lab(cfg, days: float, ideas: int, exits: int, seed: int) -> int:
    from .db import Database
    from .lab import lab_report, run_lab

    db = Database(cfg.storage.db_path)
    try:
        print(lab_report(run_lab(db, cfg, days=days, ideas=ideas, exit_variants=exits, seed=seed)))
    finally:
        db.close()
    return 0


async def _copy_mine(cfg, secrets) -> int:
    from .app import build_services

    if not (cfg.copy.enabled and cfg.helius.enabled and secrets.helius_api_key):
        print("The wallet copier needs copy.enabled, helius.enabled and HELIUS_API_KEY.", file=sys.stderr)
        return 2
    services = build_services(dataclasses.replace(cfg, mode="paper"), secrets, notifications=False)
    try:
        summary = await services.copier.mine()
        wallets = services.db.active_copy_wallets()
    finally:
        await services.aclose()
    print(f"Coins used: {summary['winner_coins']} winners (+{cfg.copy.winner_peak_pct:g}% within a day), "
          f"{summary['loser_coins']} losers ({cfg.copy.loser_trough_pct:g}% or worse)")
    print(f"Early buyers seen: {summary['wallets_seen']}   followed now: {summary['followed']}   "
          f"Helius credits: {summary['credits']}")
    for w in wallets:
        print(f"  {w['wallet']}  early into {w['winners']} winners / {w['losers']} losers  ({w['source']})")
    return 0


async def _wallet(cfg, secrets) -> int:
    from .db import Database
    from .http import HttpClient
    from .wallet import SolanaRpc, WalletError, load_keypair

    if cfg.mode == "paper":
        db = Database(cfg.storage.db_path)
        bal = db.get_state("paper_balance_lamports")
        db.close()
        start = cfg.paper.starting_balance_sol
        print(f"Paper wallet balance: {(bal / SOL) if bal is not None else start:.4f} SOL (simulated)")
    if not secrets.has_private_key:
        print("No SOLANA_PRIVATE_KEY set (not needed for paper mode). Create one with: memebot new-wallet")
        return 0
    try:
        kp = load_keypair()
    except WalletError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    http = HttpClient(cfg.http)
    try:
        bal = await SolanaRpc(http, secrets.solana_rpc_url).get_balance(str(kp.pubkey()))
        print(f"Wallet address: {kp.pubkey()}")
        print(f"On-chain balance: {bal / SOL:.6f} SOL")
    except Exception as exc:
        print(f"Wallet address: {kp.pubkey()}")
        print(f"Could not fetch balance: {type(exc).__name__}", file=sys.stderr)
    finally:
        await http.aclose()
    return 0


def cmd_new_wallet() -> int:
    from .wallet import generate_wallet

    pub, secret = generate_wallet()
    print("New Solana wallet generated. The secret key below is shown ONCE and is not saved anywhere.\n")
    print(f"Address (public, safe to share):  {pub}")
    print(f"Secret key (NEVER share):         {secret}\n")
    print("Next steps:")
    print("  1. Put the secret in your .env file as SOLANA_PRIVATE_KEY=<secret> (then clear your terminal).")
    print("  2. Use this wallet ONLY for the bot, and fund it only with money you can afford to lose.")
    print("  3. Keep an offline backup of the secret: whoever has it controls the funds.")
    return 0


def cmd_reset_kill_switch(cfg, mode: str | None, yes: bool) -> int:
    from .db import Database
    from .risk import RiskManager

    mode = mode or cfg.mode
    if not yes:
        print(f"This re-enables buying in {mode.upper()} mode after the max-total-loss kill switch tripped.\n"
              f"Re-run with --yes to confirm: memebot reset-kill-switch --mode {mode} --yes")
        return 1
    db = Database(cfg.storage.db_path)
    try:
        risk = RiskManager(db, cfg, mode)
        ks = risk.kill_switch()
        if not risk.reset_kill_switch():
            print(f"Kill switch for {mode} mode was not active.")
            return 0
        print(f"Kill switch for {mode} mode reset (was: {ks.get('reason') if ks else '?'}).")
        print("The all-time loss counter starts again from zero. Daily limits still apply.")
    finally:
        db.close()
    return 0


# ----------------------------------------------------------------------------- main

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="memebot", description="Solana meme-coin bot (paper mode by default)")
    parser.add_argument("--config", default=os.environ.get("MEMEBOT_CONFIG", "config.yaml"))
    parser.add_argument("--env-file", default=os.environ.get("MEMEBOT_ENV_FILE", ".env"))
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="run the bot 24/7")
    c = sub.add_parser("check", help="print the full verdict on one coin")
    c.add_argument("mint")
    c.add_argument("--no-social", action="store_true", help="skip the paid X lookup")
    r = sub.add_parser("report", help="win rate, PnL, best/worst trades")
    r.add_argument("--mode", choices=["paper", "live", "copy", "all"])
    rv = sub.add_parser("review", help="what happened to the coins the bot looked at (filter/exit research)")
    rv.add_argument("--days", type=float, default=7)
    bf = sub.add_parser("research-backfill", help="seed research from the existing signal/trade log")
    bf.add_argument("--hours", type=float, default=72)
    lb = sub.add_parser("lab", help="test thousands of rule variations on recorded coins against a coin flip")
    lb.add_argument("--days", type=float, default=30)
    lb.add_argument("--ideas", type=int, default=3000)
    lb.add_argument("--exits", type=int, default=40, help="exit-rule variants to replay")
    lb.add_argument("--seed", type=int, default=7)
    sub.add_parser("dashboard-data", help="print all dashboard data as JSON (used by the laptop dashboard)")
    sub.add_parser("copy-mine", help="re-pick the wallets the paper copier follows (uses Helius credits)")
    sub.add_parser("wallet", help="show wallet address and balance")
    sub.add_parser("new-wallet", help="generate a fresh wallet")
    k = sub.add_parser("reset-kill-switch", help="re-enable buying after the max-total-loss kill switch")
    k.add_argument("--mode", choices=["paper", "live"])
    k.add_argument("--yes", action="store_true")
    args = parser.parse_args(argv)

    if args.cmd == "new-wallet":
        return cmd_new_wallet()

    _load_env(args.env_file)
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    secrets = Secrets.from_env()

    if args.cmd == "run":
        setup_logging(cfg.logging.level, cfg.logging.json, file=log_file_path(cfg),
                      max_bytes=int(cfg.logging.file_max_mb * 1024 * 1024), backups=cfg.logging.file_backups)
        return cmd_run(cfg, secrets)
    setup_logging("WARNING", json_format=False, stream=sys.stderr if args.cmd == "dashboard-data" else None)
    if args.cmd == "dashboard-data":
        return asyncio.run(_dashboard_data(cfg, secrets))
    if args.cmd == "check":
        try:
            return asyncio.run(_check(cfg, secrets, args.mint, with_social=not args.no_social))
        except LiveGateError as exc:
            print(str(exc), file=sys.stderr)
            return 2
    if args.cmd == "report":
        return cmd_report(cfg, args.mode)
    if args.cmd == "review":
        return cmd_review(cfg, args.days)
    if args.cmd == "lab":
        return cmd_lab(cfg, args.days, args.ideas, args.exits, args.seed)
    if args.cmd == "copy-mine":
        return asyncio.run(_copy_mine(cfg, secrets))
    if args.cmd == "research-backfill":
        return cmd_backfill(cfg, args.hours)
    if args.cmd == "wallet":
        return asyncio.run(_wallet(cfg, secrets))
    if args.cmd == "reset-kill-switch":
        return cmd_reset_kill_switch(cfg, args.mode, args.yes)
    return 1


if __name__ == "__main__":
    sys.exit(main())
