"""Wallet: key loading (env only), transaction signing, Solana RPC helpers.

The private key is read only from SOLANA_PRIVATE_KEY, registered for log redaction,
and never printed, logged, or included in an exception message.
"""

from __future__ import annotations

import base64
import json
import os
from typing import Any, Mapping

from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import Message, to_bytes_versioned
from solders.pubkey import Pubkey
from solders.signature import Signature
from solders.transaction import Transaction, VersionedTransaction

from .http import HttpClient
from .logutil import register_secret
from .mints import b58decode


class WalletError(Exception):
    pass


class RpcError(Exception):
    pass


def keypair_from_secret(secret: str) -> Keypair:
    s = (secret or "").strip()
    try:
        if s.startswith("["):
            raw = bytes(json.loads(s))
        else:
            raw = b58decode(s)
        if len(raw) == 64:
            kp = Keypair.from_bytes(raw)
        elif len(raw) == 32:
            kp = Keypair.from_seed(raw)
        else:
            raise ValueError
    except Exception:
        # Deliberately no detail: the message must never echo any part of the key.
        raise WalletError("SOLANA_PRIVATE_KEY is not a valid base58 or JSON-array Solana secret key") from None
    return kp


def load_keypair(env: Mapping[str, str] | None = None, scrub_env: bool = False) -> Keypair:
    env = os.environ if env is None else env
    secret = env.get("SOLANA_PRIVATE_KEY", "")
    if not secret.strip():
        raise WalletError("SOLANA_PRIVATE_KEY is not set")
    register_secret(secret.strip())
    kp = keypair_from_secret(secret)
    if scrub_env and env is os.environ:
        os.environ.pop("SOLANA_PRIVATE_KEY", None)  # keep it out of child processes / crash dumps
    return kp


def generate_wallet() -> tuple[str, str]:
    kp = Keypair()
    return str(kp.pubkey()), str(kp)  # str(Keypair) is the base58 64-byte secret key


def sign_transaction_b64(tx_b64: str, keypair: Keypair) -> str:
    """Add our signature to a (possibly multi-signer) versioned transaction.

    Our signature goes at our pubkey's index among the required signers; signatures
    from other parties (e.g. a JupiterZ market maker or gasless fee payer) are left
    untouched so they can be added by Jupiter during /execute.
    """
    try:
        tx = VersionedTransaction.from_bytes(base64.b64decode(tx_b64))
    except Exception as exc:
        raise WalletError(f"could not decode swap transaction: {type(exc).__name__}") from None
    msg = tx.message
    n_signers = msg.header.num_required_signatures
    signers = list(msg.account_keys)[:n_signers]
    me = keypair.pubkey()
    if me not in signers:
        raise WalletError("our wallet is not a required signer of this transaction")
    idx = signers.index(me)
    sigs = list(tx.signatures)
    while len(sigs) < n_signers:
        sigs.append(Signature.default())
    sigs[idx] = keypair.sign_message(to_bytes_versioned(msg))
    signed = VersionedTransaction.populate(msg, sigs)
    return base64.b64encode(bytes(signed)).decode()


class SolanaRpc:
    def __init__(self, http: HttpClient, url: str):
        self.http = http
        self.url = url
        register_secret(url if ("api-key" in url or "apikey" in url or "token" in url) else None)

    async def call(self, method: str, params: list[Any]) -> Any:
        data = await self.http.post_json(self.url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                                         label=f"rpc {method}")
        if not isinstance(data, dict):
            raise RpcError(f"{method}: bad response")
        if data.get("error"):
            err = data["error"]
            raise RpcError(f"{method}: {err.get('message') if isinstance(err, dict) else err}")
        return data.get("result")

    async def get_balance(self, pubkey: str) -> int:
        res = await self.call("getBalance", [pubkey, {"commitment": "confirmed"}])
        value = res.get("value") if isinstance(res, dict) else None
        if not isinstance(value, int):
            raise RpcError("getBalance: missing value")
        return value

    async def token_accounts(self, owner: str, mint: str) -> list[dict[str, Any]]:
        res = await self.call("getTokenAccountsByOwner",
                              [owner, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
        out = []
        for acc in (res or {}).get("value", []) if isinstance(res, dict) else []:
            try:
                info = acc["account"]["data"]["parsed"]["info"]
                out.append({"pubkey": acc["pubkey"], "program": acc["account"]["owner"],
                            "amount": int(info["tokenAmount"]["amount"]),
                            "lamports": int(acc["account"].get("lamports") or 0)})
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
        return out

    async def get_token_balance(self, owner: str, mint: str) -> int:
        return sum(a["amount"] for a in await self.token_accounts(owner, mint))

    async def token_account_lamports(self, owner: str, mint: str) -> int:
        """SOL (rent) parked in our token accounts for `mint`; it comes back when they are closed."""
        return sum(a["lamports"] for a in await self.token_accounts(owner, mint))

    async def close_empty_token_accounts(self, keypair: Keypair, mint: str) -> int:
        """Reclaim the ~0.002 SOL rent held by empty token accounts for `mint`. Best effort."""
        owner = keypair.pubkey()
        empties = [a for a in await self.token_accounts(str(owner), mint) if a["amount"] == 0]
        if not empties:
            return 0
        res = await self.call("getLatestBlockhash", [{"commitment": "confirmed"}])
        blockhash = Hash.from_string(res["value"]["blockhash"])
        ixs = [
            Instruction(
                Pubkey.from_string(a["program"]),
                bytes([9]),  # SPL Token / Token-2022 CloseAccount
                [AccountMeta(Pubkey.from_string(a["pubkey"]), False, True), AccountMeta(owner, False, True),
                 AccountMeta(owner, True, False)],
            )
            for a in empties
        ]
        msg = Message.new_with_blockhash(ixs, owner, blockhash)
        tx = Transaction([keypair], msg, blockhash)
        await self.call("sendTransaction", [base64.b64encode(bytes(tx)).decode(),
                                            {"encoding": "base64", "preflightCommitment": "confirmed"}])
        return len(empties)
