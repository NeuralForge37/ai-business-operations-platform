"""Phase 5 advisory AI analysis job, safe result, and review queue API endpoints."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Body, Depends, Header, Query, Response, status
from sqlalchemy.orm import Session

from app.api.deps import (
    assert_trusted_origin_and_json,
    enforce_ai_rate_limit,
    get_client_ip_dep,
    get_container,
    get_current_user,
    get_db,
)
from app.core.authorization import CurrentUser
from app.core.container import AppContainer
from app.schemas.ai_jobs import (
    AIAnalysisTriggerRequest,
    AIJobCancelRequest,
    AIJobEnqueuePublicResponse,
    AIJobPublicRead,
)
from app.schemas.ai_results import DocumentAIAnalysisView, RequestAISummaryView

router = APIRouter(tags=["ai"])

_NO_STORE_HEADER = "private, no-store"


@router.post(
    "/requests/{request_id}/documents/{document_id}/ai-analysis",
    response_model=AIJobEnqueuePublicResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[
        Depends(assert_trusted_origin_and_json),
        Depends(enforce_ai_rate_limit),
    ],
)
def trigger_document_ai_analysis(
    request_id: uuid.UUID,
    document_id: uuid.UUID,
    payload: AIAnalysisTriggerRequest | None = Body(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> AIJobEnqueuePublicResponse:
    """Enqueue an asynchronous advisory AI document analysis job."""
    body = payload or AIAnalysisTriggerRequest()
    res = container.ai_analysis_service.enqueue_document_analysis(
        actor,
        request_id=request_id,
        document_id=document_id,
        prompt_version=body.prompt_version,
        max_attempts=body.max_attempts,
        idempotency_key=idempotency_key,
        client_ip=client_ip,
    )
    return AIJobEnqueuePublicResponse.from_enqueue_result(res)


@router.post(
    "/requests/{request_id}/ai-summary",
    response_model=AIJobEnqueuePublicResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[
        Depends(assert_trusted_origin_and_json),
        Depends(enforce_ai_rate_limit),
    ],
)
def trigger_request_ai_summary(
    request_id: uuid.UUID,
    payload: AIAnalysisTriggerRequest | None = Body(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> AIJobEnqueuePublicResponse:
    """Enqueue an asynchronous non-binding advisory AI executive summary job."""
    body = payload or AIAnalysisTriggerRequest()
    res = container.ai_analysis_service.enqueue_request_summary(
        actor,
        request_id=request_id,
        prompt_version=body.prompt_version,
        max_attempts=body.max_attempts,
        idempotency_key=idempotency_key,
        client_ip=client_ip,
    )
    return AIJobEnqueuePublicResponse.from_enqueue_result(res)


@router.get("/requests/{request_id}/ai-jobs", response_model=list[AIJobPublicRead])
def list_request_ai_jobs(
    request_id: uuid.UUID,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[AIJobPublicRead]:
    """List AI analysis jobs for one purchase request in deterministic order."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    jobs = container.ai_analysis_service.list_request_jobs(
        db, actor, request_id=request_id
    )
    return [AIJobPublicRead.from_job_read(j) for j in jobs]


@router.get("/ai/jobs/{job_id}", response_model=AIJobPublicRead)
def get_ai_job_status(
    job_id: uuid.UUID,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> AIJobPublicRead:
    """Return status and redacted error details for one AI analysis job."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    job = container.ai_analysis_service.get_job(db, actor, job_id=job_id)
    return AIJobPublicRead.from_job_read(job)


@router.post(
    "/ai/jobs/{job_id}/cancel",
    response_model=AIJobPublicRead,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def cancel_ai_job(
    job_id: uuid.UUID,
    payload: AIJobCancelRequest | None = Body(default=None),
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> AIJobPublicRead:
    """Atomically cancel a queued or active AI analysis job."""
    reason = payload.reason if payload is not None else None
    job = container.ai_analysis_service.cancel_job(
        actor,
        job_id=job_id,
        reason=reason,
        client_ip=client_ip,
    )
    return AIJobPublicRead.from_job_read(job)


@router.get("/documents/{document_id}/ai-analysis", response_model=DocumentAIAnalysisView)
def get_document_ai_analysis(
    document_id: uuid.UUID,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> DocumentAIAnalysisView:
    """Read the current published AI analysis for a single document (rejects stale results)."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.ai_analysis_service.get_current_document_analysis(
        db, actor, document_id=document_id
    )


@router.get(
    "/requests/{request_id}/ai-analyses",
    response_model=list[DocumentAIAnalysisView],
)
def list_request_document_ai_analyses(
    request_id: uuid.UUID,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[DocumentAIAnalysisView]:
    """List current published non-stale AI document analyses for a purchase request."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.ai_analysis_service.list_current_request_analyses(
        db, actor, request_id=request_id
    )


@router.get("/requests/{request_id}/ai-summary", response_model=RequestAISummaryView)
def get_request_ai_summary(
    request_id: uuid.UUID,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> RequestAISummaryView:
    """Read the current non-binding advisory AI summary for a purchase request."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.ai_analysis_service.get_current_request_summary(
        db, actor, request_id=request_id
    )


@router.get("/ai/reviews/pending", response_model=list[DocumentAIAnalysisView])
def list_pending_human_reviews(
    response: Response,
    department_id: uuid.UUID | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[DocumentAIAnalysisView]:
    """List current published AI document analyses awaiting human review in actor scope."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.ai_analysis_service.list_analyses_requiring_human_review(
        db,
        actor,
        requested_department_id=department_id,
        limit=limit,
    )
