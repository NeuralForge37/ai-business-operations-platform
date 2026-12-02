"""Authentication endpoints: login, refresh rotation, logout, logout-all, and me."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response

from app.api.deps import get_client_ip_dep, get_container, get_current_user
from app.core.authorization import CurrentUser
from app.core.config import Settings
from app.core.container import AppContainer
from app.core.types import utc_now
from app.schemas.auth import LoginRequest, LogoutResponse, TokenResponse, UserMeResponse

router = APIRouter(prefix="/auth", tags=["auth"])

_AUTH_COOKIE_PATH = "/api/v1/auth"
_CSRF_COOKIE_PATH = "/"


def _set_auth_cookies(
    response: Response,
    *,
    settings: Settings,
    refresh_token: str,
    csrf_token: str,
) -> None:
    max_age = settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400
    response.set_cookie(
        key="refresh_token",
        value=refresh_token,
        max_age=max_age,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite=settings.COOKIE_SAMESITE,
        path=_AUTH_COOKIE_PATH,
    )
    response.set_cookie(
        key="csrf_token",
        value=csrf_token,
        max_age=max_age,
        httponly=False,
        secure=settings.COOKIE_SECURE,
        samesite=settings.COOKIE_SAMESITE,
        path=_CSRF_COOKIE_PATH,
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


def _clear_auth_cookies(response: Response, *, settings: Settings) -> None:
    response.delete_cookie(
        key="refresh_token",
        path=_AUTH_COOKIE_PATH,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite=settings.COOKIE_SAMESITE,
    )
    response.delete_cookie(
        key="csrf_token",
        path=_CSRF_COOKIE_PATH,
        httponly=False,
        secure=settings.COOKIE_SECURE,
        samesite=settings.COOKIE_SAMESITE,
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


@router.post("/login", response_model=TokenResponse)
def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> TokenResponse:
    result = container.auth_service.login(
        email=str(payload.email),
        password=payload.password,
        client_ip=client_ip,
        user_agent=request.headers.get("user-agent"),
    )
    _set_auth_cookies(
        response,
        settings=container.settings,
        refresh_token=result.refresh_token,
        csrf_token=result.csrf_token,
    )
    return TokenResponse(
        access_token=result.access_token,
        expires_in=result.expires_in,
        user_id=result.user_id,
        role=result.role,
        department_id=result.department_id,
    )


@router.post("/refresh", response_model=TokenResponse)
def refresh_session(
    request: Request,
    response: Response,
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> TokenResponse:
    result = container.auth_service.refresh(
        raw_refresh_token=request.cookies.get("refresh_token"),
        csrf_cookie=request.cookies.get("csrf_token"),
        csrf_header=request.headers.get("x-csrf-token"),
        origin_header=request.headers.get("origin"),
        client_ip=client_ip,
        user_agent=request.headers.get("user-agent"),
    )
    _set_auth_cookies(
        response,
        settings=container.settings,
        refresh_token=result.refresh_token,
        csrf_token=result.csrf_token,
    )
    return TokenResponse(
        access_token=result.access_token,
        expires_in=result.expires_in,
        user_id=result.user_id,
        role=result.role,
        department_id=result.department_id,
    )


@router.post("/logout", response_model=LogoutResponse)
def logout(
    request: Request,
    response: Response,
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> LogoutResponse:
    revoked = container.auth_service.logout(
        raw_refresh_token=request.cookies.get("refresh_token"),
        csrf_cookie=request.cookies.get("csrf_token"),
        csrf_header=request.headers.get("x-csrf-token"),
        origin_header=request.headers.get("origin"),
        client_ip=client_ip,
    )
    _clear_auth_cookies(response, settings=container.settings)
    return LogoutResponse(
        status="logged_out",
        revoked_sessions=revoked,
        timestamp=utc_now(),
    )


@router.post("/logout-all", response_model=LogoutResponse)
def logout_all(
    request: Request,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> LogoutResponse:
    revoked = container.auth_service.logout_all(
        actor_id=actor.id,
        actor_role=actor.role.value,
        csrf_cookie=request.cookies.get("csrf_token"),
        csrf_header=request.headers.get("x-csrf-token"),
        origin_header=request.headers.get("origin"),
        client_ip=client_ip,
    )
    _clear_auth_cookies(response, settings=container.settings)
    return LogoutResponse(
        status="logged_out_all",
        revoked_sessions=revoked,
        timestamp=utc_now(),
    )


@router.get("/me", response_model=UserMeResponse)
def get_me(actor: CurrentUser = Depends(get_current_user)) -> UserMeResponse:
    return UserMeResponse(
        id=actor.id,
        email=actor.email,
        full_name=actor.full_name,
        role=actor.role,
        department_id=actor.department_id,
        is_active=actor.is_active,
    )
