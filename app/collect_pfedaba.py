"""Collect public internship offers from pfedaba.ma.

PFE Daba (https://pfedaba.ma) is a public Moroccan platform dedicated to
PFE internships. Its listing is backed by a public JSON API
(``GET /api/internships?page=N``) that requires no login. This collector
walks the **entire** public catalogue — every page, at a polite pace,
with one retry on transient HTTP errors — and upserts **every** offer
into the database. PFE Radar is a general observatory of Moroccan PFE
offers: no field filter is applied at collection time. Each stored
offer is still tagged with the skills extracted from its text and
with the sector the API assigns it (``field_domain``).

Data-layer guarantees:

- **Identity** — every API item carries a stable UUID (``id``) and a
  public ``slug``. Offers are upserted on that identity (falling back to
  the public URL, then to ``(title, company, city)`` for legacy rows),
  so re-running the collector never duplicates an offer: new offers are
  inserted, changed offers are updated in place.
- **Raw archive** — every page response of a run is saved verbatim
  under ``data/raw/<YYYY-MM-DD>/page-<N>.json`` and each stored offer
  points at its page file via ``raw_reference``.
- **Run record** — each run writes a :class:`~app.models.CollectionRun`
  row (pages fetched, offers seen, inserted, updated, catalogue total).

Every collected offer keeps the URL of its public page on pfedaba.ma, so
each row stays traceable to its source. Nothing is invented: titles,
companies, cities, descriptions and dates are copied from the public
listing payload.

Usage:
    python -m app.collect_pfedaba [--pause 1.0] [--raw-dir data/raw]
"""

from __future__ import annotations

import argparse
import csv
import html
import logging
import os
import re
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Collection, Iterator

import httpx
from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, defer

from .db import SessionLocal, init_db, missing_offer_columns
from .models import CollectionRun, Offer
from .skills import KeywordSkillExtractor, SkillExtractor

logger = logging.getLogger(__name__)

BASE_URL = "https://pfedaba.ma"
API_URL = f"{BASE_URL}/api/internships"
SOURCE_NAME = "pfedaba.ma"
DEFAULT_RAW_DIR = Path("data/raw")
DEFAULT_PAUSE = 1.0
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

CSV_COLUMNS = [
    "title",
    "company",
    "city",
    "description",
    "source",
    "source_url",
    "published_date",
]

# Moroccan cities seen in pfedaba.ma locations, used to repair records
# whose provider garbled the company/location fields.
_KNOWN_CITIES = [
    "Casablanca",
    "Rabat",
    "Salé",
    "Tanger",
    "Agadir",
    "Marrakech",
    "Fès",
    "Meknès",
    "Mohammedia",
    "Kénitra",
    "Tétouan",
    "El Jadida",
    "Béni Mellal",
    "Fkih Ben Salah",
    "Oujda",
    "Nador",
    "Laâyoune",
    "Settat",
    "Berrechid",
    "Khémisset",
    "Remote",
    "Télétravail",
]
_CITY_RE = re.compile(
    r"\b(" + "|".join(re.escape(c) for c in _KNOWN_CITIES) + r")\b",
    re.IGNORECASE,
)
_CITY_CANONICAL = {c.lower(): c for c in _KNOWN_CITIES}


def _strip_html(text: str | None, max_chars: int = 1500) -> str:
    """Turn an HTML description into short plain text."""
    if not text:
        return ""
    plain = re.sub(r"<[^>]+>", " ", text)
    plain = html.unescape(plain)
    plain = re.sub(r"\s+", " ", plain).strip()
    if len(plain) > max_chars:
        cut = plain[:max_chars].rsplit(" ", 1)[0]
        plain = cut.rstrip(" ,;:") + "…"
    return plain


def _find_city(*texts: str | None) -> str | None:
    """Return the first known Moroccan city found in ``texts``."""
    for text in texts:
        if not text:
            continue
        match = _CITY_RE.search(text)
        if match:
            return _CITY_CANONICAL[match.group(1).lower()]
    return None


