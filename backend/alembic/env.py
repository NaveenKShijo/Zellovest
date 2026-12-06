"""Alembic environment wiring SQLAlchemy 2.0 metadata."""

import os
import sys
from logging.config import fileConfig

# Ensure shared package is importable when alembic is run directly
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "shared", "src"))

import zellovest_shared.db.models  # noqa: F401
from dotenv import load_dotenv
from sqlalchemy import engine_from_config, pool
from zellovest_shared.db.base import Base

from alembic import context

# Load backend/.env so `uv run alembic` sees the same DATABASE_URL as the
# app (pydantic-settings loads it; plain os.getenv does not). Shell-exported
# variables still take precedence over .env values.
load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _db_url() -> str:
    url = os.getenv("DATABASE_URL", "")
    if url.startswith("postgresql+asyncpg"):
        url = url.replace("postgresql+asyncpg", "postgresql+psycopg")
    return url


def run_migrations_offline() -> None:
    """Run migrations in offline (SQL generation) mode."""
    context.configure(url=_db_url(), target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in online (live DB) mode."""
    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = _db_url()
    connectable = engine_from_config(configuration, prefix="sqlalchemy.", poolclass=pool.NullPool)
    with connectable.connect() as connection:
        if connection.dialect.name == "postgresql":
            # Some historical revision IDs exceed Alembic's default VARCHAR(32).
            # Prepare the version table before Alembic tries to record them.
            connection.exec_driver_sql(
                "CREATE TABLE IF NOT EXISTS alembic_version "
                "(version_num VARCHAR(128) NOT NULL PRIMARY KEY)"
            )
            connection.exec_driver_sql(
                "ALTER TABLE alembic_version ALTER COLUMN version_num TYPE VARCHAR(128)"
            )
            connection.commit()
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
