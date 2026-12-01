"""Helius (paid Solana data): who first funded a wallet, and the websocket URL for live transactions.

Docs: https://www.helius.dev/docs/wallet-api/funded-by and /docs/rpc/websocket/transaction-subscribe.
The API key travels in a header for HTTP calls; the websocket URL carries it, so never log that URL.
"""

from __future__ import annotations

from typing import Any

from ..http import HttpClient, HttpError


class Helius:
    def __init__(self, http: HttpClient, api_key: str, api_base: str = "https://api.helius.xyz",
                 ws_base: str = "wss://mainnet.helius-rpc.com", rpc_base: str = "https://mainnet.helius-rpc.com"):
        self.http = http
        self.key = api_key
        self.api = api_base.rstrip("/")
        self.ws_base = ws_base.rstrip("/")
        self.rpc_base = rpc_base.rstrip("/")

    async def transaction_history(self, address: str, *, time_gte: int, time_lte: int, limit: int = 100,
                                  pagination_token: str | None = None) -> dict[str, Any]:
        """Parsed transactions touching `address` (oldest first) within [time_gte, time_lte] (unix seconds).
        Returns {"data": [...], "paginationToken": ...}; 10 credits per call."""
        body: dict[str, Any] = {"address": address, "limit": limit, "sortOrder": "asc",
                                "time": {"gte": int(time_gte), "lte": int(time_lte)}}
        if pagination_token:
            body["paginationToken"] = pagination_token
        data = await self.http.post_json(f"{self.rpc_base}/v1/parsed-events/transaction-history",
                                         params={"api-key": self.key}, json=body, label="helius history")
        if not isinstance(data, dict):
            raise HttpError("helius history", 200, message="helius history: unexpected response shape")
        return data

    @property
    def ws_url(self) -> str:
        return f"{self.ws_base}/?api-key={self.key}"

    async def funded_by(self, wallet: str) -> dict[str, Any]:
        """The wallet's first funding transfer: funder, funderName, funderType, amount, timestamp, ...
        Returns {} when the wallet never received SOL (Helius answers 404)."""
        try:
            data = await self.http.get_json(f"{self.api}/v1/wallet/{wallet}/funded-by",
                                            headers={"X-Api-Key": self.key}, label="helius funded-by")
        except HttpError as exc:
            if exc.status == 404:
                return {}
            raise
        if not isinstance(data, dict):
            raise HttpError("helius funded-by", 200, message="helius funded-by: unexpected response shape")
        return data
