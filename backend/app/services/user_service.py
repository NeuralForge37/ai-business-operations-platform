"""User and department management service with strict RBAC and least-privilege controls."""

from __future__ import annotations

import uuid

from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from app.core.authorization import (
    CurrentUser,
    assert_can_change_user_role,
    assert_can_deactivate_user,
    assert_can_read_department,
    assert_can_read_user,
    assert_roles,
    resolve_department_list_scope,
    resolve_user_list_scope,
)
from app.core.config import Settings
from app.core.database import run_locked_write_transaction, with_row_lock
from app.core.exceptions import ConflictError, NotFoundError, ValidationDomainError
from app.core.password_policy import validate_password_policy
from app.core.security import Argon2PasswordService
from app.core.types import utc_now
from app.models.audit import AuditActorType, AuditEventCategory
from app.models.department import Department
from app.models.session import RefreshSession
from app.models.user import Role, User
from app.schemas.department import DepartmentCreate
from app.schemas.user import UserCreate, UserDeactivateRequest, UserRoleUpdate
from app.services.audit_service import AuditService


class UserService:
    """Manages departments and user accounts with atomic audit recording."""

    def __init__(
        self,
        *,
        settings: Settings,
        engine: Engine,
        password_service: Argon2PasswordService,
    ) -> None:
        self._settings = settings
        self._engine = engine
        self._password_service = password_service

    def list_departments(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        requested_department_id: uuid.UUID | None = None,
    ) -> list[Department]:
        scoped_dept_id = resolve_department_list_scope(actor, requested_department_id)
        stmt = select(Department).order_by(Department.code.asc())
        if scoped_dept_id is not None:
            stmt = stmt.where(Department.id == scoped_dept_id)
        return list(db.execute(stmt).scalars().all())

    def get_department(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        department_id: uuid.UUID,
    ) -> Department:
        assert_can_read_department(actor, department_id)
        dept = db.execute(
            select(Department).where(Department.id == department_id)
        ).scalar_one_or_none()
        if dept is None:
            raise NotFoundError("Department not found.", error_code="DEPARTMENT_NOT_FOUND")
        return dept

    def create_department(
        self,
        *,
        actor: CurrentUser,
        payload: DepartmentCreate,
        client_ip: str,
    ) -> Department:
        assert_roles(actor, (Role.SYSTEM_ADMIN,))
        normalized_code = payload.code.strip().upper()

        def _create_tx(tx_db: Session) -> Department:
            existing = tx_db.execute(
                select(Department).where(Department.code == normalized_code)
            ).scalar_one_or_none()
            if existing is not None:
                raise ConflictError(
                    "Department code already exists.",
                    error_code="DEPARTMENT_CODE_EXISTS",
                )
            dept = Department(
                code=normalized_code,
                name=payload.name.strip(),
                cost_center=payload.cost_center.strip(),
                is_active=True,
            )
            tx_db.add(dept)
            tx_db.flush()
            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.IDENTITY_ADMIN,
                event_type="DEPARTMENT_CREATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="department",
                entity_id=str(dept.id),
                payload={
                    "code": dept.code,
                    "name": dept.name,
                    "cost_center": dept.cost_center,
                },
                ip_address=client_ip,
            )
            return dept

        return run_locked_write_transaction(
            self._engine,
            _create_tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def list_users(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        requested_department_id: uuid.UUID | None = None,
    ) -> list[User]:
        scoped_dept_id = resolve_user_list_scope(actor, requested_department_id)
        stmt = select(User).order_by(User.email.asc())
        if scoped_dept_id is not None:
            stmt = stmt.where(User.department_id == scoped_dept_id)
        return list(db.execute(stmt).scalars().all())

    def get_user(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        user_id: uuid.UUID,
    ) -> User:
        target = db.execute(select(User).where(User.id == user_id)).scalar_one_or_none()
        if target is None:
            if actor.role in (Role.EMPLOYEE, Role.DEPARTMENT_MANAGER):
                # Do not confirm existence of arbitrary UUIDs outside scope
                assert_can_read_user(
                    actor,
                    target_user_id=user_id,
                    target_department_id=uuid.UUID(int=0),
                )
            raise NotFoundError("User not found.", error_code="USER_NOT_FOUND")
        assert_can_read_user(
            actor,
            target_user_id=target.id,
            target_department_id=target.department_id,
        )
        return target

    def create_user(
        self,
        *,
        actor: CurrentUser,
        payload: UserCreate,
        client_ip: str,
    ) -> User:
        assert_roles(actor, (Role.SYSTEM_ADMIN,))
        normalized_email = str(payload.email).strip().lower()
        validate_password_policy(
            payload.password,
            email=normalized_email,
            full_name=payload.full_name,
        )
        # Hash password OUTSIDE DB write lock so Argon2 does not block concurrent SQLite writers
        password_hash = self._password_service.hash_password(payload.password)

        def _create_tx(tx_db: Session) -> User:
            dept = tx_db.execute(
                select(Department).where(Department.id == payload.department_id)
            ).scalar_one_or_none()
            if dept is None:
                raise NotFoundError(
                    "Department not found.",
                    error_code="DEPARTMENT_NOT_FOUND",
                )
            if not dept.is_active:
                raise ValidationDomainError(
                    "Cannot assign user to an inactive department.",
                    error_code="INACTIVE_DEPARTMENT",
                )

            existing = tx_db.execute(
                select(User).where(User.email == normalized_email)
            ).scalar_one_or_none()
            if existing is not None:
                raise ConflictError(
                    "A user with this email already exists.",
                    error_code="EMAIL_ALREADY_EXISTS",
                )

            user = User(
                email=normalized_email,
                full_name=payload.full_name.strip(),
                password_hash=password_hash,
                role=payload.role.value,
                department_id=dept.id,
                is_active=True,
                token_version=1,
            )
            tx_db.add(user)
            tx_db.flush()

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.IDENTITY_ADMIN,
                event_type="USER_CREATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="user",
                entity_id=str(user.id),
                payload={
                    "email": user.email,
                    "role": user.role,
                    "department_id": str(user.department_id),
                },
                ip_address=client_ip,
            )
            return user

        return run_locked_write_transaction(
            self._engine,
            _create_tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def change_user_role(
        self,
        *,
        actor: CurrentUser,
        target_user_id: uuid.UUID,
        payload: UserRoleUpdate,
        client_ip: str,
    ) -> User:
        assert_roles(actor, (Role.SYSTEM_ADMIN,))

        def _role_tx(tx_db: Session) -> User:
            tx_now = utc_now()
            target = tx_db.execute(
                with_row_lock(select(User).where(User.id == target_user_id), tx_db)
            ).scalar_one_or_none()
            if target is None:
                raise NotFoundError("User not found.", error_code="USER_NOT_FOUND")

            active_admin_ids = (
                tx_db.execute(
                    with_row_lock(
                        select(User.id)
                        .where(
                            User.role == Role.SYSTEM_ADMIN.value,
                            User.is_active.is_(True),
                        )
                        .order_by(User.id.asc()),
                        tx_db,
                    )
                )
                .scalars()
                .all()
            )
            active_admin_count = len(active_admin_ids)
            assert_can_change_user_role(
                actor,
                target_user_id=target.id,
                target_current_role=Role(target.role),
                new_role=payload.role,
                active_admin_count=active_admin_count,
            )

            old_role = target.role
            target.role = payload.role.value
            target.token_version += 1
            target.updated_at = tx_now

            tx_db.execute(
                update(RefreshSession)
                .where(
                    RefreshSession.user_id == target.id,
                    RefreshSession.revoked_at.is_(None),
                )
                .values(revoked_at=tx_now, revoked_reason="ROLE_CHANGED")
            )

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.IDENTITY_ADMIN,
                event_type="USER_ROLE_CHANGED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="user",
                entity_id=str(target.id),
                payload={
                    "old_role": old_role,
                    "new_role": payload.role.value,
                    "reason": payload.reason.strip(),
                    "new_token_version": target.token_version,
                },
                ip_address=client_ip,
            )
            tx_db.flush()
            return target

        return run_locked_write_transaction(
            self._engine,
            _role_tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def deactivate_user(
        self,
        *,
        actor: CurrentUser,
        target_user_id: uuid.UUID,
        payload: UserDeactivateRequest,
        client_ip: str,
    ) -> User:
        assert_roles(actor, (Role.SYSTEM_ADMIN,))

        def _deactivate_tx(tx_db: Session) -> User:
            tx_now = utc_now()
            target = tx_db.execute(
                with_row_lock(select(User).where(User.id == target_user_id), tx_db)
            ).scalar_one_or_none()
            if target is None:
                raise NotFoundError("User not found.", error_code="USER_NOT_FOUND")

            active_admin_ids = (
                tx_db.execute(
                    with_row_lock(
                        select(User.id)
                        .where(
                            User.role == Role.SYSTEM_ADMIN.value,
                            User.is_active.is_(True),
                        )
                        .order_by(User.id.asc()),
                        tx_db,
                    )
                )
                .scalars()
                .all()
            )
            active_admin_count = len(active_admin_ids)
            assert_can_deactivate_user(
                actor,
                target_user_id=target.id,
                target_role=Role(target.role),
                target_is_active=target.is_active,
                active_admin_count=active_admin_count,
            )

            target.is_active = False
            target.token_version += 1
            target.updated_at = tx_now

            tx_db.execute(
                update(RefreshSession)
                .where(
                    RefreshSession.user_id == target.id,
                    RefreshSession.revoked_at.is_(None),
                )
                .values(revoked_at=tx_now, revoked_reason="USER_DEACTIVATED")
            )

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.IDENTITY_ADMIN,
                event_type="USER_DEACTIVATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="user",
                entity_id=str(target.id),
                payload={
                    "reason": payload.reason.strip(),
                    "new_token_version": target.token_version,
                },
                ip_address=client_ip,
            )
            tx_db.flush()
            return target

        return run_locked_write_transaction(
            self._engine,
            _deactivate_tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )
