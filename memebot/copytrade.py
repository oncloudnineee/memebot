"""Wallet copier - PAPER ONLY. Follows wallets that keep buying early into coins that then pump.

1. Mining (every 24 h): the research tracker knows which recorded coins later pumped (+100% within a day) and
   which crashed. For each one, Helius returns the trades on its pool around the moment the bot saw it; the
   wallets that bought then are "early buyers". Wallets that were early into several different winners, and
   rarely into losers, are followed. Wallets that appear everywhere are bots and are skipped.
2. Watching: one Helius stream on all followed wallets. A buy (tokens in, SOL out) or sell is read from the
   transaction's balance changes.
3. Copying: every copied buy first passes our own checks (RugCheck, honeypot round-trip, liquidity, the
   anti-rug volume/liquidity and buy/sell limits), then a paper buy at a real Jupiter price, in its own book
   (mode "copy": `memebot report --mode copy`). Exits use the bot's normal rules, plus a mirror exit: when the
   source wallet sells half or more of its tokens, the copy sells everything.

Nothing here can move real money: the copy book uses a paper executor only.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, Callable, Iterable

from .config import SOL_MINT, Config, LimitsConfig
from .db import Database, utc_day
from .engine import Bot
from .executor import PaperExecutor
from .exits import ExitDecision
from .http import HttpError
from .logutil import log_event
from .scoring import SocialVerdict, evaluate_market

log = logging.getLogger("memebot.copy")

STABLES = {"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"}
NOT_COINS = STABLES | {SOL_MINT}
HISTORY_CREDITS = 10


# ----------------------------------------------------------------------------- reading trades

def early_buys(items: Iterable[dict[str, Any]], mint: str, pool: str) -> dict[str, float]:
    """Wallet -> SOL spent buying `mint` from `pool`, from Helius parsed transaction history."""
    out: dict[str, float] = defaultdict(float)
    for it in items:
        p = it.get("parsed") if isinstance(it, dict) else None
        if not isinstance(p, dict) or p.get("error"):
            continue
        payer = p.get("feePayer")
        transfers = [t for t in p.get("tokenTransfers") or [] if isinstance(t, dict)]
        if not isinstance(payer, str) or not any(
                t.get("mint") == mint and t.get("toUserAccount") == payer and t.get("fromUserAccount") == pool
                for t in transfers):
            continue
        lamports = sum(int(t.get("rawTokenAmount") or 0) for t in transfers
                       if t.get("mint") == SOL_MINT and t.get("fromUserAccount") == payer
                       and t.get("toUserAccount") == pool)
        out[payer] += lamports / 1e9
    return dict(out)


def wallet_trades(result: dict[str, Any], watched: set[str]) -> list[dict[str, Any]]:
    """Buys/sells by a watched wallet (the signer) in one transactionNotification result (jsonParsed, full)."""
    tx = result.get("transaction") if isinstance(result, dict) else None
    if not isinstance(tx, dict):
        return []
    meta = tx.get("meta") or {}
    if meta.get("err"):
        return []
    msg = (tx.get("transaction") or {}).get("message") or {} if isinstance(tx.get("transaction"), dict) else {}
    keys = [k.get("pubkey") if isinstance(k, dict) else k for k in msg.get("accountKeys") or []]
    if not keys or keys[0] not in watched:
        return []
    signer = keys[0]

    def balances(rows: Any) -> dict[str, int]:
        out: dict[str, int] = defaultdict(int)
        for b in rows or []:
            if isinstance(b, dict) and b.get("owner") == signer and isinstance(b.get("mint"), str):
                try:
                    out[b["mint"]] += int((b.get("uiTokenAmount") or {}).get("amount") or 0)
                except (TypeError, ValueError):
                    continue
        return out

    pre, post = balances(meta.get("preTokenBalances")), balances(meta.get("postTokenBalances"))
    try:
        sol_delta = int(meta["postBalances"][0]) - int(meta["preBalances"][0])
    except (KeyError, IndexError, TypeError, ValueError):
        sol_delta = 0
    sol_delta += post.get(SOL_MINT, 0) - pre.get(SOL_MINT, 0)
    trades = []
    for mint in set(pre) | set(post):
        if mint in NOT_COINS:
            continue
        d = post.get(mint, 0) - pre.get(mint, 0)
        if d > 0 and sol_delta < 0:
            trades.append({"wallet": signer, "side": "buy", "mint": mint, "tokens": d, "pre_tokens": pre.get(mint, 0),
                           "sol": -sol_delta / 1e9, "signature": result.get("signature")})
        elif d < 0:
            trades.append({"wallet": signer, "side": "sell", "mint": mint, "tokens": -d,
                           "pre_tokens": pre.get(mint, 0), "sol": sol_delta / 1e9,
                           "signature": result.get("signature")})
    return trades


# ----------------------------------------------------------------------------- live wallet stream

class WalletStream:
    """One transactionSubscribe on every followed wallet; re-subscribes when the list changes."""

    def __init__(self, url: str, wallets: Callable[[], Iterable[str]], on_result: Callable[[dict], None], *,
                 ping_sec: float = 30, connect: Any = None):
        self.url = url  # contains the API key: never log it
        self.wallets = wallets
        self.on_result = on_result
        self.ping_sec = ping_sec
        self._connect = connect
        self._rid = 100
        self._sub: int | None = None
        self._pending: int | None = None
        self._current: frozenset[str] = frozenset()

    async def _sync(self, ws: Any) -> None:
        want = frozenset(self.wallets())
        if want == self._current:
            return
        if self._sub is not None:
            self._rid += 1
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": self._rid, "method": "transactionUnsubscribe",
                                      "params": [self._sub]}))
            self._sub = None
        self._current = want
        if want:
            self._rid += 1
            self._pending = self._rid
            await ws.send(json.dumps({
                "jsonrpc": "2.0", "id": self._rid, "method": "transactionSubscribe",
                "params": [{"accountInclude": sorted(want), "vote": False, "failed": False},
                           {"commitment": "confirmed", "encoding": "jsonParsed", "transactionDetails": "full",
                            "showRewards": False, "maxSupportedTransactionVersion": 0}]}))
            log_event(log, "copy_watching", wallets=len(want))

    def handle(self, raw: Any) -> None:
        try:
            msg = json.loads(raw)
        except (TypeError, ValueError):
            return
        if not isinstance(msg, dict):
            return
        if self._pending is not None and msg.get("id") == self._pending:
            self._pending = None
            if isinstance(msg.get("result"), int):
                self._sub = msg["result"]
            else:
                log_event(log, "copy_subscribe_failed", logging.WARNING, error=str(msg.get("error"))[:200])
            return
        if msg.get("method") == "transactionNotification":
            params = msg.get("params") or {}
            if params.get("subscription") == self._sub and isinstance(params.get("result"), dict):
                self.on_result(params["result"])

    async def run(self, stop: asyncio.Event) -> None:
        connect = self._connect
        if connect is None:
            from websockets.asyncio.client import connect
        backoff = 1.0
        while not stop.is_set():
            try:
                async with connect(self.url, ping_interval=self.ping_sec, ping_timeout=self.ping_sec,
                                   open_timeout=20, close_timeout=5, max_size=2 ** 24) as ws:
                    self._sub, self._pending, self._current = None, None, frozenset()
                    log_event(log, "copy_stream_connected")
                    backoff = 1.0
                    while not stop.is_set():
                        await self._sync(ws)
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                        except asyncio.TimeoutError:
                            continue
                        self.handle(raw)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_event(log, "copy_stream_disconnected", logging.WARNING, error=type(exc).__name__,
                          retry_in_sec=round(backoff, 1))
                try:
                    await asyncio.wait_for(stop.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2, 60.0)


# ----------------------------------------------------------------------------- the copy book

class CopyPaperExecutor(PaperExecutor):
    mode = "copy"
    BALANCE_KEY = "copy_balance_lamports"


def copy_config(cfg: Config) -> Config:
    c = cfg.copy
    limits = LimitsConfig(
        max_trade_sol=c.trade_sol, min_trade_sol=min(c.trade_sol, 0.01), max_daily_spend_sol=c.trade_sol * 1000,
        max_open_positions=c.max_open, max_total_exposure_sol=c.trade_sol * c.max_open,
        daily_loss_limit_sol=c.starting_balance_sol * 10, max_total_loss_sol=c.starting_balance_sol * 10,
        min_sol_reserve=0.0, live_fee_estimate_sol=cfg.limits.live_fee_estimate_sol)
    return replace(cfg, mode="copy", limits=limits,
                   paper=replace(cfg.paper, starting_balance_sol=c.starting_balance_sol))


class CopyEngine:
    def __init__(self, cfg: Config, db: Database, *, dex: Any, rug: Any, jup: Any, helius: Any,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], Any] = asyncio.sleep,
                 connect: Any = None):
        self.cfg = cfg
        self.c = cfg.copy
        self.db = db
        self.dex = dex
        self.helius = helius
        self.clock = clock
        ccfg = copy_config(cfg)
        guard = SimpleNamespace(cap_hit=lambda: False, spent_today=lambda: 0.0)
        self.bot = Bot(ccfg, db, x=None, x_guard=guard, dex=dex, rug=rug, jup=jup,
                       executor=CopyPaperExecutor(db, jup, ccfg), clock=clock, sleep=sleep)
        self.stream = WalletStream(helius.ws_url, self.watched, self.on_result, ping_sec=cfg.helius.ping_sec,
                                   connect=connect)
        self._inflight: set[str] = set()
        self._tasks: set[asyncio.Task] = set()

    # ---- wallets
    def watched(self) -> set[str]:
        return {w["wallet"] for w in self.db.active_copy_wallets()}

    def _credits_left(self) -> int:
        used = int(self.db.api_spend_on(utc_day(self.clock()), "helius")["units"])
        return max(0, self.cfg.helius.daily_credit_cap - used)

    async def _buyers(self, obs: Any, budget: list[int]) -> dict[str, float]:
        out: dict[str, float] = {}
        token = None
        lo = obs["ts"] - self.c.mine_window_before_min * 60
        hi = obs["ts"] + self.c.mine_window_after_min * 60
        for _ in range(self.c.mine_max_pages):
            if budget[0] < HISTORY_CREDITS:
                break
            try:
                page = await self.helius.transaction_history(obs["pool"], time_gte=lo, time_lte=hi,
                                                             pagination_token=token)
            except HttpError as exc:
                log_event(log, "copy_mine_history_failed", logging.WARNING, mint=obs["mint"], status=exc.status)
                break
            budget[0] -= HISTORY_CREDITS
            for w, sol in early_buys(page.get("data") or [], obs["mint"], obs["pool"]).items():
                out[w] = out.get(w, 0.0) + sol
            token = page.get("paginationToken")
            if not token:
                break
        return out

    async def mine(self) -> dict[str, Any]:
        """Re-pick the wallets to follow from the last `mine_days` of research data. Never raises on API trouble."""
        now = self.clock()
        c = self.c
        first: dict[str, Any] = {}
        for r in self.db.observations_since(now - c.mine_days * 86400):
            if r["kind"] == "candidate" and r["pool"] and r["mint"] not in first:
                first[r["mint"]] = r
        rows = list(first.values())
        winners = [r for r in rows if (r["peak_pct"] or 0) >= c.winner_peak_pct][-c.mine_max_coins:]
        losers = [r for r in rows if (r["trough_pct"] or 0) <= c.loser_trough_pct
                  and (r["peak_pct"] or 0) < 20][-c.mine_max_coins:]
        budget = [self._credits_left()]
        start = budget[0]
        wins: dict[str, int] = defaultdict(int)
        losses: dict[str, int] = defaultdict(int)
        pools = {r["pool"] for r in rows}
        for group, counter in ((winners, wins), (losers, losses)):
            for obs in group:
                for wallet, sol in (await self._buyers(obs, budget)).items():
                    if sol >= c.min_source_sol and wallet not in pools:
                        counter[wallet] += 1
        spent = start - budget[0]
        if spent:
            self.db.record_api_spend(ts=now, service="helius", purpose="copy_mine", units=spent)
        total = max(1, len(winners) + len(losers))
        picked = []
        for w in set(wins) | set(losses):
            win, lose = wins.get(w, 0), losses.get(w, 0)
            if win >= c.min_winners and win / (win + lose) >= c.min_hit_rate and (win + lose) / total <= c.max_coin_share:
                picked.append({"wallet": w, "winners": win, "losers": lose, "score": win - lose,
                               "source": "mined"})
        # Net winners first, then hit rate: a wallet that buys everything early scores ~0 however busy it is.
        picked.sort(key=lambda r: (-r["score"], -r["winners"] / (r["winners"] + r["losers"])))
        picked = picked[: c.max_wallets]
        known = {r["wallet"] for r in picked}
        picked += [{"wallet": w, "winners": 0, "losers": 0, "score": 0.0, "source": "manual"}
                   for w in c.extra_wallets if w not in known]
        self.db.replace_copy_wallets(picked, now)
        self.db.set_state("copy:last_mine", {"ts": now, "winners": len(winners), "losers": len(losers),
                                             "wallets_seen": len(set(wins) | set(losses)), "picked": len(picked),
                                             "credits": spent})
        summary = {"winner_coins": len(winners), "loser_coins": len(losers),
                   "wallets_seen": len(set(wins) | set(losses)), "followed": len(picked), "credits": spent}
        log_event(log, "copy_mined", **summary)
        return summary

    # ---- live trades of followed wallets
    def on_result(self, result: dict[str, Any]) -> None:
        for t in wallet_trades(result, self.watched()):
            if t["side"] == "buy" and t["sol"] >= self.c.min_source_sol:
                self._spawn(self.copy_buy(t))
            elif t["side"] == "sell":
                self._spawn(self.mirror_sell(t))

    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _signals_today(self) -> int:
        st = self.db.get_state("copy:signals") or {}
        return int(st.get("n", 0)) if st.get("day") == utc_day(self.clock()) else 0

    async def copy_buy(self, t: dict[str, Any]) -> int | None:
        mint, wallet = t["mint"], t["wallet"]
        now = self.clock()
        if mint in self._inflight or self.db.holds("copy", mint):
            return None
        self._inflight.add(mint)
        try:
            pair = (await self.dex.best_pairs([mint])).get(mint)
            reasons: list[str] = []
            mv = evaluate_market(pair, self.cfg.market, now) if pair else None
            if pair is None or mv is None:
                reasons.append("no DexScreener pair")
            else:
                m = mv.metrics or {}
                if (pair.liquidity_usd or 0) < self.c.min_liquidity_usd:
                    reasons.append(f"liquidity ${pair.liquidity_usd or 0:,.0f} < ${self.c.min_liquidity_usd:,.0f}")
                vl, bs = m.get("vol_liq_ratio_h1"), m.get("buy_sell_ratio_h1")
                if isinstance(vl, (int, float)) and vl > self.cfg.market.max_vol_liq_ratio_h1:
                    reasons.append(f"1h volume/liquidity {vl:.1f} > {self.cfg.market.max_vol_liq_ratio_h1:g}")
                if isinstance(bs, (int, float)) and bs > self.cfg.market.max_buy_sell_ratio_h1:
                    reasons.append(f"1h buy/sell ratio {bs:.2f} > {self.cfg.market.max_buy_sell_ratio_h1:g}")
                if not reasons:
                    # Only signals that got this far count against the daily cap (RugCheck + Jupiter are rate-limited;
                    # brand-new coins without a market are skipped above for free).
                    n = self._signals_today()
                    if n >= self.c.max_signals_per_day:
                        return None
                    self.db.set_state("copy:signals", {"day": utc_day(now), "n": n + 1})
                    sv = await self.bot.safety.check(mint)
                    reasons += sv.reasons[:3]
            symbol = pair.base_symbol if pair else None
            log_event(log, "copy_signal", wallet=wallet, mint=mint, symbol=symbol, source_sol=round(t["sol"], 3),
                      passed=not reasons, reasons=reasons[:4],
                      market_reasons=(mv.reasons[:4] if mv is not None else None))
            if reasons:
                return None
            pid = await self.bot.try_buy(mint, symbol, pair, mv, SocialVerdict(True, 0.0, []), 100.0)
            if pid:
                self.db.add_copy_link(pid, wallet, mint, now, t["tokens"])
            return pid
        except Exception:
            log.exception("copy_buy_error", extra={"fields": {"mint": mint}})
            return None
        finally:
            self._inflight.discard(mint)

    async def mirror_sell(self, t: dict[str, Any]) -> None:
        share = t["tokens"] / t["pre_tokens"] if t["pre_tokens"] else 1.0
        if share < self.c.mirror_sell_fraction:
            return
        for link in self.db.copy_links_for(t["wallet"], t["mint"]):
            pid = link["position_id"]
            p = self.db.get_position(pid)
            if p is None or p.status != "open":
                continue
            lock = self.bot._pos_locks.setdefault(pid, asyncio.Lock())
            async with lock:
                await self.bot.execute_exit(pid, ExitDecision(1.0, f"mirror: source wallet sold {share * 100:.0f}%",
                                                              urgent=True))

    # ---- main loop
    async def _mine_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            last = self.db.get_state("copy:last_mine") or {}
            due = self.clock() - float(last.get("ts", 0)) >= self.c.mine_every_hours * 3600
            if due or not self.watched():
                try:
                    await self.mine()
                except Exception:
                    log.exception("copy_mine_error")
            try:
                await asyncio.wait_for(stop.wait(), timeout=600)
            except asyncio.TimeoutError:
                pass

    async def run(self, stop: asyncio.Event) -> None:
        log_event(log, "copy_started", wallets=len(self.watched()), paper_only=True)
        tasks = [asyncio.create_task(self._mine_loop(stop)),
                 asyncio.create_task(self.stream.run(stop)),
                 asyncio.create_task(self.bot._loop("copy_exits", self.bot.manage_positions_once,
                                                    self.c.check_interval_sec, stop))]
        await stop.wait()
        for t in [*tasks, *self._tasks]:
            t.cancel()
        await asyncio.gather(*tasks, *self._tasks, return_exceptions=True)
