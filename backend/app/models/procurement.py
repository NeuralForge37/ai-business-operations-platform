"""Phase 3 procurement, reference data, budget, FX, vendor, and policy rule ORM models."""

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
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.types import ExactDecimal, UTCDateTime, utc_now
from app.models.base import Base, TimestampMixin


class CurrencyCode(StrEnum):
    TRY = "TRY"
    USD = "USD"
    EUR = "EUR"


class VendorStatus(StrEnum):
    APPROVED = "APPROVED"
    UNVERIFIED = "UNVERIFIED"
    BLOCKED = "BLOCKED"


class PurchaseRequestStatus(StrEnum):
    DRAFT = "DRAFT"
    SUBMITTED = "SUBMITTED"
    ANALYZING = "ANALYZING"
    IN_REVIEW = "IN_REVIEW"
    NEEDS_REVISION = "NEEDS_REVISION"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"


EDITABLE_REQUEST_STATUSES: frozenset[str] = frozenset(
    {
        PurchaseRequestStatus.DRAFT.value,
        PurchaseRequestStatus.NEEDS_REVISION.value,
    }
)


class RiskLevel(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class PolicyRuleType(StrEnum):
    QUOTE_THRESHOLDS = "QUOTE_THRESHOLDS"
    BUDGET_WARNING = "BUDGET_WARNING"
    SPLIT_PURCHASE = "SPLIT_PURCHASE"
    FX_STALENESS = "FX_STALENESS"
    APPROVAL_THRESHOLDS = "APPROVAL_THRESHOLDS"
    AI_PRECHECK_GATE = "AI_PRECHECK_GATE"


class RequestSequence(Base):
    """Fiscal-year sequence counter for collision-free PR-YYYY-NNNNNN generation."""

    __tablename__ = "request_sequences"

    fiscal_year: Mapped[int] = mapped_column(Integer, primary_key=True)
    last_number: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )


