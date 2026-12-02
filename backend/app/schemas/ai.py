"""Strict, versioned Pydantic v2 schemas for AI document extraction and reconciliation."""

from __future__ import annotations

import json
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field

from app.core.types import quantize_money, quantize_qty, quantize_tax_rate
from app.models.ai import (
    DetectedLanguage,
    DiscrepancyDataSource,
    DiscrepancySeverity,
    DocumentClassification,
    ExtractionReviewProvenance,
)

EXTRACTION_SCHEMA_VERSION = "1.0"
MAX_EVIDENCE_QUOTE_CHARS = 240

_NON_FINITE_TOKENS = frozenset(
    {"nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"}
)


def _reject_non_finite_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant is forbidden: {token}")


def parse_strict_json_object(raw_json: str) -> dict[str, Any]:
    """Parse JSON while rejecting NaN, Infinity, -Infinity, and non-object roots."""
    if not isinstance(raw_json, str) or not raw_json.strip():
        raise ValueError("AI response payload must be a non-empty JSON object string.")
    parsed = json.loads(raw_json, parse_constant=_reject_non_finite_constant)
    if not isinstance(parsed, dict):
        raise ValueError("AI response JSON root must be an object.")
    return parsed


def _reject_float_or_bool_decimal(value: Any) -> Any:
    """Reject Python float, bool, and non-finite strings before Decimal coercion."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("Boolean is forbidden for financial/AI decimal values.")
    if isinstance(value, float):
        raise ValueError(
            "JSON float is forbidden for financial/AI decimal values; send string or integer."
        )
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
    raise ValueError(f"Unsupported type for Decimal field: {type(value).__name__}")


def _reject_non_null_float_or_bool_decimal(value: Any) -> Any:
    if value is None:
        raise ValueError("confidence value cannot be null.")
    return _reject_float_or_bool_decimal(value)


def _quantize_confidence(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


StrictDecimalOpt = Annotated[
    Decimal | None,
    BeforeValidator(_reject_float_or_bool_decimal),
    Field(default=None),
]
StrictQtyOpt = Annotated[
    Decimal | None,
    BeforeValidator(_reject_float_or_bool_decimal),
    AfterValidator(lambda v: quantize_qty(v) if v is not None else None),
    Field(default=None),
]
StrictMoneyOpt = Annotated[
    Decimal | None,
    BeforeValidator(_reject_float_or_bool_decimal),
    AfterValidator(lambda v: quantize_money(v) if v is not None else None),
    Field(default=None),
]
StrictTaxRateOpt = Annotated[
    Decimal | None,
    BeforeValidator(_reject_float_or_bool_decimal),
    AfterValidator(lambda v: quantize_tax_rate(v) if v is not None else None),
    Field(default=None),
]
StrictConfidence = Annotated[
    Decimal,
    BeforeValidator(_reject_non_null_float_or_bool_decimal),
    AfterValidator(_quantize_confidence),
    Field(
        default=Decimal("0.0000"),
        ge=Decimal("0.0000"),
        le=Decimal("1.0000"),
        allow_inf_nan=False,
    ),
]


class StrictAIModel(BaseModel):
    """Strict Pydantic base rejecting unexpected fields across all AI contracts."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


class EvidenceVerificationStatus(StrEnum):
    """Deterministic outcome of grounding & normalizing one extracted field."""

    EVIDENCE_GROUNDED = "EVIDENCE_GROUNDED"
    MISSING = "MISSING"
    UNVERIFIED_MISSING_EVIDENCE = "UNVERIFIED_MISSING_EVIDENCE"
    EVIDENCE_NOT_FOUND_IN_SOURCE = "EVIDENCE_NOT_FOUND_IN_SOURCE"
    EVIDENCE_PAGE_MISMATCH = "EVIDENCE_PAGE_MISMATCH"
    NORMALIZATION_AMBIGUOUS = "NORMALIZATION_AMBIGUOUS"
    NORMALIZATION_INVALID = "NORMALIZATION_INVALID"
    MODEL_VS_NORMALIZER_MISMATCH = "MODEL_VS_NORMALIZER_MISMATCH"


class RawExtractedField(StrictAIModel):
    """Unverified scalar field emitted by an AI provider with required quote/page metadata."""

    raw_value: str | None = Field(default=None, max_length=500)
    claimed_numeric_value: StrictDecimalOpt = None
    evidence_quote: str | None = Field(default=None, max_length=MAX_EVIDENCE_QUOTE_CHARS)
    evidence_page: int | None = Field(default=None, ge=1)
    confidence: StrictConfidence = Decimal("0.0000")


