"""Collect public internship offers from stagiaires.ma.

Stagiaires.ma (https://www.stagiaires.ma) is a public Moroccan platform
for internships and first jobs. This collector reads its **public HTML
pages only** — no login, no account, no session cookie beyond the
anonymous cookie jar of a plain HTTP client — and stores every offer it
finds. PFE Radar is a general observatory of Moroccan PFE offers, so
there is deliberately **no relevance filter**: all offer types are
stored; the keyword skill extractor still runs to tag each offer with
the skills it mentions.

How the data is read:

- The listing page ``/stage-emploi-maroc`` is server-rendered and
  embeds one schema.org ``JobPosting`` JSON-LD block per recent offer
  (title, company, city, publication date, full description, and the
  canonical detail URL ``/stage-emploi-maroc/<id>``). The filtered
  listing pages (by sector, city, contract type...) render their offers
  client-side only, so the main listing is the walk's entry point.
- Each offer's detail page is then fetched for its own JSON-LD block
  and its embedded props (sector, contract type, work mode, stage
  type). Of those four props only the sector has a model column — it
  is persisted; the other three are parsed (and covered by tests)
  but not stored.
- Finally the collector **walks the catalogue by id**: detail URLs
  are sequential (``/stage-emploi-maroc/<id>``), so from the newest
  id on the listing page it descends id by id, parsing each page the
  same way. A *watermark* — the highest id already stored — bounds
  the walk on later runs (only ids above it are attempted). The
  first walk (no watermark) is a backfill: it keeps descending while
  offers are still within their validity window and stops after a
  long streak of expired offers / non-offer pages. Only offers whose
  ``validThrough`` has not passed are stored; expired ones and
  non-offer pages are counted and skipped.

Access rules (the site's robots.txt, verified 2026-12-05):

- ``User-Agent: *`` — ``Allow: /``, ``Disallow: /api/``,
  ``Disallow: /under-maintenance/``, ``Disallow: /*?*`` (any URL with a
  query string) and ``Crawl-delay: 1``. This collector therefore only
  ever requests path-based URLs (never a query string) and pauses at
  least one second between requests.
- No bot protection is defeated: if a page answers with a Cloudflare
  challenge instead of content, the run aborts with
  :class:`ChallengeError`.

Data-layer guarantees mirror :mod:`app.collect_pfedaba`: idempotent
upserts keyed on the source's stable identity (the numeric offer id in
the detail URL, stored as ``external_id``, with ``source_url`` and
``(title, company, city)`` fallbacks scoped to this source), a raw
archive of every fetched page under ``data/raw/<YYYY-MM-DD>/``, and a
:class:`~app.models.CollectionRun` row per run.

Usage:
    python -m app.collect_stagiaires [--pause 1.0] [--walk-pause 1.2]
        [--no-walk] [--max-pages N] [--raw-dir data/raw]
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Collection

import httpx
from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, defer

from .collect_pfedaba import (
    _clean_sector,
    _find_city,
    _retry_delay,
    _strip_html,
    _to_date,
)
from .db import SessionLocal, init_db, missing_offer_columns
from .models import CollectionRun, Offer
from .skills import KeywordSkillExtractor, SkillExtractor

logger = logging.getLogger(__name__)

BASE_URL = "https://www.stagiaires.ma"
LISTING_URL = f"{BASE_URL}/stage-emploi-maroc"
SOURCE_NAME = "stagiaires.ma"
DEFAULT_RAW_DIR = Path("data/raw")
# robots.txt asks for Crawl-delay: 1 — never pace faster than this.
DEFAULT_PAUSE = 1.0
# The catalogue walk fetches one page per offer id; pace it a little
# more gently than the crawl-delay minimum.
DEFAULT_WALK_PAUSE = 1.2
# Backfill stop rule: this many consecutive expired offers / non-offer
# pages while descending means the walk has passed the window of
# still-valid offers (they stay valid ~30 days, ~30 new offers a day).
EXPIRED_STREAK_LIMIT = 150
# The one unambiguous marker of a Cloudflare interstitial page. Other
# challenge strings (``challenge-platform``...) also appear in the
# scripts of genuine pages, so walk pages — where a non-offer page is
# an expected, non-fatal outcome — are only challenged on this one.
_INTERSTITIAL_MARKER = "Just a moment"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_JOBPOSTING_MARKER = '{"@context":"https://schema.org","@type":"JobPosting"'
_DETAIL_ID_RE = re.compile(r"/stage-emploi-maroc/(\d+)")
# Markers of a Cloudflare interstitial — content we must not try to
# work around; the run stops instead (see ChallengeError).
_CHALLENGE_MARKERS = ("Just a moment", "challenge-platform", "/cdn-cgi/challenge")

# Conservative duration patterns ("durée de 6 mois", "stage de 6 mois",
# "6 mois de stage"). Anything less explicit is left unknown.
_DURATION_RES = [
    re.compile(r"durée\s*(?:du stage\s*)?(?:de|:)\s*(\d{1,2})\s*mois", re.IGNORECASE),
    re.compile(r"stage\s*(?:de|d['’]une durée de)\s*(\d{1,2})\s*mois", re.IGNORECASE),
    re.compile(r"(\d{1,2})\s*mois\s+de\s+stage", re.IGNORECASE),
]


class ChallengeError(RuntimeError):
    """A page answered with a bot-protection challenge instead of content."""


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------


def _client_kwargs() -> dict[str, Any]:
    """httpx client arguments for an anonymous, cookie-keeping session.

    Same proxy / CA handling as the pfedaba collector (explicit
    environment pickup, ``trust_env`` off); the session is a plain
    browser-like one — no credentials of any kind.
    """
    kwargs: dict[str, Any] = {
        "headers": {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
        },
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


def fetch_url(
    client: httpx.Client,
    url: str,
    *,
    retry_delay: float | None = None,
) -> httpx.Response:
    """GET ``url``, retrying exactly once on a transient error.

    Transient means a transport failure or an HTTP ``429`` / ``5xx``
    status. Any other error — or a second failure — raises.
    """
    last_response: httpx.Response | None = None
    for attempt in (1, 2):
        try:
            response = client.get(url)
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


def _assert_usable_page(html_text: str, url: str) -> None:
    """Raise if ``html_text`` is a bot challenge or carries no offers.

    A Cloudflare interstitial is never worked around — the run stops.
    A page without any JobPosting block is treated the same way: the
    site's shape changed (or the challenge is served in a new form),
    and silently recording an empty run would hide it. Note that
    genuine pages also load Cloudflare's bot-management scripts, so
    challenge markers only count when no offer content is present.
    """
    if _JOBPOSTING_MARKER in html_text:
        return
    if any(marker in html_text for marker in _CHALLENGE_MARKERS):
        raise ChallengeError(
            f"{url} answered with a bot-protection challenge; "
            "collection stopped (challenges are never bypassed)."
        )
    raise ChallengeError(
        f"{url} contains no JobPosting block; the page shape may "
        "have changed — collection stopped rather than guessing."
    )


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def extract_jobpostings(html_text: str) -> list[dict[str, Any]]:
    """Return the schema.org JobPosting objects embedded in a page.

    The blocks appear as raw JSON inside the page's React Server
    Components stream (and, on detail pages, in a
    ``<script type="application/ld+json">`` tag). Each object is lifted
    out with a balanced-brace scan that honours JSON string escapes,
    then decoded with :func:`json.loads`. Results are deduplicated by
    offer URL, in page order.
    """
    postings: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    start = 0
    while True:
        index = html_text.find(_JOBPOSTING_MARKER, start)
        if index < 0:
            break
        depth, in_string, escaped, cursor = 0, False, False, index
        while cursor < len(html_text):
            char = html_text[cursor]
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = not in_string
            elif not in_string:
                if char == "{":
                    depth += 1
                elif char == "}":
                    depth -= 1
                    if depth == 0:
                        break
            cursor += 1
        try:
            posting = json.loads(html_text[index : cursor + 1])
        except json.JSONDecodeError:
            posting = None
        start = cursor + 1
        if not isinstance(posting, dict):
            continue
        url = posting.get("url") or ""
        if url in seen_urls:
            continue
        seen_urls.add(url)
        postings.append(posting)
    return postings


def _props_value(html_text: str, key: str) -> str | None:
    """Read one string field from a detail page's embedded props object.

    The props are serialised inside the RSC stream with escaped quotes
    (``\\"sector\\":\\"Hôtellerie\\"``). ``$undefined`` and other RSC
    placeholder tokens count as missing.
    """
    match = re.search(
        r'\\"' + re.escape(key) + r'\\":\\"([^"\\]*)\\"', html_text
    )
    if not match:
        return None
    try:
        value = json.loads(f'"{match.group(1)}"')
    except json.JSONDecodeError:
        return None
    if not isinstance(value, str) or not value or value.startswith("$"):
        return None
    return value


def parse_detail_props(html_text: str) -> dict[str, str | None]:
    """Extract the offer props embedded in a detail page.

    Returns ``sector``, ``contract_type``, ``work_type`` and
    ``stage_type`` (any of them ``None`` when the page leaves it
    unset). The sector is persisted on the offer; the other three
    have no model column yet and are parsed for the record (and
    tested) only.
    """
    return {
        "sector": _props_value(html_text, "sector"),
        "contract_type": _props_value(html_text, "contractType"),
        "work_type": _props_value(html_text, "workType"),
        "stage_type": _props_value(html_text, "type_stage"),
    }


def _external_id(posting: dict[str, Any]) -> str | None:
    """The numeric offer id from the canonical detail URL, if present."""
    match = _DETAIL_ID_RE.search(posting.get("url") or "")
    return match.group(1) if match else None


def _parse_duration(text: str) -> int | None:
    """A duration in months stated explicitly in ``text``, else ``None``."""
    for pattern in _DURATION_RES:
        match = pattern.search(text or "")
        if match:
            months = int(match.group(1))
            if 1 <= months <= 24:
                return months
    return None


def _clean_record(posting: dict[str, Any]) -> dict[str, str]:
    """Normalise one JobPosting block into storage fields."""
    title = (posting.get("title") or "").strip()

    organisation = posting.get("hiringOrganization") or {}
    company = (organisation.get("name") or "").strip()

    location = posting.get("jobLocation") or {}
    if isinstance(location, list):
        location = location[0] if location else {}
    address = location.get("address") or {}
    locality = (address.get("addressLocality") or "").strip()
    city = _find_city(locality, title) or locality or "Maroc"

    posted = (posting.get("datePosted") or "")[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", posted):
        posted = ""

    return {
        "title": title,
        "company": company,
        "city": city,
        "description": _strip_html(posting.get("description")),
        "source": SOURCE_NAME,
        "source_url": (posting.get("url") or "").strip() or LISTING_URL,
        "published_date": posted,
    }


def _detail_url(offer_id: int) -> str:
    """The canonical detail-page URL for a numeric offer id."""
    return f"{BASE_URL}/stage-emploi-maroc/{offer_id}"


def _valid_through(posting: dict[str, Any]) -> date | None:
    """The offer's ``validThrough`` date, or ``None`` if not stated.

    Schema.org allows a full timestamp; only its date part matters
    here. A missing or unparseable value returns ``None`` — the offer
    is then treated as still valid (nothing proves it expired).
    """
    raw = posting.get("validThrough")
    if not isinstance(raw, str) or not raw:
        return None
    return _to_date(raw[:10])


def _raise_if_interstitial(html_text: str, url: str) -> None:
    """Abort the run if a walk page is a Cloudflare interstitial.

    Unlike the listing page — where a page without offers is always
    suspicious — a walk page may legitimately hold no offer (a gap in
    the id sequence, another content type), so only the interstitial's
    own title marker counts as a challenge here. Challenges are never
    bypassed.
    """
    if _JOBPOSTING_MARKER not in html_text and _INTERSTITIAL_MARKER in html_text:
        raise ChallengeError(
            f"{url} answered with a bot-protection challenge; "
            "collection stopped (challenges are never bypassed)."
        )


# ---------------------------------------------------------------------------
# Storage — idempotent upsert + run record
# ---------------------------------------------------------------------------


def _find_existing(
    session: Session,
    *,
    external_id: str | None,
    source_url: str,
    key: tuple[str, str, str],
    missing: Collection[str] = (),
) -> Offer | None:
    """Locate the stored row for an offer, most reliable key first.

    Every lookup is scoped to this source: the ``(title, company,
    city)`` uniqueness constraint spans sources, so a stagiaires.ma
    offer must never "match" (and overwrite) a row another collector
    stored — such a collision surfaces as an IntegrityError instead
    and the item is skipped for this run.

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
    found = _first(
        select(Offer).where(
            Offer.source == SOURCE_NAME, Offer.source_url == source_url
        )
    )
    if found is not None:
        return found
    title, company, city = key
    return _first(
        select(Offer).where(
            Offer.source == SOURCE_NAME,
            Offer.title == title,
            Offer.company == company,
            Offer.city == city,
        )
    )


