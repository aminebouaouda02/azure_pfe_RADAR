"""Tests for the pfedaba.ma collector: pagination, retry, upsert, runs.

The public API is replaced by an ``httpx.MockTransport`` serving
synthetic catalogue pages, so the tests run fully offline.
"""

import json
from pathlib import Path

import httpx
import pytest
from sqlalchemy.orm import Session

from app.collect_pfedaba import collect, fetch_page
from app.db import make_engine
from app.models import Base, CollectionRun, Offer

BASE = "https://pfedaba.ma/internships/"


def _item(number: int, **overrides) -> dict:
    """One synthetic API item (a relevant data internship by default)."""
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


def _payload(items: list[dict], total_pages: int, total: int | None = None) -> dict:
    return {
        "data": items,
        "total": total if total is not None else len(items),
        "total_pages": total_pages,
    }


def _client(pages: dict[int, dict]) -> httpx.Client:
    """An httpx client serving ``pages`` (page number -> payload)."""

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        return httpx.Response(200, json=pages[page])

    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture()
def session() -> Session:
    engine = make_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    with Session(engine) as session:
        yield session


def _catalogue() -> dict[int, dict]:
    """Three pages, 5 items: 4 data offers and 1 marketing offer.

    Since the 2026-12-05 general-observatory decision, every offer is
    stored — the marketing one included.
    """
    return {
        1: _payload([_item(1), _item(2)], total_pages=3, total=5),
        2: _payload(
            [
                _item(3),
                _item(
                    99,
                    title="Stage PFE Marketing Digital",
                    field_domain="Marketing",
                ),
            ],
            total_pages=3,
            total=5,
        ),
        3: _payload([_item(4)], total_pages=3, total=5),
    }


def test_collect_walks_all_pages_and_records_run(
    session: Session, tmp_path: Path
) -> None:
    run = collect(
        session,
        client=_client(_catalogue()),
        raw_dir=tmp_path / "raw",
        pause=0,
        retry_delay=0,
    )

    assert run.pages_fetched == 3
    assert run.catalog_total == 5
    assert run.offers_seen == 5
    assert run.offers_inserted == 5  # no field filter: marketing included
    assert run.offers_updated == 0
    assert run.started_at is not None
    assert run.finished_at is not None
    assert session.query(Offer).count() == 5
    assert session.query(CollectionRun).count() == 1

    offer = session.query(Offer).filter_by(company="Company 1").one()
    assert offer.external_id == "00000000-0000-0000-0000-000000000001"
    assert offer.source_url == BASE + "stage-pfe-data-1-00000000"
    assert offer.duration_months == 6
    assert offer.sector == "Informatique"  # the payload's field_domain
    assert "Python" in offer.skills
    assert offer.raw_reference is not None
    assert offer.raw_reference.endswith("page-1.json")

    # Raw archive: one verbatim JSON file per fetched page.
    archive_dirs = list((tmp_path / "raw").iterdir())
    assert len(archive_dirs) == 1
    files = sorted(p.name for p in archive_dirs[0].iterdir())
    assert files == ["page-1.json", "page-2.json", "page-3.json"]
    archived = json.loads((archive_dirs[0] / "page-2.json").read_text("utf-8"))
    assert archived["total"] == 5
    assert len(archived["data"]) == 2


def test_collect_stores_non_it_offers(session: Session, tmp_path: Path) -> None:
    """General observatory: marketing/finance offers are stored, not filtered."""
    pages = {
        1: _payload(
            [
                _item(
                    201,
                    title="Stage PFE Marketing Digital",
                    company_name="Agence Com",
                    description="<p>SEO, réseaux sociaux et campagnes.</p>",
                    field_domain="Marketing",
                ),
                _item(
                    202,
                    title="Stage PFE Comptabilité et Finance",
                    company_name="Cabinet Audit",
                    location="Rabat",
                    description="<p>Clôture comptable et reporting.</p>",
                    field_domain="Finance et Comptabilité",
                ),
            ],
            total_pages=1,
            total=2,
        )
    }
    run = collect(
        session,
        client=_client(pages),
        raw_dir=tmp_path / "raw",
        pause=0,
        retry_delay=0,
    )

    assert run.offers_seen == 2
    assert run.offers_inserted == 2
    titles = {offer.title for offer in session.query(Offer).all()}
    assert titles == {
        "Stage PFE Marketing Digital",
        "Stage PFE Comptabilité et Finance",
    }


