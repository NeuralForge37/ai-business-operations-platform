"""FastAPI application factory with security headers, rate limiting, and audit exception hooks."""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.ai.document_processor import DocumentProcessor
from app.ai.providers import build_ai_provider
from app.api.v1.router import api_v1_router
from app.core.authorization import CurrentUser
from app.core.client_ip import extract_client_ip, parse_trusted_proxies
from app.core.config import Settings, get_settings
from app.core.container import AppContainer
from app.core.database import create_db_engine, create_session_factory
from app.core.exceptions import AppError, ForbiddenError, build_error_payload
from app.core.logging import configure_logging, correlation_id_ctx
from app.core.login_throttle import FixedLockoutThrottlePolicy, LoginThrottlePolicy
from app.core.rate_limit import InMemorySlidingWindowStore, RateLimitStore
from app.core.security import Argon2PasswordService, JWTService
from app.core.storage import LocalIsolatedStorage
from app.models.audit import AuditActorType, AuditEventCategory
from app.services.ai_analysis_service import AIAnalysisService
from app.services.ai_job_queue import AIJobQueueService
from app.services.ai_result_publisher import AIResultPublisherService
from app.services.approval_service import ApprovalService
from app.services.audit_service import AuditService
from app.services.auth_service import AuthService
from app.services.document_service import DocumentService
from app.services.evaluation_service import EvaluationService
from app.services.hr_profile_service import HRProfileService
from app.services.leave_policy_service import LeavePolicyService
from app.services.leave_workflow_service import LeaveWorkflowService
from app.services.notification_service import NotificationService
from app.services.policy_service import PolicyService
from app.services.reference_service import ReferenceService
from app.services.request_service import RequestService
from app.services.task_workflow_service import TaskWorkflowService
from app.services.user_service import UserService

logger = logging.getLogger("app.main")
_SAFE_CORRELATION_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def _resolve_correlation_id(request: Request) -> str:
    incoming = request.headers.get("x-correlation-id", "").strip()
    if incoming and _SAFE_CORRELATION_RE.fullmatch(incoming):
        return incoming
    return str(uuid.uuid4())


def _apply_security_headers(
    response: Response,
    *,
    correlation_id: str,
    request_path: str | None = None,
) -> None:
    response.headers["X-Correlation-ID"] = correlation_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    if request_path is not None and request_path.startswith("/api/v1/hr"):
        response.headers["Cache-Control"] = "private, no-store"


