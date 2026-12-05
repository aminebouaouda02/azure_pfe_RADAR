"""Database engine and session helpers."""

from __future__ import annotations

from typing import Iterable

from sqlalchemy import Engine, create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from .config import get_database_url
from .models import Base

# Offer columns added after the first release. ``init_db`` upgrades a
# pre-existing ``offers`` table with whichever of them it lacks, and
# the collectors check for them at startup so a run against a database
# that predates them still works (without those fields) instead of
# crashing on the missing columns.
OPTIONAL_OFFER_COLUMNS = ("sector", "valid_through")


def make_engine(database_url: str | None = None) -> Engine:
    """Create an engine for ``database_url`` (defaults to the configured URL)."""
    url = database_url or get_database_url()
    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
    return create_engine(url, connect_args=connect_args, future=True)


engine = make_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db(bind: Engine | None = None) -> None:
    """Create all tables on ``bind`` (defaults to the module-level engine).

    Also upgrades a pre-existing ``offers`` table in place: databases
    created before :attr:`Offer.external_id`, :attr:`Offer.sector`
    or :attr:`Offer.valid_through` existed gain the columns
    (``create_all`` never alters existing tables). The DDL is plain
    standard SQL, so the upgrade works the same on SQLite and
    PostgreSQL.
    """
    bind = bind or engine
    Base.metadata.create_all(bind=bind)
    _ensure_external_id_column(bind)
    _ensure_sector_column(bind)
    _ensure_valid_through_column(bind)


def _offers_columns(bind: Engine) -> set[str] | None:
    """Column names of the ``offers`` table, or ``None`` if it is absent."""
    inspector = inspect(bind)
    if "offers" not in inspector.get_table_names():
        return None
    return {column["name"] for column in inspector.get_columns("offers")}


def missing_offer_columns(
    bind: Engine, columns: Iterable[str] = OPTIONAL_OFFER_COLUMNS
) -> list[str]:
    """Which of ``columns`` an existing ``offers`` table does not have yet.

    Returns an empty list when the table does not exist (a fresh
    database receives every column from ``create_all``). Collectors
    use this at startup to stay tolerant of databases that predate the
    optional columns: they log a warning and collect without those
    fields rather than crashing on SQL that names them.
    """
    existing = _offers_columns(bind)
    if existing is None:
        return []
    return [name for name in columns if name not in existing]


def _ensure_external_id_column(bind: Engine) -> None:
    """Add ``offers.external_id`` (+ its index) if the table predates it."""
    columns = _offers_columns(bind)
    if columns is None or "external_id" in columns:
        return
    with bind.begin() as connection:
        connection.execute(
            text("ALTER TABLE offers ADD COLUMN external_id VARCHAR(64)")
        )
        connection.execute(
            text("CREATE INDEX ix_offers_external_id ON offers (external_id)")
        )


def _ensure_sector_column(bind: Engine) -> None:
    """Add ``offers.sector`` (+ its index) if the table predates it."""
    columns = _offers_columns(bind)
    if columns is None or "sector" in columns:
        return
    with bind.begin() as connection:
        connection.execute(
            text("ALTER TABLE offers ADD COLUMN sector VARCHAR(200)")
        )
        connection.execute(
            text("CREATE INDEX ix_offers_sector ON offers (sector)")
        )


def _ensure_valid_through_column(bind: Engine) -> None:
    """Add ``offers.valid_through`` (+ its index) if the table predates it."""
    columns = _offers_columns(bind)
    if columns is None or "valid_through" in columns:
        return
    with bind.begin() as connection:
        connection.execute(
            text("ALTER TABLE offers ADD COLUMN valid_through DATE")
        )
        connection.execute(
            text("CREATE INDEX ix_offers_valid_through ON offers (valid_through)")
        )
