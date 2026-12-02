"""Database engine, SQLite/PostgreSQL dialect hooks, and serialized audit transactions."""

from __future__ import annotations

import hashlib
import os
import random
import sqlite3
import threading
import time
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any, TypeVar

from sqlalchemy import Engine, Select, create_engine, event
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

T = TypeVar("T")
S = TypeVar("S", bound=Select[Any])

AUDIT_GENESIS_HASH = hashlib.sha256(
    b"AI_BUSINESS_OPS_COPILOT_AUDIT_GENESIS_V1"
).hexdigest()

# NOTE: RLock provides IN-PROCESS thread serialization only for SQLite.
# Cross-process contention is handled via BEGIN IMMEDIATE + busy_timeout + bounded retries.
_sqlite_locks_guard = threading.Lock()
_sqlite_locks_by_target: dict[str, threading.RLock] = {}


def is_sqlite_url(database_url: str) -> bool:
    """Return True if the SQLAlchemy URL targets SQLite."""
    return database_url.strip().lower().startswith("sqlite")


def is_postgresql_url(database_url: str) -> bool:
    """Return True if the SQLAlchemy URL targets PostgreSQL."""
    lowered = database_url.strip().lower()
    return lowered.startswith(("postgresql://", "postgresql+", "postgres://"))


def normalize_database_url(database_url: str) -> str:
    """Normalize PostgreSQL URLs to psycopg v3 driver when no explicit driver is set.

    - SQLite URLs are returned unchanged.
    - Explicit SQLAlchemy drivers (e.g. `postgresql+psycopg://`, `postgresql+psycopg2://`)
      are preserved unchanged.
    - Bare `postgresql://` or legacy `postgres://` URLs are normalized to
      `postgresql+psycopg://` so the optional `psycopg[binary]` v3 driver is selected
      instead of defaulting to `psycopg2`.
    """
    stripped = database_url.strip()
    lowered = stripped.lower()
    if lowered.startswith("postgres://"):
        return "postgresql+psycopg://" + stripped[len("postgres://") :]
    if lowered.startswith("postgresql://"):
        return "postgresql+psycopg://" + stripped[len("postgresql://") :]
    return stripped


def _get_sqlite_lock(database_url: str) -> threading.RLock:
    normalized = os.path.abspath(database_url) if ":///" in database_url else database_url
    with _sqlite_locks_guard:
        lock = _sqlite_locks_by_target.get(normalized)
        if lock is None:
            lock = threading.RLock()
            _sqlite_locks_by_target[normalized] = lock
        return lock


def create_db_engine(database_url: str, *, busy_timeout_ms: int = 5000) -> Engine:
    """Create a SQLAlchemy Engine with explicit SQLite WAL/FK/isolation or PostgreSQL settings."""
    normalized_url = normalize_database_url(database_url)
    if is_sqlite_url(normalized_url):
        # Ensure parent directory exists for file-backed SQLite paths
        if normalized_url.startswith("sqlite:///") and ":memory:" not in normalized_url:
            raw_path = normalized_url.removeprefix("sqlite:///")
            parent = Path(raw_path).parent
            if str(parent) and str(parent) != ".":
                parent.mkdir(parents=True, exist_ok=True)

        engine = create_engine(
            normalized_url,
            connect_args={"check_same_thread": False},
            future=True,
        )

        @event.listens_for(engine, "connect")
        def _on_sqlite_connect(dbapi_connection: Any, _connection_record: Any) -> None:
            if isinstance(dbapi_connection, sqlite3.Connection):
                # Disable Python sqlite3 implicit transactions so SQLAlchemy controls BEGIN
                dbapi_connection.isolation_level = None
                cursor = dbapi_connection.cursor()
                try:
                    cursor.execute("PRAGMA foreign_keys = ON")
                    cursor.execute("PRAGMA journal_mode = WAL")
                    cursor.execute("PRAGMA synchronous = NORMAL")
                    cursor.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
                    cursor.execute("PRAGMA temp_store = MEMORY")
                finally:
                    cursor.close()

        @event.listens_for(engine, "begin")
        def _on_sqlite_begin(conn: Connection) -> None:
            if conn.info.get("sqlite_begin_immediate"):
                conn.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                conn.exec_driver_sql("BEGIN")

        return engine

    return create_engine(normalized_url, pool_pre_ping=True, future=True)


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create a configured sessionmaker bound to the given Engine."""
    return sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
        future=True,
    )


def get_db_session(
    session_factory: sessionmaker[Session],
) -> Generator[Session, None, None]:
    """FastAPI dependency helper guaranteeing rollback on errors and clean session closure."""
    session = session_factory()
    try:
        yield session
    except Exception:
        if session.in_transaction():
            session.rollback()
        raise
    finally:
        if session.in_transaction():
            session.rollback()
        session.close()


def _is_sqlite_lock_error(exc: OperationalError) -> bool:
    msg = str(exc.orig or exc).lower()
    return "locked" in msg or "busy" in msg


def run_locked_write_transaction(
    engine: Engine,
    fn: Callable[[Session], T],
    *,
    retry_attempts: int = 5,
    on_retry: Callable[[int, Exception], None] | None = None,
) -> T:
    """Execute a write + audit callback inside a properly locked atomic transaction.

    - SQLite: acquires an in-process RLock and starts the transaction with BEGIN IMMEDIATE
      BEFORE any audit chain state read occurs, preventing DEFERRED->WRITE deadlocks.
      Retries boundedly if another external OS process holds a SQLite write lock.
    - PostgreSQL / other dialects: executes inside a normal transaction where row-level
      locking (SELECT ... FOR UPDATE) serializes the audit chain state.
    """
    is_sqlite = engine.dialect.name == "sqlite"
    if not is_sqlite:
        with engine.connect() as conn, conn.begin(), Session(
            bind=conn,
            autoflush=False,
            expire_on_commit=False,
        ) as session:
            result = fn(session)
            session.flush()
            return result

    lock = _get_sqlite_lock(str(engine.url))
    attempts = max(1, retry_attempts)
    last_exc: OperationalError | None = None

    for attempt in range(1, attempts + 1):
        try:
            with lock, engine.connect() as conn:
                conn.info["sqlite_begin_immediate"] = True
                try:
                    with conn.begin(), Session(
                        bind=conn,
                        autoflush=False,
                        expire_on_commit=False,
                    ) as session:
                        result = fn(session)
                        session.flush()
                        return result
                finally:
                    conn.info.pop("sqlite_begin_immediate", None)
        except OperationalError as exc:
            if not _is_sqlite_lock_error(exc) or attempt >= attempts:
                raise
            last_exc = exc
            if on_retry is not None:
                on_retry(attempt, exc)
            delay = min(0.25, 0.02 * (2 ** (attempt - 1))) + random.uniform(0.005, 0.025)  # noqa: S311  # nosec B311
            time.sleep(delay)

    if last_exc is not None:  # pragma: no cover
        raise last_exc
    raise RuntimeError("Unexpected SQLite retry loop termination.")  # pragma: no cover


def with_row_lock(stmt: S, db: Session, *, skip_locked: bool = False) -> S:
    """Attach FOR UPDATE (optionally SKIP LOCKED) row locking on non-SQLite backends."""
    if db.connection().dialect.name != "sqlite":
        return stmt.with_for_update(skip_locked=skip_locked)
    return stmt
