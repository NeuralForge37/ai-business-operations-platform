"""Purchase request service with Decimal math, FX snapshot, sequences, and optimistic locks."""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import CursorResult, Engine, select, update
from sqlalchemy.orm import Session

from app.core.authorization import (
    CurrentUser,
    assert_can_create_purchase_request,
    assert_can_edit_purchase_request,
    assert_can_read_purchase_request,
    resolve_purchase_request_list_scope,
)
from app.core.config import Settings
from app.core.database import run_locked_write_transaction, with_row_lock
from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError
from app.core.types import (
    quantize_fx_rate,
    quantize_money,
    quantize_qty,
    quantize_tax_rate,
    utc_now,
)
from app.models.approval import (
    ApprovalEvent,
    ApprovalStep,
    ApprovalStepStatus,
    ApprovalWorkflow,
    ApprovalWorkflowStatus,
    BudgetReservationStatus,
)
from app.models.audit import AuditActorType, AuditEventCategory
from app.models.procurement import (
    EDITABLE_REQUEST_STATUSES,
    PurchaseRequest,
    PurchaseRequestItem,
    PurchaseRequestStatus,
    RequestSequence,
    Vendor,
)
from app.models.task import TaskResolutionCode
from app.schemas.procurement import (
    PurchaseRequestCancelRequest,
    PurchaseRequestCreateRequest,
    PurchaseRequestItemInput,
    PurchaseRequestUpdateRequest,
)
from app.services.audit_service import (
    AuditService,
    canonical_json,
    hash_idempotency_payload,
    validate_idempotency_key,
)
from app.services.notification_service import NotificationService
from app.services.reference_service import ReferenceService
from app.services.task_workflow_service import TaskWorkflowService


def _compute_lines_and_totals(
    items: list[PurchaseRequestItemInput],
) -> tuple[list[dict[str, Any]], Decimal, Decimal, Decimal]:
    computed_lines: list[dict[str, Any]] = []
    subtotal_acc = Decimal("0.00")
    tax_acc = Decimal("0.00")

    for idx, item in enumerate(items):
        qty = quantize_qty(item.quantity)
        unit_price = quantize_money(item.unit_price)
        tax_rate = quantize_tax_rate(item.tax_rate)
        line_subtotal = quantize_money(qty * unit_price)
        line_tax = quantize_money(line_subtotal * tax_rate)
        line_total = line_subtotal + line_tax

        subtotal_acc += line_subtotal
        tax_acc += line_tax
        computed_lines.append(
            {
                "sort_order": idx,
                "description": item.description.strip(),
                "quantity": qty,
                "unit": item.unit.strip(),
                "unit_price": unit_price,
                "tax_rate": tax_rate,
                "line_subtotal": line_subtotal,
                "line_tax": line_tax,
                "line_total": line_total,
            }
        )

    computed_subtotal = quantize_money(subtotal_acc)
    computed_tax_total = quantize_money(tax_acc)
    computed_total = quantize_money(computed_subtotal + computed_tax_total)
    return computed_lines, computed_subtotal, computed_tax_total, computed_total


def _resolve_fx_snapshot(
    db: Session,
    *,
    currency: str,
    base_currency: str,
    declared_amount: Decimal,
    as_of_date: date,
) -> tuple[Decimal | None, date | None, Decimal | None]:
    if currency == base_currency:
        return Decimal("1.000000"), as_of_date, quantize_money(declared_amount)

    fx = ReferenceService.find_effective_fx_rate(
        db,
        from_currency=currency,
        to_currency=base_currency,
        as_of_date=as_of_date,
    )
    if fx is None:
        return None, None, None

    rate_val = quantize_fx_rate(fx.rate)
    base_amount = quantize_money(declared_amount * rate_val)
    return rate_val, fx.effective_date, base_amount


