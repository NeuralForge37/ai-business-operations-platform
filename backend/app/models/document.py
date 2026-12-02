"""Document attachment ORM model with isolated storage key, SHA-256, and provenance."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Integer,
    String,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.types import ExactDecimal, UTCDateTime, utc_now
from app.models.base import Base


class DocumentType(StrEnum):
    QUOTE = "QUOTE"
    INVOICE = "INVOICE"
    SPEC = "SPEC"
    CONTRACT = "CONTRACT"
    OTHER = "OTHER"


class DocumentMetadataSource(StrEnum):
    """Tracks whether document fields are user-declared or later AI/human verified."""

    USER_DECLARED = "USER_DECLARED"
    AI_EXTRACTED = "AI_EXTRACTED"
    HUMAN_VERIFIED = "HUMAN_VERIFIED"


class Document(Base):
    """Uploaded procurement document metadata pointing to an isolated webroot-outside file."""

    __tablename__ = "documents"
    __table_args__ = (
        CheckConstraint(
            "doc_type IN ('QUOTE', 'INVOICE', 'SPEC', 'CONTRACT', 'OTHER')",
            name="ck_documents_valid_type",
        ),
        CheckConstraint(
            "metadata_source IN ('USER_DECLARED', 'AI_EXTRACTED', 'HUMAN_VERIFIED')",
            name="ck_documents_metadata_source",
        ),
        CheckConstraint(
            "document_currency IS NULL OR document_currency IN ('TRY', 'USD', 'EUR')",
            name="ck_documents_valid_currency",
        ),
        CheckConstraint(
            "metadata_version >= 1",
            name="ck_documents_metadata_version_pos",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    request_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("purchase_requests.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    uploaded_by: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    doc_type: Mapped[str] = mapped_column(String(16), nullable=False)
    metadata_source: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=DocumentMetadataSource.USER_DECLARED.value,
    )
    original_filename_sanitized: Mapped[str] = mapped_column(String(255), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    mime_type_verified: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    page_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    image_width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    image_height: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # User-declared metadata in Phase 3 (explicitly tagged via metadata_source)
    document_number: Mapped[str | None] = mapped_column(String(64), nullable=True)
    document_number_normalized: Mapped[str | None] = mapped_column(
        String(64), nullable=True, index=True
    )
    vendor_tax_id_declared: Mapped[str | None] = mapped_column(
        String(32), nullable=True, index=True
    )
    document_amount: Mapped[Decimal | None] = mapped_column(
        ExactDecimal(14, 2), nullable=True
    )
    document_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    document_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    valid_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    metadata_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )

    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    uploaded_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )
