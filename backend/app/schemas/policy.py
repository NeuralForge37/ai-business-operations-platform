"""Pydantic v2 schemas for versioned policy documents, FTS5 search, and PRECHECK gate."""

from __future__ import annotations

import json
import re
import uuid
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator

from app.core.types import quantize_money
from app.models.document import DocumentType
from app.models.policy import PolicyLanguage
from app.schemas.common import StrictRequestModel

_POLICY_CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{2,63}$")
_NON_FINITE_TOKENS = frozenset(
    {"nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"}
)


def _reject_non_null_money_input(value: Any) -> Any:
    if value is None:
        raise ValueError("min_base_amount cannot be null.")
    if isinstance(value, bool):
        raise ValueError("Boolean is forbidden for min_base_amount.")
    if isinstance(value, float):
        raise ValueError("JSON float is forbidden for financial values; send string or integer.")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("Non-finite Decimal is forbidden.")
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.lower() in _NON_FINITE_TOKENS:
            raise ValueError("Non-finite value is forbidden.")
        try:
            dec = Decimal(stripped)
        except InvalidOperation as exc:
            raise ValueError(f"Invalid Decimal value: {value!r}") from exc
        if not dec.is_finite():
            raise ValueError("Non-finite Decimal is forbidden.")
        return stripped
    raise ValueError(f"Unsupported type for min_base_amount: {type(value).__name__}")


def _validate_clean_nonempty(value: str, *, field_name: str) -> str:
    if "\x00" in value:
        raise ValueError(f"{field_name} cannot contain NUL bytes.")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} cannot be blank.")
    return cleaned


StrictNonNullMoney = Annotated[
    Decimal,
    BeforeValidator(_reject_non_null_money_input),
    Field(ge=Decimal("0.00"), allow_inf_nan=False),
]


class PolicySectionInput(StrictRequestModel):
    """Explicitly structured clause/section belonging to one policy document version."""

    section_ref: str = Field(min_length=1, max_length=64)
    heading: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=50_000)

    @field_validator("section_ref")
    @classmethod
    def clean_section_ref(cls, v: str) -> str:
        return _validate_clean_nonempty(v, field_name="section_ref")

    @field_validator("heading")
    @classmethod
    def clean_heading(cls, v: str) -> str:
        return _validate_clean_nonempty(v, field_name="heading")

    @field_validator("content")
    @classmethod
    def clean_content(cls, v: str) -> str:
        return _validate_clean_nonempty(v, field_name="content")


class PolicyDocumentCreateRequest(StrictRequestModel):
    """Create initial version (v1) of an immutable policy document."""

    policy_code: str = Field(min_length=3, max_length=64)
    title: str = Field(min_length=3, max_length=200)
    language: PolicyLanguage
    effective_date: date
    department_id: uuid.UUID | None = None
    raw_content: str | None = None
    sections: list[PolicySectionInput] | None = None
    max_chunk_chars: int = Field(default=1200, ge=200, le=4000)
    reason: str = Field(min_length=5, max_length=300)

    @field_validator("policy_code")
    @classmethod
    def validate_policy_code(cls, v: str) -> str:
        norm = v.strip().upper()
        if not _POLICY_CODE_RE.fullmatch(norm):
            raise ValueError(
                "policy_code must be 3..64 uppercase ASCII letters, digits, '-' or '_'."
            )
        return norm

    @field_validator("title")
    @classmethod
    def clean_title(cls, v: str) -> str:
        return _validate_clean_nonempty(v, field_name="title")

    @field_validator("reason")
    @classmethod
    def clean_reason(cls, v: str) -> str:
        return _validate_clean_nonempty(v, field_name="reason")

    @model_validator(mode="after")
    def validate_source_mode(self) -> PolicyDocumentCreateRequest:
        has_raw = self.raw_content is not None and bool(self.raw_content.strip())
        has_sections = bool(self.sections)
        if has_raw == has_sections:
            raise ValueError(
                "Provide exactly one of raw_content or a non-empty sections list."
            )
        return self


