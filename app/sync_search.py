"""CLI: synchronise the Azure AI Search index with the database.

Usage: ``python -m app.sync_search``

Creates the ``offers`` index when missing and uploads every offer
from PostgreSQL. Requires ``AZURE_SEARCH_ENDPOINT`` and
``AZURE_SEARCH_API_KEY`` (see :func:`app.config.get_search_settings`);
exits with an error when the managed search layer is not configured.
"""

from __future__ import annotations

import sys

from . import search_index
from .config import get_search_settings
from .db import SessionLocal


def main() -> int:
    settings = get_search_settings()
    if settings is None:
        print(
            "Azure AI Search is not configured "
            "(AZURE_SEARCH_ENDPOINT / AZURE_SEARCH_API_KEY missing).",
            file=sys.stderr,
        )
        return 1
    endpoint, api_key = settings
    with SessionLocal() as session:
        uploaded = search_index.sync_offers(session, endpoint, api_key)
    indexed = search_index.document_count(endpoint, api_key)
    print("Azure AI Search sync — index 'offers'")
    print(f"  Offers uploaded:   {uploaded}")
    print(f"  Documents in index: {indexed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