def create_app(
    settings: Settings | None = None,
    *,
    rate_limiter: RateLimitStore | None = None,
    throttle_policy: LoginThrottlePolicy | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    cfg = settings or get_settings()
    configure_logging(cfg.LOG_LEVEL)

    engine = create_db_engine(
        cfg.DATABASE_URL, busy_timeout_ms=cfg.SQLITE_BUSY_TIMEOUT_MS
    )
    session_factory = create_session_factory(engine)
    trusted_proxies = parse_trusted_proxies(cfg.TRUSTED_PROXIES)
    limiter = rate_limiter or InMemorySlidingWindowStore()
    throttle = throttle_policy or FixedLockoutThrottlePolicy(
        threshold=cfg.LOGIN_LOCKOUT_THRESHOLD,
        lockout_minutes=cfg.LOGIN_LOCKOUT_MINUTES,
    )
    password_service = Argon2PasswordService(
        memory_cost=cfg.ARGON2_MEMORY_COST,
        time_cost=cfg.ARGON2_TIME_COST,
        parallelism=cfg.ARGON2_PARALLELISM,
        max_concurrent=cfg.ARGON2_MAX_CONCURRENT,
        acquire_timeout_sec=cfg.ARGON2_ACQUIRE_TIMEOUT_SEC,
    )
    jwt_service = JWTService(
        secret_key=cfg.JWT_SECRET_KEY.get_secret_value(),
        algorithm=cfg.JWT_ALGORITHM,
        access_expire_minutes=cfg.ACCESS_TOKEN_EXPIRE_MINUTES,
    )
    auth_service = AuthService(
        settings=cfg,
        engine=engine,
        session_factory=session_factory,
        password_service=password_service,
        jwt_service=jwt_service,
        throttle_policy=throttle,
        rate_limiter=limiter,
    )
    user_service = UserService(
        settings=cfg,
        engine=engine,
        password_service=password_service,
    )
    storage = LocalIsolatedStorage(cfg.UPLOAD_STORAGE_DIR)
    reference_service = ReferenceService(settings=cfg, engine=engine)
    policy_service = PolicyService(settings=cfg, engine=engine)
    notification_service = NotificationService(settings=cfg, engine=engine)
    task_workflow_service = TaskWorkflowService(
        settings=cfg,
        engine=engine,
        notification_service=notification_service,
    )
    request_service = RequestService(
        settings=cfg,
        engine=engine,
        task_workflow_service=task_workflow_service,
    )
    document_service = DocumentService(
        settings=cfg,
        engine=engine,
        storage=storage,
    )
    evaluation_service = EvaluationService(settings=cfg, engine=engine)
    approval_service = ApprovalService(
        settings=cfg,
        engine=engine,
        notification_service=notification_service,
        task_workflow_service=task_workflow_service,
    )
    ai_job_queue_service = AIJobQueueService(settings=cfg, engine=engine)
    ai_result_publisher_service = AIResultPublisherService(settings=cfg, engine=engine)
    document_processor = DocumentProcessor(settings=cfg, storage=storage)
    ai_provider = build_ai_provider(cfg)
    ai_analysis_service = AIAnalysisService(
        settings=cfg,
        engine=engine,
        job_queue=ai_job_queue_service,
        result_publisher=ai_result_publisher_service,
        document_processor=document_processor,
        ai_provider=ai_provider,
    )
    hr_profile_service = HRProfileService(settings=cfg, engine=engine)
    leave_policy_service = LeavePolicyService(settings=cfg, engine=engine)
    leave_workflow_service = LeaveWorkflowService(
        settings=cfg,
        engine=engine,
        notification_service=notification_service,
        task_workflow_service=task_workflow_service,
    )
    container = AppContainer(
        settings=cfg,
        engine=engine,
        session_factory=session_factory,
        trusted_proxies=trusted_proxies,
        rate_limiter=limiter,
        password_service=password_service,
        jwt_service=jwt_service,
        throttle_policy=throttle,
        auth_service=auth_service,
        user_service=user_service,
        storage=storage,
        reference_service=reference_service,
        policy_service=policy_service,
        request_service=request_service,
        document_service=document_service,
        evaluation_service=evaluation_service,
        notification_service=notification_service,
        task_workflow_service=task_workflow_service,
        approval_service=approval_service,
        ai_job_queue_service=ai_job_queue_service,
        ai_result_publisher_service=ai_result_publisher_service,
        ai_analysis_service=ai_analysis_service,
        hr_profile_service=hr_profile_service,
        leave_policy_service=leave_policy_service,
        leave_workflow_service=leave_workflow_service,
    )

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            application.state.container.engine.dispose()

    app = FastAPI(
        title=cfg.APP_NAME,
        version="0.4.0",
        docs_url="/docs" if cfg.APP_ENV in {"development", "demo"} else None,
        redoc_url=None,
        openapi_url="/openapi.json" if cfg.APP_ENV in {"development", "demo"} else None,
        lifespan=lifespan,
    )
    app.state.container = container

    @app.middleware("http")
    async def security_context_and_rate_limit_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        corr_id = _resolve_correlation_id(request)
        request.state.correlation_id = corr_id
        ctx_token = correlation_id_ctx.set(corr_id)
        try:
            if request.url.path != "/api/v1/health":
                client_ip = extract_client_ip(request, container.trusted_proxies)
                rl = container.rate_limiter.check_and_increment(
                    f"api:{client_ip}",
                    limit=cfg.RATE_LIMIT_API_PER_MINUTE,
                    window_seconds=60,
                )
                if not rl.allowed:
                    AuditService.record_security_event(
                        container.engine,
                        event_category=AuditEventCategory.AUTH_SECURITY,
                        event_type="RATE_LIMIT_EXCEEDED",
                        actor_type=AuditActorType.SYSTEM,
                        actor_id=None,
                        actor_role=None,
                        entity_type="rate_limit",
                        entity_id=f"{request.method}:{request.url.path}",
                        payload={"retry_after_seconds": rl.retry_after_seconds},
                        ip_address=client_ip,
                        correlation_id=corr_id,
                        retry_attempts=cfg.SQLITE_AUDIT_RETRY_ATTEMPTS,
                    )
                    resp = JSONResponse(
                        status_code=429,
                        content=build_error_payload(
                            error_code="RATE_LIMIT_EXCEEDED",
                            message="API rate limit exceeded. Please retry later.",
                            correlation_id=corr_id,
                        ),
                        headers={"Retry-After": str(rl.retry_after_seconds)},
                    )
                    _apply_security_headers(
                        resp, correlation_id=corr_id, request_path=request.url.path
                    )
                    return resp

            response = await call_next(request)
            _apply_security_headers(
                response, correlation_id=corr_id, request_path=request.url.path
            )
            return response
        finally:
            correlation_id_ctx.reset(ctx_token)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.ALLOWED_ORIGINS,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Idempotency-Key",
            "X-CSRF-Token",
            "X-Correlation-ID",
        ],
    )

    @app.exception_handler(AppError)
    async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
        corr_id = getattr(request.state, "correlation_id", correlation_id_ctx.get("-"))

        if isinstance(exc, ForbiddenError) and exc.error_code not in {
            "CSRF_FAILED",
            "CSRF_ORIGIN_FORBIDDEN",
        }:
            actor: CurrentUser | None = getattr(request.state, "actor", None)
            client_ip = extract_client_ip(request, container.trusted_proxies)
            AuditService.record_security_event(
                container.engine,
                event_category=AuditEventCategory.AUTH_SECURITY,
                event_type="AUTHZ_DENIED",
                actor_type=AuditActorType.USER if actor else AuditActorType.SYSTEM,
                actor_id=actor.id if actor else None,
                actor_role=actor.role.value if actor else None,
                entity_type="endpoint",
                entity_id=f"{request.method}:{request.url.path}",
                payload={"error_code": exc.error_code},
                ip_address=client_ip,
                correlation_id=corr_id,
                retry_attempts=cfg.SQLITE_AUDIT_RETRY_ATTEMPTS,
            )

        resp = JSONResponse(
            status_code=exc.status_code,
            content=build_error_payload(
                error_code=exc.error_code,
                message=exc.message,
                correlation_id=corr_id,
            ),
            headers=exc.headers,
        )
        _apply_security_headers(
            resp, correlation_id=corr_id, request_path=request.url.path
        )
        return resp

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        corr_id = getattr(request.state, "correlation_id", correlation_id_ctx.get("-"))
        fields = [
            ".".join(str(part) for part in err.get("loc", []))
            for err in exc.errors()
        ]
        logger.warning(
            "Request validation failed",
            extra={"extra_data": {"path": request.url.path, "fields": fields}},
        )
        resp = JSONResponse(
            status_code=422,
            content=build_error_payload(
                error_code="VALIDATION_ERROR",
                message="Request validation failed for one or more fields.",
                correlation_id=corr_id,
            ),
        )
        _apply_security_headers(
            resp, correlation_id=corr_id, request_path=request.url.path
        )
        return resp

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(
        request: Request, exc: Exception
    ) -> JSONResponse:
        corr_id = getattr(request.state, "correlation_id", correlation_id_ctx.get("-"))
        logger.exception(
            "Unhandled server exception",
            extra={"extra_data": {"path": request.url.path}},
        )
        resp = JSONResponse(
            status_code=500,
            content=build_error_payload(
                error_code="INTERNAL_ERROR",
                message="An unexpected internal error occurred.",
                correlation_id=corr_id,
            ),
        )
        _apply_security_headers(
            resp, correlation_id=corr_id, request_path=request.url.path
        )
        return resp

    app.include_router(api_v1_router)
    return app
