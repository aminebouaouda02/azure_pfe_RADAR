"""Tests for the stagiaires.ma collector: parsing, storage, runs.

Fully offline: the two fixtures are real pages fetched live on
2026-12-05 (trimmed, offer markup byte-identical), served through an
``httpx.MockTransport``. Per the product decision, the collector
stores **every** offer type — no test asserts an exclusion.
"""

import json
import re
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy.orm import Session

from app.collect_stagiaires import (
    ChallengeError,
    collect,
    extract_jobpostings,
    fetch_url,
    parse_detail_props,
)
from app.db import make_engine
from app.models import Base, CollectionRun, Offer

FIXTURES = Path(__file__).parent / "fixtures"
LISTING_HTML = (FIXTURES / "stagiaires_listing.html").read_text("utf-8")
DETAIL_HTML = (FIXTURES / "stagiaires_detail.html").read_text("utf-8")


def _detail_page_for(posting: dict) -> str:
    """A minimal detail page embedding ``posting`` as JSON-LD."""
    return (
        '<html><body><script type="application/ld+json">'
        + json.dumps(posting)
        + "</script></body></html>"
    )


def _client(listing_html: str = LISTING_HTML) -> httpx.Client:
    """An httpx client serving the fixture listing and detail pages."""
    postings = {
        posting["url"].rsplit("/", 1)[-1]: posting
        for posting in extract_jobpostings(listing_html)
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/stage-emploi-maroc":
            return httpx.Response(200, text=listing_html)
        match = re.fullmatch(r"/stage-emploi-maroc/(\d+)", path)
        if match:
            offer_id = match.group(1)
            if offer_id == "8530":
                return httpx.Response(200, text=DETAIL_HTML)
            return httpx.Response(200, text=_detail_page_for(postings[offer_id]))
        return httpx.Response(404)

    return httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )


@pytest.fixture()
def session() -> Session:
    engine = make_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    with Session(engine) as session:
        yield session


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def test_extract_jobpostings_from_listing_fixture() -> None:
    postings = extract_jobpostings(LISTING_HTML)

    assert len(postings) == 10
    first = postings[0]
    assert first["title"] == "Back Office & Support Coordinator (Stage) - Rabat"
    assert first["hiringOrganization"]["name"] == "Yakeey"
    assert first["jobLocation"]["address"]["addressLocality"] == "Rabat"
    assert first["datePosted"].startswith("2026-12-04")
    assert first["url"] == "https://stagiaires.ma/stage-emploi-maroc/8536"
    ids = {p["url"].rsplit("/", 1)[-1] for p in postings}
    assert ids == {
        "8536", "8535", "8534", "8533", "8531",
        "8530", "8529", "8528", "8525", "8524",
    }


def test_parse_detail_props_from_fixture() -> None:
    props = parse_detail_props(DETAIL_HTML)

    assert props == {
        "sector": "Hôtellerie",
        "contract_type": "Stage",
        "work_type": "Sur site",
        "stage_type": "Stage de fin d'études",
    }


def test_parse_detail_props_missing_values() -> None:
    assert parse_detail_props("<html><body>rien</body></html>") == {
        "sector": None,
        "contract_type": None,
        "work_type": None,
        "stage_type": None,
    }


# ---------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------