class RawExtractedLineItem(StrictAIModel):
    """Unverified line item emitted by an AI provider before deterministic math checks."""

    line_index: int = Field(ge=0)
    description: str | None = Field(default=None, max_length=500)
    quantity_raw: str | None = Field(default=None, max_length=64)
    quantity_claimed: StrictDecimalOpt = None
    unit: str | None = Field(default=None, max_length=32)
    unit_price_raw: str | None = Field(default=None, max_length=64)
    unit_price_claimed: StrictDecimalOpt = None
    vat_rate_raw: str | None = Field(default=None, max_length=64)
    vat_rate_claimed: StrictDecimalOpt = None
    line_subtotal_raw: str | None = Field(default=None, max_length=64)
    line_subtotal_claimed: StrictDecimalOpt = None
    line_tax_raw: str | None = Field(default=None, max_length=64)
    line_tax_claimed: StrictDecimalOpt = None
    line_total_raw: str | None = Field(default=None, max_length=64)
    line_total_claimed: StrictDecimalOpt = None
    evidence_quote: str | None = Field(default=None, max_length=MAX_EVIDENCE_QUOTE_CHARS)
    evidence_page: int | None = Field(default=None, ge=1)
    confidence: StrictConfidence = Decimal("0.0000")


class RawAIDocumentExtraction(StrictAIModel):
    """Top-level raw extraction payload contract returned by Mock or external AI providers."""

    schema_version: Literal["1.0"] = "1.0"
    document_classification: DocumentClassification = DocumentClassification.UNKNOWN
    detected_language: DetectedLanguage = DetectedLanguage.UNKNOWN

    supplier_name: RawExtractedField = Field(default_factory=RawExtractedField)
    supplier_tax_id: RawExtractedField = Field(default_factory=RawExtractedField)
    document_number: RawExtractedField = Field(default_factory=RawExtractedField)
    document_date: RawExtractedField = Field(default_factory=RawExtractedField)
    due_date: RawExtractedField = Field(default_factory=RawExtractedField)
    currency: RawExtractedField = Field(default_factory=RawExtractedField)
    vat_rate: RawExtractedField = Field(default_factory=RawExtractedField)
    vat_amount: RawExtractedField = Field(default_factory=RawExtractedField)
    subtotal: RawExtractedField = Field(default_factory=RawExtractedField)
    grand_total: RawExtractedField = Field(default_factory=RawExtractedField)
    payment_terms: RawExtractedField = Field(default_factory=RawExtractedField)

    line_items: list[RawExtractedLineItem] = Field(default_factory=list, max_length=200)
    missing_information: list[str] = Field(default_factory=list, max_length=50)
    model_notes: list[str] = Field(default_factory=list, max_length=20)
    overall_confidence: StrictConfidence = Decimal("0.0000")

    @classmethod
    def parse_strict_json(cls, raw_json: str) -> RawAIDocumentExtraction:
        """Parse untrusted model JSON text rejecting floats, NaN/Infinity, and extra fields."""
        obj = parse_strict_json_object(raw_json)
        return cls.model_validate(obj)

    @classmethod
    def export_json_schema(cls) -> dict[str, Any]:
        """Return JSON Schema dictionary suitable for OpenAI-compatible response_format."""
        return cls.model_json_schema()


class DocumentDiscrepancyDraft(StrictAIModel):
    """Structured mismatch or security finding ready to persist into document_discrepancies."""

    discrepancy_code: str = Field(min_length=2, max_length=64)
    severity: DiscrepancySeverity
    field_path: str = Field(min_length=1, max_length=120)
    user_declared_value: str | None = None
    ai_extracted_value: str | None = None
    evidence_quote: str | None = None
    evidence_page: int | None = Field(default=None, ge=1)
    ai_confidence: StrictDecimalOpt = None
    data_source: DiscrepancyDataSource
    detail: str = Field(min_length=1, max_length=1000)


class ReconciledField(StrictAIModel):
    """Field separating raw AI extraction from deterministic normalizer and evidence check."""

    raw_value: str | None = None
    normalized_value: str | None = None
    normalized_decimal: StrictDecimalOpt = None
    normalized_date: date | None = None
    model_claimed_numeric: StrictDecimalOpt = None
    evidence_quote: str | None = None
    evidence_page: int | None = Field(default=None, ge=1)
    evidence_verified_in_source: bool = False
    verification_status: EvidenceVerificationStatus
    model_confidence: StrictConfidence = Decimal("0.0000")
    is_reliable: bool = False
    provenance: Literal["AI_EXTRACTED_UNVERIFIED"] = (
        ExtractionReviewProvenance.AI_EXTRACTED_UNVERIFIED.value
    )
    normalization_reason_code: str | None = None


