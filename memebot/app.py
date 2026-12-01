"""Wires real clients together from config + secrets."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import httpx

from .clients.dexscreener import DexScreener
from .clients.helius import Helius
from .clients.jupiter import Jupiter
from .clients.rugcheck import RugCheck
from .clients.x import XSearchClient, XSpendGuard, make_x_client
from .config import Config, Secrets, check_live_gate
from .db import Database
from .engine import Bot
from .executor import LiveExecutor, PaperExecutor
from .holders import HolderAnalyzer
from .http import HttpClient
from .logutil import log_event, register_secret
from .notify import Notifier, TelegramNotifier
from .research import GeckoTerminal, ResearchTracker
from .wallet import SolanaRpc, load_keypair

log = logging.getLogger("memebot.app")


@dataclass
class Services:
    cfg: Config
    secrets: Secrets
    db: Database
    http: HttpClient
    x: XSearchClient | None
    x_guard: XSpendGuard
    dex: DexScreener
    rug: RugCheck
    jup: Jupiter
    rpc: SolanaRpc
    executor: Any
    notifier: Notifier
    research: ResearchTracker | None = None
    ai: Any = None
    holders: HolderAnalyzer | None = None
    helius: Helius | None = None
    copier: Any = None

    def bot(self) -> Bot:
        return Bot(self.cfg, self.db, x=self.x, x_guard=self.x_guard, dex=self.dex, rug=self.rug, jup=self.jup,
                   executor=self.executor, notifier=self.notifier, research=self.research, ai=self.ai,
                   holders=self.holders, stream_url=self.helius.ws_url if self.helius else None,
                   copier=self.copier)

    async def aclose(self) -> None:
        if self.ai is not None:
            await self.ai.client.close()
        await self.http.aclose()
        self.db.close()


def build_services(cfg: Config, secrets: Secrets, *, notifications: bool = True) -> Services:
    for s in (secrets.twitterapi_io_key, secrets.x_bearer_token, secrets.jupiter_api_key, secrets.telegram_bot_token,
              secrets.anthropic_api_key, secrets.helius_api_key):
        register_secret(s)
    db = Database(cfg.storage.db_path)
    http = HttpClient(cfg.http)
    if not secrets.jupiter_api_key:
        http.set_host_rate("api.jup.ag", min(0.45, cfg.http.host_rate_limits.get("api.jup.ag", 0.45)))
    guard = XSpendGuard(db, cfg.x.daily_cap_usd, cfg.x.provider)
    x = make_x_client(cfg.x.provider, http, cfg.x, guard, base_twitterapi=cfg.apis.twitterapi_io_base,
                      base_x=cfg.apis.x_official_base, twitterapi_key=secrets.twitterapi_io_key,
                      x_bearer=secrets.x_bearer_token)
    dex = DexScreener(http, cfg.apis.dexscreener_base)
    rug = RugCheck(http, cfg.apis.rugcheck_base)
    jup = Jupiter(http, cfg.apis.jupiter_base, secrets.jupiter_api_key)
    rpc = SolanaRpc(http, secrets.solana_rpc_url)
    gecko_host = httpx.URL(cfg.apis.geckoterminal_base).host
    if gecko_host not in cfg.http.host_rate_limits:
        http.set_host_rate(gecko_host, cfg.research.fetch_rate_per_sec)
    research = ResearchTracker(db, cfg, GeckoTerminal(http, cfg.apis.geckoterminal_base), dex, rug=rug)

    if cfg.mode == "live":
        check_live_gate(cfg, secrets)
        keypair = load_keypair(scrub_env=True)
        executor: Any = LiveExecutor(cfg, jup, rpc, keypair, secrets.live_confirm)
    else:
        executor = PaperExecutor(db, jup, cfg)

    notifier: Notifier = Notifier()
    if notifications and cfg.telegram.enabled and secrets.telegram_bot_token and secrets.telegram_chat_id:
        notifier = TelegramNotifier(http, secrets.telegram_bot_token, secrets.telegram_chat_id)
    ai = None
    if cfg.ai.enabled:
        if secrets.anthropic_api_key:
            from .ai import AiJudge, make_client

            ai = AiJudge(cfg.ai, make_client(secrets.anthropic_api_key, cfg.ai.timeout_sec), db)
        else:
            log_event(log, "ai_disabled_no_key", logging.WARNING)
    helius = holders = None
    if cfg.helius.enabled:
        if secrets.helius_api_key:
            helius = Helius(http, secrets.helius_api_key, cfg.apis.helius_base)
            http.set_host_rate(httpx.URL(cfg.apis.helius_base).host, cfg.helius.api_rate_per_sec)
            holders = HolderAnalyzer(cfg.helius, helius, db)
        else:
            log_event(log, "helius_disabled_no_key", logging.WARNING)
    copier = None
    if cfg.copy.enabled and helius is not None:
        from .copytrade import CopyEngine

        copier = CopyEngine(cfg, db, dex=dex, rug=rug, jup=jup, helius=helius)
    return Services(cfg, secrets, db, http, x, guard, dex, rug, jup, rpc, executor, notifier, research,
                    ai=ai, holders=holders, helius=helius, copier=copier)
