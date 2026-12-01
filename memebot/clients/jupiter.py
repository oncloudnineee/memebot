"""Jupiter Swap API V2: GET /order (quote, or quote + transaction with a taker), POST /execute."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..http import HttpClient, HttpError


class NoRoute(Exception):
    """Jupiter could not route this swap (no liquidity / untradeable)."""


class OrderError(Exception):
    def __init__(self, code: Any, message: str):
        self.code = code
        super().__init__(f"order could not be built (code {code}): {message}")


def _int(v: Any) -> int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        try:
            return int(v)
        except ValueError:
            return None
    return None


@dataclass
class Quote:
    input_mint: str
    output_mint: str
    in_amount: int
    out_amount: int
    other_amount_threshold: int | None
    price_impact_pct: float | None  # absolute, in percent (1.5 = 1.5%)
    slippage_bps: int | None
    request_id: str | None
    transaction: str | None
    router: str | None
    gasless: bool
    raw: dict[str, Any] = field(repr=False, default_factory=dict)


@dataclass
class ExecuteResult:
    status: str
    signature: str | None
    code: int | None
    error: str | None
    input_amount: int | None  # amount deducted from the wallet
    output_amount: int | None  # amount that arrived in the wallet
    raw: dict[str, Any] = field(repr=False, default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == "Success"


def parse_price_impact(d: dict[str, Any]) -> float | None:
    v = d.get("priceImpact")  # percentage points, e.g. -0.1 = -0.1%
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return abs(float(v))
    v = d.get("priceImpactPct")  # deprecated: decimal fraction as a string
    if isinstance(v, (str, int, float)) and not isinstance(v, bool):
        try:
            return abs(float(v)) * 100.0
        except ValueError:
            return None
    return None


def parse_quote(d: Any) -> Quote:
    if not isinstance(d, dict):
        raise NoRoute("unexpected order response")
    in_amt, out_amt = _int(d.get("inAmount")), _int(d.get("outAmount"))
    if out_amt is None or in_amt is None or out_amt <= 0:
        msg = d.get("errorMessage") or d.get("error") or "no route"
        raise NoRoute(str(msg))
    return Quote(
        input_mint=str(d.get("inputMint") or ""),
        output_mint=str(d.get("outputMint") or ""),
        in_amount=in_amt,
        out_amount=out_amt,
        other_amount_threshold=_int(d.get("otherAmountThreshold")),
        price_impact_pct=parse_price_impact(d),
        slippage_bps=_int(d.get("slippageBps")) if not isinstance(d.get("slippageBps"), float) else int(d["slippageBps"]),
        request_id=d.get("requestId") if isinstance(d.get("requestId"), str) else None,
        transaction=d.get("transaction") if isinstance(d.get("transaction"), str) else None,
        router=d.get("router") if isinstance(d.get("router"), str) else None,
        gasless=bool(d.get("gasless")),
        raw=d,
    )


def parse_execute(d: Any) -> ExecuteResult:
    if not isinstance(d, dict):
        return ExecuteResult("Failed", None, None, "unexpected execute response", None, None, {})
    return ExecuteResult(
        status=str(d.get("status") or "Failed"),
        signature=d.get("signature") if isinstance(d.get("signature"), str) else None,
        code=_int(d.get("code")) if not isinstance(d.get("code"), float) else int(d["code"]),
        error=d.get("error") if isinstance(d.get("error"), str) else None,
        input_amount=_int(d.get("totalInputAmount")) or _int(d.get("inputAmountResult")),
        output_amount=_int(d.get("totalOutputAmount")) or _int(d.get("outputAmountResult")),
        raw=d,
    )


class Jupiter:
    def __init__(self, http: HttpClient, base_url: str = "https://api.jup.ag/swap/v2", api_key: str | None = None):
        self.http = http
        self.base = base_url.rstrip("/")
        self.headers = {"x-api-key": api_key} if api_key else {}

    async def _order(self, params: dict[str, Any]) -> Quote:
        try:
            data = await self.http.get_json(f"{self.base}/order", params=params, headers=self.headers,
                                            label="jupiter order")
        except HttpError as exc:
            if exc.status in (400, 404, 422):
                raise NoRoute(exc.body[:200] or f"HTTP {exc.status}") from None
            raise
        return parse_quote(data)

    async def quote(self, input_mint: str, output_mint: str, amount: int, slippage_bps: int | None = None) -> Quote:
        """Quote only (no taker, no transaction). Used for paper trading, price checks and honeypot tests."""
        if amount <= 0:
            raise NoRoute("amount must be > 0")
        params: dict[str, Any] = {"inputMint": input_mint, "outputMint": output_mint, "amount": str(amount)}
        if slippage_bps is not None:
            params["slippageBps"] = int(slippage_bps)
        return await self._order(params)

    async def order(self, input_mint: str, output_mint: str, amount: int, taker: str, slippage_bps: int) -> Quote:
        params = {"inputMint": input_mint, "outputMint": output_mint, "amount": str(amount), "taker": taker,
                  "slippageBps": int(slippage_bps)}
        q = await self._order(params)
        if not q.transaction or not q.request_id:
            raise OrderError(q.raw.get("errorCode"), str(q.raw.get("errorMessage") or q.raw.get("error") or "empty transaction"))
        return q

    async def execute(self, signed_transaction_b64: str, request_id: str) -> ExecuteResult:
        # No automatic HTTP retry: re-sending is undocumented, so callers reconcile balances instead.
        data = await self.http.post_json(
            f"{self.base}/execute",
            json={"signedTransaction": signed_transaction_b64, "requestId": request_id},
            headers=self.headers, retries=0, label="jupiter execute",
        )
        return parse_execute(data)
