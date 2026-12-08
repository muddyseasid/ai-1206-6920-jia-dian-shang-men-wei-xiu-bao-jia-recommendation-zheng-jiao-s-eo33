"""SQLite WAL persistence layer for experiment revisions, breaker states, and hash-chained vouchers."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS experiment_revisions (
    version INTEGER PRIMARY KEY,
    config_hash TEXT NOT NULL,
    policy_json TEXT NOT NULL,
    layers_json TEXT NOT NULL,
    status TEXT NOT NULL,
    author TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS active_pointer (
    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
    active_version INTEGER NOT NULL,
    config_hash TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS breaker_states (
    experiment_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    rework_rate_7d REAL NOT NULL,
    complaint_rate_7d REAL NOT NULL,
    sample_count INTEGER NOT NULL,
    trip_reason TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ab_decisions (
    seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_id TEXT NOT NULL UNIQUE,
    ticket_id TEXT NOT NULL,
    assigned_buckets_json TEXT NOT NULL,
    winning_layer TEXT NOT NULL,
    winning_variant TEXT NOT NULL,
    quote_strategy TEXT NOT NULL,
    fallback_used INTEGER NOT NULL,
    ood_rejected INTEGER NOT NULL,
    config_hash TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL,
    created_at_utc TEXT NOT NULL,
    price_snapshot_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS breaker_vouchers (
    seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_id TEXT NOT NULL UNIQUE,
    experiment_id TEXT NOT NULL,
    from_state TEXT NOT NULL,
    to_state TEXT NOT NULL,
    trigger_metric TEXT NOT NULL,
    observed_value REAL NOT NULL,
    threshold REAL NOT NULL,
    config_hash TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    voucher_hash TEXT NOT NULL,
    created_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS subsidy_budgets (
    experiment_id TEXT PRIMARY KEY,
    seeded_cents INTEGER NOT NULL,
    consumed_cents INTEGER NOT NULL,
    config_hash TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS price_reservations (
    seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id TEXT NOT NULL UNIQUE,
    decision_id TEXT NOT NULL UNIQUE,
    experiment_id TEXT NOT NULL,
    status_code TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    recommended_quote_cents INTEGER NOT NULL,
    subsidy_cents INTEGER NOT NULL,
    margin_cents INTEGER NOT NULL,
    snapshot_json TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL,
    created_at_utc TEXT NOT NULL
);
"""


class SqliteABStore:
    """Thread-safe WAL SQLite store supporting BEGIN IMMEDIATE optimistic transactions."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(SCHEMA_SQL)
            self._migrate_legacy_columns(conn)
        finally:
            conn.close()

    @staticmethod
    def _migrate_legacy_columns(conn: sqlite3.Connection) -> None:
        """Add pricing columns to databases created before the pricing layer existed."""
        columns = {
            str(row["name"]) for row in conn.execute("PRAGMA table_info(ab_decisions)").fetchall()
        }
        if "price_snapshot_json" not in columns:
            conn.execute(
                "ALTER TABLE ab_decisions ADD COLUMN price_snapshot_json TEXT NOT NULL DEFAULT '{}'"
            )

    @contextmanager
    def begin_immediate(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def fetch_active_pointer(self) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT active_version, config_hash, updated_at_utc FROM active_pointer WHERE singleton_id = 1"
            ).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def fetch_revision(self, version: int) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT * FROM experiment_revisions WHERE version = ?",
                (version,),
            ).fetchone()
            if row is None:
                return None
            record = dict(row)
            record["policy"] = json.loads(record.pop("policy_json"))
            record["layers"] = json.loads(record.pop("layers_json"))
            return record
        finally:
            conn.close()

    def list_revisions(self) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT version, config_hash, status, author, reason, created_at_utc "
                "FROM experiment_revisions ORDER BY version ASC"
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def upsert_breaker_state(
        self,
        experiment_id: str,
        state: str,
        rework_rate_7d: float,
        complaint_rate_7d: float,
        sample_count: int,
        trip_reason: str,
        config_hash: str,
        updated_at_utc: str,
    ) -> None:
        with self.begin_immediate() as conn:
            conn.execute(
                """
                INSERT INTO breaker_states (
                    experiment_id, state, rework_rate_7d, complaint_rate_7d,
                    sample_count, trip_reason, config_hash, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(experiment_id) DO UPDATE SET
                    state = excluded.state,
                    rework_rate_7d = excluded.rework_rate_7d,
                    complaint_rate_7d = excluded.complaint_rate_7d,
                    sample_count = excluded.sample_count,
                    trip_reason = excluded.trip_reason,
                    config_hash = excluded.config_hash,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (
                    experiment_id,
                    state,
                    rework_rate_7d,
                    complaint_rate_7d,
                    sample_count,
                    trip_reason,
                    config_hash,
                    updated_at_utc,
                ),
            )

    def list_breaker_states(self) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM breaker_states ORDER BY experiment_id ASC"
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
