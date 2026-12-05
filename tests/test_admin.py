"""Tests for the key-guarded ``/admin`` maintenance endpoints.

Auth contract: no ``ADMIN_KEY`` configured → 404 (the endpoints are
disabled); missing or wrong ``X-Admin-Key`` → 401; the right key →
the endpoint runs. The cleanup deletes only offers whose stated
``valid_through`` is strictly before today; NULL and future dates
are always kept. The sync endpoint runs the CLI's flow with the
search layer faked, exactly like the API search tests do.
"""

from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import api as api_module
from app import search_index, sync_search
from app.api import app, get_db
from app.models import Base, Offer

ADMIN_KEY = "test-admin-key"
HEADERS = {"X-Admin-Key": ADMIN_KEY}

TODAY = date.today()
YESTERDAY = TODAY - timedelta(days=1)
TOMORROW = TODAY + timedelta(days=1)


@pytest.fixture()
def seeded() -> tuple[TestClient, Session]:
    """Test client + session over offers with varied ``valid_through``."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session = Session(engine)
    session.add_all(
        [
            Offer(
                title="Expired offer",
                company="Old Co",
                city="Casablanca",
                source="stagiaires.ma",
                source_url="https://example.ma/expired",
                valid_through=YESTERDAY,
            ),
            Offer(
                title="Expires today",
                company="Today Co",
                city="Casablanca",
                source="stagiaires.ma",
                source_url="https://example.ma/today",
                valid_through=TODAY,
            ),
            Offer(
                title="Still valid",
                company="Future Co",
                city="Rabat",
                source="stagiaires.ma",
                source_url="https://example.ma/future",
                valid_through=TOMORROW,
            ),
            Offer(
                title="No expiry stated",
                company="Open Co",
                city="Rabat",
                source="pfedaba.ma",
                source_url="https://example.ma/open",
                valid_through=None,
            ),
        ]
    )
    session.commit()

    def _override_db():
        with Session(engine) as request_session:
            yield request_session

    app.dependency_overrides[get_db] = _override_db
    with TestClient(app) as test_client:
        yield test_client, session
    app.dependency_overrides.clear()
    session.close()


@pytest.fixture()
def client(seeded) -> TestClient:
    return seeded[0]


def enable_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_module, "get_admin_key", lambda: ADMIN_KEY)


def disable_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_module, "get_admin_key", lambda: None)


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


def test_admin_disabled_without_key_configured(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    disable_admin(monkeypatch)
    for path in ("/admin/cleanup", "/admin/sync-search"):
        assert client.post(path).status_code == 404
        # Even presenting a key changes nothing: the endpoints are off.
        assert client.post(path, headers=HEADERS).status_code == 404


def test_admin_missing_key_is_401(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    enable_admin(monkeypatch)
    assert client.post("/admin/cleanup").status_code == 401
    assert client.post("/admin/sync-search").status_code == 401


def test_admin_wrong_key_is_401(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    enable_admin(monkeypatch)
    headers = {"X-Admin-Key": "not-the-key"}
    assert client.post("/admin/cleanup", headers=headers).status_code == 401
    assert client.post("/admin/sync-search", headers=headers).status_code == 401


# ---------------------------------------------------------------------------
# Cleanup semantics
# ---------------------------------------------------------------------------


def test_cleanup_deletes_only_expired(
    seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, session = seeded
    enable_admin(monkeypatch)
    response = client.post("/admin/cleanup", headers=HEADERS)
    assert response.status_code == 200
    assert response.json() == {"deleted": 1}

    remaining = set(session.execute(select(Offer.title)).scalars())
    assert remaining == {"Expires today", "Still valid", "No expiry stated"}

    # Idempotent: a second run has nothing left to delete.
    again = client.post("/admin/cleanup", headers=HEADERS)
    assert again.json() == {"deleted": 0}


# ---------------------------------------------------------------------------
# Sync endpoint
# ---------------------------------------------------------------------------


def _fake_search_layer(monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    monkeypatch.setattr(
        sync_search,
        "get_search_settings",
        lambda: ("https://example.search.windows.net", "test-key"),
    )
    monkeypatch.setattr(
        search_index,
        "sync_offers",
        lambda session, endpoint, key, **kw: count,
    )
    monkeypatch.setattr(
        search_index,
        "document_count",
        lambda endpoint, key, **kw: count,
    )


def test_sync_search_endpoint(
    seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _session = seeded
    enable_admin(monkeypatch)
    _fake_search_layer(monkeypatch, count=4)
    response = client.post("/admin/sync-search", headers=HEADERS)
    assert response.status_code == 200
    assert response.json() == {"uploaded": 4, "index_count": 4}


def test_sync_search_not_configured_is_503(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    enable_admin(monkeypatch)
    monkeypatch.setattr(sync_search, "get_search_settings", lambda: None)
    response = client.post("/admin/sync-search", headers=HEADERS)
    assert response.status_code == 503
