"""Tests for the Key Vault loader in :mod:`app.config`.

When ``KEYVAULT_URI`` is set, the search API key and the storage
connection string come from the vault (fetched with a managed-
identity token from IMDS); ANY failure falls back silently to the
environment variables. All HTTP is faked — no real network here.
"""

import httpx
import pytest

from app import config

VAULT_URI = "https://pfe-radar-kv01.vault.azure.net/"
ENV_SEARCH_KEY = "env-search-key"
ENV_STORAGE = "env-storage-connection"
VAULT_SEARCH_KEY = "vault-search-key"
VAULT_STORAGE = "vault-storage-connection"
ENDPOINT = "https://pfe-radar-search.search.windows.net"


class FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class FakeClient:
    """Routes config's GETs by URL; records the calls it received."""

    calls: list[tuple[str, dict]] = []

    def __init__(self, timeout: float | None = None):
        pass

    def __enter__(self) -> "FakeClient":
        return self

    def __exit__(self, *exc) -> None:
        return None

    def get(self, url: str, headers=None, params=None) -> FakeResponse:
        FakeClient.calls.append((url, headers or {}))
        if "169.254.169.254" in url:
            return FakeResponse({"access_token": "fake-imds-token"})
        if url.endswith("/secrets/search-api-key"):
            return FakeResponse({"value": VAULT_SEARCH_KEY})
        if url.endswith("/secrets/storage-connection-string"):
            return FakeResponse({"value": VAULT_STORAGE})
        raise AssertionError(f"unexpected URL: {url}")  # pragma: no cover


class FailingClient(FakeClient):
    """IMDS is unreachable — the no-managed-identity case."""

    def get(self, url: str, headers=None, params=None) -> FakeResponse:
        raise httpx.ConnectError("no route to IMDS", request=httpx.Request("GET", url))


@pytest.fixture(autouse=True)
def _reset_vault_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "_vault_secrets_cache", None)
    FakeClient.calls = []


@pytest.fixture()
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZURE_SEARCH_ENDPOINT", ENDPOINT)
    monkeypatch.setenv("AZURE_SEARCH_API_KEY", ENV_SEARCH_KEY)
    monkeypatch.setenv("AZURE_STORAGE_CONNECTION_STRING", ENV_STORAGE)


def test_vault_values_win_when_fetch_succeeds(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KEYVAULT_URI", VAULT_URI)
    monkeypatch.setattr(config.httpx, "Client", FakeClient)

    assert config.get_search_settings() == (ENDPOINT, VAULT_SEARCH_KEY)
    assert config.get_storage_connection_string() == VAULT_STORAGE

    # The token from IMDS authenticated the secret reads.
    secret_calls = [h for url, h in FakeClient.calls if "/secrets/" in url]
    assert secret_calls and all(
        h.get("Authorization") == "Bearer fake-imds-token" for h in secret_calls
    )


def test_vault_failure_falls_back_to_env(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KEYVAULT_URI", VAULT_URI)
    monkeypatch.setattr(config.httpx, "Client", FailingClient)

    assert config.get_search_settings() == (ENDPOINT, ENV_SEARCH_KEY)
    assert config.get_storage_connection_string() == ENV_STORAGE


def test_no_vault_uri_means_no_http(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KEYVAULT_URI", "")

    def forbidden_client(*args, **kwargs):  # pragma: no cover
        raise AssertionError("no HTTP client may be built without KEYVAULT_URI")

    monkeypatch.setattr(config.httpx, "Client", forbidden_client)
    assert config.get_search_settings() == (ENDPOINT, ENV_SEARCH_KEY)
    assert config.get_storage_connection_string() == ENV_STORAGE