def test_collect_maps_sector_and_updates_it_in_place(
    session: Session, tmp_path: Path
) -> None:
    """field_domain is normalised on insert and refreshed on update."""
    raw_dir = tmp_path / "raw"
    pages = {
        1: _payload(
            [
                _item(
                    301,
                    field_domain="  Data Science et Intelligence Artificielle ",
                ),
                _item(302, field_domain="   "),  # blank -> unknown
                _item(303, field_domain=None),  # missing -> unknown
            ],
            total_pages=1,
            total=3,
        )
    }
    run = collect(
        session, client=_client(pages), raw_dir=raw_dir, pause=0, retry_delay=0
    )
    assert run.offers_inserted == 3
    by_company = {o.company: o for o in session.query(Offer).all()}
    assert (
        by_company["Company 301"].sector
        == "Data Science et Intelligence Artificielle"
    )
    assert by_company["Company 302"].sector is None
    assert by_company["Company 303"].sector is None

    changed = {
        1: _payload(
            [_item(301, field_domain="Informatique")], total_pages=1, total=1
        )
    }
    run = collect(
        session, client=_client(changed), raw_dir=raw_dir, pause=0, retry_delay=0
    )
    assert run.offers_inserted == 0
    assert run.offers_updated == 1  # the sector change alone counts
    assert by_company["Company 301"].sector == "Informatique"
    assert session.query(Offer).count() == 3


def test_collect_is_idempotent(session: Session, tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw"
    first = collect(
        session, client=_client(_catalogue()), raw_dir=raw_dir, pause=0, retry_delay=0
    )
    second = collect(
        session, client=_client(_catalogue()), raw_dir=raw_dir, pause=0, retry_delay=0
    )

    assert first.offers_inserted == 5
    assert second.offers_inserted == 0
    assert second.offers_updated == 0
    assert session.query(Offer).count() == 5
    assert session.query(CollectionRun).count() == 2


def test_collect_updates_changed_offer_in_place(
    session: Session, tmp_path: Path
) -> None:
    raw_dir = tmp_path / "raw"
    collect(
        session, client=_client(_catalogue()), raw_dir=raw_dir, pause=0, retry_delay=0
    )
    original_id = session.query(Offer).filter_by(company="Company 2").one().id

    changed = _catalogue()
    changed[1]["data"][1]["description"] = "<p>Pipeline Python, Spark et Kafka.</p>"
    run = collect(
        session, client=_client(changed), raw_dir=raw_dir, pause=0, retry_delay=0
    )

    assert run.offers_inserted == 0
    assert run.offers_updated == 1
    assert session.query(Offer).count() == 5
    offer = session.query(Offer).filter_by(company="Company 2").one()
    assert offer.id == original_id  # same row, updated in place
    assert "Kafka" in offer.description
    assert "Spark" in offer.skills


def test_collect_dedupes_item_repeated_across_pages(
    session: Session, tmp_path: Path
) -> None:
    pages = {
        1: _payload([_item(1)], total_pages=2, total=2),
        2: _payload([_item(1)], total_pages=2, total=2),  # overlap with page 1
    }
    run = collect(
        session,
        client=_client(pages),
        raw_dir=tmp_path / "raw",
        pause=0,
        retry_delay=0,
    )

    assert run.offers_seen == 2
    assert run.offers_inserted == 1
    assert session.query(Offer).count() == 1


def test_collect_backfills_external_id_on_legacy_row(
    session: Session, tmp_path: Path
) -> None:
    """A row stored before external_id existed is matched by URL, not duplicated."""
    item = _item(7)
    session.add(
        Offer(
            title=item["title"],
            company=item["company_name"],
            city="Casablanca",
            description="Ancienne description.",
            source="pfedaba.ma",
            source_url=BASE + item["slug"],
            skills=[],
        )
    )
    session.commit()

    pages = {1: _payload([item], total_pages=1, total=1)}
    run = collect(
        session,
        client=_client(pages),
        raw_dir=tmp_path / "raw",
        pause=0,
        retry_delay=0,
    )

    assert run.offers_inserted == 0
    assert session.query(Offer).count() == 1
    offer = session.query(Offer).one()
    assert offer.external_id == item["id"]
    assert "Python" in offer.description  # refreshed from the API payload


def test_fetch_page_retries_once_on_server_error() -> None:
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(500, json={})
        return httpx.Response(200, json=_payload([], total_pages=1))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    response = fetch_page(client, 1, retry_delay=0)

    assert response.status_code == 200
    assert attempts["count"] == 2


def test_fetch_page_retries_once_on_transport_error() -> None:
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise httpx.ConnectError("server disconnected", request=request)
        return httpx.Response(200, json=_payload([], total_pages=1))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    response = fetch_page(client, 1, retry_delay=0)

    assert response.status_code == 200
    assert attempts["count"] == 2


def test_fetch_page_raises_after_second_failure() -> None:
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        return httpx.Response(503, json={})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(httpx.HTTPStatusError):
        fetch_page(client, 1, retry_delay=0)
    assert attempts["count"] == 2  # exactly one retry, no more
