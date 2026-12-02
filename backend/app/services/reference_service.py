"""Reference data service: FX rates, vendors, departmental budgets, and policy rules."""

from __future__ import annotations

import json
import uuid
from datetime import date
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import CursorResult, Engine, select, update
from sqlalchemy.orm import Session

from app.core.authorization import (
    CurrentUser,
    assert_can_manage_budgets_and_fx,
    assert_can_manage_policy_rules,
    assert_can_manage_vendors,
    assert_can_read_budgets,
)
from app.core.config import Settings
from app.core.database import run_locked_write_transaction, with_row_lock
from app.core.exceptions import ConflictError, NotFoundError, ValidationDomainError
from app.core.types import quantize_fx_rate, quantize_money, utc_now
from app.models.audit import AuditActorType, AuditEventCategory
from app.models.department import Department
from app.models.procurement import (
    CurrencyCode,
    DepartmentBudget,
    FXRate,
    PolicyRule,
    PolicyRuleType,
    Vendor,
)
from app.schemas.policy import AIPrecheckGateUpsertRequest
from app.schemas.procurement import (
    BudgetCreateRequest,
    BudgetUpdateRequest,
    FXRateUpsertRequest,
    PolicyRuleUpdateRequest,
    VendorCreateRequest,
    VendorStatusUpdateRequest,
)
from app.services.audit_service import AuditService
from app.services.precheck_gate import (
    POL_AI_PRECHECK_RULE_CODE,
    AIPrecheckGateState,
    build_lock_policy_rule_by_code_stmt,
    load_ai_precheck_gate_state,
    validate_precheck_gate_config,
)

DEFAULT_POLICY_CONFIG: dict[str, Any] = {
    "quote_tier_1_max": "25000.00",
    "quote_tier_2_max": "100000.00",
    "budget_warning_remaining_pct": "0.10",
    "split_purchase_window_days": 7,
    "fx_staleness_days": 30,
}