def upsert_offer(
    session: Session,
    posting: dict[str, Any],
    *,
    extractor: SkillExtractor,
    raw_reference: str,
    sector: str | None = None,
    missing: Collection[str] = (),
) -> str:
    """Insert ``posting`` or update its stored row in place.

    Returns ``"inserted"``, ``"updated"`` (a stored field actually
    changed) or ``"unchanged"``. Identity is the numeric offer id from
    the detail URL (stored as ``external_id``), with ``source_url`` and
    ``(title, company, city)`` fallbacks scoped to this source. The
    caller commits. Every offer is stored — there is no relevance
    filter; the extractor only tags skills.

    ``sector`` is the label parsed from the offer's detail page (see
    :func:`parse_detail_props`); ``None`` — e.g. when the detail page
    could not be fetched — never erases a sector stored earlier.
    ``missing`` names mapped columns the target table does not have
    yet: those fields are skipped entirely so the run continues
    without them instead of crashing.
    """
    row = _clean_record(posting)
    external_id = _external_id(posting)
    published = _to_date(row["published_date"])
    valid_through = _valid_through(posting)
    duration = _parse_duration(row["description"])
    sector = _clean_sector(sector)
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
            # See collect_pfedaba.upsert_offer: insert with only the
            # columns the table actually has.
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


