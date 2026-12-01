"""RugCheck (free): full token risk report."""

from __future__ import annotations

from typing import Any

from ..http import HttpClient, HttpError


class RugCheck:
    def __init__(self, http: HttpClient, base_url: str = "https://api.rugcheck.xyz"):
        self.http = http
        self.base = base_url.rstrip("/")

    async def report(self, mint: str) -> dict[str, Any]:
        data = await self.http.get_json(f"{self.base}/v1/tokens/{mint}/report", label="rugcheck report")
        if not isinstance(data, dict):
            raise HttpError("rugcheck report", 200, message="rugcheck report: unexpected response shape")
        return data
