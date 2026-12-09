"""Alembic environment: migrates the PostgreSQL schema defined in server/schema.py."""

from __future__ import annotations

import os
from pathlib import Path

from alembic import context
from dotenv import load_dotenv
from sqlalchemy import create_engine, pool

from server.schema import metadata

load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)

config = context.config
target_metadata = metadata


def _url() -> str:
    url = config.attributes.get("database_url") or os.getenv("DATABASE_URL", "").strip()
    if not url.startswith("postgresql"):
        raise RuntimeError("DATABASE_URL must point to PostgreSQL (postgresql+psycopg://...)")
    return url


def run_migrations_offline() -> None:
    context.configure(url=_url(), target_metadata=target_metadata, literal_binds=True, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = config.attributes.get("connection")
    if connectable is not None:
        context.configure(connection=connectable, target_metadata=target_metadata, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()
        return
    engine = create_engine(_url(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
        with context.begin_transaction():
            # Serialise concurrent "upgrade head" runs (several workers starting together).
            connection.exec_driver_sql("SELECT pg_advisory_xact_lock(724519001)")
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