def test_collect_stores_every_offer_type(session: Session, tmp_path: Path) -> None:
    run = collect(
        session,
        client=_client(),
        raw_dir=tmp_path / "raw",
        pause=0,
        retry_delay=0,
        walk=False,  # listing pass only — the walk has its own tests
    )

    assert run.source == "stagiaires.ma"
    assert run.offers_seen == 10
    assert run.offers_inserted == 10
    assert run.offers_updated == 0
    assert run.pages_fetched == 11  # 1 listing + 10 detail pages
    assert run.started_at is not None
    assert run.finished_at is not None
    assert session.query(CollectionRun).count() == 1

    offers = session.query(Offer).filter_by(source="stagiaires.ma").all()
    assert len(offers) == 10

    # No relevance filter: non-IT offers are stored like any other.
    by_company = {offer.company: offer for offer in offers}
    assert "Defacto" in by_company  # Legal Advisor (law, full-time)
    assert by_company["Defacto"].title == "Legal Advisor"
    assert "Intrepid Travel" in by_company  # Finance Associate (finance)
    assert "Beldi Boom" in by_company  # logistics PFE stage

    finance = by_company["Intrepid Travel"]
    assert finance.external_id == "8530"
    assert finance.city == "Marrakech"
    # The sector parsed from the detail page's props is persisted.
    assert finance.sector == "Hôtellerie"
    # Offers whose (synthetic) detail pages carry no props keep None.
    assert by_company["Defacto"].sector is None
    assert str(finance.published_date) == "2026-12-04"
    assert finance.source_url == "https://stagiaires.ma/stage-emploi-maroc/8530"
    assert finance.raw_reference is not None
    assert finance.raw_reference.endswith("stagiaires-offer-8530.html")

    # The skill extractor still tags offers (without gating storage).
    telecom = by_company["BTECHNOLOGIE"]
    assert "Power BI" in telecom.skills

    # A duration stated in the description is parsed (6 months here).
    logistics = by_company["Beldi Boom"]
    assert logistics.duration_months == 6

    # Raw archive: the listing page and one file per detail page.
    archive_dirs = list((tmp_path / "raw").iterdir())
    assert len(archive_dirs) == 1
    names = sorted(p.name for p in archive_dirs[0].iterdir())
    assert "stagiaires-listing.html" in names
    assert "stagiaires-offer-8530.html" in names
    assert len(names) == 11


