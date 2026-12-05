"""Tests for the in-place schema upgrades and collector tolerance.

Two related guarantees:

- ``init_db`` upgrades a pre-existing ``offers`` table in place —
  here, one created before ``sector`` existed gains the column and
  its index, with its rows preserved (the same code path runs on
  SQLite and PostgreSQL).
- The pfedaba collector stays tolerant of such a legacy table when
  ``init_db`` has *not* run: it logs a warning and collects without
  the sector field instead of crashing on the missing column.
"""

import logging
from pathlib import Path

import httpx
import pytest
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from app.collect_pfedaba import collect
from app.db import init_db, make_engine, missing_offer_columns
from app.models import CollectionRun, Offer

# The offers schema as of the release before `sector` existed.
LEGACY_OFFERS_DDL = """
CREATE TABLE offers (
    id INTEGER PRIMARY KEY,
    external_id VARCHAR(64),
    title VARCHAR(300) NOT NULL,
    company VARCHAR(200) NOT NULL,
    city VARCHAR(120) NOT NULL,
    description TEXT NOT NULL,
    source VARCHAR(120) NOT NULL,
    source_url VARCHAR(1000) NOT NULL,
    published_date DATE,
    collected_at DATETIME NOT NULL,
    skills JSON NOT NULL,
    duration_months INTEGER,
    raw_reference VARCHAR(500),
    CONSTRAINT uq_offer_title_company_city UNIQUE (title, company, city)
)
"""


def _legacy_engine():
    """An engine whose offers table predates the sector column."""
    engine = make_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text(LEGACY_OFFERS_DDL))
        connection.execute(
            text(
                "INSERT INTO offers (title, company, city, description,"
                " source, source_url, collected_at, skills) VALUES"
                " ('Ancien stage', 'Legacy Co', 'Rabat', 'desc',"
                " 'pfedaba.ma', 'https://pfedaba.ma/internships/ancien',"
                " '2026-11-01 10:00:00', '[]')"
            )
        )
    CollectionRun.__table__.create(engine)
    return engine


def test_init_db_adds_sector_to_legacy_table() -> None:
    engine = _legacy_engine()
    assert missing_offer_columns(engine) == ["sector", "valid_through"]

    init_db(bind=engine)

    inspector = inspect(engine)
    columns = {c["name"] for c in inspector.get_columns("offers")}
    assert "sector" in columns
    assert "valid_through" in columns
    indexes = {ix["name"] for ix in inspector.get_indexes("offers")}
    assert "ix_offers_sector" in indexes
    assert "ix_offers_valid_through" in indexes
    assert missing_offer_columns(engine) == []

    with Session(engine) as session:
        offer = session.query(Offer).one()  # the legacy row survived
        assert offer.company == "Legacy Co"
        assert offer.sector is None
        assert offer.valid_through is None

    init_db(bind=engine)  # upgrading twice is a no-op, not an error


def _item(number: int, **overrides) -> dict:
    external_id = f"00000000-0000-0000-0000-{number:012d}"
    item = {
        "id": external_id,
        "slug": f"stage-pfe-data-{number}-{external_id[:8]}",
        "title": f"Stage PFE Data Engineer {number}",
        "company_name": f"Company {number}",
        "location": "Casablanca",
        "description": f"<p>Pipeline Python et SQL, poste {number}.</p>",
        "posted_date": "2026-12-01T10:00:00",
        "field_domain": "Informatique",
        "duration_months": 6,
    }
    item.update(overrides)
    return item


def _client(items: list[dict]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": items, "total": len(items), "total_pages": 1},
        )

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_collector_tolerates_missing_sector_column(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """collect() without init_db: warn, store offers, skip the sector."""
    engine = _legacy_engine()  # no init_db on purpose
    with Session(engine) as session:
        with caplog.at_level(logging.WARNING, logger="app.collect_pfedaba"):
            run = collect(
                session,
                client=_client([_item(1), _item(2)]),
                raw_dir=tmp_path / "raw",
                pause=0,
                retry_delay=0,
            )
        assert run.offers_inserted == 2
        assert any(
            "sector" in record.getMessage() for record in caplog.records
        )
        # The update path is tolerant too: a second run finds the rows
        # (deferred SELECT) and reports them unchanged.
        second = collect(
            session,
            client=_client([_item(1), _item(2)]),
            raw_dir=tmp_path / "raw",
            pause=0,
            retry_delay=0,
        )
        assert second.offers_inserted == 0
        assert second.offers_updated == 0

    with engine.connect() as connection:
        count = connection.execute(
            text("SELECT count(*) FROM offers")
        ).scalar_one()
    assert count == 3  # the legacy row + the two collected offers
