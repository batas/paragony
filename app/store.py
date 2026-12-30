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
