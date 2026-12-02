"""Central operational task workflow and atomic procurement approval projection service."""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any, cast

from sqlalchemy import CursorResult, Engine, and_, or_, select, update
from sqlalchemy.orm import Session

from app.core.authorization import (
    CurrentUser,
    assert_can_access_operational_tasks,
    assert_can_assign_or_handoff_operational_task,
    assert_can_create_operational_task,
    assert_can_update_operational_task_status,
    assert_can_view_operational_task,
)
from app.core.config import Settings
from app.core.database import run_locked_write_transaction, with_row_lock
from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError
from app.core.types import ensure_utc, utc_now
from app.models.approval import ApprovalDecision, ApprovalStep
from app.models.audit import AuditActorType, AuditEventCategory
from app.models.department import Department
from app.models.hr import LeaveApprovalEvent, LeaveApprovalEventType, LeaveRequest
from app.models.procurement import PurchaseRequest
from app.models.task import (
    ACTIVE_TASK_STATUSES,
    TERMINAL_TASK_STATUSES,
    OperationalTask,
    OperationalTaskEvent,
    TaskEventType,
    TaskPriority,
    TaskResolutionCode,
    TaskSourceDomain,
    TaskStatus,
    TaskType,
)
from app.models.user import Role, User
from app.schemas.task import (
    OperationalTaskAssignmentUpdateRequest,
    OperationalTaskAssignRequest,
    OperationalTaskCreateRequest,
    OperationalTaskEventRead,
    OperationalTaskHandoffRequest,
    OperationalTaskRead,
    OperationalTaskStatusUpdateRequest,
)
from app.services.audit_service import (
    AuditService,
    canonical_json,
    hash_idempotency_payload,
    validate_idempotency_key,
)
from app.services.notification_service import NotificationService

