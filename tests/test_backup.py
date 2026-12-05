"""Tests for the Blob Storage backup (blob client faked, no live calls)."""

import json
import re
from datetime import date, datetime, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import backup
from app.models import Base, Offer


@pytest.fixture()
def session() -> Session:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    with Session(engine) as db:
        db.add_all(
            [
                Offer(
                    title="Stage PFE Data & IA",
                    company="Alpha",
                    city="Casablanca",
                    sector="Data Science et IA",
                    description="Assistant RAG.",
                    source="pfedaba.ma",
                    source_url="https://example.ma/1",
                    published_date=date(2026, 12, 1),
                    skills=["Python"],
                ),
                Offer(
                    title="Stage PFE DevOps",
                    company="Gamma",
                    city="Rabat",
                    description="CI/CD.",
                    source="stagiaires.ma",
                    source_url="https://example.ma/3",
                    published_date=date(2026, 11, 20),
                    skills=["Docker"],
                ),
            ]
        )
        db.commit()
        yield db


def test_export_offers_json_roundtrip(session: Session) -> None:
    records = json.loads(backup.export_offers_json(session))
    assert len(records) == 2
    assert records[0]["company"] == "Alpha"
    assert records[0]["published_date"] == "2026-12-01"
    assert records[0]["skills"] == ["Python"]
    assert records[1]["source"] == "stagiaires.ma"
    assert records[1]["sector"] is None


def test_blob_name_pattern() -> None:
    name = backup.blob_name(datetime(2026, 12, 5, 13, 30, 7, tzinfo=timezone.utc))
    assert name == "offers-20261205-133007.json"
    assert re.fullmatch(r"offers-\d{8}-\d{6}\.json", backup.blob_name())


class FakeBlobClient:
    def __init__(self) -> None:
        self.uploads: list[tuple[bytes, dict]] = []

    def upload_blob(self, data: bytes, **kwargs) -> None:
        self.uploads.append((data, kwargs))


class FakeServiceClient:
    """Stands in for BlobServiceClient; records what it was asked to do."""

    instance: "FakeServiceClient | None" = None

    def __init__(self) -> None:
        self.blob_client = FakeBlobClient()
        self.requested: tuple[str, str] | None = None

    @classmethod
    def from_connection_string(cls, connection_string: str) -> "FakeServiceClient":
        assert connection_string == "fake-connection-string"
        cls.instance = cls()
        return cls.instance

    def get_blob_client(self, container: str, blob: str) -> FakeBlobClient:
        self.requested = (container, blob)
        return self.blob_client


def test_upload_backup_uses_archive_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(backup, "BlobServiceClient", FakeServiceClient)
    size = backup.upload_backup("fake-connection-string", "offers-x.json", '{"a": 1}')
    service = FakeServiceClient.instance
    assert service is not None
    assert service.requested == ("pfe-radar-archive", "offers-x.json")
    data, kwargs = service.blob_client.uploads[0]
    assert data == b'{"a": 1}'
    assert kwargs["overwrite"] is True
    assert size == len(b'{"a": 1}')
