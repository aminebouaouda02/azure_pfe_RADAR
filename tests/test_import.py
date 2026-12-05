"""Tests for the CSV importer: insertion, dedupe, skill extraction."""

from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from app.db import make_engine
from app.import_csv import import_offers
from app.models import Base, Offer

CSV_HEADER = "title,company,city,description,source,source_url,published_date\n"

SAMPLE_CSV = CSV_HEADER + (
    '"Stage Data",Acme,Casablanca,"Pipeline Python et SQL avec Docker.",'
    "LinkedIn,https://www.linkedin.com,2026-11-20\n"
    '"Stage IA",Beta,Rabat,"Modèles de Machine Learning en Python.",'
    "Indeed,https://www.indeed.com,2026-11-21\n"
)


@pytest.fixture()
def session() -> Session:
    engine = make_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    with Session(engine) as session:
        yield session


def _write_csv(tmp_path: Path, content: str) -> Path:
    path = tmp_path / "offers.csv"
    path.write_text(content, encoding="utf-8")
    return path


def test_import_inserts_and_extracts_skills(session: Session, tmp_path: Path) -> None:
    result = import_offers(_write_csv(tmp_path, SAMPLE_CSV), session)

    assert result.inserted == 2
    assert result.skipped_duplicates == 0

    offers = session.query(Offer).order_by(Offer.company).all()
    assert [o.company for o in offers] == ["Acme", "Beta"]
    assert offers[0].skills == ["Python", "SQL", "Docker"]
    assert offers[1].skills == ["Python", "Machine Learning"]


def test_import_dedupes_against_database(session: Session, tmp_path: Path) -> None:
    path = _write_csv(tmp_path, SAMPLE_CSV)
    first = import_offers(path, session)
    second = import_offers(path, session)

    assert first.inserted == 2
    assert second.inserted == 0
    assert second.skipped_duplicates == 2
    assert session.query(Offer).count() == 2


def test_import_dedupes_within_file(session: Session, tmp_path: Path) -> None:
    row = (
        '"Stage Data",Acme,Casablanca,"Python et SQL.",'
        "LinkedIn,https://www.linkedin.com,2026-11-20\n"
    )
    result = import_offers(_write_csv(tmp_path, CSV_HEADER + row + row), session)

    assert result.inserted == 1
    assert result.skipped_duplicates == 1
    assert session.query(Offer).count() == 1


def test_import_rejects_missing_columns(session: Session, tmp_path: Path) -> None:
    bad = tmp_path / "bad.csv"
    bad.write_text("title,company\nX,Y\n", encoding="utf-8")
    with pytest.raises(ValueError, match="missing required columns"):
        import_offers(bad, session)
