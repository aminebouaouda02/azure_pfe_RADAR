"""SQLAlchemy data model for PFE Radar."""

from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import JSON, Date, DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """Declarative base for all PFE Radar models."""


class Offer(Base):
    """One internship offer, as collected from a public source.

    Uniqueness is enforced on ``(title, company, city)`` — the same offer
    re-collected from the same source must not create a duplicate row.
    ``skills`` holds the canonical skill names extracted from the title
    and description (see :mod:`app.skills`).

    ``external_id`` is the source's own stable identifier for the offer
    (for pfedaba.ma, the UUID the public API returns for every listing).
    Collectors upsert on it when present — an offer whose title or
    description changed at the source is updated in place, never
    duplicated — and fall back to ``source_url`` / ``(title, company,
    city)`` for rows collected before it existed.

    ``sector`` is the field of study the source assigns to the offer
    (pfedaba.ma's ``field_domain``, stagiaires.ma's sector prop). It
    arrived after the first release, so databases created earlier
    gain it through the in-place upgrade in :mod:`app.db`; collectors
    tolerate its absence (see :data:`app.db.OPTIONAL_OFFER_COLUMNS`).

    ``valid_through`` is the offer's expiry date when the source
    states one (stagiaires.ma's schema.org ``validThrough``,
    pfedaba.ma's ``application_deadline``); ``None`` means the source
    stated none, and such offers are never treated as expired. It
    arrived with the admin cleanup endpoint, so it follows the same
    in-place upgrade / collector tolerance as ``sector``.
    """

    __tablename__ = "offers"
    __table_args__ = (
        UniqueConstraint("title", "company", "city", name="uq_offer_title_company_city"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    external_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True, index=True
    )
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    company: Mapped[str] = mapped_column(String(200), nullable=False)
    city: Mapped[str] = mapped_column(String(120), nullable=False)
    sector: Mapped[str | None] = mapped_column(
        String(200), nullable=True, index=True
    )
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    source: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    source_url: Mapped[str] = mapped_column(String(1000), nullable=False, default="")
    published_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    valid_through: Mapped[date | None] = mapped_column(
        Date, nullable=True, index=True
    )
    collected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    skills: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    duration_months: Mapped[int | None] = mapped_column(Integer, nullable=True)
    raw_reference: Mapped[str | None] = mapped_column(String(500), nullable=True)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Offer {self.title!r} @ {self.company!r} ({self.city!r})>"


class CollectionRun(Base):
    """One execution of a collector against a public source.

    Records what a run saw and changed so the dataset's freshness is
    auditable: when it ran, how many catalogue pages were fetched, how
    many offers the source listed in total, and how many stored offers
    the run inserted or updated in place. Raw API responses for the run
    are archived on disk under ``data/raw/<date>/`` (see the collector).
    """

    __tablename__ = "collection_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    catalog_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pages_fetched: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    offers_seen: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    offers_inserted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    offers_updated: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<CollectionRun {self.source!r} {self.started_at} "
            f"seen={self.offers_seen} inserted={self.offers_inserted} "
            f"updated={self.offers_updated}>"
        )
