"""Approval workflow, human-in-the-loop decisions, and atomic budget reservation service."""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import CursorResult, Engine, func, select, update
from sqlalchemy.orm import Session

from app.core.authorization import (
    CurrentUser,
    assert_can_cancel_approved_request,
    assert_can_edit_purchase_request,
    assert_can_list_pending_approvals,
    assert_can_read_purchase_request,
    authorize_approval_step_decision,
    project_approval_decision_for_actor,
    project_approval_workflow_budget_for_actor,
)
from app.core.config import Settings
from app.core.database import run_locked_write_transaction, with_row_lock
from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError
from app.core.types import quantize_money, utc_now
from app.models.approval import (
    ApprovalDecision,
    ApprovalDecisionType,
    ApprovalEvent,
    ApprovalStep,
    ApprovalStepStatus,
    ApprovalWorkflow,
    ApprovalWorkflowStatus,
    BudgetReservationStatus,
    Notification,
)
from app.models.audit import AuditActorType, AuditEventCategory
from app.models.document import Document
from app.models.evaluation import FindingSeverity, RuleEvaluation
from app.models.procurement import (
    EDITABLE_REQUEST_STATUSES,
    CurrencyCode,
    DepartmentBudget,
    PurchaseRequest,
    PurchaseRequestStatus,
    RiskLevel,
)
from app.models.task import TaskResolutionCode, TaskStatus
from app.models.user import Role, User
from app.rules import build_approval_chain
from app.schemas.approval import (
    ApprovalDecisionActionResponse,
    ApprovalDecisionCreateRequest,
    ApprovalDecisionRead,
    ApprovalEventRead,
    ApprovalStepRead,
    ApprovalWorkflowRead,
    ApprovedCancelRequest,
    PendingApprovalItemRead,
    RequestApprovalHistoryRead,
    SubmitRequestResponse,
)
from app.services.audit_service import (
    AuditService,
    canonical_json,
    hash_idempotency_payload,
    validate_idempotency_key,
)
from app.services.evaluation_service import EvaluationService, compute_documents_digest
from app.services.notification_service import NotificationService
from app.services.precheck_gate import (
    POL_AI_PRECHECK_RULE_CODE,
    AIPrecheckGateDecision,
    evaluate_precheck_gate_in_tx,
)
from app.services.reference_service import ReferenceService
from app.services.task_workflow_service import TaskWorkflowService


class _SubmitBlockedByRules(Exception):
    def __init__(self, blocking_codes: list[str]) -> None:
        self.blocking_codes = blocking_codes


class _SubmitBlockedByAIPrecheck(Exception):
    def __init__(self, decision: AIPrecheckGateDecision) -> None:
        self.decision = decision


class _BudgetExhaustedOnApproval(Exception):
    def __init__(
        self,
        *,
        request_id: uuid.UUID,
        workflow_id: uuid.UUID,
        step_id: uuid.UUID,
        budget_id: uuid.UUID,
        required: Decimal,
        available: Decimal,
    ) -> None:
        self.request_id = request_id
        self.workflow_id = workflow_id
        self.step_id = step_id
        self.budget_id = budget_id
        self.required = required
        self.available = available


def _to_workflow_read(actor: CurrentUser, wf: ApprovalWorkflow) -> ApprovalWorkflowRead:
    budget_id, reserved_amount, release_reason = project_approval_workflow_budget_for_actor(
        actor, wf
    )
    decisions_read = [
        ApprovalDecisionRead.model_validate(project_approval_decision_for_actor(actor, dec))
        for dec in sorted(wf.decisions, key=lambda d: d.decided_at)
    ]
    steps_read = [
        ApprovalStepRead.model_validate(st)
        for st in sorted(wf.steps, key=lambda s: s.step_order)
    ]
    return ApprovalWorkflowRead(
        id=wf.id,
        request_id=wf.request_id,
        cycle_no=wf.cycle_no,
        evaluation_id=wf.evaluation_id,
        request_version_at_submit=wf.request_version_at_submit,
        current_request_version=wf.current_request_version,
        documents_digest_at_submit=wf.documents_digest_at_submit,
        status=ApprovalWorkflowStatus(wf.status),
        current_step_order=wf.current_step_order,
        total_steps=wf.total_steps,
        chain_snapshot=cast(dict[str, Any], json.loads(wf.chain_snapshot_json)),
        reserved_budget_id=budget_id,
        reserved_amount=reserved_amount,
        reservation_status=BudgetReservationStatus(wf.reservation_status),
        reserved_at=wf.reserved_at,
        released_at=wf.released_at,
        release_reason=release_reason,
        started_by=wf.started_by,
        started_at=wf.started_at,
        completed_at=wf.completed_at,
        steps=steps_read,
        decisions=decisions_read,
    )