ALLOWED_TASK_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.OPEN: frozenset(
        {
            TaskStatus.IN_PROGRESS,
            TaskStatus.BLOCKED,
            TaskStatus.COMPLETED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.IN_PROGRESS: frozenset(
        {
            TaskStatus.OPEN,
            TaskStatus.BLOCKED,
            TaskStatus.COMPLETED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.BLOCKED: frozenset(
        {
            TaskStatus.OPEN,
            TaskStatus.IN_PROGRESS,
            TaskStatus.COMPLETED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.COMPLETED: frozenset(),
    TaskStatus.CANCELLED: frozenset(),
}

_STATUS_EVENT_TYPES: tuple[str, ...] = (
    TaskEventType.STATUS_CHANGED.value,
    TaskEventType.COMPLETED.value,
    TaskEventType.CANCELLED.value,
)


def compute_is_overdue(
    *,
    status: str,
    due_at: datetime | None,
    now: datetime | None = None,
) -> bool:
    """Compute overdue status dynamically without storing stale boolean flags in DB."""
    if status not in ACTIVE_TASK_STATUSES or due_at is None:
        return False
    ref_now = ensure_utc(now if now is not None else utc_now())
    return ensure_utc(due_at) < ref_now


def to_task_read(
    task: OperationalTask,
    *,
    now: datetime | None = None,
) -> OperationalTaskRead:
    """Convert ORM OperationalTask into a typed read schema with live overdue calculation."""
    return OperationalTaskRead(
        id=task.id,
        task_type=TaskType(task.task_type),
        source_domain=TaskSourceDomain(task.source_domain),
        source_entity_type=task.source_entity_type,
        source_entity_id=task.source_entity_id,
        approval_step_id=task.approval_step_id,
        purchase_request_id=task.purchase_request_id,
        leave_request_id=task.leave_request_id,
        title=task.title,
        description=task.description,
        status=TaskStatus(task.status),
        resolution_code=(
            TaskResolutionCode(task.resolution_code)
            if task.resolution_code is not None
            else None
        ),
        priority=TaskPriority(task.priority),
        origin_department_id=task.origin_department_id,
        assigned_department_id=task.assigned_department_id,
        assigned_user_id=task.assigned_user_id,
        assigned_role=task.assigned_role,
        created_by_user_id=task.created_by_user_id,
        completed_by_user_id=task.completed_by_user_id,
        due_at=task.due_at,
        completed_at=task.completed_at,
        version=task.version,
        is_overdue=compute_is_overdue(
            status=task.status, due_at=task.due_at, now=now
        ),
        is_system_managed=task.task_type
        in {TaskType.PROCUREMENT_APPROVAL.value, TaskType.LEAVE_APPROVAL.value},
        created_at=task.created_at,
        updated_at=task.updated_at,
    )


def to_task_event_read(event: OperationalTaskEvent) -> OperationalTaskEventRead:
    """Convert ORM OperationalTaskEvent into a typed read schema."""
    return OperationalTaskEventRead(
        id=event.id,
        task_id=event.task_id,
        event_type=TaskEventType(event.event_type),
        from_status=(
            TaskStatus(event.from_status) if event.from_status is not None else None
        ),
        to_status=TaskStatus(event.to_status),
        from_department_id=event.from_department_id,
        to_department_id=event.to_department_id,
        from_user_id=event.from_user_id,
        to_user_id=event.to_user_id,
        actor_id=event.actor_id,
        actor_role=event.actor_role,
        audit_log_id=event.audit_log_id,
        source_approval_event_id=event.source_approval_event_id,
        note_safe=event.note_safe,
        metadata=cast(dict[str, Any], json.loads(event.metadata_json)),
        created_at=event.created_at,
    )


def _derive_approval_task_title(req: PurchaseRequest, step: ApprovalStep) -> str:
    return f"Approval required: {req.request_number} (Step {step.step_order})"[:200]


class TaskWorkflowService:
    """Manages standalone operational tasks and atomic procurement approval projections.

    Canonical lock order alignment (Phase 5 + Phase 6):
        purchase_requests (1) -> ... -> approval_workflows (7) -> approval_steps (8)
        -> department_budgets (9) -> operational_tasks (10) -> audit_chain_state (11)

    Every procurement approval projection runs inside the caller's existing locked write
    transaction. Mutation/locking of operational_tasks ALWAYS happens BEFORE
    AuditService.record_in_tx(), and append-only operational_task_events rows (requiring
    a non-null audit_log_id FK) are inserted immediately AFTER AuditService.record_in_tx().
    """

    def __init__(
        self,
        *,
        settings: Settings,
        engine: Engine,
        notification_service: NotificationService,
    ) -> None:
        self._settings = settings
        self._engine = engine
        self._notifications = notification_service

    # ------------------------------------------------------------------
    # In-Transaction Atomic Procurement Approval Projection Hooks
    # (Invoked strictly by ApprovalService and RequestService.cancel_request)
    # ------------------------------------------------------------------

    @staticmethod
    def prepare_approval_step_task_open_in_tx(
        tx_db: Session,
        *,
        req: PurchaseRequest,
        step: ApprovalStep,
        now: datetime,
    ) -> OperationalTask:
        """Create an OPEN PROCUREMENT_APPROVAL projection BEFORE audit lock (Step 10).

        All provenance fields are derived strictly from PurchaseRequest and ApprovalStep.
        due_at remains NULL (no invented SLA).
        """
        task = OperationalTask(
            task_type=TaskType.PROCUREMENT_APPROVAL.value,
            source_domain=TaskSourceDomain.PROCUREMENT.value,
            source_entity_type="approval_step",
            source_entity_id=step.id,
            approval_step_id=step.id,
            purchase_request_id=req.id,
            title=_derive_approval_task_title(req, step),
            description=req.title,
            status=TaskStatus.OPEN.value,
            resolution_code=None,
            priority=TaskPriority.NORMAL.value,
            origin_department_id=req.department_id,
            assigned_department_id=step.target_department_id,
            assigned_user_id=None,
            assigned_role=step.required_role,
            created_by_user_id=req.requester_id,
            completed_by_user_id=None,
            due_at=None,
            completed_at=None,
            version=1,
            created_at=now,
            updated_at=now,
        )
        tx_db.add(task)
        tx_db.flush()
        return task

    @staticmethod
    def prepare_approval_step_task_close_in_tx(
        tx_db: Session,
        *,
        step_id: uuid.UUID,
        actor_id: uuid.UUID,
        target_status: TaskStatus,
        resolution_code: TaskResolutionCode,
        now: datetime,
    ) -> tuple[OperationalTask, str]:
        """Lock and close the projected PROCUREMENT_APPROVAL task BEFORE audit lock (Step 10)."""
        if target_status.value not in TERMINAL_TASK_STATUSES:
            raise ConflictError(
                "Approval projection closure requires a terminal task status.",
                error_code="INVALID_TASK_TRANSITION",
            )
        task = tx_db.execute(
            with_row_lock(
                select(OperationalTask).where(
                    OperationalTask.approval_step_id == step_id
                ),
                tx_db,
            )
        ).scalar_one_or_none()
        if task is None:
            raise ConflictError(
                "Projected operational task is missing for active approval step.",
                error_code="TASK_PROJECTION_MISSING",
            )
        if task.status in TERMINAL_TASK_STATUSES:
            raise ConflictError(
                "Projected operational task is already closed.",
                error_code="TASK_ALREADY_CLOSED",
            )

        previous_status = task.status
        res = cast(
            CursorResult[Any],
            tx_db.execute(
                update(OperationalTask)
                .where(
                    OperationalTask.id == task.id,
                    OperationalTask.version == task.version,
                    OperationalTask.status == previous_status,
                )
                .values(
                    status=target_status.value,
                    resolution_code=resolution_code.value,
                    completed_at=now,
                    completed_by_user_id=actor_id,
                    version=task.version + 1,
                    updated_at=now,
                )
            ),
        )
        if res.rowcount != 1:  # pragma: no cover
            raise ConflictError(
                "Projected operational task was modified concurrently.",
                error_code="VERSION_CONFLICT",
            )
        tx_db.expire(task)
        closed_task = tx_db.execute(
            select(OperationalTask).where(OperationalTask.id == task.id)
        ).scalar_one()
        return closed_task, previous_status

    @staticmethod
    def prepare_cancel_workflow_tasks_in_tx(
        tx_db: Session,
        *,
        pending_step_ids: Sequence[uuid.UUID],
        all_step_ids: Sequence[uuid.UUID],
        actor_id: uuid.UUID,
        resolution_code: TaskResolutionCode,
        now: datetime,
    ) -> list[tuple[OperationalTask, str]]:
        """Lock and cancel projected tasks when an IN_REVIEW workflow is cancelled (Step 10)."""
        if not all_step_ids:
            return []
        tasks = list(
            tx_db.execute(
                with_row_lock(
                    select(OperationalTask)
                    .where(
                        OperationalTask.approval_step_id.in_(all_step_ids),
                        OperationalTask.status.in_(tuple(ACTIVE_TASK_STATUSES)),
                    )
                    .order_by(OperationalTask.id.asc()),
                    tx_db,
                )
            )
            .scalars()
            .all()
        )
        found_step_ids = {t.approval_step_id for t in tasks}
        for pending_sid in pending_step_ids:
            if pending_sid not in found_step_ids:
                raise ConflictError(
                    "Projected operational task is missing for active approval step.",
                    error_code="TASK_PROJECTION_MISSING",
                )

        closed_pairs: list[tuple[OperationalTask, str]] = []
        for task in tasks:
            prev_status = task.status
            res = cast(
                CursorResult[Any],
                tx_db.execute(
                    update(OperationalTask)
                    .where(
                        OperationalTask.id == task.id,
                        OperationalTask.version == task.version,
                        OperationalTask.status == prev_status,
                    )
                    .values(
                        status=TaskStatus.CANCELLED.value,
                        resolution_code=resolution_code.value,
                        completed_at=now,
                        completed_by_user_id=actor_id,
                        version=task.version + 1,
                        updated_at=now,
                    )
                ),
            )
            if res.rowcount != 1:  # pragma: no cover
                raise ConflictError(
                    "Projected operational task was modified concurrently.",
                    error_code="VERSION_CONFLICT",
                )
            tx_db.expire(task)
            reloaded = tx_db.execute(
                select(OperationalTask).where(OperationalTask.id == task.id)
            ).scalar_one()
            closed_pairs.append((reloaded, prev_status))
        return closed_pairs

    @staticmethod
    def record_approval_task_open_event_in_tx(
        tx_db: Session,
        *,
        task: OperationalTask,
        actor: CurrentUser,
        audit_log_id: uuid.UUID,
        approval_event_id: uuid.UUID,
        step_order: int,
        workflow_id: uuid.UUID,
        now: datetime,
    ) -> OperationalTaskEvent:
        """Append audit-linked TASK_CREATED event AFTER AuditService.record_in_tx()."""
        evt = OperationalTaskEvent(
            task_id=task.id,
            event_type=TaskEventType.TASK_CREATED.value,
            from_status=None,
            to_status=TaskStatus.OPEN.value,
            from_department_id=None,
            to_department_id=task.assigned_department_id,
            from_user_id=None,
            to_user_id=None,
            actor_id=actor.id,
            actor_role=actor.role.value,
            audit_log_id=audit_log_id,
            source_approval_event_id=approval_event_id,
            idempotency_key=None,
            payload_hash=None,
            note_safe=f"Projected from active approval step {step_order}.",
            metadata_json=canonical_json(
                {
                    "workflow_id": str(workflow_id),
                    "step_order": step_order,
                    "required_role": task.assigned_role,
                }
            ),
            created_at=now,
        )
        tx_db.add(evt)
        tx_db.flush()
        return evt

    @staticmethod
    def record_approval_task_close_event_in_tx(
        tx_db: Session,
        *,
        task: OperationalTask,
        from_status: str,
        actor: CurrentUser,
        audit_log_id: uuid.UUID,
        approval_event_id: uuid.UUID,
        resolution_code: TaskResolutionCode,
        now: datetime,
    ) -> OperationalTaskEvent:
        """Append audit-linked COMPLETED/CANCELLED event AFTER AuditService.record_in_tx()."""
        ev_type = (
            TaskEventType.COMPLETED.value
            if task.status == TaskStatus.COMPLETED.value
            else TaskEventType.CANCELLED.value
        )
        evt = OperationalTaskEvent(
            task_id=task.id,
            event_type=ev_type,
            from_status=from_status,
            to_status=task.status,
            from_department_id=task.assigned_department_id,
            to_department_id=task.assigned_department_id,
            from_user_id=None,
            to_user_id=None,
            actor_id=actor.id,
            actor_role=actor.role.value,
            audit_log_id=audit_log_id,
            source_approval_event_id=approval_event_id,
            idempotency_key=None,
            payload_hash=None,
            note_safe=f"Synced closure from procurement approval ({resolution_code.value}).",
            metadata_json=canonical_json(
                {
                    "resolution_code": resolution_code.value,
                    "approval_step_id": (
                        str(task.approval_step_id)
                        if task.approval_step_id is not None
                        else None
                    ),
                }
            ),
            created_at=now,
        )
        tx_db.add(evt)
        tx_db.flush()
        return evt

    # ------------------------------------------------------------------
    # In-Transaction Atomic HR Leave Approval Projection Hooks
    # (Invoked strictly by LeaveWorkflowService inside its locked tx)
    # ------------------------------------------------------------------

    @staticmethod
    def prepare_leave_approval_task_open_in_tx(
        tx_db: Session,
        *,
        leave_request: LeaveRequest,
        leave_type_code: str,
        assigned_department_id: uuid.UUID,
        assigned_role: Role,
        assigned_user_id: uuid.UUID | None,
        now: datetime,
    ) -> OperationalTask:
        """Create an OPEN LEAVE_APPROVAL projection BEFORE audit lock (Step 10)."""
        if assigned_role not in {Role.DEPARTMENT_MANAGER, Role.HR_OFFICER}:
            raise ConflictError(
                "Leave approval tasks may only be assigned to department_manager or hr_officer.",
                error_code="INVALID_LEAVE_TASK_ROLE",
            )
        title = f"Leave approval required: {leave_request.request_number}"[:200]
        description = (
            f"Leave request {leave_request.request_number} "
            f"({leave_type_code}, {leave_request.start_date.isoformat()} to "
            f"{leave_request.end_date.isoformat()}, {leave_request.requested_days} working days)"
        )
        task = OperationalTask(
            task_type=TaskType.LEAVE_APPROVAL.value,
            source_domain=TaskSourceDomain.HR.value,
            source_entity_type="leave_request",
            source_entity_id=leave_request.id,
            approval_step_id=None,
            purchase_request_id=None,
            leave_request_id=leave_request.id,
            title=title,
            description=description,
            status=TaskStatus.OPEN.value,
            resolution_code=None,
            priority=TaskPriority.NORMAL.value,
            origin_department_id=leave_request.department_id,
            assigned_department_id=assigned_department_id,
            assigned_user_id=assigned_user_id,
            assigned_role=assigned_role.value,
            created_by_user_id=leave_request.employee_user_id,
            completed_by_user_id=None,
            due_at=None,
            completed_at=None,
            version=1,
            created_at=now,
            updated_at=now,
        )
        tx_db.add(task)
        tx_db.flush()
        return task

    @staticmethod
    def prepare_leave_approval_task_close_in_tx(
        tx_db: Session,
        *,
        leave_request_id: uuid.UUID,
        actor_id: uuid.UUID,
        target_status: TaskStatus,
        resolution_code: TaskResolutionCode,
        now: datetime,
    ) -> tuple[OperationalTask, str]:
        """Lock and close the active LEAVE_APPROVAL task BEFORE audit lock (Step 10)."""
        if target_status.value not in TERMINAL_TASK_STATUSES:
            raise ConflictError(
                "Leave approval task closure requires a terminal task status.",
                error_code="INVALID_TASK_TRANSITION",
            )
        task = tx_db.execute(
            with_row_lock(
                select(OperationalTask).where(
                    OperationalTask.leave_request_id == leave_request_id,
                    OperationalTask.task_type == TaskType.LEAVE_APPROVAL.value,
                    OperationalTask.status.in_(tuple(ACTIVE_TASK_STATUSES)),
                ),
                tx_db,
            )
        ).scalar_one_or_none()
        if task is None:
            raise ConflictError(
                "Projected operational task is missing for active leave approval step.",
                error_code="TASK_PROJECTION_MISSING",
            )

        previous_status = task.status
        res = cast(
            CursorResult[Any],
            tx_db.execute(
                update(OperationalTask)
                .where(
                    OperationalTask.id == task.id,
                    OperationalTask.version == task.version,
                    OperationalTask.status == previous_status,
                )
                .values(
                    status=target_status.value,
                    resolution_code=resolution_code.value,
                    completed_at=now,
                    completed_by_user_id=actor_id,
                    version=task.version + 1,
                    updated_at=now,
                )
            ),
        )
        if res.rowcount != 1:  # pragma: no cover
            raise ConflictError(
                "Projected operational task was modified concurrently.",
                error_code="VERSION_CONFLICT",
            )
        tx_db.expire(task)
        closed_task = tx_db.execute(
            select(OperationalTask).where(OperationalTask.id == task.id)
        ).scalar_one()
        return closed_task, previous_status

    @staticmethod
    def record_leave_task_open_event_in_tx(
        tx_db: Session,
        *,
        task: OperationalTask,
        actor: CurrentUser,
        audit_log_id: uuid.UUID,
        leave_event_id: uuid.UUID,
        leave_request_id: uuid.UUID,
        now: datetime,
    ) -> OperationalTaskEvent:
        """Append audit-linked TASK_CREATED event for LEAVE_APPROVAL AFTER audit lock."""
        evt = OperationalTaskEvent(
            task_id=task.id,
            event_type=TaskEventType.TASK_CREATED.value,
            from_status=None,
            to_status=TaskStatus.OPEN.value,
            from_department_id=None,
            to_department_id=task.assigned_department_id,
            from_user_id=None,
            to_user_id=task.assigned_user_id,
            actor_id=actor.id,
            actor_role=actor.role.value,
            audit_log_id=audit_log_id,
            source_approval_event_id=None,
            idempotency_key=None,
            payload_hash=None,
            note_safe="Projected from pending leave approval step.",
            metadata_json=canonical_json(
                {
                    "leave_request_id": str(leave_request_id),
                    "leave_event_id": str(leave_event_id),
                    "assigned_role": task.assigned_role,
                }
            ),
            created_at=now,
        )
        tx_db.add(evt)
        tx_db.flush()
        return evt

    @staticmethod
    def record_leave_task_close_event_in_tx(
        tx_db: Session,
        *,
        task: OperationalTask,
        from_status: str,
        actor: CurrentUser,
        audit_log_id: uuid.UUID,
        leave_event_id: uuid.UUID,
        resolution_code: TaskResolutionCode,
        now: datetime,
    ) -> OperationalTaskEvent:
        """Append audit-linked COMPLETED/CANCELLED event for LEAVE_APPROVAL AFTER audit lock."""
        ev_type = (
            TaskEventType.COMPLETED.value
            if task.status == TaskStatus.COMPLETED.value
            else TaskEventType.CANCELLED.value
        )
        evt = OperationalTaskEvent(
            task_id=task.id,
            event_type=ev_type,
            from_status=from_status,
            to_status=task.status,
            from_department_id=task.assigned_department_id,
            to_department_id=task.assigned_department_id,
            from_user_id=task.assigned_user_id,
            to_user_id=task.assigned_user_id,
            actor_id=actor.id,
            actor_role=actor.role.value,
            audit_log_id=audit_log_id,
            source_approval_event_id=None,
            idempotency_key=None,
            payload_hash=None,
            note_safe=f"Synced closure from leave approval ({resolution_code.value}).",
            metadata_json=canonical_json(
                {
                    "resolution_code": resolution_code.value,
                    "leave_request_id": (
                        str(task.leave_request_id)
                        if task.leave_request_id is not None
                        else None
                    ),
                    "leave_event_id": str(leave_event_id),
                }
            ),
            created_at=now,
        )
        tx_db.add(evt)
        tx_db.flush()
        return evt

    # ------------------------------------------------------------------
    # Standalone OPERATIONAL_TASK Write Operations
    # ------------------------------------------------------------------

    @staticmethod
    def _guard_approval_projection_mutation(
        actor: CurrentUser,
        task: OperationalTask,
        *,
        action_verb: str,
    ) -> None:
        """Block out-of-scope probes with 403 and in-scope approval edits with 409."""
        if task.task_type == TaskType.PROCUREMENT_APPROVAL.value:
            if actor.role == Role.EMPLOYEE:
                raise ForbiddenError(
                    "You do not have access to this operational task.",
                    error_code="SCOPE_FORBIDDEN",
                )
            if (
                actor.role == Role.DEPARTMENT_MANAGER
                and task.assigned_department_id != actor.department_id
            ):
                raise ForbiddenError(
                    "You do not have access to this operational task.",
                    error_code="SCOPE_FORBIDDEN",
                )
            if task.assigned_role != actor.role.value:
                raise ForbiddenError(
                    "You do not have access to this operational task.",
                    error_code="SCOPE_FORBIDDEN",
                )
            raise ConflictError(
                "Procurement approval tasks are system-managed projections and cannot be "
                f"{action_verb} independently of ApprovalService.",
                error_code="APPROVAL_TASK_SYSTEM_MANAGED",
            )

        if task.task_type == TaskType.LEAVE_APPROVAL.value:
            if (
                actor.role not in {Role.DEPARTMENT_MANAGER, Role.HR_OFFICER}
                or task.assigned_role != actor.role.value
            ):
                raise ForbiddenError(
                    "You do not have access to this operational task.",
                    error_code="SCOPE_FORBIDDEN",
                )
            if actor.role == Role.DEPARTMENT_MANAGER:
                if task.assigned_user_id is not None:
                    if task.assigned_user_id != actor.id:
                        raise ForbiddenError(
                            "You do not have access to this operational task.",
                            error_code="SCOPE_FORBIDDEN",
                        )
                elif task.assigned_department_id != actor.department_id:
                    raise ForbiddenError(
                        "You do not have access to this operational task.",
                        error_code="SCOPE_FORBIDDEN",
                    )
            raise ConflictError(
                "Leave approval tasks are system-managed projections and cannot be "
                f"{action_verb} independently of LeaveWorkflowService.",
                error_code="APPROVAL_TASK_SYSTEM_MANAGED",
            )

    @staticmethod
    def _validate_target_department_and_assignee(
        tx_db: Session,
        *,
        department_id: uuid.UUID,
        assigned_user_id: uuid.UUID | None,
    ) -> tuple[Department, User | None]:
        dept = tx_db.execute(
            select(Department).where(Department.id == department_id)
        ).scalar_one_or_none()
        if dept is None:
            raise NotFoundError(
                "Target department not found.", error_code="DEPARTMENT_NOT_FOUND"
            )
        assignee: User | None = None
        if assigned_user_id is not None:
            assignee = tx_db.execute(
                select(User).where(User.id == assigned_user_id)
            ).scalar_one_or_none()
            if assignee is None:
                raise NotFoundError(
                    "Assigned user not found.", error_code="USER_NOT_FOUND"
                )
            if not assignee.is_active:
                raise ConflictError(
                    "Cannot assign a task to an inactive user.",
                    error_code="USER_INACTIVE",
                )
            if assignee.role == Role.SYSTEM_ADMIN.value:
                raise ForbiddenError(
                    "Operational tasks cannot be assigned to a system_admin user.",
                    error_code="ADMIN_TASK_ASSIGNMENT_PROHIBITED",
                )
            if assignee.department_id != department_id:
                raise ConflictError(
                    "Assigned user does not belong to the target department.",
                    error_code="ASSIGNEE_DEPARTMENT_MISMATCH",
                )
        return dept, assignee

    def create_task(
        self,
        *,
        actor: CurrentUser,
        payload: OperationalTaskCreateRequest,
        client_ip: str,
        idempotency_key: str | None = None,
    ) -> OperationalTaskRead:
        """Create a standalone OPERATIONAL_TASK with idempotency, audit, and notification."""
        assert_can_create_operational_task(
            actor,
            target_department_id=payload.assigned_department_id,
            assigned_user_id=payload.assigned_user_id,
            assigned_role=payload.assigned_role,
        )
        clean_idem = validate_idempotency_key(idempotency_key)
        p_hash = hash_idempotency_payload(
            {
                "action": "CREATE_TASK",
                "title": payload.title,
                "description": payload.description.strip(),
                "priority": payload.priority.value,
                "assigned_department_id": str(payload.assigned_department_id),
                "assigned_user_id": (
                    str(payload.assigned_user_id)
                    if payload.assigned_user_id is not None
                    else None
                ),
                "assigned_role": (
                    payload.assigned_role.value
                    if payload.assigned_role is not None
                    else None
                ),
                "due_at": (
                    ensure_utc(payload.due_at).isoformat()
                    if payload.due_at is not None
                    else None
                ),
            }
        )

        def _tx(tx_db: Session) -> OperationalTaskRead:
            now = utc_now()
            if clean_idem is not None:
                existing = tx_db.execute(
                    select(OperationalTask).where(
                        OperationalTask.created_by_user_id == actor.id,
                        OperationalTask.create_idempotency_key == clean_idem,
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    if existing.create_payload_hash != p_hash:
                        raise ConflictError(
                            "Idempotency-Key reused with different task creation payload.",
                            error_code="IDEMPOTENCY_KEY_CONFLICT",
                        )
                    return to_task_read(existing, now=now)

            self._validate_target_department_and_assignee(
                tx_db,
                department_id=payload.assigned_department_id,
                assigned_user_id=payload.assigned_user_id,
            )

            # Lock Step 10 (insert new task before Step 11 audit lock)
            task = OperationalTask(
                task_type=TaskType.OPERATIONAL_TASK.value,
                source_domain=TaskSourceDomain.OPERATIONS.value,
                source_entity_type=None,
                source_entity_id=None,
                approval_step_id=None,
                purchase_request_id=None,
                title=payload.title,
                description=payload.description.strip(),
                status=TaskStatus.OPEN.value,
                resolution_code=None,
                priority=payload.priority.value,
                origin_department_id=actor.department_id,
                assigned_department_id=payload.assigned_department_id,
                assigned_user_id=payload.assigned_user_id,
                assigned_role=(
                    payload.assigned_role.value
                    if payload.assigned_role is not None
                    else None
                ),
                created_by_user_id=actor.id,
                completed_by_user_id=None,
                due_at=payload.due_at,
                completed_at=None,
                version=1,
                create_idempotency_key=clean_idem,
                create_payload_hash=p_hash if clean_idem is not None else None,
                created_at=now,
                updated_at=now,
            )
            tx_db.add(task)
            tx_db.flush()

            # Step 11 (LAST row-locked resource: audit_chain_state)
            audit_entry = AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="OPERATIONAL_TASK_CREATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="operational_task",
                entity_id=str(task.id),
                payload={
                    "task_type": task.task_type,
                    "priority": task.priority,
                    "origin_department_id": str(task.origin_department_id),
                    "assigned_department_id": str(task.assigned_department_id),
                    "assigned_user_id": (
                        str(task.assigned_user_id)
                        if task.assigned_user_id is not None
                        else None
                    ),
                    "assigned_role": task.assigned_role,
                },
                ip_address=client_ip,
                created_at=now,
            )

            task_evt = OperationalTaskEvent(
                task_id=task.id,
                event_type=TaskEventType.TASK_CREATED.value,
                from_status=None,
                to_status=TaskStatus.OPEN.value,
                from_department_id=None,
                to_department_id=task.assigned_department_id,
                from_user_id=None,
                to_user_id=task.assigned_user_id,
                actor_id=actor.id,
                actor_role=actor.role.value,
                audit_log_id=audit_entry.id,
                source_approval_event_id=None,
                idempotency_key=clean_idem,
                payload_hash=p_hash if clean_idem is not None else None,
                note_safe="Operational task created.",
                metadata_json=canonical_json(
                    {
                        "priority": task.priority,
                        "assigned_role": task.assigned_role,
                    }
                ),
                created_at=now,
            )
            tx_db.add(task_evt)
            tx_db.flush()

            self._notifications.notify_task_recipients_in_tx(
                tx_db,
                task=task,
                task_event=task_evt,
                notification_type="TASK_ASSIGNED",
                title=f"New task: {task.title}",
                body_safe=f"An operational task has been assigned: {task.title}.",
                now=now,
                exclude_actor_id=actor.id,
            )
            tx_db.flush()
            return to_task_read(task, now=now)

        return run_locked_write_transaction(
            self._engine, _tx, retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS
        )

    def update_task_status(
        self,
        *,
        actor: CurrentUser,
        task_id: uuid.UUID,
        payload: OperationalTaskStatusUpdateRequest,
        client_ip: str,
        idempotency_key: str | None = None,
    ) -> OperationalTaskRead:
        """Transition status on a standalone OPERATIONAL_TASK with version & idempotency checks."""
        assert_can_access_operational_tasks(actor)
        clean_idem = validate_idempotency_key(idempotency_key)
        note_clean = payload.note.strip() if payload.note else None
        p_hash = hash_idempotency_payload(
            {
                "action": "UPDATE_TASK_STATUS",
                "task_id": str(task_id),
                "status": payload.status.value,
                "expected_version": payload.expected_version,
                "note": note_clean,
            }
        )

        def _tx(tx_db: Session) -> OperationalTaskRead:
            now = utc_now()
            # Lock Step 10: operational_tasks
            task = tx_db.execute(
                with_row_lock(
                    select(OperationalTask).where(OperationalTask.id == task_id),
                    tx_db,
                )
            ).scalar_one_or_none()
            if task is None:
                raise ForbiddenError(
                    "You do not have access to this operational task.",
                    error_code="SCOPE_FORBIDDEN",
                )

            self._guard_approval_projection_mutation(
                actor, task, action_verb="modified"
            )

            if clean_idem is not None:
                prior_evt = tx_db.execute(
                    select(OperationalTaskEvent).where(
                        OperationalTaskEvent.task_id == task_id,
                        OperationalTaskEvent.idempotency_key == clean_idem,
                        OperationalTaskEvent.event_type.in_(_STATUS_EVENT_TYPES),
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
                            "Idempotency-Key reused with different status update payload.",
                            error_code="IDEMPOTENCY_KEY_CONFLICT",
                        )
                    return to_task_read(task, now=now)

            assert_can_update_operational_task_status(
                actor,
                task_type=task.task_type,
                created_by_user_id=task.created_by_user_id,
                assigned_department_id=task.assigned_department_id,
                assigned_user_id=task.assigned_user_id,
                assigned_role=task.assigned_role,
                target_status=payload.status.value,
            )

            if task.version != payload.expected_version:
                raise ConflictError(
                    "Operational task version conflict; reload and retry.",
                    error_code="VERSION_CONFLICT",
                )

            current_status = TaskStatus(task.status)
            if payload.status not in ALLOWED_TASK_TRANSITIONS[current_status]:
                raise ConflictError(
                    f"Cannot transition operational task from {current_status.value} "
                    f"to {payload.status.value}.",
                    error_code="INVALID_TASK_TRANSITION",
                )

            new_version = payload.expected_version + 1
            update_values: dict[str, Any] = {
                "status": payload.status.value,
                "version": new_version,
                "updated_at": now,
            }
            if payload.status == TaskStatus.COMPLETED:
                update_values["resolution_code"] = TaskResolutionCode.MANUAL_COMPLETED.value
                update_values["completed_at"] = now
                update_values["completed_by_user_id"] = actor.id
                ev_type = TaskEventType.COMPLETED.value
                audit_type = "OPERATIONAL_TASK_COMPLETED"
            elif payload.status == TaskStatus.CANCELLED:
                update_values["resolution_code"] = TaskResolutionCode.MANUAL_CANCELLED.value
                update_values["completed_at"] = now
                update_values["completed_by_user_id"] = actor.id
                ev_type = TaskEventType.CANCELLED.value
                audit_type = "OPERATIONAL_TASK_CANCELLED"
            else:
                ev_type = TaskEventType.STATUS_CHANGED.value
                audit_type = "OPERATIONAL_TASK_STATUS_CHANGED"

            res = cast(
                CursorResult[Any],
                tx_db.execute(
                    update(OperationalTask)
                    .where(
                        OperationalTask.id == task_id,
                        OperationalTask.version == payload.expected_version,
                        OperationalTask.status == current_status.value,
                    )
                    .values(**update_values)
                ),
            )
            if res.rowcount != 1:  # pragma: no cover
                raise ConflictError(
                    "Operational task was modified concurrently.",
                    error_code="VERSION_CONFLICT",
                )
            tx_db.expire(task)
            updated_task = tx_db.execute(
                select(OperationalTask).where(OperationalTask.id == task_id)
            ).scalar_one()

            # Lock Step 11 (LAST): audit_chain_state
            audit_entry = AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type=audit_type,
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="operational_task",
                entity_id=str(updated_task.id),
                payload={
                    "from_status": current_status.value,
                    "to_status": payload.status.value,
                    "new_version": new_version,
                    "resolution_code": updated_task.resolution_code,
                },
                ip_address=client_ip,
                created_at=now,
            )

            task_evt = OperationalTaskEvent(
                task_id=updated_task.id,
                event_type=ev_type,
                from_status=current_status.value,
                to_status=payload.status.value,
                from_department_id=updated_task.assigned_department_id,
                to_department_id=updated_task.assigned_department_id,
                from_user_id=updated_task.assigned_user_id,
                to_user_id=updated_task.assigned_user_id,
                actor_id=actor.id,
                actor_role=actor.role.value,
                audit_log_id=audit_entry.id,
                source_approval_event_id=None,
                idempotency_key=clean_idem,
                payload_hash=p_hash if clean_idem is not None else None,
                note_safe=note_clean,
                metadata_json=canonical_json(
                    {
                        "new_version": new_version,
                        "resolution_code": updated_task.resolution_code,
                    }
                ),
                created_at=now,
            )
            tx_db.add(task_evt)
            tx_db.flush()

            if payload.status in {TaskStatus.COMPLETED, TaskStatus.CANCELLED}:
                recipients: list[uuid.UUID] = [updated_task.created_by_user_id]
                if updated_task.assigned_user_id is not None:
                    recipients.append(updated_task.assigned_user_id)
                self._notifications.notify_task_recipients_in_tx(
                    tx_db,
                    task=updated_task,
                    task_event=task_evt,
                    notification_type=f"TASK_{payload.status.value}",
                    title=f"Task {payload.status.value.lower()}: {updated_task.title}",
                    body_safe=(
                        f"Operational task '{updated_task.title}' is now "
                        f"{payload.status.value}."
                    ),
                    now=now,
                    exclude_actor_id=actor.id,
                    explicit_recipient_ids=recipients,
                )
                tx_db.flush()

            return to_task_read(updated_task, now=now)

        return run_locked_write_transaction(
            self._engine, _tx, retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS
        )

    def assign_task(
        self,
        *,
        actor: CurrentUser,
        task_id: uuid.UUID,
        payload: OperationalTaskAssignRequest,
        client_ip: str,
        idempotency_key: str | None = None,
    ) -> OperationalTaskRead:
        """Assign or reassign a standalone task within its current assigned department."""
        assert_can_access_operational_tasks(actor)
        clean_idem = validate_idempotency_key(idempotency_key)
        note_clean = payload.note.strip() if payload.note else None
        p_hash = hash_idempotency_payload(
            {
                "action": "ASSIGN_TASK",
                "task_id": str(task_id),
                "assigned_user_id": (
                    str(payload.assigned_user_id)
                    if payload.assigned_user_id is not None
                    else None
                ),
                "assigned_role": (
                    payload.assigned_role.value
                    if payload.assigned_role is not None
                    else None
                ),
                "expected_version": payload.expected_version,
                "note": note_clean,
            }
        )

        def _tx(tx_db: Session) -> OperationalTaskRead:
            now = utc_now()
            task = tx_db.execute(
                with_row_lock(
                    select(OperationalTask).where(OperationalTask.id == task_id),
                    tx_db,
                )
            ).scalar_one_or_none()
            if task is None:
                raise ForbiddenError(
                    "You do not have access to this operational task.",
                    error_code="SCOPE_FORBIDDEN",
                )

            self._guard_approval_projection_mutation(
                actor, task, action_verb="assigned or handed off"
            )

            if clean_idem is not None:
                prior_evt = tx_db.execute(
                    select(OperationalTaskEvent).where(
                        OperationalTaskEvent.task_id == task_id,
                        OperationalTaskEvent.event_type == TaskEventType.ASSIGNED.value,
                        OperationalTaskEvent.idempotency_key == clean_idem,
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
                            "Idempotency-Key reused with different assignment payload.",
                            error_code="IDEMPOTENCY_KEY_CONFLICT",
                        )
                    return to_task_read(task, now=now)

            assert_can_assign_or_handoff_operational_task(
                actor,
                task_type=task.task_type,
                current_assigned_department_id=task.assigned_department_id,
                current_assigned_role=task.assigned_role,
                target_department_id=task.assigned_department_id,
                target_user_id=payload.assigned_user_id,
                target_role=payload.assigned_role,
            )

            if task.status in TERMINAL_TASK_STATUSES:
                raise ConflictError(
                    "Cannot assign a completed or cancelled operational task.",
                    error_code="TASK_ALREADY_CLOSED",
                )
            if task.version != payload.expected_version:
                raise ConflictError(
                    "Operational task version conflict; reload and retry.",
                    error_code="VERSION_CONFLICT",
                )

            self._validate_target_department_and_assignee(
                tx_db,
                department_id=task.assigned_department_id,
                assigned_user_id=payload.assigned_user_id,
            )

            prev_user_id = task.assigned_user_id
            prev_role = task.assigned_role
            new_role = (
                payload.assigned_role.value
                if payload.assigned_role is not None
                else None
            )
            new_version = payload.expected_version + 1
            res = cast(
                CursorResult[Any],
                tx_db.execute(
                    update(OperationalTask)
                    .where(
                        OperationalTask.id == task_id,
                        OperationalTask.version == payload.expected_version,
                    )
                    .values(
                        assigned_user_id=payload.assigned_user_id,
                        assigned_role=new_role,
                        version=new_version,
                        updated_at=now,
                    )
                ),
            )
            if res.rowcount != 1:  # pragma: no cover
                raise ConflictError(
                    "Operational task was modified concurrently.",
                    error_code="VERSION_CONFLICT",
                )
            tx_db.expire(task)
            updated_task = tx_db.execute(
                select(OperationalTask).where(OperationalTask.id == task_id)
            ).scalar_one()

            audit_entry = AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="OPERATIONAL_TASK_ASSIGNED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="operational_task",
                entity_id=str(updated_task.id),
                payload={
                    "from_user_id": str(prev_user_id) if prev_user_id else None,
                    "to_user_id": (
                        str(updated_task.assigned_user_id)
                        if updated_task.assigned_user_id
                        else None
                    ),
                    "from_role": prev_role,
                    "to_role": updated_task.assigned_role,
                    "new_version": new_version,
                },
                ip_address=client_ip,
                created_at=now,
            )

            task_evt = OperationalTaskEvent(
                task_id=updated_task.id,
                event_type=TaskEventType.ASSIGNED.value,
                from_status=updated_task.status,
                to_status=updated_task.status,
                from_department_id=updated_task.assigned_department_id,
                to_department_id=updated_task.assigned_department_id,
                from_user_id=prev_user_id,
                to_user_id=updated_task.assigned_user_id,
                actor_id=actor.id,
                actor_role=actor.role.value,
                audit_log_id=audit_entry.id,
                source_approval_event_id=None,
                idempotency_key=clean_idem,
                payload_hash=p_hash if clean_idem is not None else None,
                note_safe=note_clean,
                metadata_json=canonical_json(
                    {
                        "from_role": prev_role,
                        "to_role": updated_task.assigned_role,
                        "new_version": new_version,
                    }
                ),
                created_at=now,
            )
            tx_db.add(task_evt)
            tx_db.flush()

            self._notifications.notify_task_recipients_in_tx(
                tx_db,
                task=updated_task,
                task_event=task_evt,
                notification_type="TASK_ASSIGNED",
                title=f"Task assigned: {updated_task.title}",
                body_safe=f"You have been assigned operational task '{updated_task.title}'.",
                now=now,
                exclude_actor_id=actor.id,
            )
            tx_db.flush()
            return to_task_read(updated_task, now=now)

        return run_locked_write_transaction(
            self._engine, _tx, retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS
        )

    def handoff_task(
        self,
        *,
        actor: CurrentUser,
        task_id: uuid.UUID,
        payload: OperationalTaskHandoffRequest,
        client_ip: str,
        idempotency_key: str | None = None,
    ) -> OperationalTaskRead:
        """Hand off a standalone operational task to another department with full audit trail."""
        assert_can_access_operational_tasks(actor)
        clean_idem = validate_idempotency_key(idempotency_key)
        p_hash = hash_idempotency_payload(
            {
                "action": "HANDOFF_TASK",
                "task_id": str(task_id),
                "target_department_id": str(payload.target_department_id),
                "assigned_user_id": (
                    str(payload.assigned_user_id)
                    if payload.assigned_user_id is not None
                    else None
                ),
                "assigned_role": (
                    payload.assigned_role.value
                    if payload.assigned_role is not None
                    else None
                ),
                "expected_version": payload.expected_version,
                "reason": payload.reason,
            }
        )

        def _tx(tx_db: Session) -> OperationalTaskRead:
            now = utc_now()
            task = tx_db.execute(
                with_row_lock(
                    select(OperationalTask).where(OperationalTask.id == task_id),
                    tx_db,
                )
            ).scalar_one_or_none()
            if task is None:
                raise ForbiddenError(
                    "You do not have access to this operational task.",
                    error_code="SCOPE_FORBIDDEN",
                )

            self._guard_approval_projection_mutation(
                actor, task, action_verb="assigned or handed off"
            )

            if clean_idem is not None:
                prior_evt = tx_db.execute(
                    select(OperationalTaskEvent).where(
                        OperationalTaskEvent.task_id == task_id,
                        OperationalTaskEvent.event_type == TaskEventType.HANDED_OFF.value,
                        OperationalTaskEvent.idempotency_key == clean_idem,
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
                            "Idempotency-Key reused with different handoff payload.",
                            error_code="IDEMPOTENCY_KEY_CONFLICT",
                        )
                    return to_task_read(task, now=now)

            assert_can_assign_or_handoff_operational_task(
                actor,
                task_type=task.task_type,
                current_assigned_department_id=task.assigned_department_id,
                current_assigned_role=task.assigned_role,
                target_department_id=payload.target_department_id,
                target_user_id=payload.assigned_user_id,
                target_role=payload.assigned_role,
            )

            if task.status in TERMINAL_TASK_STATUSES:
                raise ConflictError(
                    "Cannot hand off a completed or cancelled operational task.",
                    error_code="TASK_ALREADY_CLOSED",
                )
            if task.version != payload.expected_version:
                raise ConflictError(
                    "Operational task version conflict; reload and retry.",
                    error_code="VERSION_CONFLICT",
                )
            if payload.target_department_id == task.assigned_department_id:
                raise ConflictError(
                    "Handoff target department must differ from the current department; "
                    "use assign_task for intra-department assignment.",
                    error_code="SAME_DEPARTMENT_HANDOFF",
                )

            self._validate_target_department_and_assignee(
                tx_db,
                department_id=payload.target_department_id,
                assigned_user_id=payload.assigned_user_id,
            )

            prev_dept_id = task.assigned_department_id
            prev_user_id = task.assigned_user_id
            prev_role = task.assigned_role
            new_role = (
                payload.assigned_role.value
                if payload.assigned_role is not None
                else None
            )
            new_version = payload.expected_version + 1
            res = cast(
                CursorResult[Any],
                tx_db.execute(
                    update(OperationalTask)
                    .where(
                        OperationalTask.id == task_id,
                        OperationalTask.version == payload.expected_version,
                    )
                    .values(
                        assigned_department_id=payload.target_department_id,
                        assigned_user_id=payload.assigned_user_id,
                        assigned_role=new_role,
                        version=new_version,
                        updated_at=now,
                    )
                ),
            )
            if res.rowcount != 1:  # pragma: no cover
                raise ConflictError(
                    "Operational task was modified concurrently.",
                    error_code="VERSION_CONFLICT",
                )
            tx_db.expire(task)
            updated_task = tx_db.execute(
                select(OperationalTask).where(OperationalTask.id == task_id)
            ).scalar_one()

            audit_entry = AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="OPERATIONAL_TASK_HANDED_OFF",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="operational_task",
                entity_id=str(updated_task.id),
                payload={
                    "from_department_id": str(prev_dept_id),
                    "to_department_id": str(updated_task.assigned_department_id),
                    "from_user_id": str(prev_user_id) if prev_user_id else None,
                    "to_user_id": (
                        str(updated_task.assigned_user_id)
                        if updated_task.assigned_user_id
                        else None
                    ),
                    "from_role": prev_role,
                    "to_role": updated_task.assigned_role,
                    "new_version": new_version,
                },
                ip_address=client_ip,
                created_at=now,
            )

            task_evt = OperationalTaskEvent(
                task_id=updated_task.id,
                event_type=TaskEventType.HANDED_OFF.value,
                from_status=updated_task.status,
                to_status=updated_task.status,
                from_department_id=prev_dept_id,
                to_department_id=updated_task.assigned_department_id,
                from_user_id=prev_user_id,
                to_user_id=updated_task.assigned_user_id,
                actor_id=actor.id,
                actor_role=actor.role.value,
                audit_log_id=audit_entry.id,
                source_approval_event_id=None,
                idempotency_key=clean_idem,
                payload_hash=p_hash if clean_idem is not None else None,
                note_safe=payload.reason,
                metadata_json=canonical_json(
                    {
                        "from_role": prev_role,
                        "to_role": updated_task.assigned_role,
                        "new_version": new_version,
                    }
                ),
                created_at=now,
            )
            tx_db.add(task_evt)
            tx_db.flush()

            self._notifications.notify_task_recipients_in_tx(
                tx_db,
                task=updated_task,
                task_event=task_evt,
                notification_type="TASK_HANDED_OFF",
                title=f"Task handed off: {updated_task.title}",
                body_safe=f"Operational task '{updated_task.title}' was handed off to your queue.",
                now=now,
                exclude_actor_id=actor.id,
            )
            tx_db.flush()
            return to_task_read(updated_task, now=now)

        return run_locked_write_transaction(
            self._engine, _tx, retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS
        )

    def update_task_assignment(
        self,
        *,
        actor: CurrentUser,
        task_id: uuid.UUID,
        payload: OperationalTaskAssignmentUpdateRequest,
        client_ip: str,
        idempotency_key: str | None = None,
    ) -> OperationalTaskRead:
        """Dispatch unified assignment/handoff payload to assign_task or handoff_task."""
        if payload.target_department_id is not None:
            return self.handoff_task(
                actor=actor,
                task_id=task_id,
                payload=OperationalTaskHandoffRequest(
                    target_department_id=payload.target_department_id,
                    assigned_user_id=payload.assigned_user_id,
                    assigned_role=payload.assigned_role,
                    expected_version=payload.expected_version,
                    reason=(payload.reason or payload.note or "").strip(),
                ),
                client_ip=client_ip,
                idempotency_key=idempotency_key,
            )
        return self.assign_task(
            actor=actor,
            task_id=task_id,
            payload=OperationalTaskAssignRequest(
                assigned_user_id=payload.assigned_user_id,
                assigned_role=payload.assigned_role,
                expected_version=payload.expected_version,
                note=payload.note if payload.note is not None else payload.reason,
            ),
            client_ip=client_ip,
            idempotency_key=idempotency_key,
        )

    # ------------------------------------------------------------------
    # Read Operations (Strict RBAC, Department Isolation, and SoD)
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_procurement_sod_context(
        db: Session,
        *,
        actor: CurrentUser,
        task: OperationalTask,
    ) -> tuple[uuid.UUID | None, bool]:
        if task.task_type != TaskType.PROCUREMENT_APPROVAL.value:
            return None, False
        if task.approval_step_id is None or task.purchase_request_id is None:
            return None, False
        row = db.execute(
            select(PurchaseRequest.requester_id, ApprovalStep.workflow_id)
            .join(ApprovalStep, ApprovalStep.request_id == PurchaseRequest.id)
            .where(ApprovalStep.id == task.approval_step_id)
        ).first()
        if row is None:
            return None, False
        requester_id: uuid.UUID = row[0]
        workflow_id: uuid.UUID = row[1]
        already_decided = (
            db.execute(
                select(ApprovalDecision.id).where(
                    ApprovalDecision.workflow_id == workflow_id,
                    ApprovalDecision.decided_by == actor.id,
                )
            ).scalar_one_or_none()
            is not None
        )
        return requester_id, already_decided

    @staticmethod
    def _resolve_leave_sod_context(
        db: Session,
        *,
        actor: CurrentUser,
        task: OperationalTask,
    ) -> tuple[uuid.UUID | None, bool]:
        if task.task_type != TaskType.LEAVE_APPROVAL.value or task.leave_request_id is None:
            return None, False
        emp_id = db.execute(
            select(LeaveRequest.employee_user_id).where(
                LeaveRequest.id == task.leave_request_id
            )
        ).scalar_one_or_none()
        if emp_id is None:
            return None, False
        already_decided = (
            db.execute(
                select(LeaveApprovalEvent.id)
                .where(
                    LeaveApprovalEvent.leave_request_id == task.leave_request_id,
                    LeaveApprovalEvent.actor_id == actor.id,
                    LeaveApprovalEvent.event_type
                    == LeaveApprovalEventType.MANAGER_APPROVED.value,
                )
                .limit(1)
            ).scalar_one_or_none()
            is not None
        )
        return emp_id, already_decided

    @classmethod
    def get_task(
        cls,
        db: Session,
        *,
        actor: CurrentUser,
        task_id: uuid.UUID,
    ) -> OperationalTaskRead:
        """Read a single task after strict least-privilege, department, and SoD checks."""
        assert_can_access_operational_tasks(actor)
        task = db.execute(
            select(OperationalTask).where(OperationalTask.id == task_id)
        ).scalar_one_or_none()
        if task is None:
            raise ForbiddenError(
                "You do not have access to this operational task.",
                error_code="SCOPE_FORBIDDEN",
            )
        req_id, already_decided = cls._resolve_procurement_sod_context(
            db, actor=actor, task=task
        )
        leave_emp_id, already_decided_leave = cls._resolve_leave_sod_context(
            db, actor=actor, task=task
        )
        assert_can_view_operational_task(
            actor,
            task_type=task.task_type,
            task_status=task.status,
            created_by_user_id=task.created_by_user_id,
            completed_by_user_id=task.completed_by_user_id,
            origin_department_id=task.origin_department_id,
            assigned_department_id=task.assigned_department_id,
            assigned_user_id=task.assigned_user_id,
            assigned_role=task.assigned_role,
            procurement_requester_id=req_id,
            actor_already_decided_workflow=already_decided,
            leave_employee_user_id=leave_emp_id,
            actor_already_decided_leave=already_decided_leave,
        )
        return to_task_read(task)

    @classmethod
    def list_task_events(
        cls,
        db: Session,
        *,
        actor: CurrentUser,
        task_id: uuid.UUID,
    ) -> list[OperationalTaskEventRead]:
        """List immutable timeline events for a task the actor is authorized to view."""
        cls.get_task(db, actor=actor, task_id=task_id)
        events = list(
            db.execute(
                select(OperationalTaskEvent)
                .where(OperationalTaskEvent.task_id == task_id)
                .order_by(OperationalTaskEvent.created_at.asc())
            )
            .scalars()
            .all()
        )
        return [to_task_event_read(ev) for ev in events]

    @staticmethod
    def list_tasks(
        db: Session,
        *,
        actor: CurrentUser,
        status: TaskStatus | None = None,
        priority: TaskPriority | None = None,
        task_type: TaskType | None = None,
        assigned_user_id: uuid.UUID | None = None,
        department_id: uuid.UUID | None = None,
        overdue_only: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> list[OperationalTaskRead]:
        """List tasks strictly scoped to the actor's role, department, ownership, and SoD."""
        assert_can_access_operational_tasks(actor)
        now = utc_now()

        if (
            department_id is not None
            and actor.role in {Role.EMPLOYEE, Role.DEPARTMENT_MANAGER}
            and department_id != actor.department_id
        ):
            raise ForbiddenError(
                "You cannot list operational tasks for another department.",
                error_code="SCOPE_FORBIDDEN",
            )

        if (
            assigned_user_id is not None
            and actor.role == Role.EMPLOYEE
            and assigned_user_id != actor.id
        ):
            raise ForbiddenError(
                "Employees can only filter operational tasks assigned to themselves.",
                error_code="SCOPE_FORBIDDEN",
            )

        already_acted_workflows = select(ApprovalDecision.workflow_id).where(
            ApprovalDecision.decided_by == actor.id
        )
        sod_excluded_steps = (
            select(ApprovalStep.id)
            .join(PurchaseRequest, ApprovalStep.request_id == PurchaseRequest.id)
            .where(
                or_(
                    PurchaseRequest.requester_id == actor.id,
                    ApprovalStep.workflow_id.in_(already_acted_workflows),
                )
            )
        )

        already_acted_leaves = select(LeaveApprovalEvent.leave_request_id).where(
            LeaveApprovalEvent.actor_id == actor.id,
            LeaveApprovalEvent.event_type
            == LeaveApprovalEventType.MANAGER_APPROVED.value,
        )
        sod_excluded_leaves = select(LeaveRequest.id).where(
            or_(
                LeaveRequest.employee_user_id == actor.id,
                LeaveRequest.id.in_(already_acted_leaves),
            )
        )

        stmt = select(OperationalTask)

        if actor.role == Role.EMPLOYEE:
            stmt = stmt.where(
                OperationalTask.task_type == TaskType.OPERATIONAL_TASK.value,
                or_(
                    OperationalTask.created_by_user_id == actor.id,
                    OperationalTask.assigned_user_id == actor.id,
                    and_(
                        OperationalTask.assigned_user_id.is_(None),
                        OperationalTask.assigned_role == Role.EMPLOYEE.value,
                        OperationalTask.assigned_department_id == actor.department_id,
                    ),
                ),
            )
        elif actor.role == Role.DEPARTMENT_MANAGER:
            approval_vis = and_(
                OperationalTask.task_type == TaskType.PROCUREMENT_APPROVAL.value,
                OperationalTask.assigned_role == Role.DEPARTMENT_MANAGER.value,
                OperationalTask.assigned_department_id == actor.department_id,
                or_(
                    and_(
                        OperationalTask.status.in_(tuple(TERMINAL_TASK_STATUSES)),
                        OperationalTask.completed_by_user_id == actor.id,
                    ),
                    ~OperationalTask.approval_step_id.in_(sod_excluded_steps),
                ),
            )
            leave_vis = and_(
                OperationalTask.task_type == TaskType.LEAVE_APPROVAL.value,
                OperationalTask.assigned_role == Role.DEPARTMENT_MANAGER.value,
                or_(
                    OperationalTask.assigned_user_id == actor.id,
                    and_(
                        OperationalTask.assigned_user_id.is_(None),
                        OperationalTask.assigned_department_id == actor.department_id,
                    ),
                ),
                or_(
                    and_(
                        OperationalTask.status.in_(tuple(TERMINAL_TASK_STATUSES)),
                        OperationalTask.completed_by_user_id == actor.id,
                    ),
                    ~OperationalTask.leave_request_id.in_(sod_excluded_leaves),
                ),
            )
            ops_vis = and_(
                OperationalTask.task_type == TaskType.OPERATIONAL_TASK.value,
                or_(
                    OperationalTask.assigned_department_id == actor.department_id,
                    OperationalTask.origin_department_id == actor.department_id,
                    OperationalTask.created_by_user_id == actor.id,
                    OperationalTask.assigned_user_id == actor.id,
                ),
            )
            stmt = stmt.where(or_(approval_vis, leave_vis, ops_vis))
        elif actor.role in {Role.PROCUREMENT_OFFICER, Role.FINANCE_OFFICER}:
            # procurement_officer / finance_officer
            approval_vis = and_(
                OperationalTask.task_type == TaskType.PROCUREMENT_APPROVAL.value,
                OperationalTask.assigned_role == actor.role.value,
                or_(
                    and_(
                        OperationalTask.status.in_(tuple(TERMINAL_TASK_STATUSES)),
                        OperationalTask.completed_by_user_id == actor.id,
                    ),
                    ~OperationalTask.approval_step_id.in_(sod_excluded_steps),
                ),
            )
            ops_vis = and_(
                OperationalTask.task_type == TaskType.OPERATIONAL_TASK.value,
                or_(
                    OperationalTask.assigned_department_id == actor.department_id,
                    OperationalTask.origin_department_id == actor.department_id,
                    OperationalTask.created_by_user_id == actor.id,
                    OperationalTask.assigned_user_id == actor.id,
                    OperationalTask.assigned_role == actor.role.value,
                ),
            )
            stmt = stmt.where(or_(approval_vis, ops_vis))
        elif actor.role == Role.HR_OFFICER:
            hr_leave_vis = and_(
                OperationalTask.task_type == TaskType.LEAVE_APPROVAL.value,
                OperationalTask.assigned_role == Role.HR_OFFICER.value,
                or_(
                    and_(
                        OperationalTask.status.in_(tuple(TERMINAL_TASK_STATUSES)),
                        OperationalTask.completed_by_user_id == actor.id,
                    ),
                    ~OperationalTask.leave_request_id.in_(sod_excluded_leaves),
                ),
            )
            hr_ops_vis = and_(
                OperationalTask.task_type == TaskType.OPERATIONAL_TASK.value,
                or_(
                    OperationalTask.created_by_user_id == actor.id,
                    OperationalTask.assigned_user_id == actor.id,
                ),
            )
            stmt = stmt.where(or_(hr_leave_vis, hr_ops_vis))
        else:  # pragma: no cover
            raise ForbiddenError(
                "You do not have access to operational tasks.",
                error_code="INSUFFICIENT_ROLE",
            )

        if status is not None:
            stmt = stmt.where(OperationalTask.status == status.value)
        if priority is not None:
            stmt = stmt.where(OperationalTask.priority == priority.value)
        if task_type is not None:
            stmt = stmt.where(OperationalTask.task_type == task_type.value)
        if assigned_user_id is not None:
            stmt = stmt.where(OperationalTask.assigned_user_id == assigned_user_id)
        if department_id is not None:
            stmt = stmt.where(
                or_(
                    OperationalTask.assigned_department_id == department_id,
                    OperationalTask.origin_department_id == department_id,
                )
            )
        if overdue_only:
            stmt = stmt.where(
                OperationalTask.status.in_(tuple(ACTIVE_TASK_STATUSES)),
                OperationalTask.due_at.is_not(None),
                OperationalTask.due_at < now,
            )

        stmt = (
            stmt.order_by(
                OperationalTask.created_at.desc(),
                OperationalTask.id.asc(),
            )
            .offset(offset)
            .limit(limit)
        )
        rows = list(db.execute(stmt).scalars().all())
        return [to_task_read(row, now=now) for row in rows]
