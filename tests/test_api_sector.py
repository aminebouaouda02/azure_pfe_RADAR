"""Tests for the sector layer of the API (tranche 5).

Covers ``sector`` in the offer list/detail payloads, the exact
case-insensitive ``sector`` filter, and the ``by_sector`` /
``sectors`` stats fields. Existing API behaviour stays covered by
``tests/test_api.py`` and ``tests/test_api_v2.py``.
"""

from datetime import date, datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api import app, get_db
from app.models import Base, Offer


@pytest.fixture()
def client() -> TestClient:
    """Test client backed by an in-memory database with 5 offers.

    Sectors: Informatique ×2, Finance et Comptabilité ×1,
    Data Science et Intelligence Artificielle ×1, unknown ×1.
    """
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    now = datetime.now(timezone.utc)
    with Session(engine) as session:
        session.add_all(
            [
                Offer(
                    title="Stage PFE Data Engineer",
                    company="Alpha",
                    city="Casablanca",
                    sector="Informatique",
                    description="Pipelines Python et SQL.",
                    source="pfedaba.ma",
                    source_url="https://example.ma/1",
                    published_date=date(2026, 12, 1),
                    collected_at=now,
                    skills=["Python", "SQL"],
                ),
                Offer(
                    title="Stage PFE Développeur Full Stack",
                    company="Beta",
                    city="Rabat",
                    sector="Informatique",
                    description="Applications web.",
                    source="pfedaba.ma",
                    source_url="https://example.ma/2",
                    published_date=date(2026, 11, 28),
                    collected_at=now,
                    skills=["JavaScript"],
                ),
                Offer(
                    title="Stage PFE Comptabilité",
                    company="Gamma",
                    city="Casablanca",
                    sector="Finance et Comptabilité",
                    description="Clôture comptable.",
                    source="pfedaba.ma",
                    source_url="https://example.ma/3",
                    published_date=date(2026, 11, 20),
                    collected_at=now,
                    skills=[],
                ),
                Offer(
                    title="Stage PFE Modélisation ML",
                    company="Delta",
                    city="Tanger",
                    sector="Data Science et Intelligence Artificielle",
                    description="Modèles prédictifs.",
                    source="pfedaba.ma",
                    source_url="https://example.ma/4",
                    published_date=date(2026, 11, 15),
                    collected_at=now,
                    skills=["Machine Learning"],
                ),
                Offer(
                    title="Stage PFE Non Classé",
                    company="Epsilon",
                    city="Casablanca",
                    sector=None,
                    description="Secteur inconnu.",
                    source="stagiaires.ma",
                    source_url="https://example.ma/5",
                    published_date=date(2026, 11, 10),
                    collected_at=now,
                    skills=[],
                ),
            ]
        )
        session.commit()

    def _override_db():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_offer_list_contains_sector(client: TestClient) -> None:
    body = client.get("/api/offers", params={"page_size": 100}).json()
    assert body["total"] == 5
    by_company = {o["company"]: o for o in body["offers"]}
    assert by_company["Alpha"]["sector"] == "Informatique"
    assert by_company["Gamma"]["sector"] == "Finance et Comptabilité"
    assert by_company["Epsilon"]["sector"] is None


def test_offer_detail_contains_sector(client: TestClient) -> None:
    listing = client.get("/api/offers", params={"company": "Gamma"}).json()
    offer_id = listing["offers"][0]["id"]
    body = client.get(f"/api/offers/{offer_id}").json()
    assert body["sector"] == "Finance et Comptabilité"


def test_filter_by_sector_exact_case_insensitive(client: TestClient) -> None:
    body = client.get("/api/offers", params={"sector": "informatique"}).json()
    assert body["total"] == 2
    assert {o["company"] for o in body["offers"]} == {"Alpha", "Beta"}

    body = client.get("/api/offers", params={"sector": "INFORMATIQUE"}).json()
    assert body["total"] == 2

    body = client.get(
        "/api/offers", params={"sector": "Finance et Comptabilité"}
    ).json()
    assert body["total"] == 1
    assert body["offers"][0]["company"] == "Gamma"


def test_filter_by_sector_excludes_unknown_and_partial(client: TestClient) -> None:
    # Exact match: a partial label matches nothing, and the offer with
    # an unknown (NULL) sector is never returned by a sector filter.
    body = client.get("/api/offers", params={"sector": "Informat"}).json()
    assert body["total"] == 0
    body = client.get("/api/offers", params={"sector": "Marketing"}).json()
    assert body["total"] == 0


def test_stats_by_sector_shape(client: TestClient) -> None:
    body = client.get("/api/stats").json()
    assert body["total"] == 5
    assert body["sectors"] == 3
    assert body["by_sector"] == {
        "Informatique": 2,
        "Finance et Comptabilité": 1,
        "Data Science et Intelligence Artificielle": 1,
    }


def test_health_unchanged(client: TestClient) -> None:
    assert client.get("/health").json() == {"status": "ok", "offers": 5}
