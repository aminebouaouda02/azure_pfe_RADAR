"""Tests for the Offer model round-trip on SQLite."""

from datetime import date

import pytest
from sqlalchemy.orm import Session

from app.db import make_engine
from app.models import Base, Offer


@pytest.fixture()
def session() -> Session:
    engine = make_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    with Session(engine) as session:
        yield session


def test_offer_round_trip(session: Session) -> None:
    offer = Offer(
        title="Stage PFE Data & IA",
        company="HESTIM",
        city="Casablanca",
        description="Assistant RAG et LLM en Python.",
        source="LinkedIn",
        source_url="https://www.linkedin.com",
        published_date=date(2026, 11, 18),
        skills=["Python", "RAG", "LLM"],
        duration_months=6,
        raw_reference="seed:1",
    )
    session.add(offer)
    session.commit()

    loaded = session.query(Offer).one()
    assert loaded.id is not None
    assert loaded.title == "Stage PFE Data & IA"
    assert loaded.company == "HESTIM"
    assert loaded.city == "Casablanca"
    assert loaded.published_date == date(2026, 11, 18)
    assert loaded.skills == ["Python", "RAG", "LLM"]
    assert loaded.duration_months == 6
    assert loaded.raw_reference == "seed:1"
    assert loaded.collected_at is not None


def test_offer_defaults(session: Session) -> None:
    session.add(Offer(title="T", company="C", city="Rabat"))
    session.commit()

    loaded = session.query(Offer).one()
    assert loaded.description == ""
    assert loaded.skills == []
    assert loaded.published_date is None
    assert loaded.duration_months is None
    assert loaded.raw_reference is None
