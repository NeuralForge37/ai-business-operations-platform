"""Employee HR profile management service with fail-closed RBAC, cycle protection, and audit."""

from __future__ import annotations

import uuid
from typing import Any, cast

from sqlalchemy import CursorResult, Engine, or_, select, update
from sqlalchemy.orm import Session

from app.core.authorization import (
    CurrentUser,
    assert_can_access_hr_domain,
    assert_can_manage_hr_records,
    assert_can_read_employee_profile,
    project_employee_profile_fields_for_actor,
    resolve_employee_profile_list_scope,
)
from app.core.config import Settings
from app.core.database import run_locked_write_transaction, with_row_lock
from app.core.exceptions import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationDomainError,
)
from app.core.types import utc_now
from app.models.audit import AuditActorType, AuditEventCategory
from app.models.hr import EmployeeProfile, EmploymentStatus, WorkCalendarConfig
from app.models.user import Role, User
from app.schemas.hr import (
    EmployeeProfileCreateRequest,
    EmployeeProfileRead,
    EmployeeProfileUpdateRequest,
)
from app.services.audit_service import AuditService

_MAX_MANAGER_HIERARCHY_DEPTH = 64
_MAX_LIST_LIMIT = 200


class HRProfileService:
    """Manages 1:1 EmployeeProfile extensions on top of authoritative `users` records."""

    def __init__(self, *, settings: Settings, engine: Engine) -> None:
        self._settings = settings
        self._engine = engine

    @staticmethod
    def _to_read(
        actor: CurrentUser,
        *,
        profile: EmployeeProfile,
        user: User,
    ) -> EmployeeProfileRead:
        projected = project_employee_profile_fields_for_actor(
            actor,
            target_user_id=user.id,
            hire_date=profile.hire_date,
            termination_date=profile.termination_date,
        )
        return EmployeeProfileRead(
            id=profile.id,
            user_id=user.id,
            email=user.email,
            full_name=user.full_name,
            role=Role(user.role),
            department_id=user.department_id,
            employee_number=profile.employee_number,
            manager_user_id=profile.manager_user_id,
            calendar_code=profile.calendar_code,
            job_title=profile.job_title,
            employment_status=EmploymentStatus(profile.employment_status),
            hire_date=projected.hire_date,
            termination_date=projected.termination_date,
            is_restricted_view=projected.is_restricted_view,
            version=profile.version,
            created_at=profile.created_at,
            updated_at=profile.updated_at,
        )

    @staticmethod
    def _validate_manager_and_acyclic_hierarchy(
        tx_db: Session,
        *,
        target_user_id: uuid.UUID,
        candidate_manager_id: uuid.UUID | None,
    ) -> None:
        """Ensure manager is an active non-admin user and introduces no reporting cycle."""
        if candidate_manager_id is None:
            return
        if candidate_manager_id == target_user_id:
            raise ValidationDomainError(
                "An employee cannot be assigned as their own manager.",
                error_code="SELF_MANAGER_FORBIDDEN",
            )

        manager_user = tx_db.execute(
            select(User).where(User.id == candidate_manager_id)
        ).scalar_one_or_none()
        if manager_user is None:
            raise ValidationDomainError(
                "Selected manager user does not exist.",
                error_code="INVALID_MANAGER",
            )
        if not manager_user.is_active:
            raise ValidationDomainError(
                "Selected manager user is inactive and cannot be assigned.",
                error_code="INVALID_MANAGER",
            )
        if Role(manager_user.role) == Role.SYSTEM_ADMIN:
            raise ValidationDomainError(
                "system_admin accounts cannot be assigned as operational managers.",
                error_code="INVALID_MANAGER",
            )

        visited: set[uuid.UUID] = {target_user_id}
        cursor: uuid.UUID | None = candidate_manager_id
        for _ in range(_MAX_MANAGER_HIERARCHY_DEPTH):
            if cursor is None:
                return
            if cursor in visited:
                raise ValidationDomainError(
                    "Assigning this manager would create a circular reporting hierarchy.",
                    error_code="MANAGER_HIERARCHY_CYCLE",
                )
            visited.add(cursor)
            next_manager = tx_db.execute(
                select(EmployeeProfile.manager_user_id).where(
                    EmployeeProfile.user_id == cursor
                )
            ).scalar_one_or_none()
            cursor = next_manager

        raise ValidationDomainError(
            "Manager reporting hierarchy depth limit exceeded.",
            error_code="MANAGER_HIERARCHY_DEPTH_EXCEEDED",
        )

    @staticmethod
    def _assert_active_calendar(tx_db: Session, calendar_code: str) -> WorkCalendarConfig:
        cal = tx_db.execute(
            select(WorkCalendarConfig).where(WorkCalendarConfig.code == calendar_code)
        ).scalar_one_or_none()
        if cal is None or not cal.is_active:
            raise ValidationDomainError(
                "Work calendar does not exist or is inactive.",
                error_code="INVALID_WORK_CALENDAR",
            )
        return cal

    def create_employee_profile(
        self,
        *,
        actor: CurrentUser,
        payload: EmployeeProfileCreateRequest,
        client_ip: str,
    ) -> EmployeeProfileRead:
        """Create a 1:1 HR profile for an existing User (hr_officer only)."""
        assert_can_manage_hr_records(actor)

        def _tx(tx_db: Session) -> EmployeeProfileRead:
            user = tx_db.execute(
                select(User).where(User.id == payload.user_id)
            ).scalar_one_or_none()
            if user is None:
                raise NotFoundError("User not found.", error_code="USER_NOT_FOUND")
            if Role(user.role) == Role.SYSTEM_ADMIN:
                raise ValidationDomainError(
                    "Operational HR profiles cannot be created for system_admin accounts.",
                    error_code="ADMIN_HR_PROFILE_PROHIBITED",
                )

            existing_by_user = tx_db.execute(
                select(EmployeeProfile).where(EmployeeProfile.user_id == user.id)
            ).scalar_one_or_none()
            if existing_by_user is not None:
                raise ConflictError(
                    "An HR profile already exists for this user.",
                    error_code="EMPLOYEE_PROFILE_EXISTS",
                )

            existing_by_num = tx_db.execute(
                select(EmployeeProfile).where(
                    EmployeeProfile.employee_number == payload.employee_number
                )
            ).scalar_one_or_none()
            if existing_by_num is not None:
                raise ConflictError(
                    "Employee number is already assigned.",
                    error_code="EMPLOYEE_NUMBER_EXISTS",
                )

            self._assert_active_calendar(tx_db, payload.calendar_code)
            self._validate_manager_and_acyclic_hierarchy(
                tx_db,
                target_user_id=user.id,
                candidate_manager_id=payload.manager_user_id,
            )

            now = utc_now()
            profile = EmployeeProfile(
                user_id=user.id,
                employee_number=payload.employee_number,
                manager_user_id=payload.manager_user_id,
                calendar_code=payload.calendar_code,
                job_title=payload.job_title,
                employment_status=payload.employment_status.value,
                hire_date=payload.hire_date,
                termination_date=payload.termination_date,
                version=1,
                created_at=now,
                updated_at=now,
            )
            tx_db.add(profile)
            tx_db.flush()

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="HR_EMPLOYEE_PROFILE_CREATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="employee_profile",
                entity_id=str(profile.id),
                payload={
                    "user_id": str(user.id),
                    "department_id": str(user.department_id),
                    "employee_number": profile.employee_number,
                    "calendar_code": profile.calendar_code,
                    "employment_status": profile.employment_status,
                    "manager_user_id": (
                        str(profile.manager_user_id)
                        if profile.manager_user_id is not None
                        else None
                    ),
                    "version": profile.version,
                },
                ip_address=client_ip,
            )
            return self._to_read(actor, profile=profile, user=user)

        return run_locked_write_transaction(
            self._engine,
            _tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def get_employee_profile(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        user_id: uuid.UUID,
    ) -> EmployeeProfileRead:
        """Read a single employee HR profile under strict fail-closed RBAC and anti-IDOR."""
        assert_can_access_hr_domain(actor)
        row = db.execute(
            select(EmployeeProfile, User)
            .join(User, User.id == EmployeeProfile.user_id)
            .where(EmployeeProfile.user_id == user_id)
        ).one_or_none()
        if row is None:
            if actor.role != Role.HR_OFFICER and actor.id != user_id:
                # Anti-enumeration: never confirm existence of out-of-scope user IDs
                raise ForbiddenError(
                    "You do not have access to this employee HR profile.",
                    error_code="SCOPE_FORBIDDEN",
                )
            raise NotFoundError(
                "Employee HR profile not found.",
                error_code="EMPLOYEE_PROFILE_NOT_FOUND",
            )

        profile, user = row
        assert_can_read_employee_profile(
            actor,
            target_user_id=user.id,
            target_department_id=user.department_id,
            target_manager_user_id=profile.manager_user_id,
        )
        return self._to_read(actor, profile=profile, user=user)

    def list_employee_profiles(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        department_id: uuid.UUID | None = None,
        employment_status: EmploymentStatus | None = None,
        manager_user_id: uuid.UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[EmployeeProfileRead]:
        """List employee HR profiles filtered strictly by server-enforced actor scope."""
        if limit < 1 or limit > _MAX_LIST_LIMIT:
            raise ValidationDomainError(
                f"limit must be between 1 and {_MAX_LIST_LIMIT}.",
                error_code="INVALID_PAGINATION",
            )
        if offset < 0:
            raise ValidationDomainError(
                "offset must be >= 0.",
                error_code="INVALID_PAGINATION",
            )

        scope = resolve_employee_profile_list_scope(
            actor,
            requested_department_id=department_id,
            requested_manager_user_id=manager_user_id,
        )

        stmt = (
            select(EmployeeProfile, User)
            .join(User, User.id == EmployeeProfile.user_id)
            .order_by(EmployeeProfile.employee_number.asc())
        )

        if scope.only_user_id is not None:
            stmt = stmt.where(EmployeeProfile.user_id == scope.only_user_id)
        elif scope.include_direct_reports_of is not None:
            stmt = stmt.where(
                or_(
                    User.department_id == scope.department_id,
                    EmployeeProfile.manager_user_id == scope.include_direct_reports_of,
                    EmployeeProfile.user_id == actor.id,
                )
            )
        else:
            if scope.department_id is not None:
                stmt = stmt.where(User.department_id == scope.department_id)
            if scope.manager_user_id is not None:
                stmt = stmt.where(
                    EmployeeProfile.manager_user_id == scope.manager_user_id
                )

        if employment_status is not None:
            stmt = stmt.where(
                EmployeeProfile.employment_status == employment_status.value
            )

        rows = db.execute(stmt.offset(offset).limit(limit)).all()
        return [
            self._to_read(actor, profile=profile, user=user)
            for profile, user in rows
        ]

    def update_employee_profile(
        self,
        *,
        actor: CurrentUser,
        user_id: uuid.UUID,
        payload: EmployeeProfileUpdateRequest,
        client_ip: str,
    ) -> EmployeeProfileRead:
        """Update an employee HR profile with optimistic locking and cycle validation."""
        assert_can_manage_hr_records(actor)

        def _tx(tx_db: Session) -> EmployeeProfileRead:
            # Canonical HR Lock Step HR-1: lock EmployeeProfile row first
            profile = tx_db.execute(
                with_row_lock(
                    select(EmployeeProfile).where(EmployeeProfile.user_id == user_id),
                    tx_db,
                )
            ).scalar_one_or_none()
            if profile is None:
                raise NotFoundError(
                    "Employee HR profile not found.",
                    error_code="EMPLOYEE_PROFILE_NOT_FOUND",
                )
            if profile.version != payload.expected_version:
                raise ConflictError(
                    "Employee HR profile version conflict; reload and retry.",
                    error_code="VERSION_CONFLICT",
                )

            user = tx_db.execute(
                select(User).where(User.id == profile.user_id)
            ).scalar_one()

            new_manager_id = profile.manager_user_id
            if payload.clear_manager:
                new_manager_id = None
            elif payload.manager_user_id is not None:
                new_manager_id = payload.manager_user_id

            new_calendar_code = (
                payload.calendar_code
                if payload.calendar_code is not None
                else profile.calendar_code
            )
            new_job_title = (
                payload.job_title
                if payload.job_title is not None
                else profile.job_title
            )
            new_status = (
                payload.employment_status.value
                if payload.employment_status is not None
                else profile.employment_status
            )
            new_hire_date = (
                payload.hire_date
                if payload.hire_date is not None
                else profile.hire_date
            )
            new_termination_date = profile.termination_date
            if payload.clear_termination_date:
                new_termination_date = None
            elif payload.termination_date is not None:
                new_termination_date = payload.termination_date

            # Validate invariants on effective post-update state
            if new_termination_date is not None and new_termination_date < new_hire_date:
                raise ValidationDomainError(
                    "termination_date cannot precede hire_date.",
                    error_code="INVALID_TERMINATION_DATE",
                )
            if (
                new_status == EmploymentStatus.TERMINATED.value
                and new_termination_date is None
            ):
                raise ValidationDomainError(
                    "TERMINATED employment status requires termination_date.",
                    error_code="TERMINATION_DATE_REQUIRED",
                )
            if (
                new_status != EmploymentStatus.TERMINATED.value
                and new_termination_date is not None
            ):
                raise ValidationDomainError(
                    "termination_date can only be set when employment_status is TERMINATED.",
                    error_code="TERMINATION_DATE_NOT_ALLOWED",
                )

            if new_calendar_code != profile.calendar_code:
                self._assert_active_calendar(tx_db, new_calendar_code)
            if new_manager_id != profile.manager_user_id:
                self._validate_manager_and_acyclic_hierarchy(
                    tx_db,
                    target_user_id=profile.user_id,
                    candidate_manager_id=new_manager_id,
                )

            changed_fields: list[str] = []
            if new_manager_id != profile.manager_user_id:
                changed_fields.append("manager_user_id")
            if new_calendar_code != profile.calendar_code:
                changed_fields.append("calendar_code")
            if new_job_title != profile.job_title:
                changed_fields.append("job_title")
            if new_status != profile.employment_status:
                changed_fields.append("employment_status")
            if new_hire_date != profile.hire_date:
                changed_fields.append("hire_date")
            if new_termination_date != profile.termination_date:
                changed_fields.append("termination_date")

            if not changed_fields:
                raise ValidationDomainError(
                    "No profile fields were changed in the update request.",
                    error_code="NO_CHANGES_DETECTED",
                )

            now = utc_now()
            res = cast(
                CursorResult[Any],
                tx_db.execute(
                    update(EmployeeProfile)
                    .where(
                        EmployeeProfile.id == profile.id,
                        EmployeeProfile.version == payload.expected_version,
                    )
                    .values(
                        manager_user_id=new_manager_id,
                        calendar_code=new_calendar_code,
                        job_title=new_job_title,
                        employment_status=new_status,
                        hire_date=new_hire_date,
                        termination_date=new_termination_date,
                        version=payload.expected_version + 1,
                        updated_at=now,
                    )
                ),
            )
            if res.rowcount != 1:
                raise ConflictError(
                    "Employee HR profile was modified concurrently.",
                    error_code="VERSION_CONFLICT",
                )

            tx_db.expire(profile)
            updated = tx_db.execute(
                select(EmployeeProfile).where(EmployeeProfile.id == profile.id)
            ).scalar_one()

            # Minimized audit payload: IDs, status, changed field names only (no PII/free-text)
            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="HR_EMPLOYEE_PROFILE_UPDATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="employee_profile",
                entity_id=str(updated.id),
                payload={
                    "user_id": str(updated.user_id),
                    "department_id": str(user.department_id),
                    "old_version": payload.expected_version,
                    "new_version": updated.version,
                    "changed_fields": sorted(changed_fields),
                    "employment_status": updated.employment_status,
                    "calendar_code": updated.calendar_code,
                    "manager_user_id": (
                        str(updated.manager_user_id)
                        if updated.manager_user_id is not None
                        else None
                    ),
                },
                ip_address=client_ip,
            )
            return self._to_read(actor, profile=updated, user=user)

        return run_locked_write_transaction(
            self._engine,
            _tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )
