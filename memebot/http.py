"""Async HTTP client: timeouts, retries with backoff on 429/5xx, per-host rate limits.

URLs, query strings and headers are never logged (they can carry API keys or the
Telegram bot token); callers pass a short `label` for log lines instead.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any, Awaitable, Callable

import httpx

from .config import HttpConfig
from .logutil import log_event

log = logging.getLogger("memebot.http")


class HttpError(Exception):
    def __init__(self, label: str, status: int | None, body: str = "", message: str = ""):
        self.label = label
        self.status = status
        self.body = body
        super().__init__(message or f"{label}: HTTP {status}")


class RateLimiter:
    """Spaces requests to one host at most `rate_per_sec` apart."""

    def __init__(self, rate_per_sec: float, clock: Callable[[], float] = time.monotonic):
        self.interval = 1.0 / rate_per_sec if rate_per_sec > 0 else 0.0
        self._next = 0.0
        self._lock = asyncio.Lock()
        self._clock = clock

    async def acquire(self) -> None:
        if self.interval <= 0:
            return
        async with self._lock:
            now = self._clock()
            wait = self._next - now
            if wait > 0:
                await asyncio.sleep(wait)
                now = self._clock()
            self._next = max(now, self._next) + self.interval


def _retry_after_seconds(resp: httpx.Response) -> float | None:
    value = resp.headers.get("retry-after")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


class HttpClient:
    def __init__(
        self,
        cfg: HttpConfig,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.cfg = cfg
        self._sleep = sleep
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(cfg.timeout_sec, connect=cfg.connect_timeout_sec),
            transport=transport,
            headers={"User-Agent": "memebot/1.0", "Accept": "application/json"},
            follow_redirects=True,
        )
        self._limiters: dict[str, RateLimiter] = {}

    def set_host_rate(self, host: str, rate_per_sec: float) -> None:
        self._limiters[host] = RateLimiter(rate_per_sec)

    def _limiter(self, host: str) -> RateLimiter:
        if host not in self._limiters:
            rate = self.cfg.host_rate_limits.get(host, self.cfg.default_rate_per_sec)
            self._limiters[host] = RateLimiter(rate)
        return self._limiters[host]

    def _backoff(self, attempt: int) -> float:
        delay = min(self.cfg.backoff_max_sec, self.cfg.backoff_base_sec * (2**attempt))
        return delay * (0.75 + random.random() * 0.5)

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
        retries: int | None = None,
        label: str | None = None,
    ) -> httpx.Response:
        host = httpx.URL(url).host
        label = label or host
        max_retries = self.cfg.max_retries if retries is None else retries
        host_timeout = self.cfg.host_timeouts_sec.get(host)
        timeout = (httpx.Timeout(host_timeout, connect=self.cfg.connect_timeout_sec) if host_timeout
                   else httpx.USE_CLIENT_DEFAULT)
        attempt = 0
        while True:
            await self._limiter(host).acquire()
            try:
                resp = await self._client.request(method, url, params=params, json=json, headers=headers,
                                                  timeout=timeout)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt >= max_retries:
                    raise HttpError(label, None, message=f"{label}: {type(exc).__name__}") from None
                delay = self._backoff(attempt)
                log_event(log, "http_retry", logging.WARNING, api=label, error=type(exc).__name__,
                          attempt=attempt + 1, delay=round(delay, 2))
                await self._sleep(delay)
                attempt += 1
                continue

            status = resp.status_code
            if status == 429 or status >= 500:
                if attempt >= max_retries:
                    raise HttpError(label, status, resp.text[:500])
                delay = _retry_after_seconds(resp)
                delay = min(self.cfg.backoff_max_sec, delay) if delay is not None else self._backoff(attempt)
                log_event(log, "http_retry", logging.WARNING, api=label, status=status,
                          attempt=attempt + 1, delay=round(delay, 2))
                await self._sleep(delay)
                attempt += 1
                continue
            if status >= 400:
                raise HttpError(label, status, resp.text[:500])
            return resp

    async def get_json(self, url: str, **kwargs: Any) -> Any:
        resp = await self.request("GET", url, **kwargs)
        return self._decode(resp, kwargs.get("label") or httpx.URL(url).host)

    async def post_json(self, url: str, **kwargs: Any) -> Any:
        resp = await self.request("POST", url, **kwargs)
        return self._decode(resp, kwargs.get("label") or httpx.URL(url).host)

    @staticmethod
    def _decode(resp: httpx.Response, label: str) -> Any:
        try:
            return resp.json()
        except ValueError:
            raise HttpError(label, resp.status_code, resp.text[:200], f"{label}: response was not JSON") from None

    async def aclose(self) -> None:
        await self._client.aclose()