class RequestService:
    """Manages purchase requests in DRAFT/CANCELLED states without premature budget locks."""

    def __init__(
        self,
        *,
        settings: Settings,
        engine: Engine,
        task_workflow_service: TaskWorkflowService | None = None,
    ) -> None:
        self._settings = settings
        self._engine = engine
        self._task_workflow = task_workflow_service or TaskWorkflowService(
            settings=settings,
            engine=engine,
            notification_service=NotificationService(settings=settings, engine=engine),
        )

    def create_request(
        self,
        *,
        actor: CurrentUser,
        payload: PurchaseRequestCreateRequest,
        client_ip: str,
    ) -> PurchaseRequest:
        assert_can_create_purchase_request(actor)
        declared = quantize_money(payload.declared_amount)
        computed_lines, subtotal, tax_total, total = _compute_lines_and_totals(
            payload.items
        )
        category_norm = payload.category.strip().upper()
        base_currency = self._settings.BASE_CURRENCY

        def _tx(tx_db: Session) -> PurchaseRequest:
            if payload.vendor_id is not None:
                vendor = tx_db.execute(
                    select(Vendor).where(Vendor.id == payload.vendor_id)
                ).scalar_one_or_none()
                if vendor is None:
                    raise NotFoundError("Vendor not found.", error_code="VENDOR_NOT_FOUND")

            now = utc_now()
            seq_stmt = select(RequestSequence).where(
                RequestSequence.fiscal_year == payload.fiscal_year
            )
            if tx_db.connection().dialect.name != "sqlite":
                seq_stmt = seq_stmt.with_for_update()
            seq = tx_db.execute(seq_stmt).scalar_one_or_none()
            if seq is None:
                next_num = 1
                tx_db.add(
                    RequestSequence(
                        fiscal_year=payload.fiscal_year,
                        last_number=1,
                        updated_at=now,
                    )
                )
            else:
                next_num = seq.last_number + 1
                seq.last_number = next_num
                seq.updated_at = now

            request_number = f"PR-{payload.fiscal_year}-{next_num:06d}"
            fx_rate_used, fx_rate_date, base_amount = _resolve_fx_snapshot(
                tx_db,
                currency=payload.currency.value,
                base_currency=base_currency,
                declared_amount=declared,
                as_of_date=now.date(),
            )

            req = PurchaseRequest(
                request_number=request_number,
                requester_id=actor.id,
                department_id=actor.department_id,
                vendor_id=payload.vendor_id,
                vendor_name_input=(
                    payload.vendor_name_input.strip()
                    if payload.vendor_name_input
                    else None
                ),
                title=payload.title.strip(),
                description=payload.description.strip(),
                category=category_norm,
                currency=payload.currency.value,
                declared_amount=declared,
                computed_subtotal=subtotal,
                computed_tax_total=tax_total,
                computed_total=total,
                base_currency=base_currency,
                fx_rate_used=fx_rate_used,
                fx_rate_date=fx_rate_date,
                base_currency_amount=base_amount,
                fiscal_year=payload.fiscal_year,
                fiscal_quarter=payload.fiscal_quarter,
                needed_by_date=payload.needed_by_date,
                status=PurchaseRequestStatus.DRAFT.value,
                version=1,
            )
            for line in computed_lines:
                req.items.append(PurchaseRequestItem(**line))

            tx_db.add(req)
            tx_db.flush()

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="PURCHASE_REQUEST_CREATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="purchase_request",
                entity_id=str(req.id),
                payload={
                    "request_number": req.request_number,
                    "department_id": str(req.department_id),
                    "category": req.category,
                    "currency": req.currency,
                    "declared_amount": str(req.declared_amount),
                    "base_currency_amount": (
                        str(req.base_currency_amount)
                        if req.base_currency_amount is not None
                        else None
                    ),
                },
                ip_address=client_ip,
            )
            return req

        return run_locked_write_transaction(
            self._engine, _tx, retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS
        )

    def update_request(
        self,
        *,
        actor: CurrentUser,
        request_id: uuid.UUID,
        payload: PurchaseRequestUpdateRequest,
        client_ip: str,
    ) -> PurchaseRequest:
        declared = quantize_money(payload.declared_amount)
        computed_lines, subtotal, tax_total, total = _compute_lines_and_totals(
            payload.items
        )
        category_norm = payload.category.strip().upper()
        base_currency = self._settings.BASE_CURRENCY

        def _tx(tx_db: Session) -> PurchaseRequest:
            req = tx_db.execute(
                select(PurchaseRequest).where(PurchaseRequest.id == request_id)
            ).scalar_one_or_none()
            if req is None:
                assert_can_edit_purchase_request(actor, requester_id=uuid.UUID(int=0))
                raise NotFoundError(
                    "Purchase request not found.", error_code="REQUEST_NOT_FOUND"
                )
            assert_can_edit_purchase_request(actor, requester_id=req.requester_id)

            if req.status not in EDITABLE_REQUEST_STATUSES:
                raise ConflictError(
                    f"Purchase request in status {req.status} cannot be edited.",
                    error_code="REQUEST_NOT_EDITABLE",
                )
            if req.version != payload.expected_version:
                raise ConflictError(
                    "Purchase request version conflict; reload and retry.",
                    error_code="VERSION_CONFLICT",
                )

            if payload.vendor_id is not None:
                vendor = tx_db.execute(
                    select(Vendor).where(Vendor.id == payload.vendor_id)
                ).scalar_one_or_none()
                if vendor is None:
                    raise NotFoundError("Vendor not found.", error_code="VENDOR_NOT_FOUND")

            now = utc_now()
            fx_rate_used, fx_rate_date, base_amount = _resolve_fx_snapshot(
                tx_db,
                currency=payload.currency.value,
                base_currency=base_currency,
                declared_amount=declared,
                as_of_date=now.date(),
            )

            res = cast(
                CursorResult[Any],
                tx_db.execute(
                    update(PurchaseRequest)
                    .where(
                        PurchaseRequest.id == request_id,
                        PurchaseRequest.version == payload.expected_version,
                        PurchaseRequest.status.in_(tuple(EDITABLE_REQUEST_STATUSES)),
                    )
                    .values(
                        vendor_id=payload.vendor_id,
                        vendor_name_input=(
                            payload.vendor_name_input.strip()
                            if payload.vendor_name_input
                            else None
                        ),
                        title=payload.title.strip(),
                        description=payload.description.strip(),
                        category=category_norm,
                        currency=payload.currency.value,
                        declared_amount=declared,
                        computed_subtotal=subtotal,
                        computed_tax_total=tax_total,
                        computed_total=total,
                        fx_rate_used=fx_rate_used,
                        fx_rate_date=fx_rate_date,
                        base_currency_amount=base_amount,
                        fiscal_year=payload.fiscal_year,
                        fiscal_quarter=payload.fiscal_quarter,
                        needed_by_date=payload.needed_by_date,
                        version=payload.expected_version + 1,
                        updated_at=now,
                    )
                ),
            )
            if res.rowcount != 1:
                raise ConflictError(
                    "Purchase request was modified concurrently.",
                    error_code="VERSION_CONFLICT",
                )

            tx_db.expire(req)
            updated_req = tx_db.execute(
                select(PurchaseRequest).where(PurchaseRequest.id == request_id)
            ).scalar_one()
            updated_req.items.clear()
            tx_db.flush()
            for line in computed_lines:
                updated_req.items.append(PurchaseRequestItem(**line))
            tx_db.flush()

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="PURCHASE_REQUEST_UPDATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="purchase_request",
                entity_id=str(updated_req.id),
                payload={
                    "request_number": updated_req.request_number,
                    "new_version": updated_req.version,
                    "declared_amount": str(updated_req.declared_amount),
                },
                ip_address=client_ip,
            )
            return updated_req

        return run_locked_write_transaction(
            self._engine, _tx, retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS
        )

    def cancel_request(
        self,
        *,
        actor: CurrentUser,
        request_id: uuid.UUID,
        payload: PurchaseRequestCancelRequest,
        client_ip: str,
        idempotency_key: str | None = None,
    ) -> PurchaseRequest:
        clean_idem = validate_idempotency_key(idempotency_key)
        p_hash = hash_idempotency_payload(
            {
                "action": "CANCEL_REQUEST",
                "request_id": str(request_id),
                "expected_version": payload.expected_version,
                "reason": payload.reason.strip(),
            }
        )
        cancellable_statuses = frozenset(
            {
                PurchaseRequestStatus.DRAFT.value,
                PurchaseRequestStatus.NEEDS_REVISION.value,
                PurchaseRequestStatus.IN_REVIEW.value,
            }
        )

        def _tx(tx_db: Session) -> PurchaseRequest:
            if clean_idem is not None:
                prior_evt = tx_db.execute(
                    select(ApprovalEvent).where(
                        ApprovalEvent.request_id == request_id,
                        ApprovalEvent.event_type == "CANCEL_REQUEST",
                        ApprovalEvent.idempotency_key == clean_idem,
                    )
                ).scalar_one_or_none()
                if prior_evt is not None:
                    if prior_evt.actor_id != actor.id:
                        raise ForbiddenError(
                            "Idempotency key belongs to a different user.",
                            error_code="SCOPE_FORBIDDEN",
                        )
                    if prior_evt.payload_hash != p_hash:
                        raise ConflictError(
                            "Idempotency-Key reused with different cancellation payload.",
                            error_code="IDEMPOTENCY_KEY_CONFLICT",
                        )
                    return tx_db.execute(
                        select(PurchaseRequest).where(PurchaseRequest.id == request_id)
                    ).scalar_one()

            req = tx_db.execute(
                with_row_lock(
                    select(PurchaseRequest).where(PurchaseRequest.id == request_id), tx_db
                )
            ).scalar_one_or_none()
            if req is None:
                assert_can_edit_purchase_request(actor, requester_id=uuid.UUID(int=0))
                raise NotFoundError(
                    "Purchase request not found.", error_code="REQUEST_NOT_FOUND"
                )
            assert_can_edit_purchase_request(actor, requester_id=req.requester_id)

            if req.status not in cancellable_statuses:
                raise ConflictError(
                    f"Purchase request in status {req.status} cannot be cancelled.",
                    error_code="REQUEST_NOT_EDITABLE",
                )
            if req.version != payload.expected_version:
                raise ConflictError(
                    "Purchase request version conflict.",
                    error_code="VERSION_CONFLICT",
                )

            now = utc_now()
            old_status = req.status
            new_version = payload.expected_version + 1
            active_wf_id: uuid.UUID | None = None
            pending_step_ids: list[uuid.UUID] = []
            all_step_ids: list[uuid.UUID] = []

            if old_status == PurchaseRequestStatus.IN_REVIEW.value:
                active_wf = tx_db.execute(
                    with_row_lock(
                        select(ApprovalWorkflow).where(
                            ApprovalWorkflow.request_id == request_id,
                            ApprovalWorkflow.status == ApprovalWorkflowStatus.ACTIVE.value,
                        ),
                        tx_db,
                    )
                ).scalar_one_or_none()
                if active_wf is None:
                    raise ConflictError(
                        "Active approval workflow is missing for IN_REVIEW request.",
                        error_code="WORKFLOW_STATE_ERROR",
                    )
                if active_wf.current_request_version != payload.expected_version:
                    raise ConflictError(
                        "Workflow version conflict during cancellation.",
                        error_code="VERSION_CONFLICT",
                    )
                if active_wf.reservation_status != BudgetReservationStatus.NONE.value:
                    raise ConflictError(
                        "Cannot owner-cancel a request with reserved budget.",
                        error_code="BUDGET_ALREADY_RESERVED",
                    )
                steps = list(
                    tx_db.execute(
                        with_row_lock(
                            select(ApprovalStep)
                            .where(ApprovalStep.workflow_id == active_wf.id)
                            .order_by(ApprovalStep.step_order.asc()),
                            tx_db,
                        )
                    )
                    .scalars()
                    .all()
                )
                all_step_ids = [st.id for st in steps]
                pending_step_ids = [
                    st.id
                    for st in steps
                    if st.status == ApprovalStepStatus.PENDING.value
                ]
                for st in steps:
                    if st.status in {
                        ApprovalStepStatus.PENDING.value,
                        ApprovalStepStatus.WAITING.value,
                    }:
                        st.status = ApprovalStepStatus.CANCELLED.value
                        if st.decided_at is None:
                            st.decided_at = now
                wf_res = cast(
                    CursorResult[Any],
                    tx_db.execute(
                        update(ApprovalWorkflow)
                        .where(
                            ApprovalWorkflow.id == active_wf.id,
                            ApprovalWorkflow.current_request_version == payload.expected_version,
                            ApprovalWorkflow.status == ApprovalWorkflowStatus.ACTIVE.value,
                        )
                        .values(
                            status=ApprovalWorkflowStatus.CANCELLED.value,
                            current_request_version=new_version,
                            completed_at=now,
                        )
                    ),
                )
                if wf_res.rowcount != 1:
                    raise ConflictError(
                        "Approval workflow modified concurrently.",
                        error_code="VERSION_CONFLICT",
                    )
                active_wf_id = active_wf.id

            res = cast(
                CursorResult[Any],
                tx_db.execute(
                    update(PurchaseRequest)
                    .where(
                        PurchaseRequest.id == request_id,
                        PurchaseRequest.version == payload.expected_version,
                        PurchaseRequest.status.in_(tuple(cancellable_statuses)),
                    )
                    .values(
                        status=PurchaseRequestStatus.CANCELLED.value,
                        version=new_version,
                        finalized_at=now,
                        updated_at=now,
                    )
                ),
            )
            if res.rowcount != 1:
                raise ConflictError(
                    "Purchase request was modified concurrently.",
                    error_code="VERSION_CONFLICT",
                )

            tx_db.expire(req)
            cancelled = tx_db.execute(
                select(PurchaseRequest).where(PurchaseRequest.id == request_id)
            ).scalar_one()

            # Step 10 (before audit lock): atomically cancel projected approval task(s)
            cancelled_task_pairs = (
                self._task_workflow.prepare_cancel_workflow_tasks_in_tx(
                    tx_db,
                    pending_step_ids=pending_step_ids,
                    all_step_ids=all_step_ids,
                    actor_id=actor.id,
                    resolution_code=TaskResolutionCode.CANCELLED_BY_REQUESTER,
                    now=now,
                )
                if old_status == PurchaseRequestStatus.IN_REVIEW.value
                else []
            )

            audit_entry = AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="PURCHASE_REQUEST_CANCELLED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="purchase_request",
                entity_id=str(cancelled.id),
                payload={
                    "request_number": cancelled.request_number,
                    "from_status": old_status,
                    "new_version": cancelled.version,
                    "reason": payload.reason.strip(),
                },
                ip_address=client_ip,
            )
            cancel_evt = ApprovalEvent(
                request_id=cancelled.id,
                workflow_id=active_wf_id,
                step_id=None,
                event_type="CANCEL_REQUEST",
                from_status=old_status,
                to_status=PurchaseRequestStatus.CANCELLED.value,
                actor_id=actor.id,
                actor_role=actor.role.value,
                audit_log_id=audit_entry.id,
                idempotency_key=clean_idem,
                payload_hash=p_hash,
                metadata_json=canonical_json(
                    {"reason": payload.reason.strip(), "new_version": new_version}
                ),
                created_at=now,
            )
            tx_db.add(cancel_evt)
            tx_db.flush()
            for cancelled_task, prev_task_status in cancelled_task_pairs:
                self._task_workflow.record_approval_task_close_event_in_tx(
                    tx_db,
                    task=cancelled_task,
                    from_status=prev_task_status,
                    actor=actor,
                    audit_log_id=audit_entry.id,
                    approval_event_id=cancel_evt.id,
                    resolution_code=TaskResolutionCode.CANCELLED_BY_REQUESTER,
                    now=now,
                )
            return cancelled

        return run_locked_write_transaction(
            self._engine, _tx, retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS
        )

    @staticmethod
    def list_requests(
        db: Session,
        *,
        actor: CurrentUser,
        requested_department_id: uuid.UUID | None = None,
        status_filter: PurchaseRequestStatus | None = None,
    ) -> list[PurchaseRequest]:
        req_id_filter, dept_id_filter = resolve_purchase_request_list_scope(
            actor, requested_department_id
        )
        stmt = select(PurchaseRequest).order_by(
            PurchaseRequest.created_at.desc(),
            PurchaseRequest.request_number.desc(),
        )
        if req_id_filter is not None:
            stmt = stmt.where(PurchaseRequest.requester_id == req_id_filter)
        if dept_id_filter is not None:
            stmt = stmt.where(PurchaseRequest.department_id == dept_id_filter)
        if status_filter is not None:
            stmt = stmt.where(PurchaseRequest.status == status_filter.value)
        return list(db.execute(stmt).scalars().all())

    @staticmethod
    def get_request(
        db: Session,
        *,
        actor: CurrentUser,
        request_id: uuid.UUID,
    ) -> PurchaseRequest:
        req = db.execute(
            select(PurchaseRequest).where(PurchaseRequest.id == request_id)
        ).scalar_one_or_none()
        if req is None:
            assert_can_read_purchase_request(
                actor,
                requester_id=uuid.UUID(int=0),
                department_id=uuid.UUID(int=0),
            )
            raise NotFoundError(
                "Purchase request not found.", error_code="REQUEST_NOT_FOUND"
            )
        assert_can_read_purchase_request(
            actor,
            requester_id=req.requester_id,
            department_id=req.department_id,
        )
        return req