class PolicyVersionPublishRequest(StrictRequestModel):
    """Publish an immutable new version for an existing policy_code."""

    title: str = Field(min_length=3, max_length=200)
    language: PolicyLanguage
    effective_date: date
    department_id: uuid.UUID | None = None
    keep_existing_department: bool = True
    version: int | None = Field(default=None, ge=1)
    expected_version: int | None = Field(default=None, ge=1)
    raw_content: str | None = None
    sections: list[PolicySectionInput] | None = None
    max_chunk_chars: int = Field(default=1200, ge=200, le=4000)
    reason: str = Field(min_length=5, max_length=300)

    @field_validator("title")
    @classmethod
    def clean_title(cls, v: str) -> str:
        return _validate_clean_nonempty(v, field_name="title")

    @field_validator("reason")
    @classmethod
    def clean_reason(cls, v: str) -> str:
        return _validate_clean_nonempty(v, field_name="reason")

    @model_validator(mode="after")
    def validate_source_mode(self) -> PolicyVersionPublishRequest:
        has_raw = self.raw_content is not None and bool(self.raw_content.strip())
        has_sections = bool(self.sections)
        if has_raw == has_sections:
            raise ValueError(
                "Provide exactly one of raw_content or a non-empty sections list."
            )
        return self


class AIPrecheckGateConfig(StrictRequestModel):
    """Strict Revizyon 2.3 schema for POL-AI-PRECHECK config_json (forbids 'enabled')."""

    min_base_amount: StrictNonNullMoney = Decimal("0.00")
    required_doc_types: list[DocumentType] = Field(min_length=1, max_length=10)

    @field_validator("min_base_amount")
    @classmethod
    def normalize_min_amount(cls, v: Decimal) -> Decimal:
        return quantize_money(v)

    @field_validator("required_doc_types")
    @classmethod
    def validate_unique_doc_types(cls, values: list[DocumentType]) -> list[DocumentType]:
        if not values:
            raise ValueError("required_doc_types must contain at least one DocumentType.")
        seen: set[DocumentType] = set()
        for doc_type in values:
            if doc_type in seen:
                raise ValueError(
                    f"Duplicate document type in required_doc_types: {doc_type.value}"
                )
            seen.add(doc_type)
        return values

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "min_base_amount": str(quantize_money(self.min_base_amount)),
            "required_doc_types": [dt.value for dt in self.required_doc_types],
        }

    def to_canonical_json(self) -> str:
        return json.dumps(
            self.to_canonical_dict(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )


class AIPrecheckGateUpsertRequest(StrictRequestModel):
    """Create or update POL-AI-PRECHECK with DB is_active as sole runtime authority."""

    name: str = Field(default="AI Document Precheck Gate", min_length=3, max_length=160)
    config: AIPrecheckGateConfig
    is_active: bool = False
    expected_version: int | None = Field(default=None, ge=1)
    reason: str = Field(min_length=5, max_length=300)

    @field_validator("name")
    @classmethod
    def clean_name(cls, v: str) -> str:
        return _validate_clean_nonempty(v, field_name="name")

    @field_validator("reason")
    @classmethod
    def clean_reason(cls, v: str) -> str:
        return _validate_clean_nonempty(v, field_name="reason")


class PolicyChunkRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    policy_document_id: uuid.UUID
    policy_code: str
    policy_version: int
    section_ref: str
    heading: str
    content: str
    chunk_sha256: str
    language: PolicyLanguage
    chunk_order: int
    is_active: bool
    created_at: datetime


class PolicyDocumentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    policy_code: str
    version: int
    title: str
    language: PolicyLanguage
    effective_date: date
    department_id: uuid.UUID | None
    is_active: bool
    superseded_at: datetime | None
    sha256_hash: str
    created_by: uuid.UUID
    created_at: datetime
    chunks: list[PolicyChunkRead] = Field(default_factory=list)


class PolicySearchHit(BaseModel):
    """Single source-verified policy chunk returned by FTS5 / PostgreSQL search."""

    policy_document_id: uuid.UUID
    policy_chunk_id: uuid.UUID
    policy_code: str
    policy_version: int
    policy_title: str
    department_id: uuid.UUID | None
    section_ref: str
    heading: str
    content: str
    chunk_sha256: str
    language: PolicyLanguage
    chunk_order: int
    is_active: bool
    rank_score: float
    untrusted_data: Literal[True] = True


class PolicySearchResponse(BaseModel):
    """Advisory-only search response bounded strictly to authorized user scope."""

    query_normalized: str
    match_count: int
    hits: list[PolicySearchHit]
    active_only: bool
    advisory_only: Literal[True] = True
