"""FastAPI service for PFE Radar (tranche 2 — professional API).

Serves the offers collected by the system (public sources only, see
README) plus a public dashboard:

- ``GET /`` — dashboard (HTML, no login)
- ``GET /health`` — liveness + offer count
- ``GET /api/offers`` — list with filters (``city``, ``sector``,
  ``company``, ``skill``, ``q``, ``published_after``,
  ``published_before``), sorting (``sort``) and pagination
  (``page`` / ``page_size``; the legacy ``limit`` / ``offset`` pair
  is still accepted). When ``q`` is given and Azure AI Search is
  configured (see :mod:`app.search_index`), results come back in
  relevance order from the managed index; any search failure falls
  back silently to the SQL substring search. The
  ``X-Search-Backend`` response header names the path that served
  the request (``azure-ai-search`` or ``sql``).
- ``GET /api/offers/{offer_id}`` — one offer (404 when unknown)
- ``GET /api/stats`` — totals, offers by city / sector / company /
  source, top skills, offers collected per day over the last 30 days
- ``POST /admin/sync-search`` — re-run the Azure AI Search sync
  (same flow as ``python -m app.sync_search``)
- ``POST /admin/cleanup`` — delete offers whose ``valid_through``
  has passed (rows without one are never deleted)

The ``/admin`` endpoints exist for the Azure Function that pilots
the daily maintenance. They require the ``X-Admin-Key`` header to
match the ``ADMIN_KEY`` environment variable (constant-time
comparison); when ``ADMIN_KEY`` is unset they answer 404, as if
they did not exist.

Run locally: ``.venv/bin/uvicorn app.api:app --port 8000``
"""

from __future__ import annotations

import hmac
import logging
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import HTMLResponse
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from . import search_index, sync_search
from .config import get_admin_key, get_search_settings
from .db import SessionLocal
from .models import Offer

logger = logging.getLogger(__name__)

app = FastAPI(title="PFE Radar", version="0.5.0")

MAX_PAGE_SIZE = 100


class SortOrder(str, Enum):
    """Sort orders accepted by ``GET /api/offers``."""

    newest = "newest"
    oldest = "oldest"
    recently_collected = "recently_collected"


