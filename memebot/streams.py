"""Live trades on held coins (Helius transactionSubscribe).

The normal exit check runs every 20 seconds, and TWORBIT crashed in between two checks. With this stream,
any transaction that touches a held coin wakes the exit check right away (rate-limited per coin by the
engine), so a dump is seen within seconds. The stream only *triggers* checks: every decision still comes from
a real Jupiter sell quote, exactly like the 20-second loop, which keeps running as a backstop.

Reconnects with backoff; a broken stream just means the 20-second checks carry on alone.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Callable, Iterable

from .logutil import log_event

log = logging.getLogger(__name__)


def subscribe_request(req_id: int, mint: str) -> str:
    return json.dumps({
        "jsonrpc": "2.0", "id": req_id, "method": "transactionSubscribe",
        "params": [
            {"accountInclude": [mint], "vote": False, "failed": False},
            {"commitment": "processed", "encoding": "jsonParsed", "transactionDetails": "signatures",
             "showRewards": False, "maxSupportedTransactionVersion": 0},
        ],
    })


def unsubscribe_request(req_id: int, sub_id: int) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": req_id, "method": "transactionUnsubscribe", "params": [sub_id]})


class TradeStream:
    def __init__(self, url: str, wanted: Callable[[], Iterable[str]], on_activity: Callable[[str], None], *,
                 ping_sec: float = 30, connect: Any = None, sleep: Callable[[float], Any] = asyncio.sleep):
        self.url = url  # contains the API key: never log it
        self.wanted = wanted
        self.on_activity = on_activity
        self.ping_sec = ping_sec
        self._connect = connect
        self._sleep = sleep
        self._next_id = 1
        self._subs: dict[int, str] = {}  # subscription id -> mint
        self._by_mint: dict[str, int] = {}
        self._pending: dict[int, str] = {}  # request id -> mint awaiting its subscription id
        self.connected = False

    def _rid(self) -> int:
        self._next_id += 1
        return self._next_id

    async def _sync(self, ws: Any) -> None:
        want = set(self.wanted())
        have = set(self._by_mint) | set(self._pending.values())
        for mint in want - have:
            rid = self._rid()
            self._pending[rid] = mint
            await ws.send(subscribe_request(rid, mint))
        for mint in set(self._by_mint) - want:
            sub = self._by_mint.pop(mint)
            self._subs.pop(sub, None)
            await ws.send(unsubscribe_request(self._rid(), sub))

    def handle(self, raw: Any) -> None:
        try:
            msg = json.loads(raw)
        except (TypeError, ValueError):
            return
        if not isinstance(msg, dict):
            return
        if "id" in msg and msg.get("id") in self._pending:
            mint = self._pending.pop(msg["id"])
            if isinstance(msg.get("result"), int):
                self._subs[msg["result"]] = mint
                self._by_mint[mint] = msg["result"]
            else:
                log_event(log, "stream_subscribe_failed", logging.WARNING, mint=mint,
                          error=str(msg.get("error"))[:200])
            return
        if msg.get("method") == "transactionNotification":
            sub = (msg.get("params") or {}).get("subscription")
            mint = self._subs.get(sub)
            if mint:
                self.on_activity(mint)

    async def run(self, stop: asyncio.Event) -> None:
        connect = self._connect
        if connect is None:
            from websockets.asyncio.client import connect  # imported lazily: only needed when the stream is on
        backoff = 1.0
        while not stop.is_set():
            try:
                async with connect(self.url, ping_interval=self.ping_sec, ping_timeout=self.ping_sec,
                                   open_timeout=20, close_timeout=5) as ws:
                    self._subs.clear()
                    self._by_mint.clear()
                    self._pending.clear()
                    self.connected = True
                    log_event(log, "stream_connected")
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
            except Exception as exc:  # network, server close, bad key: log without the URL, retry later
                self.connected = False
                log_event(log, "stream_disconnected", logging.WARNING, error=type(exc).__name__,
                          retry_in_sec=round(backoff, 1))
                try:
                    await asyncio.wait_for(stop.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2, 60.0)
        self.connected = False