def _clean_record(item: dict[str, Any]) -> dict[str, str]:
    """Normalise one API item into a CSV row.

    Some pfedaba.ma records arrive from external providers with the
    company and location fields swapped (e.g. company="Casablanca
    (Maroc)", location="Centrale Danone"). When the company looks like a
    place and the location does not, swap them back before extracting
    the city.
    """
    title = (item.get("title") or "").strip()
    company = (item.get("company_name") or "").strip()
    location = (item.get("location") or "").strip()

    company_is_place = bool(_CITY_RE.search(company)) and (
        "(Maroc)" in company or company.lower() in _CITY_CANONICAL
    )
    location_is_place = bool(_CITY_RE.search(location))
    if company_is_place and not location_is_place and location:
        company, location = location, company

    city = (
        _find_city(location, title, company)
        or re.sub(r"\s*\(Maroc\)\s*", "", location).strip()
        or "Maroc"
    )

    posted = (item.get("posted_date") or "")[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", posted):
        posted = ""

    slug = (item.get("slug") or "").strip()
    source_url = f"{BASE_URL}/internships/{slug}" if slug else BASE_URL

    return {
        "title": title,
        "company": company,
        "city": city,
        "description": _strip_html(item.get("description")),
        "source": SOURCE_NAME,
        "source_url": source_url,
        "published_date": posted,
    }


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------


def _client_kwargs() -> dict[str, Any]:
    """httpx client arguments that work direct and behind a proxy.

    ``trust_env`` is disabled because some sandboxes export a malformed
    ``no_proxy``; the proxy and CA bundle are picked up explicitly from
    the standard environment variables instead. On a normal machine both
    are unset and httpx connects directly with default verification.
    """
    kwargs: dict[str, Any] = {
        "headers": {"User-Agent": USER_AGENT, "Accept": "application/json"},
        "timeout": 30.0,
        "follow_redirects": True,
        "trust_env": False,
    }
    proxy = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")
    if proxy:
        kwargs["proxy"] = proxy
    ca_bundle = os.environ.get("SSL_CERT_FILE")
    if ca_bundle:
        kwargs["verify"] = ca_bundle
    return kwargs


def _retry_delay(response: httpx.Response | None) -> float:
    """Seconds to wait before the single retry of a failed page fetch.

    A ``429`` waits for the server's ``Retry-After`` when provided
    (capped), otherwise a conservative pause; other transient failures
    wait a short beat.
    """
    if response is not None and response.status_code == 429:
        retry_after = response.headers.get("Retry-After", "")
        try:
            return min(float(retry_after), 30.0)
        except ValueError:
            return 5.0
    return 1.0


def fetch_page(
    client: httpx.Client,
    page: int,
    *,
    retry_delay: float | None = None,
) -> httpx.Response:
    """GET one listing page, retrying exactly once on a transient error.

    Transient means a transport failure (disconnect, timeout, ...) or an
    HTTP ``429`` / ``5xx`` status. Any other error — or a second
    failure — raises.
    """
    last_response: httpx.Response | None = None
    for attempt in (1, 2):
        try:
            response = client.get(API_URL, params={"page": page})
        except httpx.TransportError:
            if attempt == 2:
                raise
            time.sleep(retry_delay if retry_delay is not None else _retry_delay(None))
            continue
        if response.status_code == 429 or response.status_code >= 500:
            last_response = response
            if attempt == 2:
                response.raise_for_status()
            time.sleep(
                retry_delay
                if retry_delay is not None
                else _retry_delay(last_response)
            )
            continue
        response.raise_for_status()
        return response
    raise AssertionError("unreachable")  # pragma: no cover


def walk_catalogue(
    client: httpx.Client,
    *,
    pause: float = DEFAULT_PAUSE,
    retry_delay: float | None = None,
) -> Iterator[tuple[int, dict[str, Any], str]]:
    """Yield ``(page, payload, raw_text)`` for every catalogue page.

    The walk is driven by the API's own ``total_pages`` (page 1 is
    always fetched; its payload states how many pages exist). ``pause``
    seconds separate consecutive page fetches — the API rate-limits
    aggressive walkers with ``429`` responses.
    """
    page = 1
    total_pages = 1
    while page <= total_pages:
        response = fetch_page(client, page, retry_delay=retry_delay)
        payload = response.json()
        total_pages = int(payload.get("total_pages") or page)
        yield page, payload, response.text
        page += 1
        if page <= total_pages and pause > 0:
            time.sleep(pause)


# ---------------------------------------------------------------------------
# Storage — idempotent upsert + run record
# ---------------------------------------------------------------------------


def _to_date(value: str) -> date | None:
    """Parse a normalised ``YYYY-MM-DD`` string; ``None`` if empty/invalid."""
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def _parse_duration(value: Any) -> int | None:
    """Coerce the API's ``duration_months`` to an int; ``None`` if absent."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _clean_sector(value: Any) -> str | None:
    """Normalise a sector label (the API's ``field_domain``).

    Whitespace is collapsed and stripped; a missing, non-string or
    blank value counts as unknown and returns ``None``. Shared with
    the stagiaires.ma collector, which parses the same kind of label
    from its detail pages.
    """
    if not isinstance(value, str):
        return None
    cleaned = re.sub(r"\s+", " ", value).strip()
    return cleaned or None


def _find_existing(
    session: Session,
    *,
    external_id: str | None,
    source_url: str,
    key: tuple[str, str, str],
    missing: Collection[str] = (),
) -> Offer | None:
    """Locate the stored row for an API item, most reliable key first.

    ``missing`` names mapped columns the target table does not have
    (see :func:`app.db.missing_offer_columns`); those columns are
    deferred so the SELECT never names them.
    """
    options = [defer(getattr(Offer, name)) for name in missing]

    def _first(stmt: Any) -> Offer | None:
        if options:
            stmt = stmt.options(*options)
        return session.execute(stmt).scalars().first()

    if external_id:
        found = _first(
            select(Offer).where(
                Offer.source == SOURCE_NAME, Offer.external_id == external_id
            )
        )
        if found is not None:
            return found
    found = _first(select(Offer).where(Offer.source_url == source_url))
    if found is not None:
        return found
    title, company, city = key
    return _first(
        select(Offer).where(
            Offer.title == title, Offer.company == company, Offer.city == city
        )
    )


def upsert_offer(
    session: Session,
    item: dict[str, Any],
    *,
    extractor: SkillExtractor,
    raw_reference: str,
    missing: Collection[str] = (),
) -> str:
    """Insert ``item`` or update its stored row in place.

    Returns ``"inserted"``, ``"updated"`` (a stored field actually
    changed) or ``"unchanged"``. Identity is the API's stable ``id``
    (stored as ``external_id``), with ``source_url`` and
    ``(title, company, city)`` fallbacks for rows collected before
    ``external_id`` existed. The caller commits.

    ``missing`` names mapped columns the target table does not have
    yet (a database predating them): those fields are skipped
    entirely — never read, never written — so the run continues
    without them instead of crashing on SQL that names them.
    """
    row = _clean_record(item)
    external_id = (item.get("id") or "").strip() or None
    published = _to_date(row["published_date"])
    # The payload's expiry equivalent: ``application_deadline`` —
    # stated on only a few listings, ``None`` on the rest (those rows
    # keep a NULL valid_through and are never treated as expired).
    deadline = item.get("application_deadline")
    valid_through = (
        _to_date(deadline[:10]) if isinstance(deadline, str) else None
    )
    duration = _parse_duration(item.get("duration_months"))
    sector = _clean_sector(item.get("field_domain"))
    skills = extractor.extract(f"{row['title']}\n{row['description']}")

    existing = _find_existing(
        session,
        external_id=external_id,
        source_url=row["source_url"],
        key=(row["title"], row["company"], row["city"]),
        missing=missing,
    )
    if existing is None:
        values = {
            "external_id": external_id,
            "title": row["title"],
            "company": row["company"],
            "city": row["city"],
            "sector": sector,
            "description": row["description"],
            "source": row["source"],
            "source_url": row["source_url"],
            "published_date": published,
            "valid_through": valid_through,
            "skills": skills,
            "duration_months": duration,
            "raw_reference": raw_reference,
        }
        if missing:
            # A plain ORM insert names every mapped column and would
            # fail on the absent ones; insert with only the columns
            # the table actually has (table-level defaults still
            # apply to the rest).
            writable = {
                name: value for name, value in values.items() if name not in missing
            }
            session.execute(insert(Offer.__table__).values(**writable))
        else:
            session.add(Offer(**values))
            session.flush()
        return "inserted"

    changed = False
    updates = {
        "external_id": external_id,
        "title": row["title"],
        "company": row["company"],
        "city": row["city"],
        "sector": sector,
        "description": row["description"],
        "source_url": row["source_url"],
        "published_date": published,
        "valid_through": valid_through,
        "skills": skills,
        "duration_months": duration,
        "raw_reference": raw_reference,
    }
    for field, value in updates.items():
        if field in missing:
            continue
        if value is not None and getattr(existing, field) != value:
            setattr(existing, field, value)
            changed = True
    session.flush()
    return "updated" if changed else "unchanged"


def collect(
    session: Session,
    *,
    client: httpx.Client | None = None,
    extractor: SkillExtractor | None = None,
    raw_dir: str | Path = DEFAULT_RAW_DIR,
    pause: float = DEFAULT_PAUSE,
    retry_delay: float | None = None,
) -> CollectionRun:
    """Run one full collection of the pfedaba.ma catalogue into ``session``.

    Walks every page, archives each raw response under
    ``<raw_dir>/<YYYY-MM-DD>/page-<N>.json``, upserts every offer
    (all fields of study — no relevance filter), and records the run.
    Returns the committed
    :class:`CollectionRun`. A page that fails even after its retry
    aborts the run; pages already processed stay committed and the run
    row is still finalised with their counts.

    If the target ``offers`` table predates an optional column (see
    :data:`app.db.OPTIONAL_OFFER_COLUMNS`), a warning is logged and
    the run collects without that field instead of crashing; running
    :func:`app.db.init_db` upgrades the table.
    """
    extractor = extractor or KeywordSkillExtractor()
    missing = missing_offer_columns(session.get_bind())
    if missing:
        logger.warning(
            "The offers table has no %s column(s): this database predates "
            "them (init_db adds them). Collecting without those fields.",
            ", ".join(missing),
        )
    run = CollectionRun(
        source=SOURCE_NAME, started_at=datetime.now(timezone.utc)
    )
    session.add(run)
    session.flush()

    run_date = run.started_at.strftime("%Y-%m-%d")
    archive_dir = Path(raw_dir) / run_date
    archive_dir.mkdir(parents=True, exist_ok=True)

    own_client = client is None
    if own_client:
        client = httpx.Client(**_client_kwargs())
    try:
        for page, payload, raw_text in walk_catalogue(
            client, pause=pause, retry_delay=retry_delay
        ):
            (archive_dir / f"page-{page}.json").write_text(
                raw_text, encoding="utf-8"
            )
            run.pages_fetched += 1
            total = payload.get("total")
            if isinstance(total, int):
                run.catalog_total = total
            raw_reference = f"data/raw/{run_date}/page-{page}.json"
            for item in payload.get("data") or []:
                run.offers_seen += 1
                try:
                    with session.begin_nested():
                        outcome = upsert_offer(
                            session,
                            item,
                            extractor=extractor,
                            raw_reference=raw_reference,
                            missing=missing,
                        )
                except IntegrityError:
                    # Defensive: a key collision with a distinct stored
                    # offer (the (title, company, city) constraint) must
                    # not abort the whole run; the item stays "seen".
                    continue
                if outcome == "inserted":
                    run.offers_inserted += 1
                elif outcome == "updated":
                    run.offers_updated += 1
            session.commit()
    finally:
        run.finished_at = datetime.now(timezone.utc)
        session.commit()
        if own_client:
            client.close()
    return run


def write_csv(rows: list[dict[str, str]], out_path: str | Path) -> Path:
    """Write collected rows to ``out_path`` with the importer's columns."""
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    return path


def main(argv: list[str] | None = None) -> None:
    """CLI entry point: collect the full pfedaba.ma catalogue into the DB."""
    parser = argparse.ArgumentParser(
        description="Collect public PFE offers from pfedaba.ma into the database."
    )
    parser.add_argument(
        "--pause",
        type=float,
        default=DEFAULT_PAUSE,
        help="Seconds between page fetches (the API rate-limits fast walkers).",
    )
    parser.add_argument(
        "--raw-dir",
        default=str(DEFAULT_RAW_DIR),
        help="Root directory for the raw response archive.",
    )
    args = parser.parse_args(argv)

    init_db()
    with SessionLocal() as session:
        run = collect(session, raw_dir=args.raw_dir, pause=args.pause)
        total = session.query(Offer).count()

    print(f"Collection run #{run.id} — {SOURCE_NAME}")
    print(f"  Pages fetched:    {run.pages_fetched}")
    print(f"  Catalogue total:  {run.catalog_total}")
    print(f"  Offers seen:      {run.offers_seen}")
    print(f"  Offers inserted:  {run.offers_inserted}")
    print(f"  Offers updated:   {run.offers_updated}")
    print(f"  Total offers in database: {total}")


if __name__ == "__main__":
    main()