def get_db() -> Session:
    """Yield one database session per request (overridable in tests)."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def offer_dict(offer: Offer) -> dict:
    """Serialise one offer, keeping its public source URL traceable."""
    return {
        "id": offer.id,
        "title": offer.title,
        "company": offer.company,
        "city": offer.city,
        "sector": offer.sector,
        "description": offer.description,
        "source": offer.source,
        "source_url": offer.source_url,
        "published_date": offer.published_date.isoformat() if offer.published_date else None,
        "collected_at": offer.collected_at.isoformat() if offer.collected_at else None,
        "skills": list(offer.skills or []),
        "duration_months": offer.duration_months,
    }


@app.get("/health")
def health(db: Session = Depends(get_db)) -> dict:
    """Liveness probe with the current offer count."""
    total = db.execute(select(func.count()).select_from(Offer)).scalar_one()
    return {"status": "ok", "offers": total}


def _search_ranked_offers(
    db: Session,
    query: str,
    *,
    city: str | None,
    sector: str | None,
    company: str | None,
    published_after: date | None,
    published_before: date | None,
) -> list[Offer] | None:
    """Offers matching ``query`` via Azure AI Search, relevance first.

    Returns ``None`` when the managed search layer is not configured
    or fails for any reason — the caller then falls back to the SQL
    search. The remaining filters mirror the SQL path's semantics
    exactly (case-insensitive exact city / sector, partial company,
    inclusive publication range) and are applied after hydrating the
    ranked ids from PostgreSQL, so both paths answer the same query
    the same way except for ordering.
    """
    settings = get_search_settings()
    if settings is None:
        return None
    endpoint, api_key = settings
    try:
        ranked_ids = search_index.search_ids(endpoint, api_key, query.strip())
    except Exception:  # any search failure degrades to SQL, by design
        logger.warning("Azure AI Search query failed; falling back to SQL", exc_info=True)
        return None
    if not ranked_ids:
        return []
    rows = db.execute(select(Offer).where(Offer.id.in_(ranked_ids))).scalars().all()
    by_id = {offer.id: offer for offer in rows}
    offers = [by_id[offer_id] for offer_id in ranked_ids if offer_id in by_id]
    if city:
        wanted = city.strip().lower()
        offers = [o for o in offers if o.city and o.city.lower() == wanted]
    if sector:
        wanted = sector.strip().lower()
        offers = [o for o in offers if o.sector and o.sector.lower() == wanted]
    if company:
        needle = company.strip().lower()
        offers = [o for o in offers if needle in o.company.lower()]
    if published_after is not None:
        offers = [
            o
            for o in offers
            if o.published_date is not None and o.published_date >= published_after
        ]
    if published_before is not None:
        offers = [
            o
            for o in offers
            if o.published_date is not None and o.published_date <= published_before
        ]
    return offers


@app.get("/api/offers")
def list_offers(
    city: str | None = Query(default=None, description="Exact city, e.g. Casablanca"),
    sector: str | None = Query(default=None, description="Exact sector, e.g. Informatique (case-insensitive)"),
    company: str | None = Query(default=None, description="Company name (partial, case-insensitive)"),
    skill: str | None = Query(default=None, description="Skill name, e.g. Python"),
    q: str | None = Query(default=None, description="Free text in title/company/description"),
    published_after: date | None = Query(
        default=None, description="Only offers published on/after this ISO date"
    ),
    published_before: date | None = Query(
        default=None, description="Only offers published on/before this ISO date"
    ),
    sort: SortOrder = Query(default=SortOrder.newest, description="Sort order"),
    page: int = Query(default=1, ge=1, description="Page number (1-based)"),
    page_size: int = Query(default=20, ge=1, le=MAX_PAGE_SIZE, description="Offers per page"),
    limit: int | None = Query(default=None, ge=1, le=MAX_PAGE_SIZE, description="Legacy alias of page_size"),
    offset: int | None = Query(default=None, ge=0, description="Legacy alias of (page - 1) * page_size"),
    response: Response = None,  # type: ignore[assignment]
    db: Session = Depends(get_db),
) -> dict:
    """List offers with filters, sorting and pagination.

    Pagination answers carry ``total`` (filtered count), ``page``,
    ``page_size`` and ``total_pages``; ``limit`` / ``offset`` mirror the
    effective page window for older clients.
    """
    offers: list[Offer] | None = None
    backend = "sql"
    if q:
        offers = _search_ranked_offers(
            db,
            q,
            city=city,
            sector=sector,
            company=company,
            published_after=published_after,
            published_before=published_before,
        )
        if offers is not None:
            backend = "azure-ai-search"
    if response is not None:
        response.headers["X-Search-Backend"] = backend

    if offers is None:
        stmt = select(Offer)
        if city:
            stmt = stmt.where(func.lower(Offer.city) == city.strip().lower())
        if sector:
            stmt = stmt.where(func.lower(Offer.sector) == sector.strip().lower())
        if company:
            stmt = stmt.where(func.lower(Offer.company).like(f"%{company.strip().lower()}%"))
        if q:
            needle = f"%{q.strip().lower()}%"
            stmt = stmt.where(
                func.lower(Offer.title).like(needle)
                | func.lower(Offer.company).like(needle)
                | func.lower(Offer.description).like(needle)
            )
        if published_after is not None:
            stmt = stmt.where(Offer.published_date >= published_after)
        if published_before is not None:
            stmt = stmt.where(Offer.published_date <= published_before)

        if sort is SortOrder.oldest:
            stmt = stmt.order_by(Offer.published_date.asc().nullslast(), Offer.id.asc())
        elif sort is SortOrder.recently_collected:
            stmt = stmt.order_by(Offer.collected_at.desc(), Offer.id.desc())
        else:  # newest first (default)
            stmt = stmt.order_by(Offer.published_date.desc().nullslast(), Offer.id.desc())
        offers = db.execute(stmt).scalars().all()

    if skill:
        wanted = skill.strip().lower()
        offers = [o for o in offers if any(s.lower() == wanted for s in (o.skills or []))]

    total = len(offers)
    eff_limit = limit if limit is not None else page_size
    eff_offset = offset if offset is not None else (page - 1) * eff_limit
    eff_page = eff_offset // eff_limit + 1 if eff_limit else page
    total_pages = (total + eff_limit - 1) // eff_limit if eff_limit else 0
    window = offers[eff_offset : eff_offset + eff_limit]
    return {
        "total": total,
        "page": eff_page,
        "page_size": eff_limit,
        "total_pages": total_pages,
        "limit": eff_limit,
        "offset": eff_offset,
        "offers": [offer_dict(o) for o in window],
    }


@app.get("/api/offers/{offer_id}")
def get_offer(offer_id: int, db: Session = Depends(get_db)) -> dict:
    """Return one offer by id, or 404."""
    offer = db.get(Offer, offer_id)
    if offer is None:
        raise HTTPException(status_code=404, detail="Offer not found")
    return offer_dict(offer)


@app.get("/api/stats")
def stats(db: Session = Depends(get_db)) -> dict:
    """Aggregate view of the collected offers.

    ``by_city`` / ``by_company`` are the top 10 and ``by_sector`` the
    top 15 as ``{name: count}`` mappings (most common first);
    ``cities`` / ``companies`` / ``sectors`` carry the full distinct
    counts. Offers whose sector is unknown are excluded from
    ``by_sector``. ``collected_per_day`` covers the last 30 days
    (UTC), oldest first, including days with no collection.
    """
    offers = db.execute(select(Offer)).scalars().all()
    by_city: Counter[str] = Counter()
    by_sector: Counter[str] = Counter()
    by_company: Counter[str] = Counter()
    by_source: Counter[str] = Counter()
    skill_counts: Counter[str] = Counter()
    collected_counts: Counter[date] = Counter()
    last_collected_at: datetime | None = None
    for offer in offers:
        by_city[offer.city] += 1
        if offer.sector:
            by_sector[offer.sector] += 1
        by_company[offer.company] += 1
        by_source[offer.source or "unknown"] += 1
        for skill in offer.skills or []:
            skill_counts[skill] += 1
        if offer.collected_at is not None:
            collected_counts[offer.collected_at.date()] += 1
            if last_collected_at is None or offer.collected_at > last_collected_at:
                last_collected_at = offer.collected_at

    today = datetime.now(timezone.utc).date()
    collected_per_day = []
    for days_ago in range(29, -1, -1):
        day = today - timedelta(days=days_ago)
        collected_per_day.append({"date": day.isoformat(), "count": collected_counts.get(day, 0)})

    return {
        "total": len(offers),
        "cities": len(by_city),
        "sectors": len(by_sector),
        "companies": len(by_company),
        "by_city": dict(by_city.most_common(10)),
        "by_sector": dict(by_sector.most_common(15)),
        "by_company": dict(by_company.most_common(10)),
        "by_source": dict(by_source.most_common()),
        "top_skills": [{"skill": skill, "count": count} for skill, count in skill_counts.most_common(15)],
        "collected_per_day": collected_per_day,
        "last_collected_at": last_collected_at.isoformat() if last_collected_at else None,
    }


@app.get("/", response_class=HTMLResponse)
def dashboard() -> str:
    """Serve the public dashboard page."""
    return (Path(__file__).parent / "dashboard.html").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Admin endpoints — key-guarded maintenance for the piloting Azure Function
# ---------------------------------------------------------------------------


def require_admin_key(
    x_admin_key: str | None = Header(default=None),
) -> None:
    """Guard the ``/admin`` endpoints.

    No ``ADMIN_KEY`` configured → 404 (the endpoints are disabled,
    indistinguishable from unknown routes). A missing or wrong
    ``X-Admin-Key`` header → 401. The comparison is constant-time.
    """
    admin_key = get_admin_key()
    if not admin_key:
        raise HTTPException(status_code=404, detail="Not Found")
    if x_admin_key is None or not hmac.compare_digest(x_admin_key, admin_key):
        raise HTTPException(status_code=401, detail="Invalid or missing admin key")


@app.post("/admin/sync-search", dependencies=[Depends(require_admin_key)])
def admin_sync_search(db: Session = Depends(get_db)) -> dict:
    """Re-synchronise the Azure AI Search index with the database.

    Runs exactly the CLI's flow (:func:`app.sync_search.run_sync`)
    and answers ``{"uploaded": N, "index_count": M}``.
    """
    try:
        return sync_search.run_sync(db)
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


@app.post("/admin/cleanup", dependencies=[Depends(require_admin_key)])
def admin_cleanup(db: Session = Depends(get_db)) -> dict:
    """Delete offers whose stated expiry (``valid_through``) has passed.

    Only rows with a ``valid_through`` strictly before today are
    removed; rows without one (the source stated no expiry) are kept
    forever. Answers ``{"deleted": N}``.
    """
    today = datetime.now(timezone.utc).date()
    result = db.execute(
        delete(Offer).where(
            Offer.valid_through.is_not(None), Offer.valid_through < today
        )
    )
    db.commit()
    return {"deleted": result.rowcount or 0}