class ApprovalService:
    """Manages submissions, sequential human approvals, SoD, and atomic budget commits."""

    def __init__(
        self,
        *,
        settings: Settings,
        engine: Engine,
        notification_service: NotificationService | None = None,
        task_workflow_service: TaskWorkflowService | None = None,
    ) -> None:
        self._settings = settings
        self._engine = engine
        self._notifications = notification_service or NotificationService(
            settings=settings, engine=engine
        )
        self._task_workflow = task_workflow_service or TaskWorkflowService(
            settings=settings,
            engine=engine,
            notification_service=self._notifications,
        )

    def _notify_step_approvers(
        self,
        tx_db: Session,
        *,
        req: PurchaseRequest,
        step: ApprovalStep,
        event_id: uuid.UUID,
        now: datetime,
        task_id: uuid.UUID | None = None,
        task_event_id: uuid.UUID | None = None,
    ) -> None:
        self._notifications.notify_procurement_step_approvers_in_tx(
            tx_db,
            req=req,
            step=step,
            event_id=event_id,
            now=now,
            task_id=task_id,
            task_event_id=task_event_id,
        )

    def _notify_requester(
        self,
        tx_db: Session,
        *,
        req: PurchaseRequest,
        event_id: uuid.UUID,
        notification_type: str,
        title: str,
        body_safe: str,
        now: datetime,
        task_id: uuid.UUID | None = None,
        task_event_id: uuid.UUID | None = None,
    ) -> None:
        self._notifications.notify_procurement_requester_in_tx(
            tx_db,
            req=req,
            event_id=event_id,
            notification_type=notification_type,
            title=title,
            body_safe=body_safe,
            now=now,
            task_id=task_id,
            task_event_id=task_event_id,
        )

    @staticmethod
    def _count_eligible_other_approvers(
        tx_db: Session,
        *,
        department_id: uuid.UUID,
        requester_id: uuid.UUID,
    ) -> dict[Role, int]:
        mgr_count = int(
            tx_db.execute(
                select(func.count(User.id)).where(
                    User.is_active.is_(True),
                    User.role == Role.DEPARTMENT_MANAGER.value,
                    User.department_id == department_id,
                    User.id != requester_id,
                )
            ).scalar_one()
        )
        proc_count = int(
            tx_db.execute(
                select(func.count(User.id)).where(
                    User.is_active.is_(True),
                    User.role == Role.PROCUREMENT_OFFICER.value,
                    User.id != requester_id,
                )
            ).scalar_one()
        )
        fin_count = int(
            tx_db.execute(
                select(func.count(User.id)).where(
                    User.is_active.is_(True),
                    User.role == Role.FINANCE_OFFICER.value,
                    User.id != requester_id,
                )
            ).scalar_one()
        )
        return {
            Role.DEPARTMENT_MANAGER: mgr_count,
            Role.PROCUREMENT_OFFICER: proc_count,
            Role.FINANCE_OFFICER: fin_count,
        }

    def submit_request(
        self,
        *,
        actor: CurrentUser,
        request_id: uuid.UUID,
        expected_version: int,
        idempotency_key: str | None,
        client_ip: str,
    ) -> SubmitRequestResponse:
        clean_idem = validate_idempotency_key(idempotency_key)
        p_hash = hash_idempotency_payload(
            {
                "action": "SUBMIT_TO_REVIEW",
                "request_id": str(request_id),
                "expected_version": expected_version,
            }
        )

        def _tx(tx_db: Session) -> SubmitRequestResponse:
            if clean_idem is not None:
                prior_evt = tx_db.execute(
                    select(ApprovalEvent).where(
                        ApprovalEvent.request_id == request_id,
                        ApprovalEvent.event_type == "SUBMIT_TO_REVIEW",
                        ApprovalEvent.idempotency_key == clean_idem,
                    )
                ).scalar_one_or_none()
                if prior_evt is not None:
                    if prior_evt.actor_id != actor.id:
                        raise ForbiddenError(
                            "Idempotency key belongs to another user.",
                            error_code="SCOPE_FORBIDDEN",
                        )
                    if prior_evt.payload_hash != p_hash:
                        raise ConflictError(
                            "Idempotency-Key reused with different submission payload.",
                            error_code="IDEMPOTENCY_KEY_CONFLICT",
                        )
                    req_replay = tx_db.execute(
                        select(PurchaseRequest).where(PurchaseRequest.id == request_id)
                    ).scalar_one()
                    wf_replay = tx_db.execute(
                        select(ApprovalWorkflow).where(
                            ApprovalWorkflow.id == prior_evt.workflow_id
                        )
                    ).scalar_one()
                    return SubmitRequestResponse(
                        request_id=req_replay.id,
                        request_number=req_replay.request_number,
                        status=PurchaseRequestStatus(req_replay.status),
                        version=req_replay.version,
                        workflow=_to_workflow_read(actor, wf_replay),
                    )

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

            if req.status in {
                PurchaseRequestStatus.APPROVED.value,
                PurchaseRequestStatus.REJECTED.value,
                PurchaseRequestStatus.CANCELLED.value,
            }:
                raise ConflictError(
                    f"Request in terminal status {req.status} cannot be submitted.",
                    error_code="REQUEST_TERMINAL",
                )
            if req.status not in EDITABLE_REQUEST_STATUSES:
                raise ConflictError(
                    f"Request in status {req.status} cannot be submitted.",
                    error_code="REQUEST_NOT_SUBMITTABLE",
                )
            if req.version != expected_version:
                raise ConflictError(
                    "Purchase request version conflict; reload and retry.",
                    error_code="VERSION_CONFLICT",
                )

            # Enforce POL-AI-PRECHECK inside the locked submit tx (Step 1 -> 2 -> 3 -> 4 -> 5)
            # BEFORE any operational request, evaluation, workflow, step, or budget mutation.
            precheck_decision = evaluate_precheck_gate_in_tx(
                tx_db,
                request_id=req.id,
                base_currency_amount=req.base_currency_amount,
            )
            if precheck_decision.gate_active and not precheck_decision.satisfied:
                raise _SubmitBlockedByAIPrecheck(precheck_decision)

            now = utc_now()
            old_status = req.status
            v_submit = expected_version + 1

            # Atomically move request into review with single version increment (v_pre -> v_submit)
            res = cast(
                CursorResult[Any],
                tx_db.execute(
                    update(PurchaseRequest)
                    .where(
                        PurchaseRequest.id == request_id,
                        PurchaseRequest.version == expected_version,
                        PurchaseRequest.status.in_(tuple(EDITABLE_REQUEST_STATUSES)),
                    )
                    .values(
                        status=PurchaseRequestStatus.IN_REVIEW.value,
                        version=v_submit,
                        submitted_at=now,
                        updated_at=now,
                    )
                ),
            )
            if res.rowcount != 1:
                raise ConflictError(
                    "Purchase request modified concurrently during submission.",
                    error_code="VERSION_CONFLICT",
                )
            tx_db.expire(req)
            req = tx_db.execute(
                select(PurchaseRequest).where(PurchaseRequest.id == request_id)
            ).scalar_one()

            # Fresh rule evaluation inside the same tx locked strictly to v_submit
            evaluation = EvaluationService.evaluate_in_tx(
                tx_db,
                actor=actor,
                req=req,
                client_ip=client_ip,
                evaluation_request_version=v_submit,
                allowed_statuses=frozenset({PurchaseRequestStatus.IN_REVIEW.value}),
            )
            if evaluation.has_blocking_findings:
                blocking_codes = [
                    f.rule_code
                    for f in evaluation.findings
                    if (not f.passed) and f.severity == FindingSeverity.BLOCKING.value
                ]
                raise _SubmitBlockedByRules(blocking_codes)

            if req.base_currency_amount is None:  # pragma: no cover
                raise ConflictError(
                    "Base currency conversion is required before submission.",
                    error_code="MISSING_FX_CONVERSION",
                )

            failed_codes = [f.rule_code for f in evaluation.findings if not f.passed]
            policy_config, _ = ReferenceService.load_effective_policy_config(tx_db)
            eligible_counts = self._count_eligible_other_approvers(
                tx_db, department_id=req.department_id, requester_id=req.requester_id
            )
            plan = build_approval_chain(
                base_currency_amount=req.base_currency_amount,
                risk_level=RiskLevel(evaluation.risk_level),
                failed_rule_codes=failed_codes,
                requester_role=actor.role,
                eligible_other_counts=eligible_counts,
                policy_config=policy_config,
            )

            max_cycle = tx_db.execute(
                select(func.max(ApprovalWorkflow.cycle_no)).where(
                    ApprovalWorkflow.request_id == req.id
                )
            ).scalar_one()
            cycle_no = int(max_cycle or 0) + 1

            wf = ApprovalWorkflow(
                request_id=req.id,
                cycle_no=cycle_no,
                evaluation_id=evaluation.id,
                request_version_at_submit=v_submit,
                current_request_version=v_submit,
                documents_digest_at_submit=evaluation.documents_digest,
                status=ApprovalWorkflowStatus.ACTIVE.value,
                current_step_order=1,
                total_steps=len(plan.roles),
                chain_snapshot_json=canonical_json(
                    {
                        "roles": [r.value for r in plan.roles],
                        "adjustments": list(plan.adjustments),
                        "risk_level": evaluation.risk_level,
                        "risk_score": evaluation.risk_score,
                    }
                ),
                reservation_status=BudgetReservationStatus.NONE.value,
                started_by=actor.id,
                started_at=now,
            )
            tx_db.add(wf)
            tx_db.flush()

            created_steps: list[ApprovalStep] = []
            for idx, role in enumerate(plan.roles, start=1):
                st = ApprovalStep(
                    workflow_id=wf.id,
                    request_id=req.id,
                    step_order=idx,
                    required_role=role.value,
                    target_department_id=req.department_id,
                    status=(
                        ApprovalStepStatus.PENDING.value
                        if idx == 1
                        else ApprovalStepStatus.WAITING.value
                    ),
                    is_final_step=(idx == len(plan.roles)),
                    activated_at=now if idx == 1 else None,
                    created_at=now,
                )
                tx_db.add(st)
                created_steps.append(st)
            tx_db.flush()

            # Step 10 (before audit lock): project first PENDING step into operational_tasks
            projected_task = self._task_workflow.prepare_approval_step_task_open_in_tx(
                tx_db,
                req=req,
                step=created_steps[0],
                now=now,
            )

            audit_entry = AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="PURCHASE_REQUEST_SUBMITTED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="purchase_request",
                entity_id=str(req.id),
                payload={
                    "request_number": req.request_number,
                    "cycle_no": cycle_no,
                    "request_version_at_submit": v_submit,
                    "evaluation_id": str(evaluation.id),
                    "workflow_id": str(wf.id),
                    "chain": [r.value for r in plan.roles],
                    "adjustments": list(plan.adjustments),
                    "ai_precheck_gate_active": precheck_decision.gate_active,
                    "ai_precheck_rule_version": precheck_decision.rule_version,
                },
                ip_address=client_ip,
            )

            tx_db.add(
                ApprovalEvent(
                    request_id=req.id,
                    workflow_id=wf.id,
                    step_id=None,
                    event_type="REQUEST_SUBMITTED",
                    from_status=old_status,
                    to_status=PurchaseRequestStatus.SUBMITTED.value,
                    actor_id=actor.id,
                    actor_role=actor.role.value,
                    audit_log_id=audit_entry.id,
                    metadata_json=canonical_json({"cycle_no": cycle_no, "version": v_submit}),
                    created_at=now,
                )
            )
            tx_db.add(
                ApprovalEvent(
                    request_id=req.id,
                    workflow_id=wf.id,
                    step_id=None,
                    event_type="DETERMINISTIC_ANALYSIS_COMPLETED",
                    from_status=PurchaseRequestStatus.SUBMITTED.value,
                    to_status=PurchaseRequestStatus.ANALYZING.value,
                    actor_id=actor.id,
                    actor_role=actor.role.value,
                    audit_log_id=audit_entry.id,
                    metadata_json=canonical_json(
                        {
                            "evaluation_id": str(evaluation.id),
                            "risk_level": evaluation.risk_level,
                            "risk_score": evaluation.risk_score,
                        }
                    ),
                    created_at=now,
                )
            )
            evt_review = ApprovalEvent(
                request_id=req.id,
                workflow_id=wf.id,
                step_id=created_steps[0].id,
                event_type="SUBMIT_TO_REVIEW",
                from_status=PurchaseRequestStatus.ANALYZING.value,
                to_status=PurchaseRequestStatus.IN_REVIEW.value,
                actor_id=actor.id,
                actor_role=actor.role.value,
                audit_log_id=audit_entry.id,
                idempotency_key=clean_idem,
                payload_hash=p_hash,
                metadata_json=canonical_json(
                    {
                        "cycle_no": cycle_no,
                        "request_version_at_submit": v_submit,
                        "chain": [r.value for r in plan.roles],
                    }
                ),
                created_at=now,
            )
            tx_db.add(evt_review)
            tx_db.flush()

            projected_task_evt = (
                self._task_workflow.record_approval_task_open_event_in_tx(
                    tx_db,
                    task=projected_task,
                    actor=actor,
                    audit_log_id=audit_entry.id,
                    approval_event_id=evt_review.id,
                    step_order=created_steps[0].step_order,
                    workflow_id=wf.id,
                    now=now,
                )
            )

            self._notify_step_approvers(
                tx_db,
                req=req,
                step=created_steps[0],
                event_id=evt_review.id,
                now=now,
                task_id=projected_task.id,
                task_event_id=projected_task_evt.id,
            )
            tx_db.expire(wf)
            wf_loaded = tx_db.execute(
                select(ApprovalWorkflow).where(ApprovalWorkflow.id == wf.id)
            ).scalar_one()

            return SubmitRequestResponse(
                request_id=req.id,
                request_number=req.request_number,
                status=PurchaseRequestStatus(req.status),
                version=req.version,
                workflow=_to_workflow_read(actor, wf_loaded),
            )

        try:
            return run_locked_write_transaction(
                self._engine, _tx, retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS
            )
        except _SubmitBlockedByAIPrecheck as precheck_blocked:
            decision = precheck_blocked.decision
            AuditService.record_security_event(
                self._engine,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="PURCHASE_REQUEST_SUBMIT_BLOCKED_AI_PRECHECK",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="purchase_request",
                entity_id=str(request_id),
                payload={
                    "rule_code": POL_AI_PRECHECK_RULE_CODE,
                    "rule_version": decision.rule_version,
                    "missing_doc_types": list(decision.missing_doc_types),
                    "unanalyzed_or_stale_doc_ids": [
                        str(did) for did in decision.unanalyzed_or_stale_doc_ids
                    ],
                },
                ip_address=client_ip,
                retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
            )
            reasons: list[str] = []
            if decision.missing_doc_types:
                reasons.append(
                    "missing required document types: "
                    + ", ".join(decision.missing_doc_types)
                )
            if decision.unanalyzed_or_stale_doc_ids:
                reasons.append(
                    f"{len(decision.unanalyzed_or_stale_doc_ids)} required document(s) "
                    "lack a current completed AI analysis"
                )
            raise ConflictError(
                "Request cannot be submitted until AI pre-check requirements are met ("
                + "; ".join(reasons)
                + ").",
                error_code="AI_PRECHECK_GATE_FAILED",
            ) from None
        except _SubmitBlockedByRules as blocked:
            AuditService.record_security_event(
                self._engine,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="PURCHASE_REQUEST_SUBMIT_BLOCKED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="purchase_request",
                entity_id=str(request_id),
                payload={"blocking_rules": blocked.blocking_codes},
                ip_address=client_ip,
                retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
            )
            raise ConflictError(
                "Request cannot be submitted while blocking policy findings exist: "
                + ", ".join(blocked.blocking_codes),
                error_code="BLOCKING_FINDINGS_PRESENT",
            ) from None

    def _finalize_step_approve(
        self,
        tx_db: Session,
        *,
        actor: CurrentUser,
        req: PurchaseRequest,
        wf: ApprovalWorkflow,
        step: ApprovalStep,
        all_steps: list[ApprovalStep],
        payload: ApprovalDecisionCreateRequest,
        clean_idem: str | None,
        p_hash: str,
        now: datetime,
        client_ip: str,
    ) -> ApprovalDecisionActionResponse:
        old_v = payload.expected_request_version
        new_v = old_v + 1
        reason_clean = payload.reason.strip()

        if not step.is_final_step:
            dec = ApprovalDecision(
                workflow_id=wf.id,
                step_id=step.id,
                request_id=req.id,
                evaluation_id=wf.evaluation_id,
                decided_by=actor.id,
                actor_role_at_decision=actor.role.value,
                decision=ApprovalDecisionType.APPROVE.value,
                reason=reason_clean,
                request_version=old_v,
                idempotency_key=clean_idem,
                payload_hash=p_hash,
                budget_reserved_amount=None,
                decided_at=now,
            )
            tx_db.add(dec)
            # Clear current PENDING step before activating next step to satisfy unique index
            step.status = ApprovalStepStatus.APPROVED.value
            step.decided_at = now
            tx_db.flush()

            next_step = next(s for s in all_steps if s.step_order == step.step_order + 1)
            next_step.status = ApprovalStepStatus.PENDING.value
            next_step.activated_at = now
            tx_db.flush()

            self._bump_active_versions(
                tx_db,
                req_id=req.id,
                wf_id=wf.id,
                old_v=old_v,
                new_v=new_v,
                new_step_order=next_step.step_order,
                wf_status=ApprovalWorkflowStatus.ACTIVE.value,
                req_status=PurchaseRequestStatus.IN_REVIEW.value,
                now=now,
            )

            # Step 10 (before audit lock): close approved step projection & open next step
            closed_task, closed_prev_status = (
                self._task_workflow.prepare_approval_step_task_close_in_tx(
                    tx_db,
                    step_id=step.id,
                    actor_id=actor.id,
                    target_status=TaskStatus.COMPLETED,
                    resolution_code=TaskResolutionCode.APPROVED,
                    now=now,
                )
            )
            next_task = self._task_workflow.prepare_approval_step_task_open_in_tx(
                tx_db,
                req=req,
                step=next_step,
                now=now,
            )

            audit_entry = AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="APPROVAL_STEP_APPROVED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="approval_step",
                entity_id=str(step.id),
                payload={
                    "request_id": str(req.id),
                    "request_number": req.request_number,
                    "workflow_id": str(wf.id),
                    "step_order": step.step_order,
                    "decided_request_version": old_v,
                    "new_request_version": new_v,
                },
                ip_address=client_ip,
            )
            evt = ApprovalEvent(
                request_id=req.id,
                workflow_id=wf.id,
                step_id=step.id,
                event_type="STEP_APPROVED",
                from_status=PurchaseRequestStatus.IN_REVIEW.value,
                to_status=PurchaseRequestStatus.IN_REVIEW.value,
                actor_id=actor.id,
                actor_role=actor.role.value,
                audit_log_id=audit_entry.id,
                metadata_json=canonical_json(
                    {
                        "step_order": step.step_order,
                        "next_step_order": next_step.step_order,
                        "decided_request_version": old_v,
                        "new_request_version": new_v,
                    }
                ),
                created_at=now,
            )
            tx_db.add(evt)
            tx_db.flush()
            self._task_workflow.record_approval_task_close_event_in_tx(
                tx_db,
                task=closed_task,
                from_status=closed_prev_status,
                actor=actor,
                audit_log_id=audit_entry.id,
                approval_event_id=evt.id,
                resolution_code=TaskResolutionCode.APPROVED,
                now=now,
            )
            next_task_evt = self._task_workflow.record_approval_task_open_event_in_tx(
                tx_db,
                task=next_task,
                actor=actor,
                audit_log_id=audit_entry.id,
                approval_event_id=evt.id,
                step_order=next_step.step_order,
                workflow_id=wf.id,
                now=now,
            )
            self._notify_step_approvers(
                tx_db,
                req=req,
                step=next_step,
                event_id=evt.id,
                now=now,
                task_id=next_task.id,
                task_event_id=next_task_evt.id,
            )
            return ApprovalDecisionActionResponse(
                request_id=req.id,
                request_number=req.request_number,
                request_status=PurchaseRequestStatus.IN_REVIEW,
                previous_request_version=old_v,
                new_request_version=new_v,
                workflow_id=wf.id,
                workflow_status=ApprovalWorkflowStatus.ACTIVE,
                workflow_current_request_version=new_v,
                reservation_status=BudgetReservationStatus.NONE,
                reserved_amount=None,
                decision=ApprovalDecisionRead.model_validate(
                    project_approval_decision_for_actor(actor, dec)
                ),
            )

        # FINAL STEP -> lock DepartmentBudget and reserve atomically in Python Decimal
        budget = tx_db.execute(
            with_row_lock(
                select(DepartmentBudget).where(
                    DepartmentBudget.department_id == req.department_id,
                    DepartmentBudget.fiscal_year == req.fiscal_year,
                    DepartmentBudget.fiscal_quarter == req.fiscal_quarter,
                    DepartmentBudget.category == req.category,
                ),
                tx_db,
            )
        ).scalar_one_or_none()
        if budget is None:
            raise ConflictError(
                "Department budget not found for final approval.",
                error_code="BUDGET_NOT_FOUND_ON_APPROVAL",
            )
        if req.base_currency_amount is None:  # pragma: no cover
            raise ConflictError(
                "Base currency amount missing during final approval.",
                error_code="MISSING_FX_CONVERSION",
            )

        available = quantize_money(
            budget.allocated_amount - budget.committed_amount - budget.spent_amount
        )
        required = quantize_money(req.base_currency_amount)
        if available < required:
            raise _BudgetExhaustedOnApproval(
                request_id=req.id,
                workflow_id=wf.id,
                step_id=step.id,
                budget_id=budget.id,
                required=required,
                available=available,
            )

        new_committed = quantize_money(budget.committed_amount + required)
        b_res = cast(
            CursorResult[Any],
            tx_db.execute(
                update(DepartmentBudget)
                .where(
                    DepartmentBudget.id == budget.id,
                    DepartmentBudget.version == budget.version,
                )
                .values(
                    committed_amount=new_committed,
                    version=budget.version + 1,
                    updated_at=now,
                )
            ),
        )
        if b_res.rowcount != 1:  # pragma: no cover
            raise ConflictError(
                "Department budget was modified concurrently.",
                error_code="VERSION_CONFLICT",
            )

        dec = ApprovalDecision(
            workflow_id=wf.id,
            step_id=step.id,
            request_id=req.id,
            evaluation_id=wf.evaluation_id,
            decided_by=actor.id,
            actor_role_at_decision=actor.role.value,
            decision=ApprovalDecisionType.APPROVE.value,
            reason=reason_clean,
            request_version=old_v,
            idempotency_key=clean_idem,
            payload_hash=p_hash,
            budget_reserved_amount=required,
            decided_at=now,
        )
        tx_db.add(dec)
        step.status = ApprovalStepStatus.APPROVED.value
        step.decided_at = now

        self._bump_active_versions(
            tx_db,
            req_id=req.id,
            wf_id=wf.id,
            old_v=old_v,
            new_v=new_v,
            new_step_order=wf.current_step_order,
            wf_status=ApprovalWorkflowStatus.APPROVED.value,
            req_status=PurchaseRequestStatus.APPROVED.value,
            now=now,
            finalized_at=now,
            reserved_budget_id=budget.id,
            reserved_amount=required,
            reservation_status=BudgetReservationStatus.COMMITTED.value,
        )

        # Step 10 (after budget lock, before audit lock): close final step projection
        closed_task, closed_prev_status = (
            self._task_workflow.prepare_approval_step_task_close_in_tx(
                tx_db,
                step_id=step.id,
                actor_id=actor.id,
                target_status=TaskStatus.COMPLETED,
                resolution_code=TaskResolutionCode.APPROVED,
                now=now,
            )
        )

        audit_entry = AuditService.record_in_tx(
            tx_db,
            event_category=AuditEventCategory.BUSINESS_OPERATIONS,
            event_type="PURCHASE_REQUEST_APPROVED_AND_BUDGET_RESERVED",
            actor_type=AuditActorType.USER,
            actor_id=actor.id,
            actor_role=actor.role.value,
            entity_type="purchase_request",
            entity_id=str(req.id),
            payload={
                "request_number": req.request_number,
                "workflow_id": str(wf.id),
                "step_id": str(step.id),
                "budget_id": str(budget.id),
                "reserved_amount": str(required),
                "new_committed_amount": str(new_committed),
                "decided_request_version": old_v,
                "new_request_version": new_v,
            },
            ip_address=client_ip,
        )
        evt = ApprovalEvent(
            request_id=req.id,
            workflow_id=wf.id,
            step_id=step.id,
            event_type="REQUEST_APPROVED",
            from_status=PurchaseRequestStatus.IN_REVIEW.value,
            to_status=PurchaseRequestStatus.APPROVED.value,
            actor_id=actor.id,
            actor_role=actor.role.value,
            audit_log_id=audit_entry.id,
            metadata_json=canonical_json(
                {
                    "budget_id": str(budget.id),
                    "reserved_amount": str(required),
                    "decided_request_version": old_v,
                    "new_request_version": new_v,
                }
            ),
            created_at=now,
        )
        tx_db.add(evt)
        tx_db.flush()
        closed_task_evt = self._task_workflow.record_approval_task_close_event_in_tx(
            tx_db,
            task=closed_task,
            from_status=closed_prev_status,
            actor=actor,
            audit_log_id=audit_entry.id,
            approval_event_id=evt.id,
            resolution_code=TaskResolutionCode.APPROVED,
            now=now,
        )
        self._notify_requester(
            tx_db,
            req=req,
            event_id=evt.id,
            notification_type="REQUEST_APPROVED",
            title=f"Request approved: {req.request_number}",
            body_safe=(
                f"Your purchase request {req.request_number} received final approval "
                "and is ready for procurement execution."
            ),
            now=now,
            task_id=closed_task.id,
            task_event_id=closed_task_evt.id,
        )
        return ApprovalDecisionActionResponse(
            request_id=req.id,
            request_number=req.request_number,
            request_status=PurchaseRequestStatus.APPROVED,
            previous_request_version=old_v,
            new_request_version=new_v,
            workflow_id=wf.id,
            workflow_status=ApprovalWorkflowStatus.APPROVED,
            workflow_current_request_version=new_v,
            reservation_status=BudgetReservationStatus.COMMITTED,
            reserved_amount=required,
            decision=ApprovalDecisionRead.model_validate(
                project_approval_decision_for_actor(actor, dec)
            ),
        )

    def _finalize_step_negative(
        self,
        tx_db: Session,
        *,
        actor: CurrentUser,
        req: PurchaseRequest,
        wf: ApprovalWorkflow,
        step: ApprovalStep,
        all_steps: list[ApprovalStep],
        payload: ApprovalDecisionCreateRequest,
        clean_idem: str | None,
        p_hash: str,
        now: datetime,
        client_ip: str,
    ) -> ApprovalDecisionActionResponse:
        if wf.reservation_status != BudgetReservationStatus.NONE.value:  # pragma: no cover
            raise ConflictError(
                "Cannot reject or request revision on a workflow with reserved budget.",
                error_code="BUDGET_ALREADY_RESERVED",
            )
        old_v = payload.expected_request_version
        new_v = old_v + 1
        reason_clean = payload.reason.strip()
        is_revision = payload.decision == ApprovalDecisionType.REQUEST_REVISION

        dec = ApprovalDecision(
            workflow_id=wf.id,
            step_id=step.id,
            request_id=req.id,
            evaluation_id=wf.evaluation_id,
            decided_by=actor.id,
            actor_role_at_decision=actor.role.value,
            decision=payload.decision.value,
            reason=reason_clean,
            request_version=old_v,
            idempotency_key=clean_idem,
            payload_hash=p_hash,
            budget_reserved_amount=None,
            decided_at=now,
        )
        tx_db.add(dec)

        if is_revision:
            step.status = ApprovalStepStatus.REVISION_REQUESTED.value
            step.decided_at = now
            for other in all_steps:
                if other.id != step.id:
                    other.status = ApprovalStepStatus.INVALIDATED.value
            target_wf_status = ApprovalWorkflowStatus.REVISION_REQUESTED
            target_req_status = PurchaseRequestStatus.NEEDS_REVISION
            audit_type = "APPROVAL_REVISION_REQUESTED"
            evt_type = "REVISION_REQUESTED"
            notif_title = f"Revision requested: {req.request_number}"
            notif_body = (
                f"Revision was requested for {req.request_number}: {reason_clean}"
            )
            finalized_at = None
        else:
            step.status = ApprovalStepStatus.REJECTED.value
            step.decided_at = now
            for other in all_steps:
                if other.id != step.id and other.status in {
                    ApprovalStepStatus.WAITING.value,
                    ApprovalStepStatus.PENDING.value,
                }:
                    other.status = ApprovalStepStatus.CANCELLED.value
            target_wf_status = ApprovalWorkflowStatus.REJECTED
            target_req_status = PurchaseRequestStatus.REJECTED
            audit_type = "PURCHASE_REQUEST_REJECTED"
            evt_type = "REQUEST_REJECTED"
            notif_title = f"Request rejected: {req.request_number}"
            notif_body = f"Your purchase request {req.request_number} was rejected."
            finalized_at = now

        self._bump_active_versions(
            tx_db,
            req_id=req.id,
            wf_id=wf.id,
            old_v=old_v,
            new_v=new_v,
            new_step_order=wf.current_step_order,
            wf_status=target_wf_status.value,
            req_status=target_req_status.value,
            now=now,
            finalized_at=finalized_at,
        )

        # Step 10 (before audit lock): REJECT / REVISION_REQUESTED -> COMPLETED + resolution_code
        negative_resolution = (
            TaskResolutionCode.REVISION_REQUESTED
            if is_revision
            else TaskResolutionCode.REJECTED
        )
        closed_task, closed_prev_status = (
            self._task_workflow.prepare_approval_step_task_close_in_tx(
                tx_db,
                step_id=step.id,
                actor_id=actor.id,
                target_status=TaskStatus.COMPLETED,
                resolution_code=negative_resolution,
                now=now,
            )
        )

        audit_entry = AuditService.record_in_tx(
            tx_db,
            event_category=AuditEventCategory.BUSINESS_OPERATIONS,
            event_type=audit_type,
            actor_type=AuditActorType.USER,
            actor_id=actor.id,
            actor_role=actor.role.value,
            entity_type="purchase_request",
            entity_id=str(req.id),
            payload={
                "request_number": req.request_number,
                "workflow_id": str(wf.id),
                "step_id": str(step.id),
                "decision": payload.decision.value,
                "reason": reason_clean,
                "decided_request_version": old_v,
                "new_request_version": new_v,
            },
            ip_address=client_ip,
        )
        evt = ApprovalEvent(
            request_id=req.id,
            workflow_id=wf.id,
            step_id=step.id,
            event_type=evt_type,
            from_status=PurchaseRequestStatus.IN_REVIEW.value,
            to_status=target_req_status.value,
            actor_id=actor.id,
            actor_role=actor.role.value,
            audit_log_id=audit_entry.id,
            metadata_json=canonical_json(
                {
                    "decision": payload.decision.value,
                    "decided_request_version": old_v,
                    "new_request_version": new_v,
                }
            ),
            created_at=now,
        )
        tx_db.add(evt)
        tx_db.flush()
        closed_task_evt = self._task_workflow.record_approval_task_close_event_in_tx(
            tx_db,
            task=closed_task,
            from_status=closed_prev_status,
            actor=actor,
            audit_log_id=audit_entry.id,
            approval_event_id=evt.id,
            resolution_code=negative_resolution,
            now=now,
        )
        self._notify_requester(
            tx_db,
            req=req,
            event_id=evt.id,
            notification_type=evt_type,
            title=notif_title,
            body_safe=notif_body,
            now=now,
            task_id=closed_task.id,
            task_event_id=closed_task_evt.id,
        )
        return ApprovalDecisionActionResponse(
            request_id=req.id,
            request_number=req.request_number,
            request_status=target_req_status,
            previous_request_version=old_v,
            new_request_version=new_v,
            workflow_id=wf.id,
            workflow_status=target_wf_status,
            workflow_current_request_version=new_v,
            reservation_status=BudgetReservationStatus.NONE,
            reserved_amount=None,
            decision=ApprovalDecisionRead.model_validate(
                project_approval_decision_for_actor(actor, dec)
            ),
        )

    @staticmethod
    def _bump_active_versions(
        tx_db: Session,
        *,
        req_id: uuid.UUID,
        wf_id: uuid.UUID,
        old_v: int,
        new_v: int,
        new_step_order: int,
        wf_status: str,
        req_status: str,
        now: datetime,
        finalized_at: datetime | None = None,
        reserved_budget_id: uuid.UUID | None = None,
        reserved_amount: Decimal | None = None,
        reservation_status: str | None = None,
    ) -> None:
        wf_values: dict[str, Any] = {
            "status": wf_status,
            "current_request_version": new_v,
            "current_step_order": new_step_order,
        }
        if wf_status != ApprovalWorkflowStatus.ACTIVE.value:
            wf_values["completed_at"] = now
        if reserved_budget_id is not None:
            wf_values["reserved_budget_id"] = reserved_budget_id
            wf_values["reserved_amount"] = reserved_amount
            wf_values["reservation_status"] = reservation_status
            wf_values["reserved_at"] = now

        wf_res = cast(
            CursorResult[Any],
            tx_db.execute(
                update(ApprovalWorkflow)
                .where(
                    ApprovalWorkflow.id == wf_id,
                    ApprovalWorkflow.current_request_version == old_v,
                    ApprovalWorkflow.status == ApprovalWorkflowStatus.ACTIVE.value,
                )
                .values(**wf_values)
            ),
        )
        if wf_res.rowcount != 1:  # pragma: no cover
            raise ConflictError(
                "Approval workflow version conflict.", error_code="VERSION_CONFLICT"
            )

        req_values: dict[str, Any] = {
            "status": req_status,
            "version": new_v,
            "updated_at": now,
        }
        if finalized_at is not None:
            req_values["finalized_at"] = finalized_at

        req_res = cast(
            CursorResult[Any],
            tx_db.execute(
                update(PurchaseRequest)
                .where(
                    PurchaseRequest.id == req_id,
                    PurchaseRequest.version == old_v,
                    PurchaseRequest.status == PurchaseRequestStatus.IN_REVIEW.value,
                )
                .values(**req_values)
            ),
        )
        if req_res.rowcount != 1:  # pragma: no cover
            raise ConflictError(
                "Purchase request version conflict.", error_code="VERSION_CONFLICT"
            )
        tx_db.flush()

    def decide_step(
        self,
        *,
        actor: CurrentUser,
        step_id: uuid.UUID,
        payload: ApprovalDecisionCreateRequest,
        idempotency_key: str | None,
        client_ip: str,
    ) -> ApprovalDecisionActionResponse:
        clean_idem = validate_idempotency_key(idempotency_key)
        p_hash = hash_idempotency_payload(
            {
                "action": "DECIDE_STEP",
                "step_id": str(step_id),
                "decision": payload.decision.value,
                "reason": payload.reason.strip(),
                "expected_request_version": payload.expected_request_version,
            }
        )

        def _tx(tx_db: Session) -> ApprovalDecisionActionResponse:
            if clean_idem is not None:
                existing_dec = tx_db.execute(
                    select(ApprovalDecision).where(
                        ApprovalDecision.step_id == step_id,
                        ApprovalDecision.idempotency_key == clean_idem,
                    )
                ).scalar_one_or_none()
                if existing_dec is not None:
                    if existing_dec.decided_by != actor.id:
                        raise ForbiddenError(
                            "Idempotency key belongs to another user.",
                            error_code="SCOPE_FORBIDDEN",
                        )
                    if existing_dec.payload_hash != p_hash:
                        raise ConflictError(
                            "Idempotency-Key reused with different decision payload.",
                            error_code="IDEMPOTENCY_KEY_CONFLICT",
                        )
                    req_r = tx_db.execute(
                        select(PurchaseRequest).where(
                            PurchaseRequest.id == existing_dec.request_id
                        )
                    ).scalar_one()
                    wf_r = tx_db.execute(
                        select(ApprovalWorkflow).where(
                            ApprovalWorkflow.id == existing_dec.workflow_id
                        )
                    ).scalar_one()
                    return ApprovalDecisionActionResponse(
                        request_id=req_r.id,
                        request_number=req_r.request_number,
                        request_status=PurchaseRequestStatus(req_r.status),
                        previous_request_version=existing_dec.request_version,
                        new_request_version=existing_dec.request_version + 1,
                        workflow_id=wf_r.id,
                        workflow_status=ApprovalWorkflowStatus(wf_r.status),
                        workflow_current_request_version=wf_r.current_request_version,
                        reservation_status=BudgetReservationStatus(wf_r.reservation_status),
                        reserved_amount=existing_dec.budget_reserved_amount,
                        decision=ApprovalDecisionRead.model_validate(
                            project_approval_decision_for_actor(actor, existing_dec)
                        ),
                    )

            step_lookup = tx_db.execute(
                select(ApprovalStep).where(ApprovalStep.id == step_id)
            ).scalar_one_or_none()
            if step_lookup is None:
                assert_can_list_pending_approvals(actor)
                if actor.role == Role.DEPARTMENT_MANAGER:
                    raise ForbiddenError(
                        "You do not have access to this approval step.",
                        error_code="SCOPE_FORBIDDEN",
                    )
                raise NotFoundError(
                    "Approval step not found.", error_code="APPROVAL_STEP_NOT_FOUND"
                )

            # Canonical lock order: purchase_requests -> approval_workflows -> approval_steps
            req = tx_db.execute(
                with_row_lock(
                    select(PurchaseRequest).where(
                        PurchaseRequest.id == step_lookup.request_id
                    ),
                    tx_db,
                )
            ).scalar_one()
            wf = tx_db.execute(
                with_row_lock(
                    select(ApprovalWorkflow).where(
                        ApprovalWorkflow.id == step_lookup.workflow_id
                    ),
                    tx_db,
                )
            ).scalar_one()
            all_steps = list(
                tx_db.execute(
                    with_row_lock(
                        select(ApprovalStep)
                        .where(ApprovalStep.workflow_id == wf.id)
                        .order_by(ApprovalStep.step_order.asc()),
                        tx_db,
                    )
                )
                .scalars()
                .all()
            )
            step = next(s for s in all_steps if s.id == step_id)

            prior_actor_ids = list(
                tx_db.execute(
                    select(ApprovalDecision.decided_by).where(
                        ApprovalDecision.workflow_id == wf.id,
                        ApprovalDecision.step_id != step.id,
                    )
                )
                .scalars()
                .all()
            )
            authorize_approval_step_decision(
                actor,
                requester_id=req.requester_id,
                target_department_id=step.target_department_id,
                required_role=Role(step.required_role),
                prior_actor_ids_in_workflow=prior_actor_ids,
            )

            # Strict lockstep version check across caller, request, and active workflow
            if (
                req.version != wf.current_request_version
                or payload.expected_request_version != req.version
            ):
                raise ConflictError(
                    "Purchase request or workflow version mismatch; reload and retry.",
                    error_code="VERSION_CONFLICT",
                )

            if (
                req.status != PurchaseRequestStatus.IN_REVIEW.value
                or wf.status != ApprovalWorkflowStatus.ACTIVE.value
            ):
                raise ConflictError(
                    f"Request in status {req.status} is not active for approval decision.",
                    error_code="REQUEST_NOT_IN_REVIEW",
                )

            if (
                step.status != ApprovalStepStatus.PENDING.value
                or step.step_order != wf.current_step_order
            ):
                raise ConflictError(
                    "This approval step is not currently active for decision.",
                    error_code="STEP_ALREADY_DECIDED",
                )

            # Verify immutable submission snapshot integrity
            evaluation = tx_db.execute(
                select(RuleEvaluation).where(RuleEvaluation.id == wf.evaluation_id)
            ).scalar_one()
            active_docs = list(
                tx_db.execute(
                    select(Document)
                    .where(Document.request_id == req.id, Document.is_active.is_(True))
                    .order_by(Document.uploaded_at.asc())
                )
                .scalars()
                .all()
            )
            current_docs_digest = compute_documents_digest(active_docs)
            if (
                evaluation.request_version != wf.request_version_at_submit
                or current_docs_digest != wf.documents_digest_at_submit
                or evaluation.documents_digest != wf.documents_digest_at_submit
            ):
                raise ConflictError(
                    "Workflow evaluation or document digest no longer matches submit snapshot.",
                    error_code="WORKFLOW_INTEGRITY_MISMATCH",
                )

            now = utc_now()
            if payload.decision == ApprovalDecisionType.APPROVE:
                return self._finalize_step_approve(
                    tx_db,
                    actor=actor,
                    req=req,
                    wf=wf,
                    step=step,
                    all_steps=all_steps,
                    payload=payload,
                    clean_idem=clean_idem,
                    p_hash=p_hash,
                    now=now,
                    client_ip=client_ip,
                )
            return self._finalize_step_negative(
                tx_db,
                actor=actor,
                req=req,
                wf=wf,
                step=step,
                all_steps=all_steps,
                payload=payload,
                clean_idem=clean_idem,
                p_hash=p_hash,
                now=now,
                client_ip=client_ip,
            )

        try:
            return run_locked_write_transaction(
                self._engine, _tx, retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS
            )
        except _BudgetExhaustedOnApproval as exhausted:
            AuditService.record_security_event(
                self._engine,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="APPROVAL_BLOCKED_BUDGET_EXHAUSTED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="department_budget",
                entity_id=str(exhausted.budget_id),
                payload={
                    "request_id": str(exhausted.request_id),
                    "workflow_id": str(exhausted.workflow_id),
                    "step_id": str(exhausted.step_id),
                    "required_amount": str(exhausted.required),
                    "available_amount": str(exhausted.available),
                },
                ip_address=client_ip,
                retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
            )
            raise ConflictError(
                "Insufficient remaining departmental budget to complete final approval.",
                error_code="BUDGET_EXHAUSTED_ON_APPROVAL",
            ) from None

    def cancel_approved_request(
        self,
        *,
        actor: CurrentUser,
        request_id: uuid.UUID,
        payload: ApprovedCancelRequest,
        idempotency_key: str | None,
        client_ip: str,
    ) -> PurchaseRequest:
        assert_can_cancel_approved_request(actor)
        clean_idem = validate_idempotency_key(idempotency_key)
        reason_clean = payload.reason.strip()
        p_hash = hash_idempotency_payload(
            {
                "action": "CANCEL_APPROVED",
                "request_id": str(request_id),
                "expected_version": payload.expected_version,
                "reason": reason_clean,
            }
        )

        def _tx(tx_db: Session) -> PurchaseRequest:
            if clean_idem is not None:
                prior_wf = tx_db.execute(
                    select(ApprovalWorkflow).where(
                        ApprovalWorkflow.request_id == request_id,
                        ApprovalWorkflow.release_idempotency_key == clean_idem,
                    )
                ).scalar_one_or_none()
                if prior_wf is not None:
                    if prior_wf.release_payload_hash != p_hash:
                        raise ConflictError(
                            "Idempotency-Key reused with different release payload.",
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
                raise NotFoundError(
                    "Purchase request not found.", error_code="REQUEST_NOT_FOUND"
                )
            if req.status != PurchaseRequestStatus.APPROVED.value:
                raise ConflictError(
                    f"Only APPROVED requests can release committed budget (status: {req.status}).",
                    error_code="REQUEST_NOT_APPROVED",
                )

            wf = tx_db.execute(
                with_row_lock(
                    select(ApprovalWorkflow)
                    .where(
                        ApprovalWorkflow.request_id == request_id,
                        ApprovalWorkflow.status == ApprovalWorkflowStatus.APPROVED.value,
                    )
                    .order_by(ApprovalWorkflow.cycle_no.desc()),
                    tx_db,
                )
            ).scalar_one_or_none()
            if (
                wf is None
                or wf.reservation_status != BudgetReservationStatus.COMMITTED.value
                or wf.reserved_budget_id is None
                or wf.reserved_amount is None
            ):
                raise ConflictError(
                    "No committed budget reservation found for this request.",
                    error_code="NO_ACTIVE_RESERVATION",
                )

            if (
                req.version != wf.current_request_version
                or payload.expected_version != req.version
            ):
                raise ConflictError(
                    "Purchase request version conflict during cancellation.",
                    error_code="VERSION_CONFLICT",
                )

            budget = tx_db.execute(
                with_row_lock(
                    select(DepartmentBudget).where(
                        DepartmentBudget.id == wf.reserved_budget_id
                    ),
                    tx_db,
                )
            ).scalar_one()

            reserved = quantize_money(wf.reserved_amount)
            if budget.committed_amount < reserved:  # pragma: no cover
                raise ConflictError(
                    "Department budget committed balance cannot go negative.",
                    error_code="BUDGET_COMMITTED_UNDERFLOW",
                )
            new_committed = quantize_money(budget.committed_amount - reserved)
            now = utc_now()
            old_v = payload.expected_version
            new_v = old_v + 1

            b_res = cast(
                CursorResult[Any],
                tx_db.execute(
                    update(DepartmentBudget)
                    .where(
                        DepartmentBudget.id == budget.id,
                        DepartmentBudget.version == budget.version,
                    )
                    .values(
                        committed_amount=new_committed,
                        version=budget.version + 1,
                        updated_at=now,
                    )
                ),
            )
            if b_res.rowcount != 1:  # pragma: no cover
                raise ConflictError(
                    "Department budget modified concurrently.",
                    error_code="VERSION_CONFLICT",
                )

            wf_res = cast(
                CursorResult[Any],
                tx_db.execute(
                    update(ApprovalWorkflow)
                    .where(
                        ApprovalWorkflow.id == wf.id,
                        ApprovalWorkflow.current_request_version == old_v,
                        ApprovalWorkflow.reservation_status
                        == BudgetReservationStatus.COMMITTED.value,
                    )
                    .values(
                        reservation_status=BudgetReservationStatus.RELEASED.value,
                        current_request_version=new_v,
                        released_at=now,
                        release_reason=reason_clean,
                        release_idempotency_key=clean_idem,
                        release_payload_hash=p_hash,
                    )
                ),
            )
            if wf_res.rowcount != 1:  # pragma: no cover
                raise ConflictError(
                    "Workflow modified concurrently.", error_code="VERSION_CONFLICT"
                )

            req_res = cast(
                CursorResult[Any],
                tx_db.execute(
                    update(PurchaseRequest)
                    .where(
                        PurchaseRequest.id == req.id,
                        PurchaseRequest.version == old_v,
                        PurchaseRequest.status == PurchaseRequestStatus.APPROVED.value,
                    )
                    .values(
                        status=PurchaseRequestStatus.CANCELLED.value,
                        version=new_v,
                        updated_at=now,
                    )
                ),
            )
            if req_res.rowcount != 1:  # pragma: no cover
                raise ConflictError(
                    "Request modified concurrently.", error_code="VERSION_CONFLICT"
                )

            audit_entry = AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="BUDGET_RESERVATION_RELEASED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="purchase_request",
                entity_id=str(req.id),
                payload={
                    "request_number": req.request_number,
                    "workflow_id": str(wf.id),
                    "budget_id": str(budget.id),
                    "released_amount": str(reserved),
                    "new_committed_amount": str(new_committed),
                    "reason": reason_clean,
                    "new_request_version": new_v,
                },
                ip_address=client_ip,
            )
            evt = ApprovalEvent(
                request_id=req.id,
                workflow_id=wf.id,
                step_id=None,
                event_type="APPROVED_CANCELLED_BUDGET_RELEASED",
                from_status=PurchaseRequestStatus.APPROVED.value,
                to_status=PurchaseRequestStatus.CANCELLED.value,
                actor_id=actor.id,
                actor_role=actor.role.value,
                audit_log_id=audit_entry.id,
                idempotency_key=clean_idem,
                payload_hash=p_hash,
                metadata_json=canonical_json(
                    {
                        "budget_id": str(budget.id),
                        "released_amount": str(reserved),
                        "reason": reason_clean,
                        "new_request_version": new_v,
                    }
                ),
                created_at=now,
            )
            tx_db.add(evt)
            tx_db.flush()
            self._notify_requester(
                tx_db,
                req=req,
                event_id=evt.id,
                notification_type="APPROVED_REQUEST_CANCELLED",
                title=f"Approved request cancelled: {req.request_number}",
                body_safe=(
                    f"Approved request {req.request_number} was cancelled by finance "
                    f"({reason_clean})."
                ),
                now=now,
            )
            tx_db.expire(req)
            return tx_db.execute(
                select(PurchaseRequest).where(PurchaseRequest.id == req.id)
            ).scalar_one()

        return run_locked_write_transaction(
            self._engine, _tx, retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS
        )

    @staticmethod
    def list_pending_steps(
        db: Session,
        *,
        actor: CurrentUser,
        limit: int = 50,
        offset: int = 0,
    ) -> list[PendingApprovalItemRead]:
        assert_can_list_pending_approvals(actor)

        already_acted_subq = select(ApprovalDecision.workflow_id).where(
            ApprovalDecision.decided_by == actor.id
        )
        stmt = (
            select(ApprovalStep, ApprovalWorkflow, PurchaseRequest)
            .join(ApprovalWorkflow, ApprovalStep.workflow_id == ApprovalWorkflow.id)
            .join(PurchaseRequest, ApprovalStep.request_id == PurchaseRequest.id)
            .where(
                ApprovalStep.status == ApprovalStepStatus.PENDING.value,
                ApprovalStep.required_role == actor.role.value,
                ApprovalWorkflow.status == ApprovalWorkflowStatus.ACTIVE.value,
                PurchaseRequest.status == PurchaseRequestStatus.IN_REVIEW.value,
                PurchaseRequest.requester_id != actor.id,
                ~ApprovalWorkflow.id.in_(already_acted_subq),
            )
            .order_by(ApprovalStep.activated_at.asc(), PurchaseRequest.request_number.asc())
            .offset(offset)
            .limit(limit)
        )
        if actor.role == Role.DEPARTMENT_MANAGER:
            stmt = stmt.where(ApprovalStep.target_department_id == actor.department_id)

        rows = db.execute(stmt).all()
        return [
            PendingApprovalItemRead(
                step_id=step.id,
                workflow_id=wf.id,
                cycle_no=wf.cycle_no,
                step_order=step.step_order,
                total_steps=wf.total_steps,
                required_role=step.required_role,
                is_final_step=step.is_final_step,
                activated_at=step.activated_at,
                request_id=req.id,
                request_number=req.request_number,
                title=req.title,
                category=req.category,
                currency=CurrencyCode(req.currency),
                declared_amount=req.declared_amount,
                base_currency_amount=req.base_currency_amount,
                department_id=req.department_id,
                requester_id=req.requester_id,
                risk_level=RiskLevel(req.risk_level) if req.risk_level else None,
                risk_score=req.risk_score,
                current_request_version=wf.current_request_version,
            )
            for step, wf, req in rows
        ]

    @staticmethod
    def get_request_approval_history(
        db: Session,
        *,
        actor: CurrentUser,
        request_id: uuid.UUID,
    ) -> RequestApprovalHistoryRead:
        req = db.execute(
            select(PurchaseRequest).where(PurchaseRequest.id == request_id)
        ).scalar_one_or_none()
        if req is None:
            assert_can_read_purchase_request(
                actor, requester_id=uuid.UUID(int=0), department_id=uuid.UUID(int=0)
            )
            raise NotFoundError("Purchase request not found.", error_code="REQUEST_NOT_FOUND")
        assert_can_read_purchase_request(
            actor, requester_id=req.requester_id, department_id=req.department_id
        )

        workflows = list(
            db.execute(
                select(ApprovalWorkflow)
                .where(ApprovalWorkflow.request_id == request_id)
                .order_by(ApprovalWorkflow.cycle_no.desc())
            )
            .scalars()
            .all()
        )
        events = list(
            db.execute(
                select(ApprovalEvent)
                .where(ApprovalEvent.request_id == request_id)
                .order_by(ApprovalEvent.created_at.asc())
            )
            .scalars()
            .all()
        )

        safe_events: list[ApprovalEventRead] = []
        for ev in events:
            raw_meta = cast(dict[str, Any], json.loads(ev.metadata_json))
            if actor.role in {Role.EMPLOYEE, Role.SYSTEM_ADMIN}:
                raw_meta.pop("budget_id", None)
                raw_meta.pop("reserved_amount", None)
                raw_meta.pop("released_amount", None)
            if actor.role == Role.SYSTEM_ADMIN and "reason" in raw_meta:
                raw_meta["reason"] = "[RESTRICTED]"
            safe_events.append(
                ApprovalEventRead(
                    id=ev.id,
                    request_id=ev.request_id,
                    workflow_id=ev.workflow_id,
                    step_id=ev.step_id,
                    event_type=ev.event_type,
                    from_status=ev.from_status,
                    to_status=ev.to_status,
                    actor_id=ev.actor_id,
                    actor_role=ev.actor_role,
                    audit_log_id=ev.audit_log_id,
                    metadata=raw_meta,
                    created_at=ev.created_at,
                )
            )

        return RequestApprovalHistoryRead(
            request_id=req.id,
            request_number=req.request_number,
            status=PurchaseRequestStatus(req.status),
            version=req.version,
            workflows=[_to_workflow_read(actor, wf) for wf in workflows],
            events=safe_events,
        )

    @staticmethod
    def list_notifications(
        db: Session,
        *,
        actor: CurrentUser,
        unread_only: bool = False,
        limit: int = 50,
    ) -> list[Notification]:
        return NotificationService.list_notifications(
            db,
            actor=actor,
            unread_only=unread_only,
            limit=limit,
        )

    def mark_notification_read(
        self,
        *,
        actor: CurrentUser,
        notification_id: uuid.UUID,
    ) -> Notification:
        return self._notifications.mark_notification_read(
            actor=actor,
            notification_id=notification_id,
        )
