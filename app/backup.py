"""CLI: back up all offers to Azure Blob Storage as a dated JSON file.

Usage: ``python -m app.backup``

Exports every offer from the database to one JSON document and
uploads it to the ``pfe-radar-archive`` container as
``offers-YYYYMMDD-HHMMSS.json`` (UTC). Requires
``AZURE_STORAGE_CONNECTION_STRING`` (see
:func:`app.config.get_storage_connection_string`); exits with an
error when blob storage is not configured. PostgreSQL stays the
source of truth — the blob is a portable, dated snapshot.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone

from azure.storage.blob import BlobServiceClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_storage_connection_string
from .db import SessionLocal
from .models import Offer

CONTAINER_NAME = "pfe-radar-archive"


def offer_record(offer: Offer) -> dict:
    """Serialise one offer with every stored field (backup fidelity)."""
    return {
        "id": offer.id,
        "external_id": offer.external_id,
        "title": offer.title,
        "company": offer.company,
        "city": offer.city,
        "sector": offer.sector,
        "description": offer.description,
        "source": offer.source,
        "source_url": offer.source_url,
        "published_date": offer.published_date.isoformat() if offer.published_date else None,
        "collected_at": offer.collected_at.isoformat() if offer.collected_at else None,
        "skills": list(offer.skills or []),
        "duration_months": offer.duration_months,
        "raw_reference": offer.raw_reference,
    }


def export_offers(session: Session) -> list[dict]:
    """Return every offer in the database as backup records."""
    offers = session.execute(select(Offer).order_by(Offer.id)).scalars().all()
    return [offer_record(offer) for offer in offers]


def export_offers_json(session: Session) -> str:
    """Return every offer in the database as one JSON string."""
    return json.dumps(export_offers(session), ensure_ascii=False, indent=2)


def blob_name(now: datetime | None = None) -> str:
    """The dated blob name for a backup taken at ``now`` (UTC)."""
    moment = now or datetime.now(timezone.utc)
    return f"offers-{moment.strftime('%Y%m%d-%H%M%S')}.json"


def upload_backup(
    connection_string: str, name: str, payload: str
) -> int:
    """Upload ``payload`` as blob ``name``; returns the blob size in bytes."""
    service = BlobServiceClient.from_connection_string(connection_string)
    client = service.get_blob_client(container=CONTAINER_NAME, blob=name)
    data = payload.encode("utf-8")
    client.upload_blob(data, overwrite=True, content_type="application/json")
    return len(data)


def main() -> int:
    connection_string = get_storage_connection_string()
    if connection_string is None:
        print(
            "Azure Blob Storage is not configured "
            "(AZURE_STORAGE_CONNECTION_STRING missing).",
            file=sys.stderr,
        )
        return 1
    with SessionLocal() as session:
        records = export_offers(session)
    payload = json.dumps(records, ensure_ascii=False, indent=2)
    name = blob_name()
    size = upload_backup(connection_string, name, payload)
    print(f"Backup uploaded to container '{CONTAINER_NAME}'")
    print(f"  Blob:   {name}")
    print(f"  Offers: {len(records)}")
    print(f"  Size:   {size} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
