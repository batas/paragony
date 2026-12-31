"""SQLite storage for provider OAuth sessions."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Session:
    provider: str
    tokens: dict = field(default_factory=dict)
    profile: dict = field(default_factory=dict)
    status: str = "connected"  # connected | needs_login | error
    last_error: str | None = None
    updated_at: float = field(default_factory=time.time)
    last_refresh_at: float | None = None


@dataclass
class ReceiptRow:
    provider: str
    receipt_id: str
    payload: dict
    raw: dict | list | None = None
    receipt_date: str | None = None
    total: float | None = None
    currency: str | None = None
    fetched_at: float = field(default_factory=time.time)
    delivered_at: float | None = None
    delivery_attempts: int = 0
    delivery_error: str | None = None


@dataclass
class SyncState:
    provider: str
    last_attempt_at: float | None = None
    last_success_at: float | None = None
    last_error: str | None = None
    last_new_count: int = 0
    initial_sync_done: bool = False


class Store:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    @contextlib.contextmanager
    def _db(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                yield conn
                if write:
                    conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self._db(write=True) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    provider TEXT PRIMARY KEY,
                    tokens TEXT NOT NULL,
                    profile TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'connected',
                    last_error TEXT,
                    updated_at REAL NOT NULL,
                    last_refresh_at REAL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS receipts (
                    provider TEXT NOT NULL,
                    receipt_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    raw_json TEXT,
                    receipt_date TEXT,
                    total REAL,
                    currency TEXT,
                    fetched_at REAL NOT NULL,
                    delivered_at REAL,
                    delivery_attempts INTEGER NOT NULL DEFAULT 0,
                    delivery_error TEXT,
                    PRIMARY KEY (provider, receipt_id)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_receipts_date ON receipts (receipt_date DESC, fetched_at DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_receipts_pending ON receipts (delivered_at, fetched_at)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sync_state (
                    provider TEXT PRIMARY KEY,
                    last_attempt_at REAL,
                    last_success_at REAL,
                    last_error TEXT,
                    last_new_count INTEGER NOT NULL DEFAULT 0,
                    initial_sync_done INTEGER NOT NULL DEFAULT 0
                )
                """
            )

    @staticmethod
    def _row_to_session(row: sqlite3.Row) -> Session:
        return Session(
            provider=row["provider"],
            tokens=json.loads(row["tokens"] or "{}"),
            profile=json.loads(row["profile"] or "{}"),
            status=row["status"] or "connected",
            last_error=row["last_error"],
            updated_at=float(row["updated_at"] or 0),
            last_refresh_at=float(row["last_refresh_at"]) if row["last_refresh_at"] is not None else None,
        )

    def get(self, provider: str) -> Session | None:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM sessions WHERE provider = ?", (provider,)).fetchone()
        return self._row_to_session(row) if row else None

    def list(self) -> list[Session]:
        with self._db() as conn:
            rows = conn.execute("SELECT * FROM sessions ORDER BY provider").fetchall()
        return [self._row_to_session(row) for row in rows]

    def upsert(self, session: Session) -> None:
        with self._db(write=True) as conn:
            conn.execute(
                """
                INSERT INTO sessions
                    (provider, tokens, profile, status, last_error, updated_at, last_refresh_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider) DO UPDATE SET
                    tokens = excluded.tokens,
                    profile = excluded.profile,
                    status = excluded.status,
                    last_error = excluded.last_error,
                    updated_at = excluded.updated_at,
                    last_refresh_at = excluded.last_refresh_at
                """,
                (
                    session.provider,
                    json.dumps(session.tokens, ensure_ascii=False),
                    json.dumps(session.profile, ensure_ascii=False),
                    session.status,
                    session.last_error,
                    session.updated_at,
                    session.last_refresh_at,
                ),
            )

    def delete(self, provider: str) -> bool:
        with self._db(write=True) as conn:
            cur = conn.execute("DELETE FROM sessions WHERE provider = ?", (provider,))
        return cur.rowcount > 0

    # ------------------------------------------------------------ receipts

    @staticmethod
    def _row_to_receipt(row: sqlite3.Row) -> ReceiptRow:
        raw = None
        if row["raw_json"]:
            try:
                raw = json.loads(row["raw_json"])
            except ValueError:
                raw = None
        return ReceiptRow(
            provider=row["provider"],
            receipt_id=row["receipt_id"],
            payload=json.loads(row["payload_json"] or "{}"),
            raw=raw,
            receipt_date=row["receipt_date"],
            total=float(row["total"]) if row["total"] is not None else None,
            currency=row["currency"],
            fetched_at=float(row["fetched_at"] or 0),
            delivered_at=float(row["delivered_at"]) if row["delivered_at"] is not None else None,
            delivery_attempts=int(row["delivery_attempts"] or 0),
            delivery_error=row["delivery_error"],
        )

    def existing_receipt_ids(self, provider: str) -> set[str]:
        with self._db() as conn:
            rows = conn.execute(
                "SELECT receipt_id FROM receipts WHERE provider = ?", (provider,)
            ).fetchall()
        return {str(row["receipt_id"]) for row in rows}

    def insert_receipt(self, receipt: ReceiptRow) -> bool:
        payload_json = json.dumps(receipt.payload, ensure_ascii=False, separators=(",", ":"))
        raw_json = (
            json.dumps(receipt.raw, ensure_ascii=False, separators=(",", ":"))
            if receipt.raw is not None
            else None
        )
        with self._db(write=True) as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO receipts
                    (provider, receipt_id, payload_json, raw_json, receipt_date, total, currency, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt.provider,
                    receipt.receipt_id,
                    payload_json,
                    raw_json,
                    receipt.receipt_date,
                    receipt.total,
                    receipt.currency,
                    receipt.fetched_at,
                ),
            )
        return cur.rowcount > 0

    def get_receipt(self, provider: str, receipt_id: str) -> ReceiptRow | None:
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM receipts WHERE provider = ? AND receipt_id = ?",
                (provider, receipt_id),
            ).fetchone()
        return self._row_to_receipt(row) if row else None

    def update_receipt_payload(
        self,
        provider: str,
        receipt_id: str,
        payload: dict,
        *,
        receipt_date: str | None = None,
        total: float | None = None,
        currency: str | None = None,
    ) -> None:
        with self._db(write=True) as conn:
            conn.execute(
                """
                UPDATE receipts
                SET payload_json = ?,
                    receipt_date = COALESCE(?, receipt_date),
                    total = COALESCE(?, total),
                    currency = COALESCE(?, currency)
                WHERE provider = ? AND receipt_id = ?
                """,
                (
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    receipt_date,
                    total,
                    currency,
                    provider,
                    receipt_id,
                ),
            )

    def list_receipts(
        self, provider: str | None = None, limit: int = 100, offset: int = 0
    ) -> list[ReceiptRow]:
        query = "SELECT * FROM receipts"
        params: list = []
        if provider:
            query += " WHERE provider = ?"
            params.append(provider)
        query += " ORDER BY COALESCE(receipt_date, '') DESC, fetched_at DESC LIMIT ? OFFSET ?"
        params.extend([int(limit), int(offset)])
        with self._db() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_receipt(row) for row in rows]

    def count_receipts(self, provider: str | None = None) -> int:
        query = "SELECT COUNT(*) AS n FROM receipts"
        params: list = []
        if provider:
            query += " WHERE provider = ?"
            params.append(provider)
        with self._db() as conn:
            row = conn.execute(query, params).fetchone()
        return int(row["n"] or 0)

    def pending_deliveries(
        self, provider: str | None = None, limit: int = 100
    ) -> list[ReceiptRow]:
        query = "SELECT * FROM receipts WHERE delivered_at IS NULL"
        params: list = []
        if provider:
            query += " AND provider = ?"
            params.append(provider)
        query += " ORDER BY fetched_at ASC, receipt_id ASC LIMIT ?"
        params.append(int(limit))
        with self._db() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_receipt(row) for row in rows]

    def count_pending_deliveries(self, provider: str | None = None) -> int:
        query = "SELECT COUNT(*) AS n FROM receipts WHERE delivered_at IS NULL"
        params: list = []
        if provider:
            query += " AND provider = ?"
            params.append(provider)
        with self._db() as conn:
            row = conn.execute(query, params).fetchone()
        return int(row["n"] or 0)

    def mark_receipt_delivered(self, provider: str, receipt_id: str) -> None:
        with self._db(write=True) as conn:
            conn.execute(
                """
                UPDATE receipts SET delivered_at = ?, delivery_error = NULL
                WHERE provider = ? AND receipt_id = ?
                """,
                (time.time(), provider, receipt_id),
            )

    def mark_receipt_delivery_failed(self, provider: str, receipt_id: str, error: str) -> None:
        with self._db(write=True) as conn:
            conn.execute(
                """
                UPDATE receipts
                SET delivery_attempts = delivery_attempts + 1, delivery_error = ?
                WHERE provider = ? AND receipt_id = ?
                """,
                (error[:500], provider, receipt_id),
            )

    def get_sync_state(self, provider: str) -> SyncState:
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM sync_state WHERE provider = ?", (provider,)
            ).fetchone()
        if row is None:
            return SyncState(provider=provider)
        return SyncState(
            provider=row["provider"],
            last_attempt_at=float(row["last_attempt_at"]) if row["last_attempt_at"] is not None else None,
            last_success_at=float(row["last_success_at"]) if row["last_success_at"] is not None else None,
            last_error=row["last_error"],
            last_new_count=int(row["last_new_count"] or 0),
            initial_sync_done=bool(row["initial_sync_done"]),
        )

    def save_sync_state(self, state: SyncState) -> None:
        with self._db(write=True) as conn:
            conn.execute(
                """
                INSERT INTO sync_state
                    (provider, last_attempt_at, last_success_at, last_error, last_new_count, initial_sync_done)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider) DO UPDATE SET
                    last_attempt_at = excluded.last_attempt_at,
                    last_success_at = excluded.last_success_at,
                    last_error = excluded.last_error,
                    last_new_count = excluded.last_new_count,
                    initial_sync_done = excluded.initial_sync_done
                """,
                (
                    state.provider,
                    state.last_attempt_at,
                    state.last_success_at,
                    state.last_error,
                    state.last_new_count,
                    1 if state.initial_sync_done else 0,
                ),
            )