def _stored_watermark(session: Session) -> int | None:
    """The highest stagiaires.ma offer id already stored, if any.

    This is the walk's incremental bound: ids at or below it were
    attempted by earlier runs. ``None`` (nothing stored yet) puts the
    next walk in backfill mode.
    """
    values = (
        session.execute(
            select(Offer.external_id).where(
                Offer.source == SOURCE_NAME, Offer.external_id.is_not(None)
            )
        )
        .scalars()
        .all()
    )
    numeric = [int(value) for value in values if value and value.isdigit()]
    return max(numeric) if numeric else None


def _walk_catalogue(
    session: Session,
    *,
    client: httpx.Client,
    extractor: SkillExtractor,
    run: CollectionRun,
    archive_dir: Path,
    run_date: str,
    missing: Collection[str],
    newest_id: int,
    watermark: int | None,
    pause: float,
    retry_delay: float | None,
    max_pages: int | None,
) -> tuple[int, int]:
    """Descend the id sequence from ``newest_id``, storing valid offers.

    Two modes, chosen by ``watermark``:

    - **Incremental** (a watermark exists): every id in
      ``watermark + 1 .. newest_id`` is attempted exactly once — the
      offers published since the previous run.
    - **Backfill** (no watermark): the descent continues past the
      currently-valid window and stops after
      :data:`EXPIRED_STREAK_LIMIT` consecutive expired offers /
      non-offer pages, or at id 1.

    An offer is stored only while its ``validThrough`` has not passed
    (a missing ``validThrough`` counts as still valid). Expired offers
    and pages without a JobPosting block (gaps in the sequence, other
    content types, missing pages) are skipped and counted. Returns
    ``(skipped_expired, gaps)``; the run's own counters
    (``pages_fetched``, ``offers_seen``, ``offers_inserted``,
    ``offers_updated``) are updated in place and committed per offer.
    A Cloudflare interstitial aborts the walk with
    :class:`ChallengeError`, like everywhere else in this collector.
    """
    today = datetime.now(timezone.utc).date()
    backfill = watermark is None
    lower_bound = 0 if backfill else watermark
    skipped_expired = 0
    gaps = 0
    streak = 0

    offer_id = newest_id
    while offer_id > lower_bound:
        if max_pages is not None and run.pages_fetched >= max_pages:
            logger.info(
                "Walk stopped at id %d: page budget (%d) reached.",
                offer_id,
                max_pages,
            )
            break
        if pause > 0:
            time.sleep(pause)
        url = _detail_url(offer_id)
        try:
            response = fetch_url(client, url, retry_delay=retry_delay)
        except httpx.HTTPError:
            # Missing page (404) or a fetch that failed even after its
            # retry: a gap in the sequence, never a run failure.
            gaps += 1
            streak += 1
            if backfill and streak >= EXPIRED_STREAK_LIMIT:
                break
            offer_id -= 1
            continue
        run.pages_fetched += 1
        page_file = archive_dir / f"stagiaires-offer-{offer_id}.html"
        page_file.write_text(response.text, encoding="utf-8")
        html_text = response.text
        _raise_if_interstitial(html_text, url)
        postings = extract_jobpostings(html_text)
        if not postings:
            gaps += 1
            streak += 1
            if backfill and streak >= EXPIRED_STREAK_LIMIT:
                break
            offer_id -= 1
            continue
        posting = postings[0]
        run.offers_seen += 1
        valid_through = _valid_through(posting)
        if valid_through is not None and valid_through < today:
            skipped_expired += 1
            streak += 1
            if backfill and streak >= EXPIRED_STREAK_LIMIT:
                break
            offer_id -= 1
            continue
        # A still-valid offer: the expired/gap streak is broken.
        streak = 0
        sector = parse_detail_props(html_text)["sector"]
        raw_reference = f"data/raw/{run_date}/stagiaires-offer-{offer_id}.html"
        try:
            with session.begin_nested():
                outcome = upsert_offer(
                    session,
                    posting,
                    extractor=extractor,
                    raw_reference=raw_reference,
                    sector=sector,
                    missing=missing,
                )
        except IntegrityError:
            # Same cross-source collision rule as the listing walk:
            # skip the item, keep going.
            outcome = "unchanged"
        if outcome == "inserted":
            run.offers_inserted += 1
        elif outcome == "updated":
            run.offers_updated += 1
        session.commit()
        offer_id -= 1

    logger.info(
        "Catalogue walk: %s mode, newest id %d, watermark %s — "
        "%d expired offer(s) skipped, %d gap(s).",
        "backfill" if backfill else "incremental",
        newest_id,
        watermark,
        skipped_expired,
        gaps,
    )
    return skipped_expired, gaps


