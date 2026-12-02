"""Immutable input/output types for the deterministic rule engine."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from app.models.evaluation import FindingDataSource, FindingSeverity
from app.models.procurement import RiskLevel


@dataclass(frozen=True)
class RuleItemSnapshot:
    id: uuid.UUID
    description: str
    quantity: Decimal
    unit_price: Decimal
    tax_rate: Decimal
    line_total: Decimal


@dataclass(frozen=True)
class RuleDocumentSnapshot:
    id: uuid.UUID
    doc_type: str
    metadata_source: str
    sha256_hash: str
    document_number_normalized: str | None
    vendor_tax_id_declared: str | None
    document_amount: Decimal | None
    document_currency: str | None
    document_date: date | None
    valid_until: date | None


@dataclass(frozen=True)
class RuleFXSnapshot:
    from_currency: str
    to_currency: str
    rate: Decimal
    effective_date: date
    source: str


@dataclass(frozen=True)
class RuleBudgetSnapshot:
    id: uuid.UUID
    allocated_amount: Decimal
    committed_amount: Decimal
    spent_amount: Decimal
    version: int


@dataclass(frozen=True)
class RuleVendorSnapshot:
    id: uuid.UUID
    name: str
    tax_id: str | None
    status: str


@dataclass(frozen=True)
class RulePeerRequestSnapshot:
    id: uuid.UUID
    request_number: str
    requester_id: uuid.UUID
    department_id: uuid.UUID
    vendor_id: uuid.UUID | None
    currency: str
    declared_amount: Decimal
    base_currency_amount: Decimal | None
    created_date: date
    active_document_hashes: tuple[str, ...]
    active_invoice_keys: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class RuleRequestSnapshot:
    id: uuid.UUID
    request_number: str
    requester_id: uuid.UUID
    department_id: uuid.UUID
    vendor_id: uuid.UUID | None
    category: str
    currency: str
    declared_amount: Decimal
    computed_total: Decimal
    base_currency: str
    fx_rate_used: Decimal | None
    fx_rate_date: date | None
    base_currency_amount: Decimal | None
    fiscal_year: int
    fiscal_quarter: int
    created_date: date
    version: int


@dataclass(frozen=True)
class RuleContext:
    request: RuleRequestSnapshot
    items: tuple[RuleItemSnapshot, ...]
    active_documents: tuple[RuleDocumentSnapshot, ...]
    fx_rate: RuleFXSnapshot | None
    budget: RuleBudgetSnapshot | None
    vendor: RuleVendorSnapshot | None
    peer_requests: tuple[RulePeerRequestSnapshot, ...]
    policy_config: dict[str, Any]
    evaluation_date: date
    doc_fx_rates: dict[str, RuleFXSnapshot]


@dataclass(frozen=True)
class RuleFindingResult:
    rule_code: str
    passed: bool
    severity: FindingSeverity
    data_source: FindingDataSource
    title: str
    detail: str
    policy_ref: str
    field_path: str | None
    evidence: dict[str, Any]


@dataclass(frozen=True)
class RuleEvaluationOutput:
    findings: tuple[RuleFindingResult, ...]
    has_blocking_findings: bool
    risk_score: int
    risk_level: RiskLevel
    recommended_approval_chain: tuple[str, ...]