class ReferenceService:
    """Manages budgets (optimistically locked), FX rates, vendors, and policy rules."""

    def __init__(self, *, settings: Settings, engine: Engine) -> None:
        self._settings = settings
        self._engine = engine

    # ------------------------------------------------------------------
    # FX Rates
    # ------------------------------------------------------------------

    def upsert_fx_rate(
        self,
        *,
        actor: CurrentUser,
        payload: FXRateUpsertRequest,
        client_ip: str,
    ) -> FXRate:
        assert_can_manage_budgets_and_fx(actor)
        if payload.from_currency == payload.to_currency:
            raise ValidationDomainError(
                "from_currency and to_currency must be different.",
                error_code="INVALID_FX_PAIR",
            )

        rate_val = quantize_fx_rate(payload.rate)

        def _tx(tx_db: Session) -> FXRate:
            existing = tx_db.execute(
                select(FXRate).where(
                    FXRate.from_currency == payload.from_currency.value,
                    FXRate.to_currency == payload.to_currency.value,
                    FXRate.effective_date == payload.effective_date,
                )
            ).scalar_one_or_none()
            if existing is not None:
                old_rate = str(existing.rate)
                existing.rate = rate_val
                existing.source = payload.source.strip()
                existing.created_by = actor.id
                tx_db.flush()
                AuditService.record_in_tx(
                    tx_db,
                    event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                    event_type="FX_RATE_UPDATED",
                    actor_type=AuditActorType.USER,
                    actor_id=actor.id,
                    actor_role=actor.role.value,
                    entity_type="fx_rate",
                    entity_id=str(existing.id),
                    payload={
                        "pair": f"{existing.from_currency}/{existing.to_currency}",
                        "effective_date": existing.effective_date.isoformat(),
                        "old_rate": old_rate,
                        "new_rate": str(rate_val),
                    },
                    ip_address=client_ip,
                )
                return existing

            row = FXRate(
                from_currency=payload.from_currency.value,
                to_currency=payload.to_currency.value,
                rate=rate_val,
                effective_date=payload.effective_date,
                source=payload.source.strip(),
                created_by=actor.id,
            )
            tx_db.add(row)
            tx_db.flush()
            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="FX_RATE_CREATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="fx_rate",
                entity_id=str(row.id),
                payload={
                    "pair": f"{row.from_currency}/{row.to_currency}",
                    "effective_date": row.effective_date.isoformat(),
                    "rate": str(rate_val),
                },
                ip_address=client_ip,
            )
            return row

        return run_locked_write_transaction(
            self._engine, _tx, retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS
        )

    @staticmethod
    def list_fx_rates(db: Session) -> list[FXRate]:
        return list(
            db.execute(
                select(FXRate).order_by(
                    FXRate.effective_date.desc(), FXRate.from_currency.asc()
                )
            )
            .scalars()
            .all()
        )

    @staticmethod
    def find_effective_fx_rate(
        db: Session,
        *,
        from_currency: str,
        to_currency: str,
        as_of_date: date,
    ) -> FXRate | None:
        return db.execute(
            select(FXRate)
            .where(
                FXRate.from_currency == from_currency,
                FXRate.to_currency == to_currency,
                FXRate.effective_date <= as_of_date,
            )
            .order_by(FXRate.effective_date.desc())
            .limit(1)
        ).scalar_one_or_none()

    # ------------------------------------------------------------------
    # Vendors
    # ------------------------------------------------------------------

    def create_vendor(
        self,
        *,
        actor: CurrentUser,
        payload: VendorCreateRequest,
        client_ip: str,
    ) -> Vendor:
        assert_can_manage_vendors(actor)
        normalized_tax = payload.tax_id.strip() if payload.tax_id else None

        def _tx(tx_db: Session) -> Vendor:
            if normalized_tax is not None:
                existing = tx_db.execute(
                    select(Vendor).where(Vendor.tax_id == normalized_tax)
                ).scalar_one_or_none()
                if existing is not None:
                    raise ConflictError(
                        "A vendor with this tax ID already exists.",
                        error_code="VENDOR_TAX_ID_EXISTS",
                    )

            vendor = Vendor(
                name=payload.name.strip(),
                tax_id=normalized_tax,
                status=payload.status.value,
                default_currency=payload.default_currency.value,
                notes=payload.notes.strip() if payload.notes else None,
                created_by=actor.id,
            )
            tx_db.add(vendor)
            tx_db.flush()
            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="VENDOR_CREATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="vendor",
                entity_id=str(vendor.id),
                payload={
                    "name": vendor.name,
                    "tax_id": vendor.tax_id,
                    "status": vendor.status,
                },
                ip_address=client_ip,
            )
            return vendor

        return run_locked_write_transaction(
            self._engine, _tx, retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS
        )

    def update_vendor_status(
        self,
        *,
        actor: CurrentUser,
        vendor_id: uuid.UUID,
        payload: VendorStatusUpdateRequest,
        client_ip: str,
    ) -> Vendor:
        assert_can_manage_vendors(actor)

        def _tx(tx_db: Session) -> Vendor:
            vendor = tx_db.execute(
                select(Vendor).where(Vendor.id == vendor_id)
            ).scalar_one_or_none()
            if vendor is None:
                raise NotFoundError("Vendor not found.", error_code="VENDOR_NOT_FOUND")
            old_status = vendor.status
            vendor.status = payload.status.value
            if payload.notes is not None:
                vendor.notes = payload.notes.strip()
            vendor.updated_at = utc_now()
            tx_db.flush()
            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="VENDOR_STATUS_CHANGED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="vendor",
                entity_id=str(vendor.id),
                payload={
                    "old_status": old_status,
                    "new_status": vendor.status,
                    "reason": payload.reason.strip(),
                },
                ip_address=client_ip,
            )
            return vendor

        return run_locked_write_transaction(
            self._engine, _tx, retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS
        )

    @staticmethod
    def list_vendors(db: Session) -> list[Vendor]:
        return list(db.execute(select(Vendor).order_by(Vendor.name.asc())).scalars().all())

    @staticmethod
    def get_vendor(db: Session, *, vendor_id: uuid.UUID) -> Vendor:
        vendor = db.execute(
            select(Vendor).where(Vendor.id == vendor_id)
        ).scalar_one_or_none()
        if vendor is None:
            raise NotFoundError("Vendor not found.", error_code="VENDOR_NOT_FOUND")
        return vendor

    # ------------------------------------------------------------------
    # Departmental Budgets (NO draft reservation in Phase 3)
    # ------------------------------------------------------------------

    @staticmethod
    def compute_available_budget(budget: DepartmentBudget) -> Decimal:
        """Compute remaining budget strictly in Python Decimal."""
        return quantize_money(
            budget.allocated_amount - budget.committed_amount - budget.spent_amount
        )

    def create_budget(
        self,
        *,
        actor: CurrentUser,
        payload: BudgetCreateRequest,
        client_ip: str,
    ) -> DepartmentBudget:
        assert_can_manage_budgets_and_fx(actor)
        category_norm = payload.category.strip().upper()
        if payload.currency.value != self._settings.BASE_CURRENCY:
            raise ValidationDomainError(
                f"Budgets must use base currency {self._settings.BASE_CURRENCY}.",
                error_code="INVALID_BUDGET_CURRENCY",
            )

        def _tx(tx_db: Session) -> DepartmentBudget:
            dept = tx_db.execute(
                select(Department).where(Department.id == payload.department_id)
            ).scalar_one_or_none()
            if dept is None:
                raise NotFoundError(
                    "Department not found.", error_code="DEPARTMENT_NOT_FOUND"
                )
            existing = tx_db.execute(
                select(DepartmentBudget).where(
                    DepartmentBudget.department_id == payload.department_id,
                    DepartmentBudget.fiscal_year == payload.fiscal_year,
                    DepartmentBudget.fiscal_quarter == payload.fiscal_quarter,
                    DepartmentBudget.category == category_norm,
                )
            ).scalar_one_or_none()
            if existing is not None:
                raise ConflictError(
                    "Budget already exists for this department/period/category.",
                    error_code="BUDGET_ALREADY_EXISTS",
                )

            budget = DepartmentBudget(
                department_id=payload.department_id,
                fiscal_year=payload.fiscal_year,
                fiscal_quarter=payload.fiscal_quarter,
                category=category_norm,
                currency=CurrencyCode.TRY.value,
                allocated_amount=quantize_money(payload.allocated_amount),
                committed_amount=Decimal("0.00"),
                spent_amount=Decimal("0.00"),
                version=1,
            )
            tx_db.add(budget)
            tx_db.flush()
            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="DEPARTMENT_BUDGET_CREATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="department_budget",
                entity_id=str(budget.id),
                payload={
                    "department_id": str(budget.department_id),
                    "fiscal_year": budget.fiscal_year,
                    "fiscal_quarter": budget.fiscal_quarter,
                    "category": budget.category,
                    "allocated_amount": str(budget.allocated_amount),
                },
                ip_address=client_ip,
            )
            return budget

        return run_locked_write_transaction(
            self._engine, _tx, retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS
        )

    def update_budget(
        self,
        *,
        actor: CurrentUser,
        budget_id: uuid.UUID,
        payload: BudgetUpdateRequest,
        client_ip: str,
    ) -> DepartmentBudget:
        assert_can_manage_budgets_and_fx(actor)
        new_allocated = quantize_money(payload.allocated_amount)

        def _tx(tx_db: Session) -> DepartmentBudget:
            budget = tx_db.execute(
                with_row_lock(
                    select(DepartmentBudget).where(DepartmentBudget.id == budget_id),
                    tx_db,
                )
            ).scalar_one_or_none()
            if budget is None:
                raise NotFoundError("Budget not found.", error_code="BUDGET_NOT_FOUND")
            if budget.version != payload.expected_version:
                raise ConflictError(
                    "Budget version conflict; reload and retry.",
                    error_code="VERSION_CONFLICT",
                )
            floor_amount = quantize_money(budget.committed_amount + budget.spent_amount)
            if new_allocated < floor_amount:
                raise ValidationDomainError(
                    "Allocated amount cannot be below committed + spent amount.",
                    error_code="BUDGET_BELOW_COMMITTED",
                )

            old_allocated = str(budget.allocated_amount)
            now = utc_now()
            res = cast(
                CursorResult[Any],
                tx_db.execute(
                    update(DepartmentBudget)
                    .where(
                        DepartmentBudget.id == budget_id,
                        DepartmentBudget.version == payload.expected_version,
                    )
                    .values(
                        allocated_amount=new_allocated,
                        version=payload.expected_version + 1,
                        updated_at=now,
                    )
                ),
            )
            if res.rowcount != 1:
                raise ConflictError(
                    "Budget was modified concurrently.",
                    error_code="VERSION_CONFLICT",
                )

            tx_db.expire(budget)
            updated_budget = tx_db.execute(
                select(DepartmentBudget).where(DepartmentBudget.id == budget_id)
            ).scalar_one()

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="DEPARTMENT_BUDGET_UPDATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="department_budget",
                entity_id=str(budget_id),
                payload={
                    "old_allocated_amount": old_allocated,
                    "new_allocated_amount": str(new_allocated),
                    "new_version": updated_budget.version,
                    "reason": payload.reason.strip(),
                },
                ip_address=client_ip,
            )
            return updated_budget

        return run_locked_write_transaction(
            self._engine, _tx, retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS
        )

    @staticmethod
    def list_budgets(
        db: Session,
        *,
        actor: CurrentUser,
        requested_department_id: uuid.UUID | None = None,
    ) -> list[DepartmentBudget]:
        scoped_dept = assert_can_read_budgets(actor, requested_department_id)
        stmt = select(DepartmentBudget).order_by(
            DepartmentBudget.fiscal_year.desc(),
            DepartmentBudget.fiscal_quarter.desc(),
            DepartmentBudget.category.asc(),
        )
        if scoped_dept is not None:
            stmt = stmt.where(DepartmentBudget.department_id == scoped_dept)
        return list(db.execute(stmt).scalars().all())

    @staticmethod
    def get_budget(
        db: Session,
        *,
        actor: CurrentUser,
        budget_id: uuid.UUID,
    ) -> DepartmentBudget:
        assert_can_read_budgets(actor, None)
        budget = db.execute(
            select(DepartmentBudget).where(DepartmentBudget.id == budget_id)
        ).scalar_one_or_none()
        if budget is None:
            if actor.role == actor.role.DEPARTMENT_MANAGER:
                assert_can_read_budgets(actor, uuid.UUID(int=0))
            raise NotFoundError("Budget not found.", error_code="BUDGET_NOT_FOUND")
        assert_can_read_budgets(actor, budget.department_id)
        return budget

    # ------------------------------------------------------------------
    # Policy Rules
    # ------------------------------------------------------------------

    @staticmethod
    def list_policy_rules(db: Session) -> list[PolicyRule]:
        return list(
            db.execute(select(PolicyRule).order_by(PolicyRule.rule_code.asc()))
            .scalars()
            .all()
        )

    def update_policy_rule(
        self,
        *,
        actor: CurrentUser,
        rule_code: str,
        payload: PolicyRuleUpdateRequest,
        client_ip: str,
    ) -> PolicyRule:
        assert_can_manage_policy_rules(actor)
        normalized_code = rule_code.strip().upper()

        def _tx(tx_db: Session) -> PolicyRule:
            rule = tx_db.execute(
                build_lock_policy_rule_by_code_stmt(normalized_code, tx_db)
            ).scalar_one_or_none()
            if rule is None:
                raise NotFoundError(
                    "Policy rule not found.", error_code="POLICY_RULE_NOT_FOUND"
                )
            if (
                payload.expected_version is not None
                and rule.version != payload.expected_version
            ):
                raise ConflictError(
                    "Policy rule version conflict; reload and retry.",
                    error_code="VERSION_CONFLICT",
                )

            if (
                rule.rule_type == PolicyRuleType.AI_PRECHECK_GATE.value
                or rule.rule_code == POL_AI_PRECHECK_RULE_CODE
            ):
                validated_gate_cfg = validate_precheck_gate_config(payload.config)
                new_cfg_json = validated_gate_cfg.to_canonical_json()
                new_cfg_payload = validated_gate_cfg.to_canonical_dict()
            else:
                new_cfg_payload = payload.config
                new_cfg_json = json.dumps(
                    payload.config, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                )

            old_version = rule.version
            old_is_active = rule.is_active
            old_cfg = json.loads(rule.config_json)
            rule.config_json = new_cfg_json
            rule.is_active = payload.is_active
            rule.version += 1
            rule.updated_by = actor.id
            rule.updated_at = utc_now()
            tx_db.flush()
            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.IDENTITY_ADMIN,
                event_type="POLICY_RULE_UPDATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="policy_rule",
                entity_id=rule.rule_code,
                payload={
                    "old_version": old_version,
                    "new_version": rule.version,
                    "old_is_active": old_is_active,
                    "new_is_active": rule.is_active,
                    "is_active": rule.is_active,
                    "old_config": old_cfg,
                    "new_config": new_cfg_payload,
                    "reason": payload.reason.strip(),
                },
                ip_address=client_ip,
            )
            return rule

        return run_locked_write_transaction(
            self._engine, _tx, retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS
        )

    def upsert_ai_precheck_gate(
        self,
        *,
        actor: CurrentUser,
        payload: AIPrecheckGateUpsertRequest,
        client_ip: str,
    ) -> PolicyRule:
        """Create or update POL-AI-PRECHECK atomically under canonical Step 2 row lock."""
        assert_can_manage_policy_rules(actor)
        new_cfg_json = payload.config.to_canonical_json()
        new_cfg_payload = payload.config.to_canonical_dict()

        def _tx(tx_db: Session) -> PolicyRule:
            existing = tx_db.execute(
                build_lock_policy_rule_by_code_stmt(POL_AI_PRECHECK_RULE_CODE, tx_db)
            ).scalar_one_or_none()
            now = utc_now()
            if existing is None:
                if payload.expected_version is not None:
                    raise ConflictError(
                        "Policy rule does not exist yet; omit expected_version.",
                        error_code="VERSION_CONFLICT",
                    )
                rule = PolicyRule(
                    rule_code=POL_AI_PRECHECK_RULE_CODE,
                    name=payload.name.strip(),
                    version=1,
                    rule_type=PolicyRuleType.AI_PRECHECK_GATE.value,
                    config_json=new_cfg_json,
                    is_active=payload.is_active,
                    updated_by=actor.id,
                    created_at=now,
                    updated_at=now,
                )
                tx_db.add(rule)
                tx_db.flush()
                AuditService.record_in_tx(
                    tx_db,
                    event_category=AuditEventCategory.IDENTITY_ADMIN,
                    event_type="POLICY_RULE_CREATED",
                    actor_type=AuditActorType.USER,
                    actor_id=actor.id,
                    actor_role=actor.role.value,
                    entity_type="policy_rule",
                    entity_id=rule.rule_code,
                    payload={
                        "rule_type": rule.rule_type,
                        "new_version": 1,
                        "is_active": rule.is_active,
                        "new_config": new_cfg_payload,
                        "reason": payload.reason.strip(),
                    },
                    ip_address=client_ip,
                )
                return rule

            if (
                payload.expected_version is not None
                and existing.version != payload.expected_version
            ):
                raise ConflictError(
                    "Policy rule version conflict; reload and retry.",
                    error_code="VERSION_CONFLICT",
                )

            old_version = existing.version
            old_is_active = existing.is_active
            old_cfg = json.loads(existing.config_json)
            existing.name = payload.name.strip()
            existing.config_json = new_cfg_json
            existing.is_active = payload.is_active
            existing.version += 1
            existing.updated_by = actor.id
            existing.updated_at = now
            tx_db.flush()
            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.IDENTITY_ADMIN,
                event_type="POLICY_RULE_UPDATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="policy_rule",
                entity_id=existing.rule_code,
                payload={
                    "old_version": old_version,
                    "new_version": existing.version,
                    "old_is_active": old_is_active,
                    "new_is_active": existing.is_active,
                    "is_active": existing.is_active,
                    "old_config": old_cfg,
                    "new_config": new_cfg_payload,
                    "reason": payload.reason.strip(),
                },
                ip_address=client_ip,
            )
            return existing

        return run_locked_write_transaction(
            self._engine, _tx, retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS
        )

    @staticmethod
    def get_ai_precheck_gate_state(
        db: Session, *, lock_row: bool = False
    ) -> AIPrecheckGateState:
        """Read authoritative POL-AI-PRECHECK gate state (missing row => closed)."""
        return load_ai_precheck_gate_state(db, lock_row=lock_row)

    @staticmethod
    def load_effective_policy_config(db: Session) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Merge persisted active PolicyRule overrides with deterministic defaults."""
        merged = dict(DEFAULT_POLICY_CONFIG)
        rules = (
            db.execute(
                select(PolicyRule)
                .where(PolicyRule.is_active.is_(True))
                .order_by(PolicyRule.rule_code.asc())
            )
            .scalars()
            .all()
        )
        snapshot_rules: list[dict[str, Any]] = []
        for rule in rules:
            cfg = json.loads(rule.config_json)
            if isinstance(cfg, dict):
                for key, val in cfg.items():
                    if key in merged:
                        merged[key] = val
            snapshot_rules.append(
                {
                    "rule_code": rule.rule_code,
                    "version": rule.version,
                    "rule_type": rule.rule_type,
                    "config": cfg,
                }
            )
        return merged, snapshot_rules
