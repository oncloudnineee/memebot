"""The trading engine: discovery scans, entry decisions, position management, daily tasks."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from .clients.dexscreener import PairInfo
from .clients.jupiter import NoRoute
from .clients.x import XBudgetExceeded, XSearchClient, XSpendGuard
from .config import SOL_MINT, Config
from .db import Database, Position, utc_day
from .executor import TradeFailed
from .exits import ExitDecision, PositionView, Snapshot, decide_exit
from .http import HttpError
from .logutil import log_event
from .mints import extract_dex_refs, extract_mints
from .notify import Notifier
from .report import mode_report
from .risk import RiskManager
from .research import coin_features, reason_label
from .safety import SafetyChecker, SafetyVerdict
from .scoring import MarketVerdict, SocialVerdict, evaluate_market, evaluate_social, is_distinctive_ticker

log = logging.getLogger("memebot.engine")
SOL = 1_000_000_000


class MentionWindow:
    """Rolling record of which accounts posted which coin, for ranking discovery candidates."""

    def __init__(self, window_sec: float):
        self.window = window_sec
        self.mints: dict[str, dict[str, float]] = {}
        self.refs: dict[str, dict[str, float]] = {}

    def add(self, posts: list, now: float) -> None:
        for p in posts:
            ts = p.created_at or now
            for m in extract_mints(p.text, p.urls):
                d = self.mints.setdefault(m, {})
                d[p.author.id] = max(d.get(p.author.id, 0), ts)
            for r in extract_dex_refs(p.text, p.urls):
                d = self.refs.setdefault(r, {})
                d[p.author.id] = max(d.get(p.author.id, 0), ts)

    def prune(self, now: float) -> None:
        cutoff = now - self.window
        for store in (self.mints, self.refs):
            for key in list(store):
                store[key] = {a: t for a, t in store[key].items() if t >= cutoff}
                if not store[key]:
                    del store[key]

    def top_refs(self, n: int) -> list[str]:
        return [r for r, _ in sorted(self.refs.items(), key=lambda kv: -len(kv[1]))[:n]]

    def merge_ref(self, ref: str, mint: str | None) -> None:
        authors = self.refs.pop(ref, {})
        if mint:
            d = self.mints.setdefault(mint, {})
            for a, t in authors.items():
                d[a] = max(d.get(a, 0), t)

    def ranked(self) -> list[tuple[str, int]]:
        return sorted(((m, len(a)) for m, a in self.mints.items()), key=lambda kv: -kv[1])


@dataclass
class CoinVerdict:
    mint: str
    symbol: str | None
    pair: PairInfo | None
    market: MarketVerdict
    safety: SafetyVerdict | None = None
    social: SocialVerdict | None = None
    combined: float | None = None
    passed: bool = False
    reasons: list[str] = field(default_factory=list)
    holders: Any = None  # HolderReport (Helius) or None
    ai: Any = None  # AiVerdict (Claude) or None


class Bot:
    def __init__(self, cfg: Config, db: Database, *, x: XSearchClient | None, x_guard: XSpendGuard, dex: Any,
                 rug: Any, jup: Any, executor: Any, notifier: Notifier | None = None, research: Any = None,
                 ai: Any = None, holders: Any = None, stream_url: str | None = None, copier: Any = None,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep):
        if executor.mode != cfg.mode:
            raise ValueError(f"executor mode {executor.mode} != config mode {cfg.mode}")
        self.cfg = cfg
        self.db = db
        self.mode = cfg.mode
        self.x = x
        self.x_guard = x_guard
        self.dex = dex
        self.jup = jup
        self.executor = executor
        self.notifier = notifier or Notifier()
        self.research = research
        self.clock = clock
        self.sleep = sleep
        self.safety = SafetyChecker(rug, jup, cfg.safety, clock)
        self.risk = RiskManager(db, cfg, cfg.mode, clock)
        self.mentions = MentionWindow(cfg.discovery.rank_window_min * 60)
        self.trade_lock = asyncio.Lock()
        self._last_discovery_ts: float | None = None
        self._warned: set[str] = set()
        self._rejection_alerts: dict[str, float] = {}
        self.ai = ai  # AiJudge or None
        self.holders = holders  # HolderAnalyzer or None
        self.stream_url = stream_url  # Helius websocket for live trades on held coins, or None
        self.copier = copier  # CopyEngine (paper-only wallet copier) or None
        self.stream: Any = None
        self._pos_locks: dict[int, asyncio.Lock] = {}
        self._stream_last: dict[str, float] = {}
        self._stream_busy: set[str] = set()
        self._stream_tasks: set[asyncio.Task] = set()

    # ================================================================== helpers
    async def notify(self, text: str) -> None:
        prefix = {"paper": "[PAPER] ", "live": "[LIVE] "}.get(self.mode, f"[{self.mode.upper()}] ")
        await self.notifier.send(prefix + text)

    async def _notify_rejection(self, mint: str, text: str) -> None:
        """Rejections of interest, at most once per coin every 6 hours."""
        now = self.clock()
        if now - self._rejection_alerts.get(mint, 0) >= 6 * 3600:
            self._rejection_alerts[mint] = now
            await self.notify(text)

    def _warn_once(self, key: str, event: str, **fields: Any) -> None:
        if key not in self._warned:
            self._warned.add(key)
            log_event(log, event, logging.WARNING, **fields)

    async def _on_x_cap(self) -> None:
        day = utc_day(self.clock())
        if self.db.get_state("x_cap_notified_day") != day:
            self.db.set_state("x_cap_notified_day", day)
            spent = self.x_guard.spent_today()
            log_event(log, "x_cap_reached", logging.WARNING, spent_usd=round(spent, 4), cap_usd=self.cfg.x.daily_cap_usd)
            await self.notify(f"X data cap reached (${spent:.2f} of ${self.cfg.x.daily_cap_usd:.2f}). "
                              "No X reads and no new trades until 00:00 UTC. Open positions are still managed.")

    def _update_confirmation(self, mint: str, passed: bool, scan_id: int, now: float) -> int:
        if not passed:
            self.db.clear_confirmation(mint)
            return 0
        row = self.db.get_confirmation(mint)
        if row and row["last_scan_id"] == scan_id - 1 and now - row["last_ts"] <= self.cfg.entry.confirmation_window_sec:
            count = int(row["count"]) + 1
        else:
            count = 1
        self.db.set_confirmation(mint, count, scan_id, now)
        return count

    def _observe(self, mint: str, symbol: str | None, pair: PairInfo | None, stage: str, passed: bool,
                 reasons: list[str], now: float, mv: Any = None, sv: Any = None, so: Any = None,
                 **scores: Any) -> None:
        """Record a coin for outcome research. Never raises: research must not affect trading."""
        if self.research is None:
            return
        holders, ai = scores.pop("holders", None), scores.pop("ai", None)
        try:
            features = coin_features(pair, mv, sv, so, scores.get("combined"), holders=holders, ai=ai)
            self.research.observe(kind="candidate", mode=self.mode, mint=mint, symbol=symbol, stage=stage,
                                  pool=pair.pair_address if pair else None, passed=passed, reasons=reasons,
                                  price_usd=pair.price_usd if pair else None, now=now, features=features, **scores)
        except Exception:
            log.exception("research_observe_error")

    def _observe_exit(self, p: Position, reason: str, now: float) -> None:
        if self.research is None:
            return
        try:
            self.research.observe(kind="exit", mode=self.mode, mint=p.mint, symbol=p.symbol,
                                  stage=reason_label(reason), reasons=[reason], ref_id=p.id, now=now)
        except Exception:
            log.exception("research_observe_error")

    def _in_cooldown(self, mint: str, now: float) -> bool:
        last = self.db.last_exit_time(self.mode, mint)
        return last is not None and now - last < self.cfg.entry.rebuy_cooldown_hours * 3600

    # ================================================================== evaluation
    async def social_lookup(self, mint: str, symbol: str | None) -> SocialVerdict:
        if self.x is None:
            return SocialVerdict(False, 0.0, ["X provider not configured (no API key)"])
        now = self.clock()
        since = now - self.cfg.social.window_min * 60
        pages = self.cfg.x.lookup_max_pages
        ca_posts = await self.x.search(f'"{mint}"', since, pages, "lookup")
        tag_posts = []
        if is_distinctive_ticker(symbol, self.cfg.social):
            tag_posts = await self.x.search(f"${symbol.strip().lstrip('$').upper()}", since, pages, "lookup_cashtag")
        verdict = evaluate_social(mint, ca_posts, tag_posts, self.cfg.social, now)
        verdict.posts = list(ca_posts) + list(tag_posts)
        return verdict

    async def _holder_check(self, mint: str, sv: SafetyVerdict) -> Any:
        if self.holders is None:
            return None
        try:
            return await self.holders.analyze(mint, sv.details.get("holder_owners") or [], sv.details.get("creator"))
        except Exception:
            log.exception("holder_check_error", extra={"fields": {"mint": mint}})
            return None

    async def _ai_check(self, mint: str, symbol: str | None, so: SocialVerdict, mv: MarketVerdict) -> Any:
        if self.ai is None or not so.posts:
            return None
        m, sm = mv.metrics or {}, so.metrics or {}
        raw = {"liquidity_usd": m.get("liquidity_usd"), "mcap_usd": m.get("mcap_usd"),
               "pair_age_min": m.get("pair_age_min"), "change_h1_pct": m.get("change_h1_pct"),
               "change_m5_pct": m.get("change_m5_pct"), "buy_sell_ratio_h1": m.get("buy_sell_ratio_h1"),
               "distinct_authors": sm.get("distinct_authors"), "spam_ratio": sm.get("spam_ratio"),
               "post_acceleration": sm.get("accel_ratio")}
        context = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in raw.items()}
        try:
            return await self.ai.judge(mint, symbol, so.posts, context)
        except Exception:
            log.exception("ai_check_error", extra={"fields": {"mint": mint}})
            return None

    def _paid_check_reasons(self, holders: Any, ai: Any) -> list[str]:
        """Only in filter mode do the paid checks block a buy; in shadow mode they are just recorded."""
        out: list[str] = []
        if holders is not None and self.cfg.helius.mode == "filter":
            out += holders.reasons(self.cfg.helius)
        if ai is not None and self.cfg.ai.mode == "filter" and ai.risk >= self.cfg.ai.max_risk:
            out.append(f"AI: buzz looks coordinated (risk {ai.risk:.0f} >= {self.cfg.ai.max_risk:g})")
        return out

    def _combine(self, market: MarketVerdict, social: SocialVerdict) -> tuple[float, list[str]]:
        e = self.cfg.entry
        combined = round(e.social_weight * social.score + (1 - e.social_weight) * market.score, 1)
        reasons = []
        if social.score < e.min_social_score:
            reasons.append(f"social score {social.score:.0f} < {e.min_social_score:g}")
        if market.score < e.min_market_score:
            reasons.append(f"market score {market.score:.0f} < {e.min_market_score:g}")
        if combined < e.min_combined_score:
            reasons.append(f"combined score {combined:.0f} < {e.min_combined_score:g}")
        return combined, reasons

    async def evaluate_coin(self, mint: str, *, full: bool = True, with_social: bool = True) -> CoinVerdict:
        """Full verdict on one coin (used by the `check` command)."""
        now = self.clock()
        pair = (await self.dex.best_pairs([mint])).get(mint)
        market = evaluate_market(pair, self.cfg.market, now)
        v = CoinVerdict(mint, pair.base_symbol if pair else None, pair, market, reasons=list(market.reasons))
        if not market.ok and not full:
            return v
        v.safety = await self.safety.check(mint, use_cache=False, full=True)
        v.symbol = v.symbol or v.safety.details.get("symbol")
        v.reasons += v.safety.reasons
        if with_social and (full or v.safety.ok):
            v.social = await self.social_lookup(mint, v.symbol)
            v.reasons += v.social.reasons
            v.combined, extra = self._combine(market, v.social)
            v.reasons += extra
        if not v.safety.error:
            v.holders = await self._holder_check(mint, v.safety)
        if v.social is not None:
            v.ai = await self._ai_check(mint, v.symbol, v.social, market)
        v.reasons += self._paid_check_reasons(v.holders, v.ai)
        v.passed = bool(market.ok and v.safety.ok and v.social and v.social.ok and not v.reasons)
        return v

    # ================================================================== discovery scan
    async def scan_once(self) -> dict[str, Any]:
        now = self.clock()
        scan_id = self.db.next_scan_id()
        summary: dict[str, Any] = {"scan_id": scan_id, "candidates": 0, "market_ok": 0, "safe": 0,
                                   "social_checked": 0, "passed": 0, "bought": []}
        tripped = self.risk.check_loss_limits(self.db.open_positions(self.mode))
        if tripped:
            await self.notify(f"KILL SWITCH TRIPPED: {tripped}. No new buys until you run reset-kill-switch.")
        if self.risk.kill_switch():
            self._warn_once("ks", "scan_skipped_kill_switch", reason=self.risk.kill_switch().get("reason"))
            return summary
        if self.x is None:
            self._warn_once("nox", "scan_skipped_no_x_provider",
                            hint="set TWITTERAPI_IO_KEY (or X_BEARER_TOKEN with x.provider: x_official)")
            return summary
        if self.x_guard.cap_hit():
            await self._on_x_cap()
            return summary

        # ---- 1. discovery on X
        since = self._last_discovery_ts - 30 if self._last_discovery_ts else now - self.cfg.discovery.interval_sec
        posts = []
        for q in self.cfg.x.discovery_queries:
            try:
                posts += await self.x.search(q, since, self.cfg.x.discovery_max_pages, "discovery")
            except XBudgetExceeded:
                await self._on_x_cap()
                return summary
            except HttpError as exc:
                log_event(log, "discovery_search_failed", logging.WARNING, error=str(exc))
        self._last_discovery_ts = now
        self.mentions.add(posts, now)
        self.mentions.prune(now)
        for ref in self.mentions.top_refs(self.cfg.discovery.max_dex_link_resolutions):
            try:
                self.mentions.merge_ref(ref, await self.dex.resolve_ref(ref))
            except HttpError:
                break

        boosts: list[str] = []
        if self.cfg.discovery.use_dexscreener_boosts:
            try:
                boosts = (await self.dex.latest_boosts())[: self.cfg.discovery.max_boost_candidates]
            except HttpError as exc:
                log_event(log, "boosts_failed", logging.WARNING, error=str(exc))

        ranked = self.mentions.ranked()
        authors = dict(ranked)
        pending = self.db.pending_confirmations(scan_id - 1, now - self.cfg.entry.confirmation_window_sec)
        ordered = list(dict.fromkeys([*pending, *(m for m, _ in ranked), *boosts]))
        candidates = [m for m in ordered if not self.db.holds(self.mode, m) and not self._in_cooldown(m, now)]
        candidates = candidates[: self.cfg.discovery.max_candidates_per_scan]
        summary["candidates"] = len(candidates)
        if not candidates:
            log_event(log, "scan_done", **summary, posts=len(posts))
            return summary

        # ---- 2. market filters (one batched DexScreener call)
        try:
            pairs = await self.dex.best_pairs(candidates)
        except HttpError as exc:
            log_event(log, "dexscreener_failed", logging.WARNING, error=str(exc))
            return summary
        market_ok: list[tuple[str, MarketVerdict]] = []
        for m in candidates:
            mv = evaluate_market(pairs.get(m), self.cfg.market, now)
            sym = pairs[m].base_symbol if pairs.get(m) else None
            if not mv.ok:
                self.db.record_signal(ts=now, scan_id=scan_id, mint=m, symbol=sym, stage="market", passed=False,
                                      market=mv.score, reasons=mv.reasons)
                self._observe(m, sym, pairs.get(m), "market", False, mv.reasons, now, mv=mv, market=mv.score)
                self._update_confirmation(m, False, scan_id, now)
                continue
            market_ok.append((m, mv))
        summary["market_ok"] = len(market_ok)

        # ---- 3. safety (RugCheck + honeypot)
        safe: list[tuple[str, MarketVerdict, SafetyVerdict]] = []
        for m, mv in market_ok:
            sv = await self.safety.check(m)
            if not sv.ok:
                self.db.record_signal(ts=now, scan_id=scan_id, mint=m, symbol=pairs[m].base_symbol, stage="safety",
                                      passed=False, market=mv.score, reasons=sv.reasons)
                if not sv.error:  # an API outage is not a verdict on the coin
                    self._observe(m, pairs[m].base_symbol, pairs[m], "safety", False, sv.reasons, now, mv=mv, sv=sv,
                              market=mv.score)
                was_pending = m in pending
                self._update_confirmation(m, False, scan_id, now)
                if (was_pending or authors.get(m, 0) >= self.cfg.social.min_distinct_authors) and not sv.error:
                    await self._notify_rejection(
                        m, f"Rejected {pairs[m].base_symbol or m[:8]} ({m}) at safety: " + "; ".join(sv.reasons[:4]))
                continue
            safe.append((m, mv, sv))
        summary["safe"] = len(safe)

        # ---- 4. social (paid X lookups, at most N per scan; pending confirmations first)
        pending_set = set(pending)
        safe.sort(key=lambda t: (t[0] not in pending_set, -authors.get(t[0], 0), -t[1].score))
        for m, mv, sv in safe[: self.cfg.discovery.max_social_lookups_per_scan]:
            pair = pairs[m]
            symbol = pair.base_symbol or sv.details.get("symbol")
            try:
                so = await self.social_lookup(m, symbol)
            except XBudgetExceeded:
                await self._on_x_cap()
                break
            except HttpError as exc:
                log_event(log, "social_lookup_failed", logging.WARNING, mint=m, error=str(exc))
                continue
            summary["social_checked"] += 1
            hr = await self._holder_check(m, sv)
            ai = await self._ai_check(m, symbol, so, mv)
            paid_reasons = self._paid_check_reasons(hr, ai)
            combined, threshold_reasons = self._combine(mv, so)
            reasons = so.reasons + threshold_reasons + paid_reasons
            passed = so.ok and not threshold_reasons and not paid_reasons
            count = self._update_confirmation(m, passed, scan_id, now)
            self.db.record_signal(ts=now, scan_id=scan_id, mint=m, symbol=symbol, stage="signal", passed=passed,
                                  social=so.score, market=mv.score, combined=combined,
                                  reasons=reasons or [f"confirmation {count}/{self.cfg.entry.confirmations_required}"])
            log_event(log, "signal", mint=m, symbol=symbol, passed=passed, social=so.score, market=mv.score,
                      combined=combined, confirmations=count, reasons=reasons[:4], social_metrics=so.metrics,
                      **(ai.log_fields() if ai is not None else {}),
                      **({"holders": hr.features()} if hr is not None else {}))
            pid = None
            confirmed = passed and count >= self.cfg.entry.confirmations_required
            if passed:
                summary["passed"] += 1
                if confirmed:
                    pid = await self.try_buy(m, symbol, pair, mv, so, combined, scan_id)
                    if pid:
                        summary["bought"].append(m)
            elif combined >= self.cfg.telegram.notify_rejections_min_combined:
                await self._notify_rejection(
                    m, f"Near miss {symbol or m[:8]} ({m}): combined {combined:.0f} - " + "; ".join(reasons[:3]))
            stage = ("bought" if pid else "not_bought") if confirmed else ("confirming" if passed else "social")
            self._observe(m, symbol, pair, stage, passed, reasons, now, mv=mv, sv=sv, so=so, social=so.score,
                          market=mv.score, combined=combined, ref_id=pid, holders=hr, ai=ai)
        for m, mv, sv in safe[self.cfg.discovery.max_social_lookups_per_scan:]:
            self._observe(m, pairs[m].base_symbol, pairs[m], "unchecked", True, [], now, mv=mv, sv=sv,
                          market=mv.score)
        log_event(log, "scan_done", **summary, posts=len(posts))
        return summary

    # ================================================================== entries
    async def try_buy(self, mint: str, symbol: str | None, pair: PairInfo, mv: MarketVerdict, so: SocialVerdict,
                      combined: float, scan_id: int | None = None) -> int | None:
        async with self.trade_lock:
            now = self.clock()
            if self.db.holds(self.mode, mint) or self._in_cooldown(mint, now):
                return None
            positions = self.db.open_positions(self.mode)
            desired = self.risk.size_for_conviction(combined, self.cfg.entry.min_combined_score)
            try:
                balance = await self.executor.sol_balance()
            except Exception as exc:
                log_event(log, "balance_check_failed", logging.WARNING, error=type(exc).__name__)
                return None
            decision = self.risk.evaluate_buy(desired, balance, positions, x_cap_hit=self.x_guard.cap_hit())
            if not decision.allowed:
                self.db.record_signal(ts=now, scan_id=scan_id, mint=mint, symbol=symbol, stage="risk", passed=False,
                                      social=so.score, market=mv.score, combined=combined, reasons=decision.reasons)
                log_event(log, "buy_blocked_by_risk", mint=mint, reasons=decision.reasons)
                if any("kill switch" in r for r in decision.reasons):
                    await self.notify("KILL SWITCH active: " + decision.reasons[0])
                return None
            try:
                fill = await self.executor.buy(mint, decision.size_lamports, self.cfg.entry.slippage_bps,
                                               self.cfg.safety.max_buy_price_impact_pct)
            except (TradeFailed, HttpError, NoRoute) as exc:
                log_event(log, "buy_failed", logging.WARNING, mint=mint, error=str(exc))
                await self.notify(f"Buy failed for {symbol or mint[:8]}: {exc}")
                return None
            if fill.sol_lamports > decision.size_lamports:
                log_event(log, "fill_exceeded_size", logging.ERROR, mint=mint, size=decision.size_lamports,
                          filled=fill.sol_lamports)
            pid = self.db.open_position(
                mode=self.mode, mint=mint, symbol=symbol, opened_at=now, entry_sol_lamports=fill.sol_lamports,
                entry_fee_lamports=fill.fee_lamports, tokens=fill.token_amount, stop_pct=self.cfg.exit.stop_loss_pct,
                entry_liquidity_usd=pair.liquidity_usd, entry_social=so.score, entry_market=mv.score,
                entry_combined=combined,
            )
            self.db.record_trade(position_id=pid, mode=self.mode, mint=mint, side="buy", ts=now,
                                 sol_lamports=fill.sol_lamports, token_amount=fill.token_amount,
                                 fee_lamports=fill.fee_lamports, price_impact_pct=fill.price_impact_pct,
                                 signature=fill.signature, reason=f"combined {combined:.0f}")
            self.db.clear_confirmation(mint)
            log_event(log, "buy", mint=mint, symbol=symbol, position_id=pid, sol=fill.sol_lamports / SOL,
                      tokens=fill.token_amount, fee=fill.fee_lamports, signature=fill.signature,
                      social=so.score, market=mv.score, combined=combined)
            await self.notify(f"BUY {symbol or '?'} {fill.sol_lamports / SOL:.4f} SOL (score {combined:.0f}: "
                              f"social {so.score:.0f}, market {mv.score:.0f})\n{mint}"
                              + (f"\nhttps://solscan.io/tx/{fill.signature}" if fill.signature else ""))
            return pid

    # ================================================================== position management
    async def manage_positions_once(self) -> None:
        positions = self.db.open_positions(self.mode)
        if not positions:
            return
        now = self.clock()
        try:
            pairs = await self.dex.best_pairs([p.mint for p in positions])
        except HttpError as exc:
            log_event(log, "dexscreener_failed", logging.WARNING, error=str(exc))
            pairs = {}
        for p in positions:
            try:
                await self._manage_one(p, pairs.get(p.mint), now)
            except Exception:
                log.exception("manage_position_error", extra={"fields": {"position_id": p.id, "mint": p.mint}})
        tripped = self.risk.check_loss_limits(self.db.open_positions(self.mode))
        if tripped:
            log_event(log, "kill_switch_tripped", logging.ERROR, reason=tripped)
            await self.notify(f"KILL SWITCH TRIPPED: {tripped}. No new buys until you run reset-kill-switch. "
                              "Open positions keep being managed by the exit rules.")

    async def _manage_one(self, p: Position, pair: PairInfo | None, now: float) -> None:
        # One check at a time per position, on its current state: the 20 s loop and the live stream both land here.
        lock = self._pos_locks.setdefault(p.id, asyncio.Lock())
        async with lock:
            current = self.db.get_position(p.id)
            if current is None or current.status != "open":
                self._pos_locks.pop(p.id, None)
                return
            await self._manage_one_locked(current, pair, now)

    # ---- live trades (Helius stream): any trade on a held coin triggers its exit check within seconds
    def held_mints(self) -> set[str]:
        return {p.mint for p in self.db.open_positions(self.mode)}

    def on_trade_activity(self, mint: str) -> None:
        now = self.clock()
        if mint in self._stream_busy or now - self._stream_last.get(mint, 0.0) < self.cfg.helius.stream_min_check_sec:
            return
        self._stream_last[mint] = now
        self._stream_busy.add(mint)
        task = asyncio.get_running_loop().create_task(self._stream_check(mint))
        self._stream_tasks.add(task)
        task.add_done_callback(self._stream_tasks.discard)

    async def _stream_check(self, mint: str) -> None:
        try:
            for p in self.db.open_positions(self.mode):
                if p.mint == mint:
                    await self._manage_one(p, None, self.clock())
        except Exception:
            log.exception("stream_check_error", extra={"fields": {"mint": mint}})
        finally:
            self._stream_busy.discard(mint)

    async def _manage_one_locked(self, p: Position, pair: PairInfo | None, now: float) -> None:
        if p.tokens_remaining <= 0:
            self.db.update_position(p.id, status="closed", closed_at=now, exit_reason=p.exit_reason or "empty")
            return
        sell_route_ok, value = True, None
        try:
            q = await self.jup.quote(p.mint, SOL_MINT, p.tokens_remaining)
            value = q.out_amount
        except NoRoute:
            sell_route_ok = False
        except HttpError as exc:
            log_event(log, "exit_quote_unavailable", logging.WARNING, mint=p.mint, error=str(exc))
            return  # API trouble is not a coin emergency: try again next tick
        gain = (value / p.cost_basis_remaining - 1) * 100 if value is not None and p.cost_basis_remaining > 0 else None

        safety_failed, safety_reasons = False, []
        if now - (p.last_safety_at or 0) >= self.cfg.safety.recheck_interval_sec:
            sv = await self.safety.check(p.mint)
            if sv.error:
                self.db.update_position(p.id, last_safety_at=now - self.cfg.safety.recheck_interval_sec + 60)
            else:
                self.db.update_position(p.id, last_safety_at=now)
                if not sv.ok:
                    safety_failed, safety_reasons = True, sv.reasons

        social_score = None
        ec = self.cfg.exit
        if (ec.social_fade_exit and gain is not None and gain > 0 and self.x is not None
                and now - (p.last_social_at or 0) >= ec.social_fade_check_min * 60 and not self.x_guard.cap_hit()):
            try:
                so = await self.social_lookup(p.mint, p.symbol)
                social_score = so.score
                self.db.update_position(p.id, last_social_at=now, last_social_score=so.score)
            except (XBudgetExceeded, HttpError):
                pass

        snap = Snapshot(
            gain_pct=gain, sell_route_ok=sell_route_ok,
            liquidity_usd=pair.liquidity_usd if pair else None,
            buys_m5=pair.buys_m5 if pair else None, sells_m5=pair.sells_m5 if pair else None,
            change_m5=pair.change_m5 if pair else None,
            safety_failed=safety_failed, safety_reasons=safety_reasons, social_score=social_score,
        )
        view = PositionView(p.opened_at, p.stop_pct, p.tp_steps_done, p.peak_gain_pct, p.entry_liquidity_usd)
        decision = decide_exit(view, snap, ec, now)
        updates: dict[str, Any] = {"last_checked_at": now}
        if gain is not None:
            updates.update(last_gain_pct=gain, last_value_lamports=value, peak_gain_pct=max(p.peak_gain_pct, gain))
        else:
            updates["last_value_lamports"] = 0  # no route = worth nothing for loss accounting
        self.db.update_position(p.id, **updates)
        if decision.sell:
            log_event(log, "exit_signal", mint=p.mint, symbol=p.symbol, reason=decision.reason,
                      fraction=round(decision.sell_fraction, 3), gain_pct=round(gain, 2) if gain is not None else None)
            await self.execute_exit(p.id, decision)

    async def execute_exit(self, pid: int, decision: ExitDecision) -> bool:
        async with self.trade_lock:
            p = self.db.get_position(pid)
            if p is None or p.status != "open" or p.tokens_remaining <= 0:
                return False
            amount = p.tokens_remaining if decision.full else int(p.tokens_remaining * decision.sell_fraction)
            if not decision.full and p.tokens_remaining - amount < p.tokens_initial * 0.01:
                amount = p.tokens_remaining  # don't leave unsellable dust
            if amount <= 0:
                return False
            ec = self.cfg.exit
            slippage = ec.emergency_slippage_bps if decision.emergency else ec.slippage_bps
            urgent = decision.urgent or decision.emergency
            fill, last_error = None, None
            for attempt in range(1 + ec.sell_retries):
                try:
                    fill = await self.executor.sell(p.mint, amount, slippage)  # fresh quote/order every attempt
                    break
                except (TradeFailed, HttpError, NoRoute) as exc:
                    last_error = exc
                    log_event(log, "sell_attempt_failed", logging.WARNING, mint=p.mint, attempt=attempt + 1,
                              slippage_bps=slippage, error=str(exc))
                    if attempt < ec.sell_retries:
                        if urgent:
                            # The price is running away from us: retry quickly and accept more slippage each time.
                            slippage = min(ec.max_slippage_bps, max(ec.emergency_slippage_bps, slippage * 2))
                            await self.sleep(min(ec.retry_delay_sec, 0.5))
                        else:
                            await self.sleep(ec.retry_delay_sec * (attempt + 1))
            now = self.clock()
            if fill is None:
                self.db.update_position(pid, sell_failures=p.sell_failures + 1)
                await self.notify(f"SELL FAILED after {1 + ec.sell_retries} attempts for {p.symbol or p.mint[:8]} "
                                  f"({decision.reason}): {last_error}. Will retry next check.")
                return False

            sold = min(fill.token_amount, p.tokens_remaining)
            full_close = decision.full or amount >= p.tokens_remaining or p.tokens_remaining - sold <= 0
            cost_portion = p.cost_basis_remaining if full_close else p.cost_basis_remaining * sold // p.tokens_remaining
            net = fill.sol_lamports - fill.fee_lamports
            pnl = net - cost_portion
            updates: dict[str, Any] = {
                "tokens_remaining": 0 if full_close else p.tokens_remaining - sold,
                "cost_basis_remaining": 0 if full_close else p.cost_basis_remaining - cost_portion,
                "proceeds_lamports": p.proceeds_lamports + net,
                "realized_pnl_lamports": p.realized_pnl_lamports + pnl,
                "sell_failures": 0,
            }
            if decision.new_stop_pct is not None:
                updates["stop_pct"] = decision.new_stop_pct
            if decision.new_tp_steps_done is not None:
                updates["tp_steps_done"] = decision.new_tp_steps_done
            if full_close:
                updates.update(status="closed", closed_at=now, exit_reason=decision.reason)
            self.db.update_position(pid, **updates)
            self.db.record_trade(position_id=pid, mode=self.mode, mint=p.mint, side="sell", ts=now,
                                 sol_lamports=fill.sol_lamports, token_amount=sold, fee_lamports=fill.fee_lamports,
                                 pnl_lamports=pnl, price_impact_pct=fill.price_impact_pct, signature=fill.signature,
                                 reason=decision.reason)
            self._observe_exit(p, decision.reason, now)
            total_pnl = p.realized_pnl_lamports + pnl
            log_event(log, "sell", mint=p.mint, symbol=p.symbol, position_id=pid, reason=decision.reason,
                      tokens=sold, sol=fill.sol_lamports / SOL, pnl_sol=pnl / SOL, closed=full_close,
                      emergency=decision.emergency, signature=fill.signature)
            await self.notify(
                f"SELL {'ALL' if full_close else f'{decision.sell_fraction:.0%}'} {p.symbol or '?'}: {decision.reason}\n"
                f"got {fill.sol_lamports / SOL:.4f} SOL, PnL on this sale {pnl / SOL:+.4f} SOL"
                + (f", position total {total_pnl / SOL:+.4f} SOL" if full_close else "")
                + (f"\nhttps://solscan.io/tx/{fill.signature}" if fill.signature else "")
            )
            if full_close:
                await self.executor.after_full_exit(p.mint)
            return True

    # ================================================================== daily tasks
    async def snapshot_equity(self, now: float) -> None:
        """Hourly: SOL in the wallet + value of open positions (for the dashboard's balance chart)."""
        if now - float(self.db.get_state(f"equity_last:{self.mode}", 0)) < 3600:
            return
        try:
            wallet = await self.executor.sol_balance()
        except Exception as exc:
            log_event(log, "equity_snapshot_failed", logging.WARNING, error=type(exc).__name__)
            return
        held = sum(p.last_value_lamports if p.last_value_lamports is not None else p.cost_basis_remaining
                   for p in self.db.open_positions(self.mode))
        self.db.record_equity(ts=now, mode=self.mode, wallet_lamports=wallet, positions_lamports=held)
        self.db.set_state(f"equity_last:{self.mode}", now)

    async def daily_tasks_once(self) -> None:
        now = self.clock()
        await self.snapshot_equity(now)
        day = utc_day(now)
        hour = datetime.fromtimestamp(now, tz=timezone.utc).hour
        if hour >= self.cfg.telegram.daily_summary_hour_utc and self.db.get_state("last_summary_day") != day:
            self.db.set_state("last_summary_day", day)
            if self.notifier.enabled:
                x = self.db.x_spend_summary(day)
                await self.notify("Daily summary\n" + mode_report(self.db, self.mode, self.clock)
                                  + f"\nX data today: ${x['cost']:.2f}")

    # ================================================================== main loop
    async def _loop(self, name: str, fn: Callable[[], Awaitable[Any]], interval: float, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await fn()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception(f"{name}_error")
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    async def run(self, stop: asyncio.Event) -> None:
        resumed = self.db.open_positions(self.mode)
        log_event(log, "bot_started", mode=self.mode, open_positions=len(resumed),
                  x_provider=self.cfg.x.provider if self.x else None, x_cap_usd=self.cfg.x.daily_cap_usd)
        await self.notify(f"Bot started in {self.mode.upper()} mode, {len(resumed)} open position(s) resumed.")
        tasks = [
            asyncio.create_task(self._loop("exits", self.manage_positions_once, self.cfg.exit.check_interval_sec, stop)),
            asyncio.create_task(self._loop("scan", self.scan_once, self.cfg.discovery.interval_sec, stop)),
            asyncio.create_task(self._loop("daily", self.daily_tasks_once, 60, stop)),
        ]
        if self.research is not None and self.cfg.research.enabled:
            tasks.append(asyncio.create_task(
                self._loop("research", self.research.fetch_due_once, self.cfg.research.fetch_interval_sec, stop)))
            tasks.append(asyncio.create_task(self._loop("research_enrich", self.research.enrich_once, 60, stop)))
        if self.stream_url and self.cfg.helius.stream_exits:
            from .streams import TradeStream

            self.stream = TradeStream(self.stream_url, self.held_mints, self.on_trade_activity,
                                      ping_sec=self.cfg.helius.ping_sec)
            tasks.append(asyncio.create_task(self.stream.run(stop)))
        if self.copier is not None:
            tasks.append(asyncio.create_task(self.copier.run(stop)))
        await stop.wait()
        log_event(log, "shutdown_requested")
        async with self.trade_lock:  # never cancel in the middle of a trade
            pending = [*tasks, *self._stream_tasks]
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        log_event(log, "bot_stopped", mode=self.mode)
        await self.notify("Bot stopped.")
