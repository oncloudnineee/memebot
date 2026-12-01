"""SQLite storage: positions, trades, signals, X spend, confirmations and bot state.

All money is stored as integers: lamports for SOL, atomic units for tokens.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS positions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  mode TEXT NOT NULL,
  mint TEXT NOT NULL,
  symbol TEXT,
  status TEXT NOT NULL DEFAULT 'open',
  opened_at REAL NOT NULL,
  closed_at REAL,
  entry_sol_lamports INTEGER NOT NULL,
  entry_fee_lamports INTEGER NOT NULL DEFAULT 0,
  tokens_initial INTEGER NOT NULL,
  tokens_remaining INTEGER NOT NULL,
  cost_basis_remaining INTEGER NOT NULL,
  proceeds_lamports INTEGER NOT NULL DEFAULT 0,
  realized_pnl_lamports INTEGER NOT NULL DEFAULT 0,
  peak_gain_pct REAL NOT NULL DEFAULT 0,
  tp_steps_done INTEGER NOT NULL DEFAULT 0,
  stop_pct REAL NOT NULL,
  entry_liquidity_usd REAL,
  entry_social REAL,
  entry_market REAL,
  entry_combined REAL,
  last_gain_pct REAL,
  last_value_lamports INTEGER,
  last_checked_at REAL,
  last_safety_at REAL,
  last_social_at REAL,
  last_social_score REAL,
  sell_failures INTEGER NOT NULL DEFAULT 0,
  exit_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_positions_mode_status ON positions(mode, status);
CREATE INDEX IF NOT EXISTS idx_positions_mint ON positions(mint);

CREATE TABLE IF NOT EXISTS trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  position_id INTEGER,
  mode TEXT NOT NULL,
  mint TEXT NOT NULL,
  side TEXT NOT NULL,
  ts REAL NOT NULL,
  sol_lamports INTEGER NOT NULL,
  token_amount INTEGER NOT NULL,
  fee_lamports INTEGER NOT NULL DEFAULT 0,
  pnl_lamports INTEGER,
  price_impact_pct REAL,
  signature TEXT,
  reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_trades_mode_ts ON trades(mode, ts);

CREATE TABLE IF NOT EXISTS signals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  scan_id INTEGER,
  mint TEXT NOT NULL,
  symbol TEXT,
  stage TEXT NOT NULL,
  passed INTEGER NOT NULL,
  social REAL,
  market REAL,
  combined REAL,
  reasons TEXT
);
CREATE INDEX IF NOT EXISTS idx_signals_mint_ts ON signals(mint, ts);

CREATE TABLE IF NOT EXISTS x_spend (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  day TEXT NOT NULL,
  provider TEXT NOT NULL,
  purpose TEXT,
  requests INTEGER NOT NULL,
  posts INTEGER NOT NULL,
  users INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_x_spend_day ON x_spend(day);

CREATE TABLE IF NOT EXISTS api_spend (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  day TEXT NOT NULL,
  service TEXT NOT NULL,
  purpose TEXT,
  units INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL NOT NULL DEFAULT 0,
  note TEXT
);
CREATE INDEX IF NOT EXISTS idx_api_spend_day ON api_spend(day, service);

CREATE TABLE IF NOT EXISTS wallet_funders (
  wallet TEXT PRIMARY KEY,
  funder TEXT,
  funder_name TEXT,
  funder_type TEXT,
  funded_at REAL,
  amount REAL,
  fetched_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS copy_wallets (
  wallet TEXT PRIMARY KEY,
  winners INTEGER NOT NULL DEFAULT 0,
  losers INTEGER NOT NULL DEFAULT 0,
  score REAL NOT NULL DEFAULT 0,
  source TEXT NOT NULL DEFAULT 'mined',
  active INTEGER NOT NULL DEFAULT 1,
  mined_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS copy_links (
  position_id INTEGER PRIMARY KEY,
  wallet TEXT NOT NULL,
  mint TEXT NOT NULL,
  ts REAL NOT NULL,
  source_tokens INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_copy_links_wallet ON copy_links(wallet, mint);

CREATE TABLE IF NOT EXISTS confirmations (
  mint TEXT PRIMARY KEY,
  count INTEGER NOT NULL,
  last_scan_id INTEGER NOT NULL,
  last_ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- Research: coins the bot looked at (kind=candidate) and every sell (kind=exit), followed for 24 h.
CREATE TABLE IF NOT EXISTS observations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  mode TEXT NOT NULL,
  ts REAL NOT NULL,
  mint TEXT NOT NULL,
  symbol TEXT,
  pool TEXT,
  stage TEXT NOT NULL,
  passed INTEGER,
  reasons TEXT,
  price_usd REAL,
  social REAL,
  market REAL,
  combined REAL,
  ref_id INTEGER,
  status TEXT NOT NULL DEFAULT 'pending',
  fetch_attempts INTEGER NOT NULL DEFAULT 0,
  note TEXT,
  ref_price REAL,
  peak_pct REAL,
  trough_pct REAL,
  ret_1h REAL,
  ret_6h REAL,
  ret_24h REAL,
  sim_pct REAL,
  sim_reason TEXT,
  features TEXT,
  enriched INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_obs_status_ts ON observations(status, ts);

-- 24 h of price candles per completed observation (zlib-compressed JSON), for the strategy lab.
CREATE TABLE IF NOT EXISTS obs_candles (
  observation_id INTEGER PRIMARY KEY,
  data BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_obs_mint_kind_stage ON observations(mint, kind, stage, ts);

-- Hourly wallet value (SOL in the wallet + value of open positions), for the dashboard.
CREATE TABLE IF NOT EXISTS equity (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  mode TEXT NOT NULL,
  wallet_lamports INTEGER NOT NULL,
  positions_lamports INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_equity_mode_ts ON equity(mode, ts);
"""

