"""Authentication, bounded Argon2id verification, lockout, and refresh token family rotation."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, Engine, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.database import run_locked_write_transaction, with_row_lock
from app.core.exceptions import ForbiddenError, RateLimitExceededError, UnauthorizedError
from app.core.login_throttle import LoginThrottlePolicy
from app.core.password_policy import MAX_PASSWORD_UTF8_BYTES
from app.core.rate_limit import RateLimitStore
from app.core.security import (
    Argon2PasswordService,
    JWTService,
    generate_csrf_token,
    generate_opaque_token,
    hash_opaque_token,
    verify_csrf_token,
)
from app.core.types import format_utc_canonical, utc_now
from app.models.audit import AuditActorType, AuditEventCategory
from app.models.session import RefreshSession
from app.models.user import Role, User
from app.services.audit_service import AuditService


@dataclass(frozen=True)
class LoginResult:
    access_token: str
    expires_in: int
    refresh_token: str
    csrf_token: str
    user_id: uuid.UUID
    role: Role
    department_id: uuid.UUID


@dataclass(frozen=True)
class RefreshResult:
    access_token: str
    expires_in: int
    refresh_token: str
    csrf_token: str
    user_id: uuid.UUID
    role: Role
    department_id: uuid.UUID


class AuthService:
    """Handles login, refresh rotation with reuse detection, logout, and CSRF checks."""

    def __init__(
        self,
        *,
        settings: Settings,
        engine: Engine,
        session_factory: sessionmaker[Session],
        password_service: Argon2PasswordService,
        jwt_service: JWTService,
        throttle_policy: LoginThrottlePolicy,
        rate_limiter: RateLimitStore,
    ) -> None:
        self._settings = settings
        self._engine = engine
        self._session_factory = session_factory
        self._password_service = password_service
        self._jwt_service = jwt_service
        self._throttle_policy = throttle_policy
        self._rate_limiter = rate_limiter

    def _validate_origin_and_csrf(
        self,
        *,
        origin_header: str | None,
        csrf_cookie: str | None,
        csrf_header: str | None,
        client_ip: str,
        actor_id: uuid.UUID | None = None,
        actor_role: str | None = None,
    ) -> None:
        if origin_header:
            normalized_origin = origin_header.strip().rstrip("/")
            if normalized_origin not in self._settings.ALLOWED_ORIGINS:
                AuditService.record_security_event(
                    self._engine,
                    event_category=AuditEventCategory.AUTH_SECURITY,
                    event_type="CSRF_FAILED",
                    actor_type=AuditActorType.USER if actor_id else AuditActorType.SYSTEM,
                    actor_id=actor_id,
                    actor_role=actor_role,
                    entity_type="auth_session",
                    entity_id=str(actor_id) if actor_id else "anonymous",
                    payload={"reason": "ORIGIN_NOT_ALLOWED", "origin": normalized_origin},
                    ip_address=client_ip,
                    retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
                )
                raise ForbiddenError(
                    "Origin not allowed.",
                    error_code="CSRF_ORIGIN_FORBIDDEN",
                )

        if not verify_csrf_token(csrf_cookie, csrf_header):
            AuditService.record_security_event(
                self._engine,
                event_category=AuditEventCategory.AUTH_SECURITY,
                event_type="CSRF_FAILED",
                actor_type=AuditActorType.USER if actor_id else AuditActorType.SYSTEM,
                actor_id=actor_id,
                actor_role=actor_role,
                entity_type="auth_session",
                entity_id=str(actor_id) if actor_id else "anonymous",
                payload={"reason": "CSRF_TOKEN_MISMATCH"},
                ip_address=client_ip,
                retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
            )
            raise ForbiddenError(
                "CSRF validation failed.",
                error_code="CSRF_FAILED",
            )

    def login(
        self,
        *,
        email: str,
        password: str,
        client_ip: str,
        user_agent: str | None,
    ) -> LoginResult:
        # 1. Rate limit BEFORE any Argon2 work
        rl = self._rate_limiter.check_and_increment(
            f"login:{client_ip}",
            limit=self._settings.RATE_LIMIT_LOGIN_PER_MINUTE,
            window_seconds=60,
        )
        if not rl.allowed:
            AuditService.record_security_event(
                self._engine,
                event_category=AuditEventCategory.AUTH_SECURITY,
                event_type="RATE_LIMIT_EXCEEDED",
                actor_type=AuditActorType.SYSTEM,
                actor_id=None,
                actor_role=None,
                entity_type="rate_limit",
                entity_id="POST:/api/v1/auth/login",
                payload={"retry_after_seconds": rl.retry_after_seconds},
                ip_address=client_ip,
                retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
            )
            raise RateLimitExceededError(
                "Too many login attempts. Please retry later.",
                retry_after=rl.retry_after_seconds,
            )

        normalized_email = email.strip().lower()
        if len(password.encode("utf-8")) > MAX_PASSWORD_UTF8_BYTES:
            AuditService.record_security_event(
                self._engine,
                event_category=AuditEventCategory.AUTH_SECURITY,
                event_type="AUTH_LOGIN_FAILED",
                actor_type=AuditActorType.SYSTEM,
                actor_id=None,
                actor_role=None,
                entity_type="auth",
                entity_id=normalized_email[:64],
                payload={"reason": "OVERSIZED_PASSWORD_INPUT"},
                ip_address=client_ip,
                retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
            )
            raise UnauthorizedError(
                "Invalid email or password.",
                error_code="INVALID_CREDENTIALS",
            )

        with self._session_factory() as read_db:
            user = read_db.execute(
                select(User).where(User.email == normalized_email)
            ).scalar_one_or_none()

        if user is None:
            self._password_service.verify_dummy(password)
            AuditService.record_security_event(
                self._engine,
                event_category=AuditEventCategory.AUTH_SECURITY,
                event_type="AUTH_LOGIN_FAILED",
                actor_type=AuditActorType.SYSTEM,
                actor_id=None,
                actor_role=None,
                entity_type="auth",
                entity_id=normalized_email[:64],
                payload={"reason": "INVALID_CREDENTIALS"},
                ip_address=client_ip,
                retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
            )
            raise UnauthorizedError(
                "Invalid email or password.",
                error_code="INVALID_CREDENTIALS",
            )

        if not user.is_active:
            self._password_service.verify_dummy(password)
            AuditService.record_security_event(
                self._engine,
                event_category=AuditEventCategory.AUTH_SECURITY,
                event_type="AUTH_LOGIN_FAILED",
                actor_type=AuditActorType.USER,
                actor_id=user.id,
                actor_role=user.role,
                entity_type="user",
                entity_id=str(user.id),
                payload={"reason": "ACCOUNT_INACTIVE"},
                ip_address=client_ip,
                retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
            )
            raise UnauthorizedError(
                "Invalid email or password.",
                error_code="INVALID_CREDENTIALS",
            )

        now = utc_now()
        throttle_decision = self._throttle_policy.check_allowed(
            failed_attempts=user.failed_login_attempts,
            locked_until=user.locked_until,
            now=now,
        )
        if throttle_decision.blocked:
            AuditService.record_security_event(
                self._engine,
                event_category=AuditEventCategory.AUTH_SECURITY,
                event_type="AUTH_LOGIN_FAILED",
                actor_type=AuditActorType.USER,
                actor_id=user.id,
                actor_role=user.role,
                entity_type="user",
                entity_id=str(user.id),
                payload={
                    "reason": throttle_decision.reason or "ACCOUNT_LOCKED",
                    "locked_until": (
                        format_utc_canonical(throttle_decision.locked_until)
                        if throttle_decision.locked_until
                        else None
                    ),
                },
                ip_address=client_ip,
                retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
            )
            raise UnauthorizedError(
                "Invalid email or password.",
                error_code="INVALID_CREDENTIALS",
            )

        # Password verification OUTSIDE DB write lock so Argon2 never holds SQLite write locks
        password_ok = self._password_service.verify_password(password, user.password_hash)

        if not password_ok:
            user_id = user.id

            def _record_failure(tx_db: Session) -> None:
                tx_now = utc_now()
                locked_user = tx_db.execute(
                    with_row_lock(select(User).where(User.id == user_id), tx_db)
                ).scalar_one()

                # Reset expired lock counter cleanly before counting new failure
                current_failures = locked_user.failed_login_attempts
                if (
                    locked_user.locked_until is not None
                    and locked_user.locked_until <= tx_now
                ):
                    current_failures = 0
                    locked_user.locked_until = None

                # Already locked by a concurrent login thread
                if (
                    locked_user.locked_until is not None
                    and locked_user.locked_until > tx_now
                ):
                    AuditService.record_in_tx(
                        tx_db,
                        event_category=AuditEventCategory.AUTH_SECURITY,
                        event_type="AUTH_LOGIN_FAILED",
                        actor_type=AuditActorType.USER,
                        actor_id=locked_user.id,
                        actor_role=locked_user.role,
                        entity_type="user",
                        entity_id=str(locked_user.id),
                        payload={"reason": "ACCOUNT_LOCKED"},
                        ip_address=client_ip,
                    )
                    return

                outcome = self._throttle_policy.record_failure(
                    current_failed_attempts=current_failures,
                    now=tx_now,
                )
                locked_user.failed_login_attempts = outcome.failed_attempts
                locked_user.locked_until = outcome.locked_until
                locked_user.updated_at = tx_now

                AuditService.record_in_tx(
                    tx_db,
                    event_category=AuditEventCategory.AUTH_SECURITY,
                    event_type="AUTH_LOGIN_FAILED",
                    actor_type=AuditActorType.USER,
                    actor_id=locked_user.id,
                    actor_role=locked_user.role,
                    entity_type="user",
                    entity_id=str(locked_user.id),
                    payload={
                        "reason": "BAD_PASSWORD",
                        "failed_attempts": outcome.failed_attempts,
                    },
                    ip_address=client_ip,
                )
                if outcome.just_locked and outcome.locked_until is not None:
                    AuditService.record_in_tx(
                        tx_db,
                        event_category=AuditEventCategory.AUTH_SECURITY,
                        event_type="AUTH_ACCOUNT_LOCKED",
                        actor_type=AuditActorType.SYSTEM,
                        actor_id=locked_user.id,
                        actor_role=locked_user.role,
                        entity_type="user",
                        entity_id=str(locked_user.id),
                        payload={
                            "failed_attempts": outcome.failed_attempts,
                            "locked_until": format_utc_canonical(outcome.locked_until),
                        },
                        ip_address=client_ip,
                    )

            run_locked_write_transaction(
                self._engine,
                _record_failure,
                retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
            )
            raise UnauthorizedError(
                "Invalid email or password.",
                error_code="INVALID_CREDENTIALS",
            )

        raw_refresh = generate_opaque_token()
        refresh_hash = hash_opaque_token(raw_refresh)
        csrf_token = generate_csrf_token()
        family_id = uuid.uuid4()
        user_id = user.id

        def _record_success(tx_db: Session) -> tuple[bool, User]:
            tx_now = utc_now()
            tx_user = tx_db.execute(
                with_row_lock(select(User).where(User.id == user_id), tx_db)
            ).scalar_one()

            # Re-verify lock and active status inside the write lock against concurrent races
            decision = self._throttle_policy.check_allowed(
                failed_attempts=tx_user.failed_login_attempts,
                locked_until=tx_user.locked_until,
                now=tx_now,
            )
            if not tx_user.is_active or decision.blocked:
                AuditService.record_in_tx(
                    tx_db,
                    event_category=AuditEventCategory.AUTH_SECURITY,
                    event_type="AUTH_LOGIN_FAILED",
                    actor_type=AuditActorType.USER,
                    actor_id=tx_user.id,
                    actor_role=tx_user.role,
                    entity_type="user",
                    entity_id=str(tx_user.id),
                    payload={"reason": decision.reason or "ACCOUNT_UNAVAILABLE"},
                    ip_address=client_ip,
                )
                return False, tx_user

            tx_user.failed_login_attempts = 0
            tx_user.locked_until = None
            tx_user.last_login_at = tx_now
            tx_user.updated_at = tx_now

            session_row = RefreshSession(
                user_id=tx_user.id,
                token_family_id=family_id,
                token_hash=refresh_hash,
                expires_at=tx_now + timedelta(days=self._settings.REFRESH_TOKEN_EXPIRE_DAYS),
                ip_address=client_ip,
                user_agent=(user_agent or "")[:255] or None,
                created_at=tx_now,
            )
            tx_db.add(session_row)
            tx_db.flush()

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.AUTH_SECURITY,
                event_type="AUTH_LOGIN_SUCCESS",
                actor_type=AuditActorType.USER,
                actor_id=tx_user.id,
                actor_role=tx_user.role,
                entity_type="refresh_session",
                entity_id=str(session_row.id),
                payload={"token_family_id": str(family_id)},
                ip_address=client_ip,
            )
            return True, tx_user

        allowed, tx_user = run_locked_write_transaction(
            self._engine,
            _record_success,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )
        if not allowed:
            raise UnauthorizedError(
                "Invalid email or password.",
                error_code="INVALID_CREDENTIALS",
            )

        access_token, expires_in = self._jwt_service.create_access_token(
            user_id=tx_user.id,
            role=tx_user.role,
            department_id=tx_user.department_id,
            token_version=tx_user.token_version,
        )
        return LoginResult(
            access_token=access_token,
            expires_in=expires_in,
            refresh_token=raw_refresh,
            csrf_token=csrf_token,
            user_id=tx_user.id,
            role=Role(tx_user.role),
            department_id=tx_user.department_id,
        )

    def refresh(
        self,
        *,
        raw_refresh_token: str | None,
        csrf_cookie: str | None,
        csrf_header: str | None,
        origin_header: str | None,
        client_ip: str,
        user_agent: str | None,
    ) -> RefreshResult:
        rl = self._rate_limiter.check_and_increment(
            f"refresh:{client_ip}",
            limit=self._settings.RATE_LIMIT_REFRESH_PER_MINUTE,
            window_seconds=60,
        )
        if not rl.allowed:
            AuditService.record_security_event(
                self._engine,
                event_category=AuditEventCategory.AUTH_SECURITY,
                event_type="RATE_LIMIT_EXCEEDED",
                actor_type=AuditActorType.SYSTEM,
                actor_id=None,
                actor_role=None,
                entity_type="rate_limit",
                entity_id="POST:/api/v1/auth/refresh",
                payload={"retry_after_seconds": rl.retry_after_seconds},
                ip_address=client_ip,
                retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
            )
            raise RateLimitExceededError(
                "Too many token refresh requests.",
                retry_after=rl.retry_after_seconds,
            )

        self._validate_origin_and_csrf(
            origin_header=origin_header,
            csrf_cookie=csrf_cookie,
            csrf_header=csrf_header,
            client_ip=client_ip,
        )

        if not raw_refresh_token:
            raise UnauthorizedError(
                "Missing refresh token.",
                error_code="INVALID_REFRESH_TOKEN",
            )

        token_hash = hash_opaque_token(raw_refresh_token)
        new_raw_refresh = generate_opaque_token()
        new_refresh_hash = hash_opaque_token(new_raw_refresh)
        new_csrf = generate_csrf_token()

        def _rotate_tx(tx_db: Session) -> tuple[str, User | None]:
            tx_now = utc_now()
            existing = tx_db.execute(
                with_row_lock(
                    select(RefreshSession).where(RefreshSession.token_hash == token_hash),
                    tx_db,
                )
            ).scalar_one_or_none()

            if existing is None:
                AuditService.record_in_tx(
                    tx_db,
                    event_category=AuditEventCategory.AUTH_SECURITY,
                    event_type="AUTH_REFRESH_FAILED",
                    actor_type=AuditActorType.SYSTEM,
                    actor_id=None,
                    actor_role=None,
                    entity_type="refresh_session",
                    entity_id="unknown",
                    payload={"reason": "TOKEN_NOT_FOUND"},
                    ip_address=client_ip,
                )
                return "not_found", None

            owner = tx_db.execute(
                with_row_lock(select(User).where(User.id == existing.user_id), tx_db)
            ).scalar_one()

            # Reuse detection: revoked token presented again -> revoke entire family
            if existing.revoked_at is not None:
                tx_db.execute(
                    update(RefreshSession)
                    .where(
                        RefreshSession.token_family_id == existing.token_family_id,
                        RefreshSession.revoked_at.is_(None),
                    )
                    .values(revoked_at=tx_now, revoked_reason="REUSE_DETECTED")
                )
                AuditService.record_in_tx(
                    tx_db,
                    event_category=AuditEventCategory.AUTH_SECURITY,
                    event_type="AUTH_REFRESH_REUSE_DETECTED",
                    actor_type=AuditActorType.USER,
                    actor_id=owner.id,
                    actor_role=owner.role,
                    entity_type="refresh_session",
                    entity_id=str(existing.id),
                    payload={
                        "token_family_id": str(existing.token_family_id),
                        "original_revoked_reason": existing.revoked_reason,
                    },
                    ip_address=client_ip,
                )
                return "reused", owner

            if existing.expires_at <= tx_now:
                existing.revoked_at = tx_now
                existing.revoked_reason = "EXPIRED"
                AuditService.record_in_tx(
                    tx_db,
                    event_category=AuditEventCategory.AUTH_SECURITY,
                    event_type="AUTH_REFRESH_FAILED",
                    actor_type=AuditActorType.USER,
                    actor_id=owner.id,
                    actor_role=owner.role,
                    entity_type="refresh_session",
                    entity_id=str(existing.id),
                    payload={"reason": "EXPIRED"},
                    ip_address=client_ip,
                )
                return "expired", owner

            if not owner.is_active:
                existing.revoked_at = tx_now
                existing.revoked_reason = "USER_INACTIVE"
                AuditService.record_in_tx(
                    tx_db,
                    event_category=AuditEventCategory.AUTH_SECURITY,
                    event_type="AUTH_REFRESH_FAILED",
                    actor_type=AuditActorType.USER,
                    actor_id=owner.id,
                    actor_role=owner.role,
                    entity_type="refresh_session",
                    entity_id=str(existing.id),
                    payload={"reason": "USER_INACTIVE"},
                    ip_address=client_ip,
                )
                return "inactive", owner

            replacement = RefreshSession(
                user_id=owner.id,
                token_family_id=existing.token_family_id,
                token_hash=new_refresh_hash,
                expires_at=tx_now + timedelta(days=self._settings.REFRESH_TOKEN_EXPIRE_DAYS),
                ip_address=client_ip,
                user_agent=(user_agent or "")[:255] or None,
                created_at=tx_now,
            )
            tx_db.add(replacement)
            tx_db.flush()

            existing.revoked_at = tx_now
            existing.revoked_reason = "ROTATED"
            existing.replaced_by_session_id = replacement.id

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.AUTH_SECURITY,
                event_type="AUTH_REFRESH_ROTATED",
                actor_type=AuditActorType.USER,
                actor_id=owner.id,
                actor_role=owner.role,
                entity_type="refresh_session",
                entity_id=str(replacement.id),
                payload={
                    "token_family_id": str(existing.token_family_id),
                    "previous_session_id": str(existing.id),
                },
                ip_address=client_ip,
            )
            return "ok", owner

        outcome, owner = run_locked_write_transaction(
            self._engine,
            _rotate_tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

        if outcome == "reused":
            raise UnauthorizedError(
                "Refresh token reuse detected; session family revoked.",
                error_code="REFRESH_TOKEN_REUSED",
            )
        if outcome != "ok" or owner is None:
            raise UnauthorizedError(
                "Invalid or expired refresh token.",
                error_code="INVALID_REFRESH_TOKEN",
            )

        access_token, expires_in = self._jwt_service.create_access_token(
            user_id=owner.id,
            role=owner.role,
            department_id=owner.department_id,
            token_version=owner.token_version,
        )
        return RefreshResult(
            access_token=access_token,
            expires_in=expires_in,
            refresh_token=new_raw_refresh,
            csrf_token=new_csrf,
            user_id=owner.id,
            role=Role(owner.role),
            department_id=owner.department_id,
        )

    def logout(
        self,
        *,
        raw_refresh_token: str | None,
        csrf_cookie: str | None,
        csrf_header: str | None,
        origin_header: str | None,
        client_ip: str,
    ) -> int:
        self._validate_origin_and_csrf(
            origin_header=origin_header,
            csrf_cookie=csrf_cookie,
            csrf_header=csrf_header,
            client_ip=client_ip,
        )
        if not raw_refresh_token:
            return 0

        token_hash = hash_opaque_token(raw_refresh_token)

        def _logout_tx(tx_db: Session) -> int:
            tx_now = utc_now()
            existing = tx_db.execute(
                with_row_lock(
                    select(RefreshSession).where(RefreshSession.token_hash == token_hash),
                    tx_db,
                )
            ).scalar_one_or_none()
            if existing is None or existing.revoked_at is not None:
                return 0
            owner = tx_db.execute(
                with_row_lock(select(User).where(User.id == existing.user_id), tx_db)
            ).scalar_one()
            existing.revoked_at = tx_now
            existing.revoked_reason = "LOGOUT"
            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.AUTH_SECURITY,
                event_type="AUTH_LOGOUT",
                actor_type=AuditActorType.USER,
                actor_id=owner.id,
                actor_role=owner.role,
                entity_type="refresh_session",
                entity_id=str(existing.id),
                payload={"token_family_id": str(existing.token_family_id)},
                ip_address=client_ip,
            )
            return 1

        return run_locked_write_transaction(
            self._engine,
            _logout_tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def logout_all(
        self,
        *,
        actor_id: uuid.UUID,
        actor_role: str,
        csrf_cookie: str | None,
        csrf_header: str | None,
        origin_header: str | None,
        client_ip: str,
    ) -> int:
        self._validate_origin_and_csrf(
            origin_header=origin_header,
            csrf_cookie=csrf_cookie,
            csrf_header=csrf_header,
            client_ip=client_ip,
            actor_id=actor_id,
            actor_role=actor_role,
        )

        def _logout_all_tx(tx_db: Session) -> int:
            tx_now = utc_now()
            user = tx_db.execute(
                with_row_lock(select(User).where(User.id == actor_id), tx_db)
            ).scalar_one()
            user.token_version += 1
            user.updated_at = tx_now

            res = cast(
                CursorResult[Any],
                tx_db.execute(
                    update(RefreshSession)
                    .where(
                        RefreshSession.user_id == actor_id,
                        RefreshSession.revoked_at.is_(None),
                    )
                    .values(revoked_at=tx_now, revoked_reason="LOGOUT_ALL")
                ),
            )
            revoked_count = int(res.rowcount or 0)
            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.AUTH_SECURITY,
                event_type="AUTH_LOGOUT_ALL",
                actor_type=AuditActorType.USER,
                actor_id=user.id,
                actor_role=user.role,
                entity_type="user",
                entity_id=str(user.id),
                payload={
                    "revoked_sessions": revoked_count,
                    "new_token_version": user.token_version,
                },
                ip_address=client_ip,
            )
            return revoked_count

        return run_locked_write_transaction(
            self._engine,
            _logout_all_tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )
