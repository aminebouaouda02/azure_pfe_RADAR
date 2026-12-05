"""Application configuration, loaded from environment variables.

If ``DATABASE_URL`` is not set, the application falls back to a local
SQLite file in the project root so development and tests need zero setup.
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent

load_dotenv(PROJECT_ROOT / ".env")

DEFAULT_DATABASE_URL = f"sqlite:///{PROJECT_ROOT / 'pfe_radar.db'}"


def get_database_url() -> str:
    """Return the configured database URL, or the local SQLite default."""
    return os.getenv("DATABASE_URL") or DEFAULT_DATABASE_URL


def get_search_settings() -> tuple[str, str] | None:
    """Return ``(endpoint, api_key)`` for Azure AI Search, or ``None``.

    Both ``AZURE_SEARCH_ENDPOINT`` and ``AZURE_SEARCH_API_KEY`` must be
    set; when either is missing the managed search layer is disabled
    and callers fall back to plain SQL search.
    """
    endpoint = os.getenv("AZURE_SEARCH_ENDPOINT")
    api_key = os.getenv("AZURE_SEARCH_API_KEY")
    if endpoint and api_key:
        return endpoint.rstrip("/"), api_key
    return None


def get_storage_connection_string() -> str | None:
    """Return the Azure Blob Storage connection string, or ``None``."""
    return os.getenv("AZURE_STORAGE_CONNECTION_STRING") or None
