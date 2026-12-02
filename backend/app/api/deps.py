"""FastAPI dependencies for container access, clean DB sessions, and JWT/RBAC auth."""

from __future__ import annotations

from collections.abc import Generator
from typing import cast

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.authorization import CurrentUser
from app.core.client_ip import extract_client_ip
from app.core.container import AppContainer
from app.core.database import get_db_session
from app.core.exceptions import (
    ForbiddenError,
    RateLimitExceededError,
    UnauthorizedError,
    ValidationDomainError,
)
from app.models.audit import AuditActorType, AuditEventCategory
from app.models.user import Role, User
from app.services.audit_service import AuditService

_bearer_scheme = HTTPBearer(auto_error=False)


def get_container(request: Request) -> AppContainer:
    """Retrieve the typed AppContainer from FastAPI app state."""
    return cast(AppContainer, request.app.state.container)


def get_db(
    container: AppContainer = Depends(get_container),
) -> Generator[Session, None, None]:
    """Provide a request-scoped database session with automatic rollback on failure."""
    yield from get_db_session(container.session_factory)


def get_client_ip_dep(
    request: Request,
    container: AppContainer = Depends(get_container),
) -> str:
    """Extract verified client IP honoring TRUSTED_PROXIES configuration."""
    return extract_client_ip(request, container.trusted_proxies)


def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> CurrentUser:
    """Validate access JWT and verify live user status/token_version in a short read session.

    Uses an isolated short-lived read session so endpoint write sessions remain completely clean
    (no open DEFERRED SQLite transaction) when entering locked audit writes.
    """
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise UnauthorizedError(
            "Authentication credentials were not provided.",
            error_code="AUTH_REQUIRED",
        )

    claims = container.jwt_service.decode_access_token(credentials.credentials)

    with container.session_factory() as auth_db:
        user = auth_db.execute(
            select(User).where(User.id == claims.user_id)
        ).scalar_one_or_none()

    if (
        user is None
        or not user.is_active
        or user.token_version != claims.token_version
        or user.role != claims.role
        or user.department_id != claims.department_id
    ):
        AuditService.record_security_event(
            container.engine,
            event_category=AuditEventCategory.AUTH_SECURITY,
            event_type="AUTH_TOKEN_REJECTED",
            actor_type=AuditActorType.USER if user is not None else AuditActorType.SYSTEM,
            actor_id=user.id if user is not None else None,
            actor_role=user.role if user is not None else None,
            entity_type="user",
            entity_id=str(claims.user_id),
            payload={"reason": "TOKEN_REVOKED_OR_OUTDATED"},
            ip_address=client_ip,
            retry_attempts=container.settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )
        raise UnauthorizedError(
            "Token is no longer valid.",
            error_code="TOKEN_REVOKED",
        )

    actor = CurrentUser(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        role=Role(user.role),
        department_id=user.department_id,
        token_version=user.token_version,
        is_active=user.is_active,
    )
    request.state.actor = actor
    return actor


def assert_trusted_origin_and_json(
    request: Request,
    container: AppContainer = Depends(get_container),
) -> None:
    """Enforce Origin allowlist (when present) and JSON content-type on workflow mutations."""
    origin = request.headers.get("origin")
    if origin is not None:
        cleaned = origin.strip()
        if cleaned and cleaned not in container.settings.ALLOWED_ORIGINS:
            raise ForbiddenError(
                "Request origin is not permitted.",
                error_code="CSRF_ORIGIN_FORBIDDEN",
            )
    if request.method in {"POST", "PATCH", "PUT", "DELETE"}:
        content_type = request.headers.get("content-type")
        if content_type and not content_type.lower().split(";")[0].strip() == "application/json":
            raise ValidationDomainError(
                "Content-Type must be application/json.",
                error_code="INVALID_CONTENT_TYPE",
            )


def enforce_ai_rate_limit(
    request: Request,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> None:
    """Enforce bounded per-actor/IP rate limiting on AI job trigger endpoints."""
    rl = container.rate_limiter.check_and_increment(
        f"ai:{actor.id}:{client_ip}",
        limit=container.settings.RATE_LIMIT_AI_PER_MINUTE,
        window_seconds=60,
    )
    if not rl.allowed:
        corr_id = getattr(request.state, "correlation_id", None)
        AuditService.record_security_event(
            container.engine,
            event_category=AuditEventCategory.AUTH_SECURITY,
            event_type="AI_RATE_LIMIT_EXCEEDED",
            actor_type=AuditActorType.USER,
            actor_id=actor.id,
            actor_role=actor.role.value,
            entity_type="rate_limit",
            entity_id=f"{request.method}:{request.url.path}",
            payload={"retry_after_seconds": rl.retry_after_seconds},
            ip_address=client_ip,
            correlation_id=corr_id,
            retry_attempts=container.settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )
        raise RateLimitExceededError(
            "AI request rate limit exceeded. Please retry later.",
            retry_after=rl.retry_after_seconds,
            error_code="AI_RATE_LIMIT_EXCEEDED",
        )
