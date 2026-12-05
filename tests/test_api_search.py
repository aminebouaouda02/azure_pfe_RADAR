"""Tests for the API's Azure AI Search path (search layer faked).

When Azure AI Search is configured, ``q`` answers come back in the
index's relevance order; any failure falls back silently to the SQL
search. The ``X-Search-Backend`` header names the serving path.
"""

from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import api as api_module
from app import search_index
from app.api import app, get_db
from app.models import Base, Offer


@pytest.fixture()
def seeded() -> tuple[TestClient, dict[str, int]]:
    """Test client with 3 offers; returns (client, {company: id})."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    offers = [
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
    with Session(engine) as session:
        session.add_all(offers)
        session.commit()
        ids = {offer.company: offer.id for offer in offers}

    def _override_db():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    with TestClient(app) as test_client:
        yield test_client, ids
    app.dependency_overrides.clear()


@pytest.fixture()
def client(seeded) -> TestClient:
    return seeded[0]


def enable_search(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        api_module,
        "get_search_settings",
        lambda: ("https://example.search.windows.net", "test-key"),
    )


def test_search_backend_ranks_by_relevance(
    client: TestClient, seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = seeded
    enable_search(monkeypatch)
    # Relevance order deliberately differs from newest-first SQL order.
    ranked = [ids["Gamma"], ids["Alpha"], ids["Beta"]]
    monkeypatch.setattr(
        search_index, "search_ids", lambda endpoint, key, query, **kw: ranked
    )
    response = client.get("/api/offers", params={"q": "stage"})
    assert response.headers["x-search-backend"] == "azure-ai-search"
    body = response.json()
    assert body["total"] == 3
    assert [o["company"] for o in body["offers"]] == ["Gamma", "Alpha", "Beta"]


def test_search_backend_applies_filters_and_pagination(
    client: TestClient, seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ids = seeded
    enable_search(monkeypatch)
    ranked = [ids["Gamma"], ids["Alpha"], ids["Beta"]]
    monkeypatch.setattr(
        search_index, "search_ids", lambda endpoint, key, query, **kw: ranked
    )
    body = client.get(
        "/api/offers", params={"q": "stage", "city": "casablanca"}
    ).json()
    assert body["total"] == 2
    assert [o["company"] for o in body["offers"]] == ["Alpha", "Beta"]
    page2 = client.get(
        "/api/offers", params={"q": "stage", "page_size": 2, "page": 2}
    ).json()
    assert page2["total"] == 3
    assert [o["company"] for o in page2["offers"]] == ["Beta"]


def test_search_backend_empty_result(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    enable_search(monkeypatch)
    monkeypatch.setattr(
        search_index, "search_ids", lambda endpoint, key, query, **kw: []
    )
    response = client.get("/api/offers", params={"q": "zzzz"})
    assert response.headers["x-search-backend"] == "azure-ai-search"
    assert response.json()["total"] == 0


def test_search_failure_falls_back_to_sql(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    enable_search(monkeypatch)

    def boom(endpoint, key, query, **kw):
        raise RuntimeError("search service down")

    monkeypatch.setattr(search_index, "search_ids", boom)
    response = client.get("/api/offers", params={"q": "power bi"})
    assert response.headers["x-search-backend"] == "sql"
    body = response.json()
    assert body["total"] == 1
    assert body["offers"][0]["company"] == "Beta"


def test_search_not_configured_uses_sql(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api_module, "get_search_settings", lambda: None)
    response = client.get("/api/offers", params={"q": "power bi"})
    assert response.headers["x-search-backend"] == "sql"
    assert response.json()["total"] == 1


def test_no_query_never_uses_search(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    enable_search(monkeypatch)

    def forbidden(endpoint, key, query, **kw):  # pragma: no cover
        raise AssertionError("search must not be called without q")

    monkeypatch.setattr(search_index, "search_ids", forbidden)
    response = client.get("/api/offers")
    assert response.headers["x-search-backend"] == "sql"
    assert response.json()["total"] == 3