class ReconciledLineItem(StrictAIModel):
    """Reconciled line item keeping raw AI values distinct from recomputed Decimal totals."""

    line_index: int = Field(ge=0)
    description: str | None = None
    quantity_raw: str | None = None
    quantity_normalized: StrictQtyOpt = None
    unit: str | None = None
    unit_price_raw: str | None = None
    unit_price_normalized: StrictMoneyOpt = None
    vat_rate_raw: str | None = None
    vat_rate_normalized: StrictTaxRateOpt = None
    computed_line_subtotal: StrictMoneyOpt = None
    computed_line_tax: StrictMoneyOpt = None
    computed_line_total: StrictMoneyOpt = None
    declared_line_subtotal: StrictMoneyOpt = None
    declared_line_tax: StrictMoneyOpt = None
    declared_line_total: StrictMoneyOpt = None
    math_mismatch: bool = False
    evidence_quote: str | None = None
    evidence_page: int | None = Field(default=None, ge=1)
    evidence_verified_in_source: bool = False
    verification_status: EvidenceVerificationStatus
    model_confidence: StrictConfidence = Decimal("0.0000")
    is_reliable: bool = False
    provenance: Literal["AI_EXTRACTED_UNVERIFIED"] = (
        ExtractionReviewProvenance.AI_EXTRACTED_UNVERIFIED.value
    )
    errors: list[str] = Field(default_factory=list)


class UserDeclaredDocumentSnapshot(StrictAIModel):
    """Read-only snapshot of user-declared document metadata for discrepancy checks."""

    document_number: str | None = None
    vendor_tax_id_declared: str | None = None
    document_amount: StrictMoneyOpt = None
    document_currency: str | None = None
    document_date: date | None = None
    valid_until: date | None = None


class TokenUsage(StrictAIModel):
    """Provider token accounting with non-negative bounds."""

    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)


class ReconciledDocumentExtraction(StrictAIModel):
    """Final unverified, evidence-checked extraction payload ready for DB persistence."""

    schema_version: Literal["1.0"] = "1.0"
    provenance: Literal["AI_EXTRACTED_UNVERIFIED"] = (
        ExtractionReviewProvenance.AI_EXTRACTED_UNVERIFIED.value
    )
    is_human_verified: Literal[False] = False
    document_classification: DocumentClassification = DocumentClassification.UNKNOWN
    detected_language: DetectedLanguage = DetectedLanguage.UNKNOWN

    supplier_name: ReconciledField
    supplier_tax_id: ReconciledField
    document_number: ReconciledField
    document_date: ReconciledField
    due_date: ReconciledField
    currency: ReconciledField
    vat_rate: ReconciledField
    vat_amount: ReconciledField
    subtotal: ReconciledField
    grand_total: ReconciledField
    payment_terms: ReconciledField

    line_items: list[ReconciledLineItem] = Field(default_factory=list)
    recomputed_subtotal: StrictMoneyOpt = None
    recomputed_vat_total: StrictMoneyOpt = None
    recomputed_grand_total: StrictMoneyOpt = None

    missing_information: list[str] = Field(default_factory=list)
    discrepancies: list[DocumentDiscrepancyDraft] = Field(default_factory=list)
    model_notes: list[str] = Field(default_factory=list)

    model_overall_confidence: StrictConfidence = Decimal("0.0000")
    adjusted_overall_confidence: StrictConfidence = Decimal("0.0000")
    prompt_injection_flagged: bool = False
    prompt_injection_details: list[dict[str, Any]] = Field(default_factory=list)

    def to_extracted_payload_json(self) -> str:
        """Serialize full reconciled extraction contract using Decimal-safe JSON."""
        return self.model_dump_json()

    def to_normalized_totals_json(self) -> str:
        """Serialize normalized currency, totals, tax ID, and dates using Decimal strings."""
        payload = {
            "currency": self.currency.normalized_value if self.currency.is_reliable else None,
            "supplier_tax_id": (
                self.supplier_tax_id.normalized_value
                if self.supplier_tax_id.is_reliable
                else None
            ),
            "document_date": (
                self.document_date.normalized_value if self.document_date.is_reliable else None
            ),
            "due_date": self.due_date.normalized_value if self.due_date.is_reliable else None,
            "vat_rate": (
                str(self.vat_rate.normalized_decimal)
                if self.vat_rate.is_reliable and self.vat_rate.normalized_decimal is not None
                else None
            ),
            "vat_amount": (
                str(self.vat_amount.normalized_decimal)
                if self.vat_amount.is_reliable and self.vat_amount.normalized_decimal is not None
                else None
            ),
            "subtotal": (
                str(self.subtotal.normalized_decimal)
                if self.subtotal.is_reliable and self.subtotal.normalized_decimal is not None
                else None
            ),
            "grand_total": (
                str(self.grand_total.normalized_decimal)
                if self.grand_total.is_reliable and self.grand_total.normalized_decimal is not None
                else None
            ),
            "recomputed_subtotal": (
                str(self.recomputed_subtotal) if self.recomputed_subtotal is not None else None
            ),
            "recomputed_vat_total": (
                str(self.recomputed_vat_total) if self.recomputed_vat_total is not None else None
            ),
            "recomputed_grand_total": (
                str(self.recomputed_grand_total)
                if self.recomputed_grand_total is not None
                else None
            ),
        }
        return json.dumps(payload, ensure_ascii=False)
