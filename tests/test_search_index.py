"""Tests for the Azure AI Search layer (all HTTP faked, no live calls)."""

import json
from datetime import date

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import search_index
from app.models import Base, Offer

ENDPOINT = "https://example.search.windows.net"
API_KEY = "test-key"


def make_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def sample_offer(**overrides) -> Offer:
    values = dict(
        id=42,
        title="Stage PFE Data & IA",
        company="Alpha",
        city="Casablanca",
        sector="Data Science et IA",
        description="Assistant RAG et LLM en Python.",
        source="pfedaba.ma",
        source_url="https://example.ma/42",
        published_date=date(2026, 12, 1),
        skills=["Python", "RAG"],
    )
    values.update(overrides)
    return Offer(**values)


def test_offer_document_mapping() -> None:
    doc = search_index.offer_document(sample_offer())
    assert doc["id"] == "42"
    assert doc["title"] == "Stage PFE Data & IA"
    assert doc["sector"] == "Data Science et IA"
    assert doc["skills"] == ["Python", "RAG"]
    assert doc["published_at"] == "2026-12-01T00:00:00Z"
    assert doc["url"] == "https://example.ma/42"


def test_offer_document_omits_null_fields() -> None:
    doc = search_index.offer_document(sample_offer(sector=None, published_date=None))
    assert "sector" not in doc
    assert "published_at" not in doc


def test_offer_document_truncates_long_description() -> None:
    doc = search_index.offer_document(sample_offer(description="x" * 9000))
    assert len(doc["description"]) == search_index.MAX_DESCRIPTION_CHARS


def test_ensure_index_puts_definition() -> None:
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["api_key"] = request.headers.get("api-key")
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"name": "offers"})

    search_index.ensure_index(ENDPOINT, API_KEY, client=make_client(handler))
    assert seen["method"] == "PUT"
    assert "/indexes/offers?" in seen["url"]
    assert "api-version=2024-07-01" in seen["url"]
    assert seen["api_key"] == API_KEY
    fields = {f["name"]: f for f in seen["body"]["fields"]}
    assert fields["id"]["key"] is True
    assert fields["skills"]["type"] == "Collection(Edm.String)"
    assert fields["skills"]["searchable"] is True
    assert fields["city"]["filterable"] is True and fields["city"]["facetable"] is True
    assert fields["sector"]["filterable"] is True
    assert fields["source"]["filterable"] is True


def test_search_ids_returns_ranked_int_ids() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["search"] == "python"
        assert body["select"] == "id"
        return httpx.Response(
            200,
            json={
                "value": [
                    {"id": "7", "@search.score": 3.1},
                    {"id": "3", "@search.score": 2.4},
                    {"id": "9", "@search.score": 0.9},
                ]
            },
        )

    ids = search_index.search_ids(ENDPOINT, API_KEY, "python", client=make_client(handler))
    assert ids == [7, 3, 9]


def test_search_ids_raises_on_http_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"message": "down"}})

    with pytest.raises(httpx.HTTPStatusError):
        search_index.search_ids(ENDPOINT, API_KEY, "python", client=make_client(handler))


def test_document_count_parses_plain_int() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/docs/$count")
        return httpx.Response(200, text="1325")

    assert search_index.document_count(ENDPOINT, API_KEY, client=make_client(handler)) == 1325


def test_upload_documents_rejects_failed_items() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"value": [{"key": "42", "status": False, "errorMessage": "too big"}]},
        )

    with pytest.raises(RuntimeError):
        search_index.upload_documents(
            ENDPOINT, API_KEY, [{"id": "42"}], client=make_client(handler)
        )


def test_sync_offers_uploads_everything_in_batches() -> None:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    with Session(engine) as session:
        session.add_all(
            [
                sample_offer(id=1, title="Un"),
                sample_offer(id=2, title="Deux"),
                sample_offer(id=3, title="Trois"),
            ]
        )
        session.commit()

    uploaded_batches: list[list[dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            return httpx.Response(201, json={"name": "offers"})
        body = json.loads(request.content)
        uploaded_batches.append(body["value"])
        return httpx.Response(
            200,
            json={
                "value": [
                    {"key": item["id"], "status": True} for item in body["value"]
                ]
            },
        )

    with Session(engine) as session:
        count = search_index.sync_offers(
            session, ENDPOINT, API_KEY, client=make_client(handler)
        )
    assert count == 3
    flat = [item for batch in uploaded_batches for item in batch]
    assert [item["id"] for item in flat] == ["1", "2", "3"]
    assert all(item["@search.action"] == "mergeOrUpload" for item in flat)