OBSERVATION_COLUMNS = frozenset({
    "kind", "mode", "ts", "mint", "symbol", "pool", "stage", "passed", "reasons", "price_usd", "social", "market",
    "combined", "ref_id", "status", "fetch_attempts", "note", "ref_price", "peak_pct", "trough_pct", "ret_1h",
    "ret_6h", "ret_24h", "sim_pct", "sim_reason", "features", "enriched",
})
# Columns added after the first release, so existing databases are upgraded in place.
_OBSERVATION_MIGRATIONS = (("features", "TEXT"), ("enriched", "INTEGER NOT NULL DEFAULT 0"))


def utc_day(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def utc_day_start(ts: float) -> float:
    d = datetime.fromtimestamp(ts, tz=timezone.utc)
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp()


@dataclass
class Position:
    id: int
    mode: str
    mint: str
    symbol: str | None
    status: str
    opened_at: float
    closed_at: float | None
    entry_sol_lamports: int
    entry_fee_lamports: int
    tokens_initial: int
    tokens_remaining: int
    cost_basis_remaining: int
    proceeds_lamports: int
    realized_pnl_lamports: int
    peak_gain_pct: float
    tp_steps_done: int
    stop_pct: float
    entry_liquidity_usd: float | None
    entry_social: float | None
    entry_market: float | None
    entry_combined: float | None
    last_gain_pct: float | None
    last_value_lamports: int | None
    last_checked_at: float | None
    last_safety_at: float | None
    last_social_at: float | None
    last_social_score: float | None
    sell_failures: int
    exit_reason: str | None

    @property
    def entry_cost_lamports(self) -> int:
        return self.entry_sol_lamports + self.entry_fee_lamports


class Database:
    def __init__(self, path: str, clock=time.time):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self.clock = clock
        with self._lock:
            if path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._migrate()
            self._conn.executescript(SCHEMA)

    def _migrate(self) -> None:
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(observations)")}
        if cols:  # the table exists (new databases get every column from SCHEMA)
            for name, ddl in _OBSERVATION_MIGRATIONS:
                if name not in cols:
                    self._conn.execute(f"ALTER TABLE observations ADD COLUMN {name} {ddl}")

    def close(self) -> None:
        self._conn.close()

    # ----------------------------------------------------------------- helpers
    def _exec(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, tuple(params))

    def _one(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchone()

    def _all(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchall()

    # ----------------------------------------------------------------- state
    def get_state(self, key: str, default: Any = None) -> Any:
        row = self._one("SELECT value FROM state WHERE key=?", (key,))
        return json.loads(row["value"]) if row else default

    def set_state(self, key: str, value: Any) -> None:
        self._exec(
            "INSERT INTO state(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
        )

    def delete_state(self, key: str) -> None:
        self._exec("DELETE FROM state WHERE key=?", (key,))

    def next_scan_id(self) -> int:
        with self._lock:
            n = int(self.get_state("scan_id", 0)) + 1
            self.set_state("scan_id", n)
            return n

    # ----------------------------------------------------------------- positions
    def open_position(
        self, *, mode: str, mint: str, symbol: str | None, opened_at: float, entry_sol_lamports: int,
        entry_fee_lamports: int, tokens: int, stop_pct: float, entry_liquidity_usd: float | None,
        entry_social: float | None, entry_market: float | None, entry_combined: float | None,
    ) -> int:
        cur = self._exec(
            """INSERT INTO positions(mode, mint, symbol, status, opened_at, entry_sol_lamports,
               entry_fee_lamports, tokens_initial, tokens_remaining, cost_basis_remaining, stop_pct,
               entry_liquidity_usd, entry_social, entry_market, entry_combined, last_safety_at,
               last_social_at, last_social_score, last_value_lamports, last_gain_pct)
               VALUES(?,?,?,'open',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)""",
            (mode, mint, symbol, opened_at, entry_sol_lamports, entry_fee_lamports, tokens, tokens,
             entry_sol_lamports + entry_fee_lamports, stop_pct, entry_liquidity_usd, entry_social,
             entry_market, entry_combined, opened_at, opened_at, entry_social,
             entry_sol_lamports + entry_fee_lamports),
        )
        return int(cur.lastrowid)

    def get_position(self, pid: int) -> Position | None:
        row = self._one("SELECT * FROM positions WHERE id=?", (pid,))
        return Position(**dict(row)) if row else None

    def open_positions(self, mode: str) -> list[Position]:
        rows = self._all("SELECT * FROM positions WHERE mode=? AND status='open' ORDER BY id", (mode,))
        return [Position(**dict(r)) for r in rows]

    def closed_positions(self, mode: str | None = None) -> list[Position]:
        if mode:
            rows = self._all("SELECT * FROM positions WHERE mode=? AND status='closed' ORDER BY id", (mode,))
        else:
            rows = self._all("SELECT * FROM positions WHERE status='closed' ORDER BY id")
        return [Position(**dict(r)) for r in rows]

    _UPDATABLE = {
        "tokens_remaining", "cost_basis_remaining", "proceeds_lamports", "realized_pnl_lamports",
        "peak_gain_pct", "tp_steps_done", "stop_pct", "last_gain_pct", "last_value_lamports",
        "last_checked_at", "last_safety_at", "last_social_at", "last_social_score", "sell_failures",
        "exit_reason", "status", "closed_at", "symbol",
    }

    def update_position(self, pid: int, **values: Any) -> None:
        bad = set(values) - self._UPDATABLE
        if bad:
            raise ValueError(f"cannot update position fields: {bad}")
        if not values:
            return
        cols = ", ".join(f"{k}=?" for k in values)
        self._exec(f"UPDATE positions SET {cols} WHERE id=?", (*values.values(), pid))

    def holds(self, mode: str, mint: str) -> bool:
        return self._one("SELECT 1 FROM positions WHERE mode=? AND mint=? AND status='open'", (mode, mint)) is not None

    def last_exit_time(self, mode: str, mint: str) -> float | None:
        row = self._one("SELECT MAX(closed_at) AS t FROM positions WHERE mode=? AND mint=? AND status='closed'",
                        (mode, mint))
        return row["t"] if row and row["t"] is not None else None

    # ----------------------------------------------------------------- trades
    def record_trade(
        self, *, position_id: int | None, mode: str, mint: str, side: str, ts: float, sol_lamports: int,
        token_amount: int, fee_lamports: int = 0, pnl_lamports: int | None = None,
        price_impact_pct: float | None = None, signature: str | None = None, reason: str | None = None,
    ) -> int:
        cur = self._exec(
            """INSERT INTO trades(position_id, mode, mint, side, ts, sol_lamports, token_amount, fee_lamports,
               pnl_lamports, price_impact_pct, signature, reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (position_id, mode, mint, side, ts, sol_lamports, token_amount, fee_lamports, pnl_lamports,
             price_impact_pct, signature, reason),
        )
        return int(cur.lastrowid)

    def trades(self, mode: str | None = None) -> list[sqlite3.Row]:
        if mode:
            return self._all("SELECT * FROM trades WHERE mode=? ORDER BY id", (mode,))
        return self._all("SELECT * FROM trades ORDER BY id")

    def buy_spend_since(self, mode: str, since_ts: float) -> int:
        row = self._one(
            "SELECT COALESCE(SUM(sol_lamports + fee_lamports), 0) AS s FROM trades WHERE mode=? AND side='buy' AND ts>=?",
            (mode, since_ts),
        )
        return int(row["s"])

    def realized_pnl_since(self, mode: str, since_ts: float) -> int:
        row = self._one(
            "SELECT COALESCE(SUM(pnl_lamports), 0) AS s FROM trades WHERE mode=? AND side='sell' AND ts>=?",
            (mode, since_ts),
        )
        return int(row["s"])

    def realized_pnl_total(self, mode: str) -> int:
        return self.realized_pnl_since(mode, 0)

    # ----------------------------------------------------------------- signals
    def record_signal(
        self, *, ts: float, scan_id: int | None, mint: str, symbol: str | None, stage: str, passed: bool,
        social: float | None = None, market: float | None = None, combined: float | None = None,
        reasons: list[str] | None = None,
    ) -> None:
        self._exec(
            """INSERT INTO signals(ts, scan_id, mint, symbol, stage, passed, social, market, combined, reasons)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (ts, scan_id, mint, symbol, stage, int(passed), social, market, combined, json.dumps(reasons or [])),
        )

    def signals_count_since(self, since_ts: float) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM signals WHERE ts>=?", (since_ts,))
        return int(row["n"])

    # ----------------------------------------------------------------- confirmations
    def get_confirmation(self, mint: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM confirmations WHERE mint=?", (mint,))

    def set_confirmation(self, mint: str, count: int, scan_id: int, ts: float) -> None:
        self._exec(
            """INSERT INTO confirmations(mint, count, last_scan_id, last_ts) VALUES(?,?,?,?)
               ON CONFLICT(mint) DO UPDATE SET count=excluded.count, last_scan_id=excluded.last_scan_id,
               last_ts=excluded.last_ts""",
            (mint, count, scan_id, ts),
        )

    def clear_confirmation(self, mint: str) -> None:
        self._exec("DELETE FROM confirmations WHERE mint=?", (mint,))

    def pending_confirmations(self, scan_id: int, since_ts: float) -> list[str]:
        rows = self._all(
            "SELECT mint FROM confirmations WHERE count>=1 AND last_scan_id=? AND last_ts>=? ORDER BY last_ts DESC",
            (scan_id, since_ts),
        )
        return [r["mint"] for r in rows]

    # ----------------------------------------------------------------- X spend
    def record_x_spend(self, *, ts: float, provider: str, purpose: str, requests: int, posts: int, users: int,
                       cost_usd: float) -> None:
        self._exec(
            "INSERT INTO x_spend(ts, day, provider, purpose, requests, posts, users, cost_usd) VALUES(?,?,?,?,?,?,?,?)",
            (ts, utc_day(ts), provider, purpose, requests, posts, users, cost_usd),
        )

    def x_spend_on(self, day: str) -> float:
        row = self._one("SELECT COALESCE(SUM(cost_usd), 0) AS s FROM x_spend WHERE day=?", (day,))
        return float(row["s"])

    def x_spend_summary(self, day: str) -> dict[str, Any]:
        row = self._one(
            """SELECT COALESCE(SUM(cost_usd),0) AS cost, COALESCE(SUM(requests),0) AS requests,
               COALESCE(SUM(posts),0) AS posts FROM x_spend WHERE day=?""",
            (day,),
        )
        return dict(row)

    # ----------------------------------------------------------------- paid APIs (Claude, Helius)
    def record_api_spend(self, *, ts: float, service: str, purpose: str, units: int = 0, cost_usd: float = 0.0,
                         note: str | None = None) -> None:
        """units = tokens for Claude, credits for Helius; cost_usd where it is metered in money."""
        self._exec(
            "INSERT INTO api_spend(ts, day, service, purpose, units, cost_usd, note) VALUES(?,?,?,?,?,?,?)",
            (ts, utc_day(ts), service, purpose, int(units), float(cost_usd), note),
        )

    def api_spend_on(self, day: str, service: str) -> dict[str, Any]:
        row = self._one(
            """SELECT COALESCE(SUM(cost_usd),0) AS cost, COALESCE(SUM(units),0) AS units, COUNT(*) AS calls
               FROM api_spend WHERE day=? AND service=?""",
            (day, service),
        )
        return dict(row)

    def api_spend_by_day(self, service: str, days: int, now: float) -> list[dict[str, Any]]:
        rows = self._all(
            """SELECT day, COALESCE(SUM(cost_usd),0) AS cost, COALESCE(SUM(units),0) AS units, COUNT(*) AS calls
               FROM api_spend WHERE service=? AND ts>=? GROUP BY day ORDER BY day""",
            (service, now - days * 86400),
        )
        return [dict(r) for r in rows]

    def get_wallet_funder(self, wallet: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM wallet_funders WHERE wallet=?", (wallet,))
        return dict(row) if row else None

    def save_wallet_funder(self, wallet: str, *, funder: str | None, funder_name: str | None,
                           funder_type: str | None, funded_at: float | None, amount: float | None,
                           fetched_at: float) -> None:
        self._exec(
            """INSERT INTO wallet_funders(wallet, funder, funder_name, funder_type, funded_at, amount, fetched_at)
               VALUES(?,?,?,?,?,?,?) ON CONFLICT(wallet) DO UPDATE SET funder=excluded.funder,
               funder_name=excluded.funder_name, funder_type=excluded.funder_type, funded_at=excluded.funded_at,
               amount=excluded.amount, fetched_at=excluded.fetched_at""",
            (wallet, funder, funder_name, funder_type, funded_at, amount, fetched_at),
        )

    # ----------------------------------------------------------------- wallet copier
    def replace_copy_wallets(self, rows: list[dict[str, Any]], now: float) -> None:
        """The new mined list replaces the old one (manual wallets are kept)."""
        self._exec("UPDATE copy_wallets SET active=0 WHERE source='mined'")
        for r in rows:
            self._exec(
                """INSERT INTO copy_wallets(wallet, winners, losers, score, source, active, mined_at)
                   VALUES(?,?,?,?,?,1,?) ON CONFLICT(wallet) DO UPDATE SET winners=excluded.winners,
                   losers=excluded.losers, score=excluded.score, source=excluded.source, active=1,
                   mined_at=excluded.mined_at""",
                (r["wallet"], int(r.get("winners", 0)), int(r.get("losers", 0)), float(r.get("score", 0)),
                 r.get("source", "mined"), now),
            )

    def active_copy_wallets(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._all("SELECT * FROM copy_wallets WHERE active=1 ORDER BY score DESC")]

    def add_copy_link(self, position_id: int, wallet: str, mint: str, ts: float, source_tokens: int) -> None:
        self._exec("INSERT OR REPLACE INTO copy_links(position_id, wallet, mint, ts, source_tokens) VALUES(?,?,?,?,?)",
                   (position_id, wallet, mint, ts, int(source_tokens)))

    def copy_links_for(self, wallet: str, mint: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self._all("SELECT * FROM copy_links WHERE wallet=? AND mint=?", (wallet, mint))]

    def copy_wallet_stats(self) -> list[dict[str, Any]]:
        """Per source wallet: copies made and their realized PnL (closed copies only)."""
        rows = self._all(
            """SELECT l.wallet AS wallet, COUNT(*) AS copies,
                      SUM(CASE WHEN p.status='closed' THEN 1 ELSE 0 END) AS closed,
                      SUM(CASE WHEN p.status='closed' THEN p.realized_pnl_lamports ELSE 0 END) AS pnl_lamports
               FROM copy_links l JOIN positions p ON p.id = l.position_id GROUP BY l.wallet
               ORDER BY pnl_lamports DESC""")
        return [dict(r) for r in rows]

    # ----------------------------------------------------------------- research observations
    def add_observation(self, **values: Any) -> int:
        bad = set(values) - OBSERVATION_COLUMNS
        if bad:
            raise ValueError(f"unknown observation columns: {sorted(bad)}")
        if isinstance(values.get("reasons"), (list, tuple)):
            values["reasons"] = json.dumps(list(values["reasons"]))
        if isinstance(values.get("features"), dict):
            values["features"] = json.dumps(values["features"], separators=(",", ":"))
        cols = list(values)
        cur = self._exec(f"INSERT INTO observations({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})",
                         [values[c] for c in cols])
        return int(cur.lastrowid)

    def update_observation(self, oid: int, **values: Any) -> None:
        bad = set(values) - OBSERVATION_COLUMNS
        if bad or not values:
            raise ValueError(f"bad observation update: {sorted(bad) or 'nothing to update'}")
        if isinstance(values.get("features"), dict):
            values["features"] = json.dumps(values["features"], separators=(",", ":"))
        cols = list(values)
        self._exec(f"UPDATE observations SET {', '.join(c + '=?' for c in cols)} WHERE id=?",
                   [values[c] for c in cols] + [oid])

    def last_observation_ts(self, mint: str, kind: str, stage: str) -> float | None:
        row = self._one("SELECT MAX(ts) AS t FROM observations WHERE mint=? AND kind=? AND stage=?", (mint, kind, stage))
        return row["t"] if row else None

    def due_observations(self, observed_before: float, limit: int) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM observations WHERE status='pending' AND ts<=? ORDER BY ts LIMIT ?",
                         (observed_before, limit))

    # ----------------------------------------------------------------- equity snapshots
    def record_equity(self, *, ts: float, mode: str, wallet_lamports: int, positions_lamports: int) -> None:
        self._exec("INSERT INTO equity(ts, mode, wallet_lamports, positions_lamports) VALUES(?,?,?,?)",
                   (ts, mode, int(wallet_lamports), int(positions_lamports)))

    def equity_since(self, mode: str, since_ts: float) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM equity WHERE mode=? AND ts>=? ORDER BY ts", (mode, since_ts))

    def save_candles(self, oid: int, blob: bytes) -> None:
        self._exec("INSERT OR REPLACE INTO obs_candles(observation_id, data) VALUES(?, ?)", (oid, blob))

    def prune_candles(self, observed_before: float) -> int:
        cur = self._exec("DELETE FROM obs_candles WHERE observation_id IN (SELECT id FROM observations WHERE ts<?)",
                         (observed_before,))
        return cur.rowcount

    def observations_to_enrich(self, since_ts: float, limit: int) -> list[sqlite3.Row]:
        return self._all(
            """SELECT * FROM observations WHERE kind='candidate' AND stage='market' AND enriched=0
               AND features IS NOT NULL AND ts>=? ORDER BY ts DESC LIMIT ?""", (since_ts, limit))

    def lab_rows(self, since_ts: float) -> list[sqlite3.Row]:
        """Completed candidate observations that have both recorded features and stored candles."""
        return self._all(
            """SELECT o.id, o.ts, o.mint, o.symbol, o.stage, o.features, o.ref_price, c.data AS candles
               FROM observations o JOIN obs_candles c ON c.observation_id = o.id
               WHERE o.kind='candidate' AND o.status='done' AND o.features IS NOT NULL AND o.ts>=?
               ORDER BY o.ts""", (since_ts,))

    def lab_dead_rows(self, since_ts: float) -> list[sqlite3.Row]:
        """Recorded coins that never traded again after being seen (dead or rugged): the lab counts them as -100%."""
        return self._all(
            """SELECT id, ts, mint, symbol, stage, features FROM observations
               WHERE kind='candidate' AND status='nodata' AND note LIKE 'no trades after%'
               AND features IS NOT NULL AND ts>=? ORDER BY ts""", (since_ts,))

    def observation_exists(self, kind: str, mint: str, ts: float) -> bool:
        return self._one("SELECT 1 FROM observations WHERE kind=? AND mint=? AND ts=?", (kind, mint, ts)) is not None

    def signals_between(self, since_ts: float, until_ts: float) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM signals WHERE ts>=? AND ts<=? ORDER BY ts", (since_ts, until_ts))

    def observations_since(self, since_ts: float, status: str | None = "done") -> list[sqlite3.Row]:
        if status is None:
            return self._all("SELECT * FROM observations WHERE ts>=? ORDER BY ts", (since_ts,))
        return self._all("SELECT * FROM observations WHERE ts>=? AND status=? ORDER BY ts", (since_ts, status))
