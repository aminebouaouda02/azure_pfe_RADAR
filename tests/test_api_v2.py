"""Tests for the professional PFE Radar API (tranche 2 upgrade).

Covers the company / date filters, the sort orders, ``page`` /
``page_size`` pagination, the enriched ``/api/stats`` shape and the
404 error body. The original tranche-2 behaviours stay covered by
``tests/test_api.py``.
"""

from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api import app, get_db
from app.models import Base, Offer


@pytest.fixture()
def client() -> TestClient:
    """Test client backed by an in-memory SQLite database with 6 offers.

    ``collected_at`` values are set relative to *now* so the
    last-30-days stats window is exercised whatever the run date is.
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
                    title="Stage PFE Data",
                    company="Alpha",
                    city="Casablanca",
                    description="Pipelines Python et SQL.",
                    source="pfedaba.ma",
                    source_url="https://example.ma/1",
                    published_date=date(2026, 12, 1),
                    collected_at=now - timedelta(days=1),
                    skills=["Python", "SQL"],
                ),
                Offer(
                    title="Stage PFE BI",
                    company="Beta",
                    city="Casablanca",
                    description="Tableaux de bord Power BI et SQL.",
                    source="pfedaba.ma",
                    source_url="https://example.ma/2",
                    published_date=date(2026, 11, 15),
                    collected_at=now - timedelta(days=2),
                    skills=["Power BI", "SQL"],
                ),
                Offer(
                    title="Stage PFE DevOps",
                    company="Gamma",
                    city="Rabat",
                    description="CI/CD et Docker.",
                    source="pfedaba.ma",
                    source_url="https://example.ma/3",
                    published_date=date(2026, 11, 20),
                    collected_at=now - timedelta(hours=3),
                    skills=["Docker"],
                ),
                Offer(
                    title="Stage PFE Cloud",
                    company="Delta Tech",
                    city="Rabat",
                    description="Infrastructure Azure.",
                    source="pfedaba.ma",
                    source_url="https://example.ma/4",
                    published_date=date(2026, 10, 5),
                    collected_at=now - timedelta(days=3),
                    skills=["Azure"],
                ),
                Offer(
                    title="Stage PFE Mobile",
                    company="Alpha",
                    city="Tanger",
                    description="Application Flutter.",
                    source="pfedaba.ma",
                    source_url="https://example.ma/5",
                    published_date=date(2026, 12, 2),
                    collected_at=now - timedelta(hours=2),
                    skills=["Flutter"],
                ),
                Offer(
                    title="Stage PFE Full Stack",
                    company="Epsilon",
                    city="Casablanca",
                    description="Un peu de tout.",
                    source="pfedaba.ma",
                    source_url="https://example.ma/6",
                    published_date=None,
                    collected_at=now - timedelta(hours=1),
                    skills=[f"Skill{i:02d}" for i in range(1, 21)],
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


# ---------------------------------------------------------------- filters


def test_filter_by_company_partial_case_insensitive(client: TestClient) -> None:
    body = client.get("/api/offers", params={"company": "alpha"}).json()
    assert body["total"] == 2
    assert {o["city"] for o in body["offers"]} == {"Casablanca", "Tanger"}

    body = client.get("/api/offers", params={"company": "TECH"}).json()
    assert body["total"] == 1
    assert body["offers"][0]["company"] == "Delta Tech"


def test_filter_by_published_after(client: TestClient) -> None:
    body = client.get("/api/offers", params={"published_after": "2026-11-16"}).json()
    # 2026-12-01, 2026-11-20, 2026-12-02 — the undated offer is excluded.
    assert body["total"] == 3


def test_filter_by_published_before(client: TestClient) -> None:
    body = client.get("/api/offers", params={"published_before": "2026-11-20"}).json()
    assert body["total"] == 3


def test_filter_by_published_range(client: TestClient) -> None:
    body = client.get(
        "/api/offers",
        params={"published_after": "2026-11-01", "published_before": "2026-11-30"},
    ).json()
    assert body["total"] == 2
    assert {o["company"] for o in body["offers"]} == {"Beta", "Gamma"}


def test_combined_city_and_skill_filters(client: TestClient) -> None:
    body = client.get("/api/offers", params={"city": "Casablanca", "skill": "sql"}).json()
    assert body["total"] == 2


def test_invalid_date_filter_is_422(client: TestClient) -> None:
    assert client.get("/api/offers", params={"published_after": "hier"}).status_code == 422


# ---------------------------------------------------------------- sorting


def test_sort_oldest_first_undated_last(client: TestClient) -> None:
    body = client.get("/api/offers", params={"sort": "oldest"}).json()
    assert body["offers"][0]["company"] == "Delta Tech"  # 2026-10-05
    assert body["offers"][-1]["company"] == "Epsilon"  # no published date


def test_sort_recently_collected(client: TestClient) -> None:
    body = client.get("/api/offers", params={"sort": "recently_collected"}).json()
    titles = [o["title"] for o in body["offers"]]
    assert titles[:3] == ["Stage PFE Full Stack", "Stage PFE Mobile", "Stage PFE DevOps"]


def test_invalid_sort_is_422(client: TestClient) -> None:
    assert client.get("/api/offers", params={"sort": "banana"}).status_code == 422


# ------------------------------------------------------------- pagination


def test_page_pagination(client: TestClient) -> None:
    page1 = client.get("/api/offers", params={"page": 1, "page_size": 2}).json()
    assert page1["total"] == 6
    assert page1["page"] == 1
    assert page1["page_size"] == 2
    assert page1["total_pages"] == 3
    assert len(page1["offers"]) == 2
    # Newest first: 2026-12-02 (Alpha, Tanger) then 2026-12-01 (Alpha, Casa).
    assert page1["offers"][0]["title"] == "Stage PFE Mobile"

    page3 = client.get("/api/offers", params={"page": 3, "page_size": 2}).json()
    assert len(page3["offers"]) == 2
    assert page3["offers"][-1]["title"] == "Stage PFE Full Stack"  # undated, last

    page4 = client.get("/api/offers", params={"page": 4, "page_size": 2}).json()
    assert page4["total"] == 6
    assert page4["offers"] == []


def test_page_size_above_max_is_422(client: TestClient) -> None:
    assert client.get("/api/offers", params={"page_size": 101}).status_code == 422


def test_page_zero_is_422(client: TestClient) -> None:
    assert client.get("/api/offers", params={"page": 0}).status_code == 422


# ------------------------------------------------------------------ stats


def test_stats_enriched_shape(client: TestClient) -> None:
    body = client.get("/api/stats").json()
    assert body["total"] == 6
    assert body["cities"] == 3
    assert body["companies"] == 5
    assert body["by_city"] == {"Casablanca": 3, "Rabat": 2, "Tanger": 1}
    assert body["by_company"]["Alpha"] == 2
    assert body["last_collected_at"] is not None


def test_stats_top_skills_capped_at_15(client: TestClient) -> None:
    body = client.get("/api/stats").json()
    assert len(body["top_skills"]) == 15
    assert body["top_skills"][0] == {"skill": "SQL", "count": 2}


def test_stats_collected_per_day_last_30_days(client: TestClient) -> None:
    body = client.get("/api/stats").json()
    series = body["collected_per_day"]
    assert len(series) == 30
    assert sum(entry["count"] for entry in series) == 6
    dates = [entry["date"] for entry in series]
    assert dates == sorted(dates)  # oldest first
    assert dates[-1] == datetime.now(timezone.utc).date().isoformat()


# ----------------------------------------------------------------- errors


def test_missing_offer_404_json_body(client: TestClient) -> None:
    response = client.get("/api/offers/424242")
    assert response.status_code == 404
    assert response.json() == {"detail": "Offer not found"}


def test_health_reports_offer_count(client: TestClient) -> None:
    assert client.get("/health").json() == {"status": "ok", "offers": 6}
