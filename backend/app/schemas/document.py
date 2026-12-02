"""Pydantic v2 schemas for secure document metadata and storage reconciliation."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.types import quantize_money
from app.models.document import DocumentMetadataSource, DocumentType
from app.models.procurement import CurrencyCode
from app.schemas.common import StrictRequestModel


class DocumentMetadataUpdateRequest(StrictRequestModel):
    expected_request_version: int = Field(ge=1)
    doc_type: DocumentType
    document_number: str | None = Field(default=None, max_length=64)
    vendor_tax_id_declared: str | None = Field(default=None, max_length=32)
    document_amount: Decimal | None = Field(
        default=None, gt=Decimal("0"), allow_inf_nan=False
    )
    document_currency: CurrencyCode | None = None
    document_date: date | None = None
    valid_until: date | None = None

    @field_validator("document_amount", mode="before")
    @classmethod
    def reject_float_amount(cls, v: Any) -> Any:
        if isinstance(v, float):
            raise ValueError("JSON float is forbidden; pass string or integer.")
        return v

    @field_validator("document_amount")
    @classmethod
    def norm_amount(cls, v: Decimal | None) -> Decimal | None:
        return quantize_money(v) if v is not None else None


class DocumentDeactivateRequest(StrictRequestModel):
    expected_request_version: int = Field(ge=1)
    reason: str = Field(min_length=5, max_length=300)


class DocumentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    request_id: uuid.UUID
    uploaded_by: uuid.UUID
    doc_type: DocumentType
    metadata_source: DocumentMetadataSource
    original_filename_sanitized: str
    mime_type_verified: str
    size_bytes: int
    sha256_hash: str
    page_count: int | None
    image_width: int | None
    image_height: int | None
    document_number: str | None
    vendor_tax_id_declared: str | None
    document_amount: Decimal | None
    document_currency: CurrencyCode | None
    document_date: date | None
    valid_until: date | None
    is_active: bool
    uploaded_at: datetime


class StorageReconciliationReport(BaseModel):
    stale_temp_files: list[str]
    orphan_files: list[str]
    missing_files: list[str]
    checked_at: datetime