def collect(
    session: Session,
    *,
    client: httpx.Client | None = None,
    extractor: SkillExtractor | None = None,
    raw_dir: str | Path = DEFAULT_RAW_DIR,
    pause: float = DEFAULT_PAUSE,
    retry_delay: float | None = None,
    walk: bool = True,
    max_pages: int | None = None,
    walk_pause: float = DEFAULT_WALK_PAUSE,
    force_backfill: bool = False,
) -> CollectionRun:
    """Run one collection of stagiaires.ma into ``session``.

    Fetches the listing page, then each offer's detail page (at least
    ``pause`` seconds between requests — the site's crawl-delay is 1),
    archives every fetched page under
    ``<raw_dir>/<YYYY-MM-DD>/stagiaires-*.html``, upserts every offer
    found, and records the run. A detail page that fails even after its
    retry does not lose the offer: the listing page's own JobPosting
    block is stored instead. A challenged or offer-less listing page
    aborts the run with :class:`ChallengeError`.

    Unless ``walk`` is false, the run then walks the catalogue by id
    (see :func:`_walk_catalogue`): an incremental descent from the
    listing's newest id down to the stored watermark, or a full
    backfill when nothing is stored yet — or when ``force_backfill``
    is set, which re-descends the whole valid window even when a
    watermark already exists (a database that only ever saw the
    listing's top 10 must be backfilled this way). ``max_pages`` caps
    the total number of pages fetched by the whole run (listing,
    detail pages and walk alike); ``walk_pause`` paces the walk's
    fetches. The walk's extra counters are not model columns — they
    ride on the returned run as the plain attributes
    ``walk_skipped_expired`` and ``walk_gaps`` and are written to
    the log.

    If the target ``offers`` table predates an optional column (see
    :data:`app.db.OPTIONAL_OFFER_COLUMNS`), a warning is logged and
    the run collects without that field instead of crashing.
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
    # Not model columns: the walk's skip counters, for the log and the
    # CLI summary (see the docstring).
    run.walk_skipped_expired = 0
    run.walk_gaps = 0
    # Read the watermark before the listing pass stores anything: it
    # must describe the database as earlier runs left it. A forced
    # backfill ignores it — the walk re-descends the whole valid
    # window even when offers are already stored.
    watermark = None if force_backfill else _stored_watermark(session)

    run_date = run.started_at.strftime("%Y-%m-%d")
    archive_dir = Path(raw_dir) / run_date
    archive_dir.mkdir(parents=True, exist_ok=True)

    own_client = client is None
    if own_client:
        client = httpx.Client(**_client_kwargs())
    try:
        listing = fetch_url(client, LISTING_URL, retry_delay=retry_delay)
        run.pages_fetched += 1
        listing_file = archive_dir / "stagiaires-listing.html"
        listing_file.write_text(listing.text, encoding="utf-8")
        _assert_usable_page(listing.text, LISTING_URL)
        listing_reference = f"data/raw/{run_date}/stagiaires-listing.html"

        postings = extract_jobpostings(listing.text)
        run.offers_seen = len(postings)
        session.commit()

        for posting in postings:
            if pause > 0:
                time.sleep(pause)
            external_id = _external_id(posting)
            detail_url = posting.get("url") or LISTING_URL
            record = posting
            sector: str | None = None
            raw_reference = listing_reference
            detail = None
            if max_pages is None or run.pages_fetched < max_pages:
                try:
                    detail = fetch_url(
                        client, detail_url, retry_delay=retry_delay
                    )
                    run.pages_fetched += 1
                except httpx.HTTPError:
                    detail = None
            if detail is not None:
                detail_file = archive_dir / f"stagiaires-offer-{external_id}.html"
                detail_file.write_text(detail.text, encoding="utf-8")
                detail_postings = extract_jobpostings(detail.text)
                if detail_postings:
                    record = detail_postings[0]
                sector = parse_detail_props(detail.text)["sector"]
                raw_reference = (
                    f"data/raw/{run_date}/stagiaires-offer-{external_id}.html"
                )
            try:
                with session.begin_nested():
                    outcome = upsert_offer(
                        session,
                        record,
                        extractor=extractor,
                        raw_reference=raw_reference,
                        sector=sector,
                        missing=missing,
                    )
            except IntegrityError:
                # A (title, company, city) collision with a row owned
                # by another source: skip the item, keep the run going.
                continue
            if outcome == "inserted":
                run.offers_inserted += 1
            elif outcome == "updated":
                run.offers_updated += 1
            session.commit()

        if walk:
            listing_ids = [
                int(value)
                for posting in postings
                if (value := _external_id(posting)) and value.isdigit()
            ]
            if listing_ids:
                skipped_expired, gaps = _walk_catalogue(
                    session,
                    client=client,
                    extractor=extractor,
                    run=run,
                    archive_dir=archive_dir,
                    run_date=run_date,
                    missing=missing,
                    newest_id=max(listing_ids),
                    watermark=watermark,
                    pause=walk_pause,
                    retry_delay=retry_delay,
                    max_pages=max_pages,
                )
                run.walk_skipped_expired = skipped_expired
                run.walk_gaps = gaps
                session.commit()
    finally:
        run.finished_at = datetime.now(timezone.utc)
        session.commit()
        if own_client:
            client.close()
    return run


def main(argv: list[str] | None = None) -> None:
    """CLI entry point: collect stagiaires.ma offers into the database."""
    parser = argparse.ArgumentParser(
        description="Collect public offers from stagiaires.ma into the database."
    )
    parser.add_argument(
        "--pause",
        type=float,
        default=DEFAULT_PAUSE,
        help="Seconds between requests (robots.txt crawl-delay is 1; "
        "values below 1 are raised to 1).",
    )
    parser.add_argument(
        "--walk-pause",
        type=float,
        default=DEFAULT_WALK_PAUSE,
        help="Seconds between catalogue-walk requests (robots.txt "
        "crawl-delay is 1; values below 1 are raised to 1).",
    )
    parser.add_argument(
        "--no-walk",
        action="store_true",
        help="Listing scrape only; skip the catalogue walk by id.",
    )
    parser.add_argument(
        "--force-backfill",
        action="store_true",
        help="Ignore the stored watermark and re-descend the whole "
        "currently-valid window (needed once when the database only "
        "ever saw the listing's top 10).",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=None,
        help="Cap the total number of pages fetched by this run.",
    )
    parser.add_argument(
        "--raw-dir",
        default=str(DEFAULT_RAW_DIR),
        help="Root directory for the raw page archive.",
    )
    args = parser.parse_args(argv)
    pause = max(args.pause, DEFAULT_PAUSE)
    walk_pause = max(args.walk_pause, DEFAULT_PAUSE)

    init_db()
    with SessionLocal() as session:
        run = collect(
            session,
            raw_dir=args.raw_dir,
            pause=pause,
            walk=not args.no_walk,
            max_pages=args.max_pages,
            walk_pause=walk_pause,
            force_backfill=args.force_backfill,
        )
        total = (
            session.query(Offer).filter_by(source=SOURCE_NAME).count()
        )

    print(f"Collection run #{run.id} — {SOURCE_NAME}")
    print(f"  Pages fetched:    {run.pages_fetched}")
    print(f"  Offers seen:      {run.offers_seen}")
    print(f"  Offers inserted:  {run.offers_inserted}")
    print(f"  Offers updated:   {run.offers_updated}")
    print(
        f"  Walk — expired offers skipped: "
        f"{getattr(run, 'walk_skipped_expired', 0)}"
    )
    print(f"  Walk — pages without an offer: {getattr(run, 'walk_gaps', 0)}")
    print(f"  Total {SOURCE_NAME} offers in database: {total}")


if __name__ == "__main__":
    main()
