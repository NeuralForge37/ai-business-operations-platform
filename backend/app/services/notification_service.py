"""Generalized transaction-safe in-app notification service with DB deduplication."""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import datetime

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.core.authorization import CurrentUser
from app.core.config import Settings
from app.core.database import run_locked_write_transaction, with_row_lock
from app.core.exceptions import ForbiddenError, ValidationDomainError
from app.core.types import utc_now
from app.models.approval import (
    ApprovalDecision,
    ApprovalStep,
    Notification,
    NotificationSourceDomain,
)
from app.models.hr import LeaveRequest
from app.models.procurement import PurchaseRequest
from app.models.task import OperationalTask, OperationalTaskEvent
from app.models.user import Role, User


class NotificationService:
    """Creates deduplicated in-transaction notifications and serves per-user inbox reads."""

    def __init__(self, *, settings: Settings, engine: Engine) -> None:
        self._settings = settings
        self._engine = engine

    @staticmethod
    def create_in_tx(
        tx_db: Session,
        *,
        recipient_user_ids: Iterable[uuid.UUID],
        source_domain: NotificationSourceDomain,
        notification_type: str,
        title: str,
        body_safe: str,
        now: datetime,
        request_id: uuid.UUID | None = None,
        event_id: uuid.UUID | None = None,
        task_id: uuid.UUID | None = None,
        task_event_id: uuid.UUID | None = None,
        dedup_key: str | None = None,
    ) -> list[Notification]:
        """Insert deduplicated notifications inside an active write transaction."""
        has_procurement_anchor = request_id is not None and event_id is not None
        has_task_anchor = task_id is not None and task_event_id is not None
        if not (has_procurement_anchor or has_task_anchor):
            raise ValidationDomainError(
                "Notification must reference either a procurement event or a task event.",
                error_code="INVALID_NOTIFICATION_ANCHOR",
            )

        unique_recipients: list[uuid.UUID] = []
        seen: set[uuid.UUID] = set()
        for uid in recipient_user_ids:
            if uid not in seen:
                seen.add(uid)
                unique_recipients.append(uid)

        if not unique_recipients:
            return []

        clean_dedup = dedup_key[:128] if dedup_key is not None else None
        existing_recipients: set[uuid.UUID] = set()
        if clean_dedup is not None:
            existing_recipients = set(
                tx_db.execute(
                    select(Notification.recipient_user_id).where(
                        Notification.recipient_user_id.in_(unique_recipients),
                        Notification.dedup_key == clean_dedup,
                    )
                )
                .scalars()
                .all()
            )

        created: list[Notification] = []
        clean_title = title.strip()[:200]
        clean_body = body_safe.strip()
        for uid in unique_recipients:
            if uid in existing_recipients:
                continue
            row = Notification(
                recipient_user_id=uid,
                source_domain=source_domain.value,
                request_id=request_id,
                event_id=event_id,
                task_id=task_id,
                task_event_id=task_event_id,
                dedup_key=clean_dedup,
                notification_type=notification_type,
                title=clean_title,
                body_safe=clean_body,
                is_read=False,
                created_at=now,
            )
            tx_db.add(row)
            created.append(row)
        return created

    @classmethod
    def notify_procurement_step_approvers_in_tx(
        cls,
        tx_db: Session,
        *,
        req: PurchaseRequest,
        step: ApprovalStep,
        event_id: uuid.UUID,
        now: datetime,
        task_id: uuid.UUID | None = None,
        task_event_id: uuid.UUID | None = None,
    ) -> list[Notification]:
        """Notify all SoD-eligible active approvers for a newly PENDING approval step."""
        stmt = select(User.id).where(
            User.is_active.is_(True),
            User.role == step.required_role,
            User.id != req.requester_id,
        )
        if step.required_role == Role.DEPARTMENT_MANAGER.value:
            stmt = stmt.where(User.department_id == step.target_department_id)
        prior_ids = set(
            tx_db.execute(
                select(ApprovalDecision.decided_by).where(
                    ApprovalDecision.workflow_id == step.workflow_id
                )
            )
            .scalars()
            .all()
        )
        recipient_ids = [
            uid for uid in tx_db.execute(stmt).scalars().all() if uid not in prior_ids
        ]
        return cls.create_in_tx(
            tx_db,
            recipient_user_ids=recipient_ids,
            source_domain=NotificationSourceDomain.PROCUREMENT_APPROVAL,
            request_id=req.id,
            event_id=event_id,
            task_id=task_id,
            task_event_id=task_event_id,
            dedup_key=f"approval_event:{event_id}:APPROVAL_STEP_ASSIGNED",
            notification_type="APPROVAL_STEP_ASSIGNED",
            title=f"Approval required: {req.request_number}",
            body_safe=(
                f"Purchase request {req.request_number} awaits your "
                f"{step.required_role} review (step {step.step_order})."
            ),
            now=now,
        )

    @classmethod
    def notify_procurement_requester_in_tx(
        cls,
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
    ) -> list[Notification]:
        """Notify the purchase request owner on approval, rejection, revision, or cancel."""
        return cls.create_in_tx(
            tx_db,
            recipient_user_ids=(req.requester_id,),
            source_domain=NotificationSourceDomain.PROCUREMENT_APPROVAL,
            request_id=req.id,
            event_id=event_id,
            task_id=task_id,
            task_event_id=task_event_id,
            dedup_key=f"approval_event:{event_id}:{notification_type}",
            notification_type=notification_type,
            title=title,
            body_safe=body_safe,
            now=now,
        )

    @classmethod
    def notify_task_recipients_in_tx(
        cls,
        tx_db: Session,
        *,
        task: OperationalTask,
        task_event: OperationalTaskEvent,
        notification_type: str,
        title: str,
        body_safe: str,
        now: datetime,
        exclude_actor_id: uuid.UUID | None = None,
        explicit_recipient_ids: Iterable[uuid.UUID] | None = None,
    ) -> list[Notification]:
        """Resolve active recipients for a standalone OPERATIONAL_TASK event and notify."""
        recipient_ids: list[uuid.UUID] = []
        if explicit_recipient_ids is not None:
            cand_ids = list(explicit_recipient_ids)
            if cand_ids:
                active_ids = set(
                    tx_db.execute(
                        select(User.id).where(
                            User.id.in_(cand_ids),
                            User.is_active.is_(True),
                            User.role != Role.SYSTEM_ADMIN.value,
                        )
                    )
                    .scalars()
                    .all()
                )
                recipient_ids = [uid for uid in cand_ids if uid in active_ids]
        elif task.assigned_user_id is not None:
            active_uid = tx_db.execute(
                select(User.id).where(
                    User.id == task.assigned_user_id,
                    User.is_active.is_(True),
                    User.role != Role.SYSTEM_ADMIN.value,
                )
            ).scalar_one_or_none()
            if active_uid is not None:
                recipient_ids = [active_uid]
        elif task.assigned_role is not None:
            stmt = select(User.id).where(
                User.is_active.is_(True),
                User.role == task.assigned_role,
                User.role != Role.SYSTEM_ADMIN.value,
            )
            if task.assigned_role in {
                Role.EMPLOYEE.value,
                Role.DEPARTMENT_MANAGER.value,
            }:
                stmt = stmt.where(User.department_id == task.assigned_department_id)
            recipient_ids = list(tx_db.execute(stmt).scalars().all())
        else:
            # Unassigned department queue -> notify active department managers of target dept
            recipient_ids = list(
                tx_db.execute(
                    select(User.id).where(
                        User.is_active.is_(True),
                        User.role == Role.DEPARTMENT_MANAGER.value,
                        User.department_id == task.assigned_department_id,
                    )
                )
                .scalars()
                .all()
            )

        if exclude_actor_id is not None:
            recipient_ids = [uid for uid in recipient_ids if uid != exclude_actor_id]

        return cls.create_in_tx(
            tx_db,
            recipient_user_ids=recipient_ids,
            source_domain=NotificationSourceDomain.OPERATIONAL_TASK,
            request_id=None,
            event_id=None,
            task_id=task.id,
            task_event_id=task_event.id,
            dedup_key=f"task_event:{task_event.id}:{notification_type}",
            notification_type=notification_type,
            title=title,
            body_safe=body_safe,
            now=now,
        )

    @classmethod
    def notify_leave_approvers_in_tx(
        cls,
        tx_db: Session,
        *,
        leave_request: LeaveRequest,
        task: OperationalTask,
        task_event: OperationalTaskEvent,
        leave_event_id: uuid.UUID,
        now: datetime,
        excluded_actor_ids: Iterable[uuid.UUID] = (),
    ) -> list[Notification]:
        """Notify SoD-eligible active approvers for a newly pending leave approval step."""
        excluded = set(excluded_actor_ids)
        excluded.add(leave_request.employee_user_id)

        recipient_ids: list[uuid.UUID] = []
        if task.assigned_user_id is not None:
            active_uid = tx_db.execute(
                select(User.id).where(
                    User.id == task.assigned_user_id,
                    User.is_active.is_(True),
                    User.role != Role.SYSTEM_ADMIN.value,
                )
            ).scalar_one_or_none()
            if active_uid is not None and active_uid not in excluded:
                recipient_ids = [active_uid]
        elif task.assigned_role is not None:
            stmt = select(User.id).where(
                User.is_active.is_(True),
                User.role == task.assigned_role,
                User.role != Role.SYSTEM_ADMIN.value,
            )
            if task.assigned_role == Role.DEPARTMENT_MANAGER.value:
                stmt = stmt.where(User.department_id == task.assigned_department_id)
            recipient_ids = [
                uid
                for uid in tx_db.execute(stmt).scalars().all()
                if uid not in excluded
            ]

        return cls.create_in_tx(
            tx_db,
            recipient_user_ids=recipient_ids,
            source_domain=NotificationSourceDomain.HR_LEAVE,
            request_id=None,
            event_id=None,
            task_id=task.id,
            task_event_id=task_event.id,
            dedup_key=f"leave_event:{leave_event_id}:LEAVE_APPROVAL_ASSIGNED",
            notification_type="LEAVE_APPROVAL_ASSIGNED",
            title=f"Leave approval required: {leave_request.request_number}",
            body_safe=(
                f"Leave request {leave_request.request_number} "
                f"({leave_request.start_date.isoformat()} to "
                f"{leave_request.end_date.isoformat()}, "
                f"{leave_request.requested_days} working days) awaits your "
                f"{task.assigned_role} review."
            ),
            now=now,
        )

    @classmethod
    def notify_leave_participants_in_tx(
        cls,
        tx_db: Session,
        *,
        recipient_user_ids: Iterable[uuid.UUID],
        task_id: uuid.UUID,
        task_event_id: uuid.UUID,
        leave_event_id: uuid.UUID,
        notification_type: str,
        title: str,
        body_safe: str,
        now: datetime,
        exclude_actor_id: uuid.UUID | None = None,
    ) -> list[Notification]:
        """Notify active non-admin leave participants anchored to the synced task event."""
        cand_ids = [
            uid for uid in recipient_user_ids if exclude_actor_id is None or uid != exclude_actor_id
        ]
        if not cand_ids:
            return []
        active_ids = set(
            tx_db.execute(
                select(User.id).where(
                    User.id.in_(cand_ids),
                    User.is_active.is_(True),
                    User.role != Role.SYSTEM_ADMIN.value,
                )
            )
            .scalars()
            .all()
        )
        recipients = [uid for uid in cand_ids if uid in active_ids]
        return cls.create_in_tx(
            tx_db,
            recipient_user_ids=recipients,
            source_domain=NotificationSourceDomain.HR_LEAVE,
            request_id=None,
            event_id=None,
            task_id=task_id,
            task_event_id=task_event_id,
            dedup_key=f"leave_event:{leave_event_id}:{notification_type}",
            notification_type=notification_type,
            title=title,
            body_safe=body_safe,
            now=now,
        )

    @staticmethod
    def list_notifications(
        db: Session,
        *,
        actor: CurrentUser,
        unread_only: bool = False,
        source_domain: NotificationSourceDomain | None = None,
        limit: int = 50,
    ) -> list[Notification]:
        """List notifications belonging strictly to the authenticated recipient."""
        stmt = (
            select(Notification)
            .where(Notification.recipient_user_id == actor.id)
            .order_by(Notification.created_at.desc())
            .limit(limit)
        )
        if unread_only:
            stmt = stmt.where(Notification.is_read.is_(False))
        if source_domain is not None:
            stmt = stmt.where(Notification.source_domain == source_domain.value)
        return list(db.execute(stmt).scalars().all())

    def mark_notification_read(
        self,
        *,
        actor: CurrentUser,
        notification_id: uuid.UUID,
    ) -> Notification:
        """Mark a single notification as read after strict recipient ownership check."""

        def _tx(tx_db: Session) -> Notification:
            notif = tx_db.execute(
                with_row_lock(
                    select(Notification).where(Notification.id == notification_id),
                    tx_db,
                )
            ).scalar_one_or_none()
            if notif is None:
                raise ForbiddenError(
                    "You do not have access to this notification.",
                    error_code="SCOPE_FORBIDDEN",
                )
            if notif.recipient_user_id != actor.id:
                raise ForbiddenError(
                    "You can only mark your own notifications as read.",
                    error_code="SCOPE_FORBIDDEN",
                )
            if not notif.is_read:
                notif.is_read = True
                notif.read_at = utc_now()
                tx_db.flush()
            return notif

        return run_locked_write_transaction(
            self._engine, _tx, retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS
        )
