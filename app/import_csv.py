"""Import internship offers from a CSV file into the database.

Expected columns:
    title, company, city, description, source, source_url, published_date

Optional columns:
    duration_months, raw_reference

Offers are deduplicated on ``(title, company, city)`` — both against rows
already in the database and against duplicates inside the same file.
Skills are extracted from ``title + description`` at import time.

Usage:
    python -m app.import_csv --csv data/seed_offers.csv
"""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import SessionLocal, init_db
from .models import Offer
from .skills import KeywordSkillExtractor, SkillExtractor

REQUIRED_COLUMNS = {
    "title",
    "company",
    "city",
    "description",
    "source",
    "source_url",
    "published_date",
}


@dataclass
class ImportResult:
    """Outcome of one CSV import run."""

    inserted: int = 0
    skipped_duplicates: int = 0


def _parse_date(value: str | None) -> date | None:
    """Parse an ISO (YYYY-MM-DD) or DD/MM/YYYY date; ``None`` if empty/invalid."""
    if not value or not value.strip():
        return None
    value = value.strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def _parse_int(value: str | None) -> int | None:
    """Parse an optional integer cell; ``None`` if empty/invalid."""
    if not value or not value.strip():
        return None
    try:
        return int(value.strip())
    except ValueError:
        return None


def import_offers(
    csv_path: str | Path,
    session: Session,
    extractor: SkillExtractor | None = None,
) -> ImportResult:
    """Import offers from ``csv_path`` into ``session``'s database.

    Returns an :class:`ImportResult` with insert/skip counts. The session
    is committed once, at the end.
    """
    extractor = extractor or KeywordSkillExtractor()
    path = Path(csv_path)

    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        missing = REQUIRED_COLUMNS - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"CSV is missing required columns: {sorted(missing)}")
        rows = list(reader)

    existing: set[tuple[str, str, str]] = set(
        session.execute(select(Offer.title, Offer.company, Offer.city)).all()
    )

    result = ImportResult()
    for row in rows:
        key = (row["title"].strip(), row["company"].strip(), row["city"].strip())
        if key in existing:
            result.skipped_duplicates += 1
            continue
        existing.add(key)

        text = f"{row['title']}\n{row['description']}"
        session.add(
            Offer(
                title=key[0],
                company=key[1],
                city=key[2],
                description=row["description"].strip(),
                source=row["source"].strip(),
                source_url=row["source_url"].strip(),
                published_date=_parse_date(row.get("published_date")),
                skills=extractor.extract(text),
                duration_months=_parse_int(row.get("duration_months")),
                raw_reference=(row.get("raw_reference") or "").strip() or None,
            )
        )
        result.inserted += 1

    session.commit()
    return result


def main(argv: list[str] | None = None) -> None:
    """CLI entry point: import a CSV file into the configured database."""
    parser = argparse.ArgumentParser(description="Import PFE offers from a CSV file.")
    parser.add_argument("--csv", required=True, help="Path to the CSV file to import.")
    args = parser.parse_args(argv)

    init_db()
    with SessionLocal() as session:
        result = import_offers(args.csv, session)
        total = session.query(Offer).count()

    print(f"Inserted: {result.inserted}")
    print(f"Skipped (duplicates): {result.skipped_duplicates}")
    print(f"Total offers in database: {total}")


if __name__ == "__main__":
    main()
