"""Alembic migration environment supporting SQLite batch mode and PostgreSQL."""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from app.core.database import create_db_engine, is_sqlite_url, normalize_database_url
from app.models import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _resolve_database_url() -> str:
    env_url = os.environ.get("DATABASE_URL")
    if env_url:
        return env_url
    cfg_url = config.get_main_option("sqlalchemy.url")
    if cfg_url:
        return cfg_url
    return "sqlite:///./copilot_dev.db"


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = normalize_database_url(_resolve_database_url())
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=is_sqlite_url(url),
    )
    with context.begin_transaction():
        context.run_migrations()


def _toggle_sqlite_fks(connection: object, *, enabled: bool, verify_check: bool = False) -> None:
    from sqlalchemy.engine import Connection

    if not isinstance(connection, Connection) or connection.dialect.name != "sqlite":
        return
    raw_conn = connection.connection
    driver_conn = getattr(raw_conn, "driver_connection", raw_conn)
    cur = driver_conn.cursor()
    try:
        if verify_check:
            violations = cur.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise RuntimeError(
                    f"SQLite foreign_key_check failed after migration: {violations}"
                )
        val = "ON" if enabled else "OFF"
        cur.execute(f"PRAGMA foreign_keys = {val}")
    finally:
        cur.close()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode using our configured Engine."""
    url = _resolve_database_url()
    connectable = config.attributes.get("connection")
    if connectable is None:
        engine = create_db_engine(url)
        try:
            with engine.connect() as connection:
                _toggle_sqlite_fks(connection, enabled=False)
                context.configure(
                    connection=connection,
                    target_metadata=target_metadata,
                    render_as_batch=connection.dialect.name == "sqlite",
                )
                try:
                    with context.begin_transaction():
                        context.run_migrations()
                finally:
                    _toggle_sqlite_fks(connection, enabled=True, verify_check=True)
        finally:
            engine.dispose()
    else:
        _toggle_sqlite_fks(connectable, enabled=False)
        context.configure(
            connection=connectable,
            target_metadata=target_metadata,
            render_as_batch=connectable.dialect.name == "sqlite",
        )
        try:
            with context.begin_transaction():
                context.run_migrations()
        finally:
            _toggle_sqlite_fks(connectable, enabled=True, verify_check=True)


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
