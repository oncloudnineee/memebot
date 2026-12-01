"""Trade execution. PaperExecutor simulates fills from real Jupiter quotes; LiveExecutor signs and sends.

The paper executor has no access to a key or to /execute, so paper mode cannot move money.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Awaitable, Callable

from solders.keypair import Keypair

from .clients.jupiter import ExecuteResult, Jupiter, NoRoute, OrderError
from .config import LIVE_CONFIRM_PHRASE, SOL_MINT, Config, LiveGateError, sol_to_lamports
from .db import Database
from .http import HttpError
from .logutil import log_event
from .wallet import RpcError, SolanaRpc, WalletError, sign_transaction_b64

log = logging.getLogger("memebot.executor")


class TradeFailed(Exception):
    pass


@dataclass
class Fill:
    sol_lamports: int  # buy: SOL put into the swap; sell: SOL received from the swap
    token_amount: int  # buy: tokens received; sell: tokens sold
    fee_lamports: int  # network/priority fees and rent paid on top
    price_impact_pct: float | None
    signature: str | None


def _check_impact(impact: float | None, max_impact: float | None) -> None:
    if max_impact is None:
        return
    if impact is None:
        raise TradeFailed("price impact unknown; refusing to buy")
    if impact > max_impact:
        raise TradeFailed(f"price impact {impact:.2f}% > {max_impact:g}%")


class PaperExecutor:
    mode = "paper"
    BALANCE_KEY = "paper_balance_lamports"

    def __init__(self, db: Database, jup: Jupiter, cfg: Config):
        self.db = db
        self.jup = jup
        self.cfg = cfg
        self.fee = cfg.paper.simulated_fee_lamports
        self.haircut_bps = cfg.paper.extra_slippage_bps

    async def sol_balance(self) -> int:
        bal = self.db.get_state(self.BALANCE_KEY)
        if bal is None:
            bal = sol_to_lamports(self.cfg.paper.starting_balance_sol)
            self.db.set_state(self.BALANCE_KEY, bal)
        return int(bal)

    async def buy(self, mint: str, lamports: int, slippage_bps: int, max_price_impact_pct: float | None) -> Fill:
        bal = await self.sol_balance()
        if bal < lamports + self.fee:
            raise TradeFailed("paper balance too low")
        try:
            q = await self.jup.quote(SOL_MINT, mint, lamports, slippage_bps)
        except NoRoute as exc:
            raise TradeFailed(f"no buy route: {exc}") from None
        _check_impact(q.price_impact_pct, max_price_impact_pct)
        tokens = q.out_amount * (10_000 - self.haircut_bps) // 10_000
        if tokens <= 0:
            raise TradeFailed("quote returned no tokens")
        self.db.set_state(self.BALANCE_KEY, bal - lamports - self.fee)
        return Fill(lamports, tokens, self.fee, q.price_impact_pct, None)

    async def sell(self, mint: str, token_amount: int, slippage_bps: int) -> Fill:
        try:
            q = await self.jup.quote(mint, SOL_MINT, token_amount, slippage_bps)
        except NoRoute as exc:
            raise TradeFailed(f"no sell route: {exc}") from None
        out = q.out_amount * (10_000 - self.haircut_bps) // 10_000
        bal = await self.sol_balance()
        self.db.set_state(self.BALANCE_KEY, bal + out - self.fee)
        return Fill(out, token_amount, self.fee, q.price_impact_pct, None)

    async def after_full_exit(self, mint: str) -> None:
        return None


class LiveExecutor:
    mode = "live"

    def __init__(self, cfg: Config, jup: Jupiter, rpc: SolanaRpc, keypair: Keypair, live_confirm: str | None,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, settle_polls: int = 10,
                 settle_delay: float = 1.5):
        # Defence in depth: refuse to even construct without both unlocks.
        if cfg.mode != "live" or live_confirm != LIVE_CONFIRM_PHRASE:
            raise LiveGateError("LiveExecutor requires mode: live AND LIVE_TRADING_CONFIRM")
        self.cfg = cfg
        self.jup = jup
        self.rpc = rpc
        self.kp = keypair
        self.pubkey = str(keypair.pubkey())
        self.sleep = sleep
        self.settle_polls = settle_polls
        self.settle_delay = settle_delay

    async def sol_balance(self) -> int:
        return await self.rpc.get_balance(self.pubkey)

    async def _execute(self, signed: str, request_id: str) -> ExecuteResult | None:
        """Returns None when the outcome is unknown (network error); callers reconcile via balances."""
        try:
            return await self.jup.execute(signed, request_id)
        except HttpError as exc:
            log_event(log, "execute_outcome_unknown", logging.WARNING, error=str(exc))
            return None

    async def _settle_tokens(self, mint: str, before: int, expect_increase: bool) -> int:
        current = before
        for _ in range(self.settle_polls):
            try:
                current = await self.rpc.get_token_balance(self.pubkey, mint)
            except (RpcError, HttpError):
                pass
            if (current > before) if expect_increase else (current < before):
                return current
            await self.sleep(self.settle_delay)
        return current

    async def buy(self, mint: str, lamports: int, slippage_bps: int, max_price_impact_pct: float | None) -> Fill:
        try:
            order = await self.jup.order(SOL_MINT, mint, lamports, self.pubkey, slippage_bps)
        except (NoRoute, OrderError) as exc:
            raise TradeFailed(str(exc)) from None
        _check_impact(order.price_impact_pct, max_price_impact_pct)
        if order.in_amount > lamports:
            raise TradeFailed(f"order input {order.in_amount} exceeds sized amount {lamports}")
        try:
            signed = sign_transaction_b64(order.transaction, self.kp)
        except WalletError as exc:
            raise TradeFailed(str(exc)) from None
        bal0 = await self.rpc.get_balance(self.pubkey)
        tok0 = await self.rpc.get_token_balance(self.pubkey, mint)
        rent0 = await self._parked_rent(mint)
        res = await self._execute(signed, order.request_id)
        if res is not None and not res.ok:
            raise TradeFailed(f"swap failed (code {res.code}): {res.error}")
        tok1 = await self._settle_tokens(mint, tok0, expect_increase=True)
        if tok1 <= tok0 and (res is None or not res.output_amount):
            raise TradeFailed("swap outcome unknown and no tokens arrived")
        tokens = tok1 - tok0 if tok1 > tok0 else int(res.output_amount)
        sol_in = (res.input_amount if res and res.input_amount else order.in_amount)
        try:
            bal1 = await self.rpc.get_balance(self.pubkey)
            # Rent locked in a newly created token account (~0.002 SOL) is not a cost: the account
            # is closed after the full exit and the SOL comes back. If unknown, count it (pessimistic).
            rent1 = await self._parked_rent(mint)
            parked = max(0, rent1 - rent0) if rent0 is not None and rent1 is not None else 0
            fee = max(0, bal0 - bal1 - sol_in - parked)
        except (RpcError, HttpError):
            fee = sol_to_lamports(self.cfg.limits.live_fee_estimate_sol)
        return Fill(sol_in, tokens, fee, order.price_impact_pct, res.signature if res else None)

    async def _parked_rent(self, mint: str) -> int | None:
        try:
            return await self.rpc.token_account_lamports(self.pubkey, mint)
        except (RpcError, HttpError):
            return None

    async def sell(self, mint: str, token_amount: int, slippage_bps: int) -> Fill:
        onchain = await self.rpc.get_token_balance(self.pubkey, mint)
        amount = min(token_amount, onchain)
        if amount <= 0:
            raise TradeFailed("no tokens in wallet to sell")
        try:
            order = await self.jup.order(mint, SOL_MINT, amount, self.pubkey, slippage_bps)
            signed = sign_transaction_b64(order.transaction, self.kp)
        except (NoRoute, OrderError, WalletError) as exc:
            raise TradeFailed(str(exc)) from None
        bal0 = await self.rpc.get_balance(self.pubkey)
        res = await self._execute(signed, order.request_id)
        if res is not None and not res.ok:
            raise TradeFailed(f"swap failed (code {res.code}): {res.error}")
        tok1 = await self._settle_tokens(mint, onchain, expect_increase=False)
        if tok1 >= onchain:
            raise TradeFailed("sell not confirmed: tokens still in wallet")
        sold = onchain - tok1
        try:
            bal1 = await self.rpc.get_balance(self.pubkey)
        except (RpcError, HttpError):
            bal1 = None
        if res is not None and res.output_amount:
            sol_out = res.output_amount
            fee = max(0, sol_out - (bal1 - bal0)) if bal1 is not None else 0
        else:
            sol_out = max(0, bal1 - bal0) if bal1 is not None else order.out_amount
            fee = 0
        return Fill(sol_out, sold, fee, order.price_impact_pct, res.signature if res else None)

    async def after_full_exit(self, mint: str) -> None:
        try:
            closed = await self.rpc.close_empty_token_accounts(self.kp, mint)
            if closed:
                log_event(log, "token_account_closed", mint=mint, accounts=closed)
        except Exception as exc:  # best effort: rent reclaim must never break the bot
            log_event(log, "token_account_close_failed", logging.WARNING, mint=mint, error=type(exc).__name__)