class FXRate(Base):
    """Deterministic foreign exchange rate snapshot table."""

    __tablename__ = "fx_rates"
    __table_args__ = (
        UniqueConstraint(
            "from_currency",
            "to_currency",
            "effective_date",
            name="uq_fx_rates_pair_date",
        ),
        CheckConstraint(
            "from_currency IN ('TRY', 'USD', 'EUR') AND to_currency IN ('TRY', 'USD', 'EUR')",
            name="ck_fx_rates_valid_currencies",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    from_currency: Mapped[str] = mapped_column(String(3), nullable=False, index=True)
    to_currency: Mapped[str] = mapped_column(String(3), nullable=False, index=True)
    rate: Mapped[Decimal] = mapped_column(ExactDecimal(12, 6), nullable=False)
    effective_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )


class Vendor(TimestampMixin, Base):
    """Supplier registry with approval and blocklist status."""

    __tablename__ = "vendors"
    __table_args__ = (
        CheckConstraint(
            "status IN ('APPROVED', 'UNVERIFIED', 'BLOCKED')",
            name="ck_vendors_valid_status",
        ),
        CheckConstraint(
            "default_currency IN ('TRY', 'USD', 'EUR')",
            name="ck_vendors_valid_currency",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(String(160), nullable=False, index=True)
    tax_id: Mapped[str | None] = mapped_column(
        String(32), unique=True, nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=VendorStatus.UNVERIFIED.value
    )
    default_currency: Mapped[str] = mapped_column(
        String(3), nullable=False, default=CurrencyCode.TRY.value
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )


class DepartmentBudget(TimestampMixin, Base):
    """Quarterly departmental budget allocation and optimistic version tracking."""

    __tablename__ = "department_budgets"
    __table_args__ = (
        UniqueConstraint(
            "department_id",
            "fiscal_year",
            "fiscal_quarter",
            "category",
            name="uq_department_budgets_scope",
        ),
        CheckConstraint(
            "fiscal_quarter BETWEEN 1 AND 4",
            name="ck_department_budgets_quarter",
        ),
        CheckConstraint(
            "currency IN ('TRY', 'USD', 'EUR')",
            name="ck_department_budgets_currency",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    department_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("departments.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    fiscal_year: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    fiscal_quarter: Mapped[int] = mapped_column(Integer, nullable=False)
    category: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    currency: Mapped[str] = mapped_column(
        String(3), nullable=False, default=CurrencyCode.TRY.value
    )
    allocated_amount: Mapped[Decimal] = mapped_column(
        ExactDecimal(14, 2), nullable=False
    )
    committed_amount: Mapped[Decimal] = mapped_column(
        ExactDecimal(14, 2), nullable=False, default=Decimal("0.00")
    )
    spent_amount: Mapped[Decimal] = mapped_column(
        ExactDecimal(14, 2), nullable=False, default=Decimal("0.00")
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class PolicyRule(TimestampMixin, Base):
    """Versioned deterministic procurement rule configuration."""

    __tablename__ = "policy_rules"
    __table_args__ = (
        CheckConstraint(
            "rule_type IN ('QUOTE_THRESHOLDS', 'BUDGET_WARNING', 'SPLIT_PURCHASE', "
            "'FX_STALENESS', 'APPROVAL_THRESHOLDS', 'AI_PRECHECK_GATE')",
            name="ck_policy_rules_type",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    rule_code: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    rule_type: Mapped[str] = mapped_column(String(64), nullable=False)
    config_json: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    updated_by: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )


class PurchaseRequest(TimestampMixin, Base):
    """Enterprise purchase request with Decimal totals, FX snapshot, and version locking."""

    __tablename__ = "purchase_requests"
    __table_args__ = (
        CheckConstraint(
            "currency IN ('TRY', 'USD', 'EUR') AND base_currency IN ('TRY', 'USD', 'EUR')",
            name="ck_purchase_requests_currencies",
        ),
        CheckConstraint(
            "fiscal_quarter BETWEEN 1 AND 4",
            name="ck_purchase_requests_quarter",
        ),
        CheckConstraint(
            "status IN ('DRAFT', 'SUBMITTED', 'ANALYZING', 'IN_REVIEW', "
            "'NEEDS_REVISION', 'APPROVED', 'REJECTED', 'CANCELLED')",
            name="ck_purchase_requests_status",
        ),
        CheckConstraint(
            "risk_level IS NULL OR risk_level IN ('LOW', 'MEDIUM', 'HIGH', 'CRITICAL')",
            name="ck_purchase_requests_risk_level",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    request_number: Mapped[str] = mapped_column(
        String(32), unique=True, nullable=False, index=True
    )
    requester_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    department_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("departments.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    vendor_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("vendors.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    vendor_name_input: Mapped[str | None] = mapped_column(String(160), nullable=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)

    declared_amount: Mapped[Decimal] = mapped_column(ExactDecimal(14, 2), nullable=False)
    computed_subtotal: Mapped[Decimal] = mapped_column(
        ExactDecimal(14, 2), nullable=False
    )
    computed_tax_total: Mapped[Decimal] = mapped_column(
        ExactDecimal(14, 2), nullable=False
    )
    computed_total: Mapped[Decimal] = mapped_column(ExactDecimal(14, 2), nullable=False)

    base_currency: Mapped[str] = mapped_column(
        String(3), nullable=False, default=CurrencyCode.TRY.value
    )
    fx_rate_used: Mapped[Decimal | None] = mapped_column(
        ExactDecimal(12, 6), nullable=True
    )
    fx_rate_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    base_currency_amount: Mapped[Decimal | None] = mapped_column(
        ExactDecimal(14, 2), nullable=True
    )

    fiscal_year: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    fiscal_quarter: Mapped[int] = mapped_column(Integer, nullable=False)
    needed_by_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=PurchaseRequestStatus.DRAFT.value, index=True
    )
    risk_level: Mapped[str | None] = mapped_column(String(16), nullable=True)
    risk_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    submitted_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    finalized_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    items: Mapped[list[PurchaseRequestItem]] = relationship(
        "PurchaseRequestItem",
        back_populates="request",
        cascade="all, delete-orphan",
        order_by="PurchaseRequestItem.sort_order",
        lazy="selectin",
    )


class PurchaseRequestItem(TimestampMixin, Base):
    """Line item belonging to a PurchaseRequest with deterministic tax/total math."""

    __tablename__ = "purchase_request_items"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    request_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("purchase_requests.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    description: Mapped[str] = mapped_column(String(255), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(ExactDecimal(12, 3), nullable=False)
    unit: Mapped[str] = mapped_column(String(32), nullable=False, default="unit")
    unit_price: Mapped[Decimal] = mapped_column(ExactDecimal(14, 2), nullable=False)
    tax_rate: Mapped[Decimal] = mapped_column(
        ExactDecimal(5, 4), nullable=False, default=Decimal("0.0000")
    )
    line_subtotal: Mapped[Decimal] = mapped_column(ExactDecimal(14, 2), nullable=False)
    line_tax: Mapped[Decimal] = mapped_column(ExactDecimal(14, 2), nullable=False)
    line_total: Mapped[Decimal] = mapped_column(ExactDecimal(14, 2), nullable=False)

    request: Mapped[PurchaseRequest] = relationship(
        "PurchaseRequest", back_populates="items"
    )
