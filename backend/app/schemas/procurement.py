"""Pydantic v2 schemas for purchase requests, items, budgets, FX rates, vendors, and rules."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.types import quantize_fx_rate, quantize_money, quantize_qty, quantize_tax_rate
from app.models.procurement import (
    CurrencyCode,
    PolicyRuleType,
    PurchaseRequestStatus,
    RiskLevel,
    VendorStatus,
)
from app.schemas.common import StrictRequestModel

MoneyInput = Annotated[Decimal, Field(allow_inf_nan=False)]


def _reject_float_input(value: Any) -> Any:
    if isinstance(value, float):
        raise ValueError("JSON float is forbidden for financial values; send string or integer.")
    return value


class FXRateUpsertRequest(StrictRequestModel):
    from_currency: CurrencyCode
    to_currency: CurrencyCode = CurrencyCode.TRY
    rate: Decimal = Field(gt=Decimal("0"), allow_inf_nan=False)
    effective_date: date
    source: str = Field(min_length=2, max_length=64)

    @field_validator("rate", mode="before")
    @classmethod
    def reject_float_rate(cls, v: Any) -> Any:
        return _reject_float_input(v)

    @field_validator("rate")
    @classmethod
    def normalize_rate(cls, v: Decimal) -> Decimal:
        return quantize_fx_rate(v)


class FXRateRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    from_currency: CurrencyCode
    to_currency: CurrencyCode
    rate: Decimal
    effective_date: date
    source: str
    created_by: uuid.UUID
    created_at: datetime


class VendorCreateRequest(StrictRequestModel):
    name: str = Field(min_length=2, max_length=160)
    tax_id: str | None = Field(default=None, min_length=5, max_length=32)
    status: VendorStatus = VendorStatus.UNVERIFIED
    default_currency: CurrencyCode = CurrencyCode.TRY
    notes: str | None = Field(default=None, max_length=1000)


class VendorStatusUpdateRequest(StrictRequestModel):
    status: VendorStatus
    notes: str | None = Field(default=None, max_length=1000)
    reason: str = Field(min_length=5, max_length=300)


class VendorRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    tax_id: str | None
    status: VendorStatus
    default_currency: CurrencyCode
    notes: str | None
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime


class BudgetCreateRequest(StrictRequestModel):
    department_id: uuid.UUID
    fiscal_year: int = Field(ge=2020, le=2100)
    fiscal_quarter: int = Field(ge=1, le=4)
    category: str = Field(min_length=2, max_length=64)
    currency: CurrencyCode = CurrencyCode.TRY
    allocated_amount: Decimal = Field(ge=Decimal("0"), allow_inf_nan=False)

    @field_validator("allocated_amount", mode="before")
    @classmethod
    def reject_float_alloc(cls, v: Any) -> Any:
        return _reject_float_input(v)

    @field_validator("allocated_amount")
    @classmethod
    def norm_alloc(cls, v: Decimal) -> Decimal:
        return quantize_money(v)


class BudgetUpdateRequest(StrictRequestModel):
    allocated_amount: Decimal = Field(ge=Decimal("0"), allow_inf_nan=False)
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=5, max_length=300)

    @field_validator("allocated_amount", mode="before")
    @classmethod
    def reject_float_alloc(cls, v: Any) -> Any:
        return _reject_float_input(v)

    @field_validator("allocated_amount")
    @classmethod
    def norm_alloc(cls, v: Decimal) -> Decimal:
        return quantize_money(v)


class BudgetRead(BaseModel):
    id: uuid.UUID
    department_id: uuid.UUID
    fiscal_year: int
    fiscal_quarter: int
    category: str
    currency: CurrencyCode
    allocated_amount: Decimal
    committed_amount: Decimal
    spent_amount: Decimal
    available_amount: Decimal
    version: int
    created_at: datetime
    updated_at: datetime


class PolicyRuleUpdateRequest(StrictRequestModel):
    config: dict[str, Any]
    is_active: bool = True
    expected_version: int | None = Field(default=None, ge=1)
    reason: str = Field(min_length=5, max_length=300)


class PolicyRuleRead(BaseModel):
    id: uuid.UUID
    rule_code: str
    name: str
    version: int
    rule_type: PolicyRuleType
    config: dict[str, Any]
    is_active: bool
    updated_by: uuid.UUID
    created_at: datetime
    updated_at: datetime


class PurchaseRequestItemInput(StrictRequestModel):
    description: str = Field(min_length=2, max_length=255)
    quantity: Decimal = Field(gt=Decimal("0"), allow_inf_nan=False)
    unit: str = Field(default="unit", min_length=1, max_length=32)
    unit_price: Decimal = Field(ge=Decimal("0"), allow_inf_nan=False)
    tax_rate: Decimal = Field(
        default=Decimal("0.0000"),
        ge=Decimal("0"),
        le=Decimal("1"),
        allow_inf_nan=False,
    )

    @field_validator("quantity", "unit_price", "tax_rate", mode="before")
    @classmethod
    def reject_float_item_fields(cls, v: Any) -> Any:
        return _reject_float_input(v)

    @field_validator("quantity")
    @classmethod
    def norm_qty(cls, v: Decimal) -> Decimal:
        return quantize_qty(v)

    @field_validator("unit_price")
    @classmethod
    def norm_unit_price(cls, v: Decimal) -> Decimal:
        return quantize_money(v)

    @field_validator("tax_rate")
    @classmethod
    def norm_tax(cls, v: Decimal) -> Decimal:
        return quantize_tax_rate(v)


class PurchaseRequestItemRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    sort_order: int
    description: str
    quantity: Decimal
    unit: str
    unit_price: Decimal
    tax_rate: Decimal
    line_subtotal: Decimal
    line_tax: Decimal
    line_total: Decimal


class PurchaseRequestCreateRequest(StrictRequestModel):
    title: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=5, max_length=4000)
    category: str = Field(min_length=2, max_length=64)
    currency: CurrencyCode = CurrencyCode.TRY
    declared_amount: Decimal = Field(gt=Decimal("0"), allow_inf_nan=False)
    vendor_id: uuid.UUID | None = None
    vendor_name_input: str | None = Field(default=None, min_length=2, max_length=160)
    fiscal_year: int = Field(ge=2020, le=2100)
    fiscal_quarter: int = Field(ge=1, le=4)
    needed_by_date: date | None = None
    items: list[PurchaseRequestItemInput] = Field(min_length=1, max_length=100)

    @field_validator("declared_amount", mode="before")
    @classmethod
    def reject_float_declared(cls, v: Any) -> Any:
        return _reject_float_input(v)

    @field_validator("declared_amount")
    @classmethod
    def norm_declared(cls, v: Decimal) -> Decimal:
        return quantize_money(v)


class PurchaseRequestUpdateRequest(StrictRequestModel):
    expected_version: int = Field(ge=1)
    title: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=5, max_length=4000)
    category: str = Field(min_length=2, max_length=64)
    currency: CurrencyCode = CurrencyCode.TRY
    declared_amount: Decimal = Field(gt=Decimal("0"), allow_inf_nan=False)
    vendor_id: uuid.UUID | None = None
    vendor_name_input: str | None = Field(default=None, min_length=2, max_length=160)
    fiscal_year: int = Field(ge=2020, le=2100)
    fiscal_quarter: int = Field(ge=1, le=4)
    needed_by_date: date | None = None
    items: list[PurchaseRequestItemInput] = Field(min_length=1, max_length=100)

    @field_validator("declared_amount", mode="before")
    @classmethod
    def reject_float_declared(cls, v: Any) -> Any:
        return _reject_float_input(v)

    @field_validator("declared_amount")
    @classmethod
    def norm_declared(cls, v: Decimal) -> Decimal:
        return quantize_money(v)


class PurchaseRequestCancelRequest(StrictRequestModel):
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=5, max_length=300)


class PurchaseRequestRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    request_number: str
    requester_id: uuid.UUID
    department_id: uuid.UUID
    vendor_id: uuid.UUID | None
    vendor_name_input: str | None
    title: str
    description: str
    category: str
    currency: CurrencyCode
    declared_amount: Decimal
    computed_subtotal: Decimal
    computed_tax_total: Decimal
    computed_total: Decimal
    base_currency: CurrencyCode
    fx_rate_used: Decimal | None
    fx_rate_date: date | None
    base_currency_amount: Decimal | None
    fiscal_year: int
    fiscal_quarter: int
    needed_by_date: date | None
    status: PurchaseRequestStatus
    risk_level: RiskLevel | None
    risk_score: int | None
    version: int
    submitted_at: datetime | None = None
    finalized_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    items: list[PurchaseRequestItemRead]
