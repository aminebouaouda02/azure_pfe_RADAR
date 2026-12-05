"""Tests for the PFE Radar FastAPI service (tranche 2)."""

from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api import app, get_db
from app.models import Base, Offer


@pytest.fixture()
def client() -> TestClient:
    """Test client backed by an in-memory SQLite database with 3 offers."""
    # StaticPool keeps a single shared connection, so the in-memory
    # database survives across the sessions TestClient opens per request.
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    with Session(engine) as session:
        session.add_all(
            [
                Offer(
                    title="Stage PFE Data & IA",
                    company="Alpha",
                    city="Casablanca",
                    description="Assistant RAG et LLM en Python.",
                    source="pfedaba.ma",
                    source_url="https://example.ma/1",
                    published_date=date(2026, 12, 1),
                    skills=["Python", "RAG", "LLM"],
                ),
                Offer(
                    title="Stage PFE Business Intelligence",
                    company="Beta",
                    city="Casablanca",
                    description="Tableaux de bord Power BI et SQL.",
                    source="pfedaba.ma",
                    source_url="https://example.ma/2",
                    published_date=date(2026, 11, 28),
                    skills=["SQL", "Power BI"],
                ),
                Offer(
                    title="Stage PFE DevOps",
                    company="Gamma",
                    city="Rabat",
                    description="CI/CD et Docker sur Azure.",
                    source="pfedaba.ma",
                    source_url="https://example.ma/3",
                    published_date=date(2026, 11, 20),
                    skills=["Docker", "Azure"],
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


def test_health(client: TestClient) -> None:
    assert client.get("/health").json() == {"status": "ok", "offers": 3}


def test_list_offers(client: TestClient) -> None:
    body = client.get("/api/offers").json()
    assert body["total"] == 3
    assert len(body["offers"]) == 3
    # Newest first.
    assert body["offers"][0]["company"] == "Alpha"


def test_filter_by_city(client: TestClient) -> None:
    body = client.get("/api/offers", params={"city": "Rabat"}).json()
    assert body["total"] == 1
    assert body["offers"][0]["company"] == "Gamma"


def test_filter_by_skill_case_insensitive(client: TestClient) -> None:
    body = client.get("/api/offers", params={"skill": "python"}).json()
    assert body["total"] == 1
    assert body["offers"][0]["company"] == "Alpha"


def test_search_text(client: TestClient) -> None:
    body = client.get("/api/offers", params={"q": "power bi"}).json()
    assert body["total"] == 1
    assert body["offers"][0]["company"] == "Beta"


def test_pagination(client: TestClient) -> None:
    body = client.get("/api/offers", params={"limit": 2, "offset": 2}).json()
    assert body["total"] == 3
    assert len(body["offers"]) == 1


def test_get_one_offer(client: TestClient) -> None:
    offer_id = client.get("/api/offers").json()["offers"][0]["id"]
    body = client.get(f"/api/offers/{offer_id}").json()
    assert body["company"] == "Alpha"
    assert body["source_url"] == "https://example.ma/1"


def test_get_missing_offer_404(client: TestClient) -> None:
    assert client.get("/api/offers/9999").status_code == 404


def test_stats(client: TestClient) -> None:
    body = client.get("/api/stats").json()
    assert body["total"] == 3
    assert body["by_city"] == {"Casablanca": 2, "Rabat": 1}
    assert body["by_source"] == {"pfedaba.ma": 3}
    assert {"skill": "Python", "count": 1} in body["top_skills"]


def test_dashboard_serves_html(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert "PFE Radar" in response.text
    assert "/api/offers" in response.text
