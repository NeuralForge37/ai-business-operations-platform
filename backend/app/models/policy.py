"""Versioned immutable company policy documents, chunks, and Turkish search normalization."""

from __future__ import annotations

import unicodedata
import uuid
from datetime import date, datetime
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.types import UTCDateTime, utc_now
from app.models.base import Base

_TURKISH_CHAR_TRANSLATION = str.maketrans(
    {
        "İ": "i",
        "I": "i",
        "ı": "i",
        "Ğ": "g",
        "ğ": "g",
        "Ü": "u",
        "ü": "u",
        "Ş": "s",
        "ş": "s",
        "Ö": "o",
        "ö": "o",
        "Ç": "c",
        "ç": "c",
    }
)


class PolicyLanguage(StrEnum):
    TR = "tr"
    EN = "en"


def normalize_turkish_search_text(raw_text: str) -> str:
    """Fold Turkish dotted/dotless characters and diacritics for consistent FTS5 search."""
    translated = raw_text.translate(_TURKISH_CHAR_TRANSLATION)
    decomposed = unicodedata.normalize("NFKD", translated)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return " ".join(stripped.lower().split())


class PolicyDocument(Base):
    """Immutable versioned procurement policy header; policy_code is NOT unique alone."""

    __tablename__ = "policy_documents"
    __table_args__ = (
        UniqueConstraint("policy_code", "version", name="uq_policy_documents_code_version"),
        CheckConstraint("version >= 1", name="ck_policy_documents_version_pos"),
        CheckConstraint("language IN ('tr', 'en')", name="ck_policy_documents_valid_language"),
        Index(
            "uq_policy_documents_single_active",
            "policy_code",
            unique=True,
            sqlite_where=text("is_active = 1"),
            postgresql_where=text("is_active IS TRUE"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    policy_code: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    language: Mapped[str] = mapped_column(String(2), nullable=False)
    effective_date: Mapped[date] = mapped_column(Date, nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    superseded_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    sha256_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    department_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("departments.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    created_by: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )

    chunks: Mapped[list[PolicyChunk]] = relationship(
        "PolicyChunk",
        back_populates="policy_document",
        order_by="PolicyChunk.chunk_order",
        lazy="selectin",
    )


class PolicyChunk(Base):
    """Immutable section chunk anchored to a specific PolicyDocument version."""

    __tablename__ = "policy_chunks"
    __table_args__ = (
        UniqueConstraint("policy_document_id", "chunk_order", name="uq_policy_chunks_doc_order"),
        CheckConstraint("policy_version >= 1", name="ck_policy_chunks_version_pos"),
        CheckConstraint("chunk_order >= 0", name="ck_policy_chunks_order_nonneg"),
        CheckConstraint("language IN ('tr', 'en')", name="ck_policy_chunks_valid_language"),
        Index(
            "ix_policy_chunks_active_lang",
            "is_active",
            "language",
            "policy_code",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    policy_document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("policy_documents.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    policy_code: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    section_ref: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    heading: Mapped[str] = mapped_column(String(200), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    search_text_normalized: Mapped[str] = mapped_column(Text, nullable=False)
    chunk_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    language: Mapped[str] = mapped_column(String(2), nullable=False)
    chunk_order: Mapped[int] = mapped_column(Integer, nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )

    policy_document: Mapped[PolicyDocument] = relationship(
        "PolicyDocument", back_populates="chunks"
    )
