"""Application configuration, loaded from environment variables.

If ``DATABASE_URL`` is not set, the application falls back to a local
SQLite file in the project root so development and tests need zero setup.

Managed secrets optionally come from Azure Key Vault: when
``KEYVAULT_URI`` is set, the search API key and the storage
connection string are fetched from the vault through the VM's
managed identity (the Azure Instance Metadata Service token
endpoint). The vault is strictly an override — any failure (no
identity assigned, vault unreachable, secret missing) falls back
silently to the plain environment variables below, so the app keeps
working on machines with no Azure identity at all.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import httpx
from dotenv import load_dotenv

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent

load_dotenv(PROJECT_ROOT / ".env")

DEFAULT_DATABASE_URL = f"sqlite:///{PROJECT_ROOT / 'pfe_radar.db'}"

# Azure Instance Metadata Service: the token endpoint a VM with a
# managed identity uses to authenticate to other Azure services.
IMDS_TOKEN_URL = (
    "http://169.254.169.254/metadata/identity/oauth2/token"
    "?api-version=2018-02-01&resource=https://vault.azure.net"
)
VAULT_API_VERSION = "7.4"
# Short on purpose: the vault is an optional override, and a slow or
# absent metadata endpoint must never stall the application.
VAULT_TIMEOUT_SECONDS = 3.0
VAULT_SECRET_NAMES = ("search-api-key", "storage-connection-string")

# Secrets fetched from the vault, cached for the process lifetime:
# they do not rotate while the app runs, and re-fetching on every
# call would put an IMDS round trip on every search request.
_vault_secrets_cache: dict[str, str] | None = None


def get_database_url() -> str:
    """Return the configured database URL, or the local SQLite default."""
    return os.getenv("DATABASE_URL") or DEFAULT_DATABASE_URL


def get_admin_key() -> str | None:
    """Return the key guarding the ``/admin`` endpoints, or ``None``.

    When ``ADMIN_KEY`` is unset the admin endpoints are disabled
    entirely (they answer 404), so a deployment that never sets it
    exposes no maintenance surface at all.
    """
    return os.getenv("ADMIN_KEY") or None


def _fetch_vault_secrets() -> dict[str, str] | None:
    """Fetch the managed secrets from Key Vault, or ``None``.

    Uses the VM's managed identity: an access token from IMDS, then
    one GET per secret in :data:`VAULT_SECRET_NAMES`. ANY failure —
    no ``KEYVAULT_URI``, no identity, a network error, a missing
    secret — returns ``None`` after a single log line; callers then
    use the environment variables, by design.
    """
    global _vault_secrets_cache
    if _vault_secrets_cache is not None:
        return _vault_secrets_cache
    vault_uri = (os.getenv("KEYVAULT_URI") or "").rstrip("/")
    if not vault_uri:
        return None
    try:
        with httpx.Client(timeout=VAULT_TIMEOUT_SECONDS) as client:
            token_response = client.get(
                IMDS_TOKEN_URL, headers={"Metadata": "true"}
            )
            token_response.raise_for_status()
            access_token = token_response.json()["access_token"]
            headers = {"Authorization": f"Bearer {access_token}"}
            secrets: dict[str, str] = {}
            for name in VAULT_SECRET_NAMES:
                response = client.get(
                    f"{vault_uri}/secrets/{name}",
                    params={"api-version": VAULT_API_VERSION},
                    headers=headers,
                )
                response.raise_for_status()
                secrets[name] = response.json()["value"]
    except Exception:
        logger.warning(
            "Key Vault lookup failed; using environment settings instead.",
            exc_info=True,
        )
        return None
    _vault_secrets_cache = secrets
    return secrets


def get_search_settings() -> tuple[str, str] | None:
    """Return ``(endpoint, api_key)`` for Azure AI Search, or ``None``.

    Both ``AZURE_SEARCH_ENDPOINT`` and an API key must be available;
    when either is missing the managed search layer is disabled and
    callers fall back to plain SQL search. The key comes from Key
    Vault when configured (see the module docstring), else from
    ``AZURE_SEARCH_API_KEY``.
    """
    endpoint = os.getenv("AZURE_SEARCH_ENDPOINT")
    api_key = os.getenv("AZURE_SEARCH_API_KEY")
    vault = _fetch_vault_secrets()
    if vault is not None and vault.get("search-api-key"):
        api_key = vault["search-api-key"]
    if endpoint and api_key:
        return endpoint.rstrip("/"), api_key
    return None


def get_storage_connection_string() -> str | None:
    """Return the Azure Blob Storage connection string, or ``None``.

    Key Vault wins when configured; ``AZURE_STORAGE_CONNECTION_STRING``
    is the fallback (and the only source off Azure).
    """
    vault = _fetch_vault_secrets()
    if vault is not None and vault.get("storage-connection-string"):
        return vault["storage-connection-string"]
    return os.getenv("AZURE_STORAGE_CONNECTION_STRING") or None
