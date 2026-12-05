"""CLI: synchronise the Azure AI Search index with the database.

Usage: ``python -m app.sync_search``

Creates the ``offers`` index when missing and uploads every offer
from PostgreSQL. Requires ``AZURE_SEARCH_ENDPOINT`` and
``AZURE_SEARCH_API_KEY`` (see :func:`app.config.get_search_settings`);
exits with an error when the managed search layer is not configured.

The sync itself lives in :func:`run_sync` so the API's
``POST /admin/sync-search`` endpoint runs exactly the same flow.
"""

from __future__ import annotations

import sys

from sqlalchemy.orm import Session

from . import search_index
from .config import get_search_settings
from .db import SessionLocal


def run_sync(session: Session) -> dict[str, int]:
    """Synchronise the search index with the offers in ``session``.

    Returns ``{"uploaded": N, "index_count": M}`` — the offers sent
    to the index and the documents the index holds afterwards.
    Raises :class:`RuntimeError` when the managed search layer is not
    configured; service errors propagate as ``httpx`` exceptions.
    """
    settings = get_search_settings()
    if settings is None:
        raise RuntimeError(
            "Azure AI Search is not configured "
            "(AZURE_SEARCH_ENDPOINT / AZURE_SEARCH_API_KEY missing)."
        )
    endpoint, api_key = settings
    uploaded = search_index.sync_offers(session, endpoint, api_key)
    indexed = search_index.document_count(endpoint, api_key)
    return {"uploaded": uploaded, "index_count": indexed}


def main() -> int:
    with SessionLocal() as session:
        try:
            result = run_sync(session)
        except RuntimeError as error:
            print(error, file=sys.stderr)
            return 1
    print("Azure AI Search sync — index 'offers'")
    print(f"  Offers uploaded:   {result['uploaded']}")
    print(f"  Documents in index: {result['index_count']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