def test_collect_is_idempotent(session: Session, tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw"
    first = collect(
        session,
        client=_client(),
        raw_dir=raw_dir,
        pause=0,
        retry_delay=0,
        walk=False,
    )
    second = collect(
        session,
        client=_client(),
        raw_dir=raw_dir,
        pause=0,
        retry_delay=0,
        walk=False,
    )

    assert first.offers_inserted == 10
    assert second.offers_inserted == 0
    assert second.offers_updated == 0
    assert session.query(Offer).filter_by(source="stagiaires.ma").count() == 10
    assert session.query(CollectionRun).count() == 2


def test_collect_updates_changed_offer_in_place(
    session: Session, tmp_path: Path
) -> None:
    raw_dir = tmp_path / "raw"
    collect(
        session,
        client=_client(),
        raw_dir=raw_dir,
        pause=0,
        retry_delay=0,
        walk=False,
    )
    original_id = (
        session.query(Offer).filter_by(company="Intrepid Travel").one().id
    )

    changed_detail = DETAIL_HTML.replace(
        "comptes fournisseurs", "comptes fournisseurs (Excel, Power BI)"
    )
    assert changed_detail != DETAIL_HTML

    postings = {
        p["url"].rsplit("/", 1)[-1]: p
        for p in extract_jobpostings(LISTING_HTML)
    }

    def full_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/stage-emploi-maroc":
            return httpx.Response(200, text=LISTING_HTML)
        match = re.fullmatch(r"/stage-emploi-maroc/(\d+)", path)
        if match:
            offer_id = match.group(1)
            if offer_id == "8530":
                return httpx.Response(200, text=changed_detail)
            return httpx.Response(200, text=_detail_page_for(postings[offer_id]))
        return httpx.Response(404)

    client = httpx.Client(
        transport=httpx.MockTransport(full_handler), follow_redirects=True
    )
    run = collect(
        session, client=client, raw_dir=raw_dir, pause=0, retry_delay=0, walk=False
    )

    assert run.offers_inserted == 0
    assert run.offers_updated == 1
    assert session.query(Offer).filter_by(source="stagiaires.ma").count() == 10
    offer = session.query(Offer).filter_by(company="Intrepid Travel").one()
    assert offer.id == original_id  # same row, updated in place
    assert "Power BI" in offer.skills


def test_collect_aborts_on_challenge_page(session: Session, tmp_path: Path) -> None:
    challenge = (
        "<html><head><title>Just a moment...</title></head>"
        "<body>challenge-platform</body></html>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=challenge)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(ChallengeError):
        collect(
            session,
            client=client,
            raw_dir=tmp_path / "raw",
            pause=0,
            retry_delay=0,
        )
    assert session.query(Offer).count() == 0


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------


def test_fetch_url_retries_once_on_server_error() -> None:
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(500, text="boom")
        return httpx.Response(200, text="<html></html>")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    response = fetch_url(client, "https://www.stagiaires.ma/x", retry_delay=0)

    assert response.status_code == 200
    assert attempts["count"] == 2


def test_fetch_url_raises_after_second_failure() -> None:
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        return httpx.Response(503, text="down")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(httpx.HTTPStatusError):
        fetch_url(client, "https://www.stagiaires.ma/x", retry_delay=0)
    assert attempts["count"] == 2  # exactly one retry, no more


# ---------------------------------------------------------------------------
# Catalogue walk
# ---------------------------------------------------------------------------

_TODAY = date.today()
_FUTURE = (_TODAY + timedelta(days=20)).isoformat()
_RECENT = (_TODAY - timedelta(days=2)).isoformat()
_PAST = (_TODAY - timedelta(days=20)).isoformat()
_LONG_AGO = (_TODAY - timedelta(days=60)).isoformat()


def _synthetic_posting(offer_id: int, *, valid_until: str, posted: str) -> dict:
    """A minimal JobPosting for offer ``offer_id`` with the given dates."""
    return {
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "title": f"Offre {offer_id}",
        "hiringOrganization": {
            "@type": "Organization",
            "name": f"Entreprise {offer_id}",
        },
        "jobLocation": {
            "@type": "Place",
            "address": {
                "@type": "PostalAddress",
                "addressLocality": "Casablanca",
            },
        },
        "datePosted": f"{posted}T06:00:00.000Z",
        "validThrough": f"{valid_until}T06:00:00.000Z",
        "description": f"Description de l'offre {offer_id}.",
        "url": f"https://stagiaires.ma/stage-emploi-maroc/{offer_id}",
    }


def _embedded(posting: dict) -> str:
    """``posting`` as compact JSON — the shape the extractor scans for."""
    return json.dumps(posting, separators=(",", ":"), ensure_ascii=False)


def _walk_detail_page(posting: dict) -> str:
    """A detail page embedding ``posting`` as compact JSON-LD."""
    return (
        '<html><body><script type="application/ld+json">'
        + _embedded(posting)
        + "</script></body></html>"
    )


class _WalkSite:
    """A fake stagiaires.ma: one listing page + per-id detail pages.

    ``details`` maps an offer id to a posting dict (served as a detail
    page), ``"gap"`` (a 200 page holding no offer) or ``"404"`` —
    also the default for ids absent from the mapping.
    """

    def __init__(self, listing_postings: list[dict], details: dict) -> None:
        self.listing_postings = listing_postings
        self.details = details
        self.requested: list[str] = []

    def client(self) -> httpx.Client:
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            self.requested.append(path)
            if path == "/stage-emploi-maroc":
                body = "".join(
                    _embedded(p) for p in self.listing_postings
                )
                return httpx.Response(
                    200, text=f"<html><body>{body}</body></html>"
                )
            match = re.fullmatch(r"/stage-emploi-maroc/(\d+)", path)
            if match:
                behaviour = self.details.get(int(match.group(1)), "404")
                if behaviour == "404":
                    return httpx.Response(404)
                if behaviour == "gap":
                    return httpx.Response(
                        200, text="<html><body>autre contenu</body></html>"
                    )
                return httpx.Response(200, text=_walk_detail_page(behaviour))
            return httpx.Response(404)

        return httpx.Client(
            transport=httpx.MockTransport(handler), follow_redirects=True
        )

    def detail_ids(self) -> list[int]:
        """The offer ids whose detail page was requested, in order."""
        ids = []
        for path in self.requested:
            match = re.fullmatch(r"/stage-emploi-maroc/(\d+)", path)
            if match:
                ids.append(int(match.group(1)))
        return ids


def _stored_ids(session: Session) -> set[str]:
    return {
        offer.external_id
        for offer in session.query(Offer).filter_by(source="stagiaires.ma")
    }


def test_walk_synthetic_detail_page_is_parseable() -> None:
    posting = _synthetic_posting(42, valid_until=_FUTURE, posted=_RECENT)
    found = extract_jobpostings(_walk_detail_page(posting))
    assert len(found) == 1
    assert found[0]["title"] == "Offre 42"


def test_walk_backfill_stops_after_expired_streak(
    session: Session, tmp_path: Path
) -> None:
    valid_ids = [300, 299, 298, 297, 296]
    expired_ids = list(range(295, 145, -1))  # 295..146: exactly 150
    assert len(expired_ids) == 150
    details: dict = {}
    listing = []
    for offer_id in valid_ids:
        posting = _synthetic_posting(
            offer_id, valid_until=_FUTURE, posted=_RECENT
        )
        details[offer_id] = posting
        listing.append(posting)
    for offer_id in expired_ids:
        details[offer_id] = _synthetic_posting(
            offer_id, valid_until=_PAST, posted=_LONG_AGO
        )
    # One more valid offer just below the streak: never reached.
    details[145] = _synthetic_posting(145, valid_until=_FUTURE, posted=_RECENT)
    site = _WalkSite(listing, details)

    run = collect(
        session,
        client=site.client(),
        raw_dir=tmp_path / "raw",
        pause=0,
        retry_delay=0,
        walk_pause=0,
    )

    assert run.walk_skipped_expired == 150
    assert run.walk_gaps == 0
    assert run.offers_inserted == 5
    assert run.offers_updated == 0
    assert _stored_ids(session) == {"296", "297", "298", "299", "300"}
    assert 145 not in site.detail_ids()
    # 1 listing + 5 listing details + 5 walk re-fetches + 150 expired.
    assert run.pages_fetched == 161
    assert run.offers_seen == 5 + 5 + 150


def test_walk_incremental_only_fetches_above_watermark(
    session: Session, tmp_path: Path
) -> None:
    session.add(
        Offer(
            title="Ancienne offre",
            company="OldCo",
            city="Rabat",
            source="stagiaires.ma",
            external_id="100",
            source_url="https://stagiaires.ma/stage-emploi-maroc/100",
        )
    )
    session.commit()
    details = {
        offer_id: _synthetic_posting(
            offer_id, valid_until=_FUTURE, posted=_RECENT
        )
        for offer_id in range(101, 106)
    }
    site = _WalkSite([details[105]], details)

    run = collect(
        session,
        client=site.client(),
        raw_dir=tmp_path / "raw",
        pause=0,
        retry_delay=0,
        walk_pause=0,
    )

    assert set(site.detail_ids()) == {101, 102, 103, 104, 105}
    assert 100 not in site.detail_ids()
    assert _stored_ids(session) == {"100", "101", "102", "103", "104", "105"}
    # 105 via the listing pass, 101..104 via the walk (105 re-checked).
    assert run.offers_inserted == 5
    assert run.walk_skipped_expired == 0
    assert run.walk_gaps == 0


def test_walk_force_backfill_ignores_stored_watermark(
    session: Session, tmp_path: Path
) -> None:
    """A database that only ever saw the listing pass needs a way to
    backfill: ``force_backfill`` re-descends the whole valid window
    even though a watermark (id 100) already exists."""
    session.add(
        Offer(
            title="Ancienne offre",
            company="OldCo",
            city="Rabat",
            source="stagiaires.ma",
            external_id="100",
            source_url="https://stagiaires.ma/stage-emploi-maroc/100",
        )
    )
    session.commit()
    details = {
        offer_id: _synthetic_posting(
            offer_id, valid_until=_FUTURE, posted=_RECENT
        )
        for offer_id in range(99, 106)
    }
    site = _WalkSite([details[105]], details)

    run = collect(
        session,
        client=site.client(),
        raw_dir=tmp_path / "raw",
        pause=0,
        retry_delay=0,
        walk_pause=0,
        force_backfill=True,
    )

    # The valid offer below the watermark (99) is fetched and stored;
    # 100 is re-fetched and updated in place; ids 98..1 are gaps.
    assert 99 in site.detail_ids()
    assert 100 in site.detail_ids()
    assert _stored_ids(session) == {
        "99",
        "100",
        "101",
        "102",
        "103",
        "104",
        "105",
    }
    assert run.offers_inserted == 6
    assert run.offers_updated == 1
    assert run.walk_skipped_expired == 0
    assert run.walk_gaps == 98
    # 1 listing + 1 listing detail + 7 walk fetches (105..99).
    assert run.pages_fetched == 9
    assert run.offers_seen == 8


def test_walk_skips_expired_and_survives_gaps(
    session: Session, tmp_path: Path
) -> None:
    details = {
        50: _synthetic_posting(50, valid_until=_FUTURE, posted=_RECENT),
        49: _synthetic_posting(49, valid_until=_PAST, posted=_LONG_AGO),
        48: _synthetic_posting(48, valid_until=_FUTURE, posted=_RECENT),
        47: "gap",
        # ids 46..1 fall back to 404
    }
    site = _WalkSite([details[50]], details)

    run = collect(
        session,
        client=site.client(),
        raw_dir=tmp_path / "raw",
        pause=0,
        retry_delay=0,
        walk_pause=0,
    )

    assert _stored_ids(session) == {"48", "50"}
    assert run.walk_skipped_expired == 1
    # id 47 (200 without an offer) + ids 46..1 (404): 47 gaps, and the
    # valid offer at 48 reset the streak, so the walk reached id 1.
    assert run.walk_gaps == 47
    assert run.offers_inserted == 2  # 50 via listing, 48 via the walk
    assert 1 in site.detail_ids()
    assert 0 not in site.detail_ids()


def test_walk_second_run_is_incremental_and_idempotent(
    session: Session, tmp_path: Path
) -> None:
    details = {
        50: _synthetic_posting(50, valid_until=_FUTURE, posted=_RECENT),
        49: _synthetic_posting(49, valid_until=_PAST, posted=_LONG_AGO),
        48: _synthetic_posting(48, valid_until=_FUTURE, posted=_RECENT),
        47: "gap",
    }
    raw_dir = tmp_path / "raw"
    first = collect(
        session,
        client=_WalkSite([details[50]], details).client(),
        raw_dir=raw_dir,
        pause=0,
        retry_delay=0,
        walk_pause=0,
    )
    assert first.offers_inserted == 2

    site = _WalkSite([details[50]], details)
    second = collect(
        session,
        client=site.client(),
        raw_dir=raw_dir,
        pause=0,
        retry_delay=0,
        walk_pause=0,
    )

    assert second.offers_inserted == 0
    assert second.offers_updated == 0
    assert session.query(Offer).filter_by(source="stagiaires.ma").count() == 2
    # The watermark is now 50, the listing's newest id: the walk has
    # nothing to fetch — only the listing pass's own detail fetch ran.
    assert site.detail_ids() == [50]


def test_walk_respects_max_pages(session: Session, tmp_path: Path) -> None:
    details = {
        offer_id: _synthetic_posting(
            offer_id, valid_until=_FUTURE, posted=_RECENT
        )
        for offer_id in range(40, 51)
    }
    site = _WalkSite([details[50]], details)

    run = collect(
        session,
        client=site.client(),
        raw_dir=tmp_path / "raw",
        pause=0,
        retry_delay=0,
        walk_pause=0,
        max_pages=3,
    )

    # Listing page + its detail page + one walk fetch (id 50 again);
    # the budget then stops the walk before id 49.
    assert run.pages_fetched == 3
    assert 49 not in site.detail_ids()
