"""Azure AI Search layer for PFE Radar (managed search over the offers).

The offers live in PostgreSQL (see :mod:`app.models`); this module
mirrors them into an Azure AI Search index so the API's free-text
search can rank by relevance instead of substring matching. The index
is a disposable copy — PostgreSQL stays the source of truth, and any
failure here must degrade to the SQL search, never break the API.

Public surface:

- :func:`ensure_index` — create the ``offers`` index when missing.
- :func:`sync_offers` — upload every offer from the database.
- :func:`search_ids` — ranked offer ids for a free-text query.
- :func:`document_count` — how many documents the index holds.

All calls go through the Search REST API with ``httpx`` (already a
project dependency); configuration comes from
:func:`app.config.get_search_settings`.
"""

from __future__ import annotations

from datetime import datetime, time, timezone

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Offer

INDEX_NAME = "offers"
API_VERSION = "2024-07-01"
UPLOAD_BATCH_SIZE = 500
# Free-text queries return at most this many ranked ids; the API then
# applies its own filters and pagination on the hydrated offers.
SEARCH_TOP = 1000
# Descriptions are truncated for indexing only (the database keeps the
# full text): plenty for relevance ranking, and it keeps every
# document comfortably inside the service's size limits.
MAX_DESCRIPTION_CHARS = 8000

# Fields of the ``offers`` index. ``title`` / ``company`` /
# ``description`` / ``skills`` carry the searchable text; ``city`` /
# ``sector`` / ``source`` are filterable and facetable;
# ``published_at`` is filterable and sortable.
INDEX_DEFINITION: dict = {
    "name": INDEX_NAME,
    "fields": [
        {"name": "id", "type": "Edm.String", "key": True, "retrievable": True},
        {"name": "title", "type": "Edm.String", "searchable": True, "retrievable": True},
        {"name": "company", "type": "Edm.String", "searchable": True, "retrievable": True},
        {
            "name": "city",
            "type": "Edm.String",
            "filterable": True,
            "facetable": True,
            "retrievable": True,
        },
        {
            "name": "sector",
            "type": "Edm.String",
            "filterable": True,
            "facetable": True,
            "retrievable": True,
        },
        {
            "name": "skills",
            "type": "Collection(Edm.String)",
            "searchable": True,
            "filterable": True,
            "retrievable": True,
        },
        {"name": "description", "type": "Edm.String", "searchable": True, "retrievable": True},
        {
            "name": "published_at",
            "type": "Edm.DateTimeOffset",
            "filterable": True,
            "sortable": True,
            "retrievable": True,
        },
        {
            "name": "source",
            "type": "Edm.String",
            "filterable": True,
            "facetable": True,
            "retrievable": True,
        },
        {"name": "url", "type": "Edm.String", "retrievable": True},
    ],
}


def _client(client: httpx.Client | None) -> httpx.Client:
    return client if client is not None else httpx.Client(timeout=30.0)


def _headers(api_key: str) -> dict[str, str]:
    return {"api-key": api_key, "Content-Type": "application/json"}


def _index_url(endpoint: str) -> str:
    return f"{endpoint}/indexes/{INDEX_NAME}?api-version={API_VERSION}"


def _docs_url(endpoint: str, action: str) -> str:
    return f"{endpoint}/indexes/{INDEX_NAME}/docs/{action}?api-version={API_VERSION}"


def ensure_index(
    endpoint: str, api_key: str, client: httpx.Client | None = None
) -> None:
    """Create the ``offers`` index when it does not exist yet.

    Uses create-or-update (PUT) so re-running a sync is harmless.
    Raises ``httpx.HTTPStatusError`` on any service error.
    """
    http = _client(client)
    response = http.put(
        _index_url(endpoint), headers=_headers(api_key), json=INDEX_DEFINITION
    )
    response.raise_for_status()


def offer_document(offer: Offer) -> dict:
    """Map one :class:`~app.models.Offer` to its index document.

    ``None`` fields are omitted (the service treats a missing field as
    null); ``published_date`` becomes a UTC midnight
    ``Edm.DateTimeOffset``.
    """
    document: dict = {
        "id": str(offer.id),
        "title": offer.title,
        "company": offer.company,
        "city": offer.city,
        "skills": list(offer.skills or []),
        "description": (offer.description or "")[:MAX_DESCRIPTION_CHARS],
        "source": offer.source or "",
        "url": offer.source_url or "",
    }
    if offer.sector:
        document["sector"] = offer.sector
    if offer.published_date is not None:
        published = datetime.combine(offer.published_date, time.min, tzinfo=timezone.utc)
        document["published_at"] = published.strftime("%Y-%m-%dT%H:%M:%SZ")
    return document


def upload_documents(
    endpoint: str,
    api_key: str,
    documents: list[dict],
    client: httpx.Client | None = None,
) -> None:
    """Upload (merge-or-upload) a batch of documents to the index."""
    if not documents:
        return
    http = _client(client)
    payload = {
        "value": [{"@search.action": "mergeOrUpload", **doc} for doc in documents]
    }
    response = http.post(
        _docs_url(endpoint, "index"), headers=_headers(api_key), json=payload
    )
    response.raise_for_status()
    failures = [
        item
        for item in response.json().get("value", [])
        if not item.get("status", False)
    ]
    if failures:
        keys = ", ".join(str(item.get("key")) for item in failures[:5])
        raise RuntimeError(f"Azure AI Search rejected documents: {keys}")


def sync_offers(
    session: Session,
    endpoint: str,
    api_key: str,
    client: httpx.Client | None = None,
) -> int:
    """Create the index if needed and upload every offer in the database.

    Returns the number of offers uploaded.
    """
    http = _client(client)
    ensure_index(endpoint, api_key, client=http)
    offers = session.execute(select(Offer).order_by(Offer.id)).scalars().all()
    documents = [offer_document(offer) for offer in offers]
    for start in range(0, len(documents), UPLOAD_BATCH_SIZE):
        upload_documents(
            endpoint, api_key, documents[start : start + UPLOAD_BATCH_SIZE], client=http
        )
    return len(documents)


def document_count(
    endpoint: str, api_key: str, client: httpx.Client | None = None
) -> int:
    """Return how many documents the ``offers`` index currently holds."""
    http = _client(client)
    response = http.get(_docs_url(endpoint, "$count"), headers=_headers(api_key))
    response.raise_for_status()
    return int(response.text.strip())


def search_ids(
    endpoint: str,
    api_key: str,
    query: str,
    top: int = SEARCH_TOP,
    client: httpx.Client | None = None,
) -> list[int]:
    """Return the offer ids matching ``query``, best relevance first.

    Raises on any service error — the API layer treats that as "fall
    back to SQL search".
    """
    http = _client(client)
    response = http.post(
        _docs_url(endpoint, "search"),
        headers=_headers(api_key),
        json={"search": query, "top": top, "select": "id"},
    )
    response.raise_for_status()
    ids: list[int] = []
    for hit in response.json().get("value", []):
        try:
            ids.append(int(hit["id"]))
        except (KeyError, TypeError, ValueError):
            continue
    return ids
