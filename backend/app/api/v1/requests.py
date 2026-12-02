"""Purchase request CRUD, rule evaluation, and Phase 4 workflow submission/cancellation API."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Body, Depends, Header, Query, status
from sqlalchemy.orm import Session

from app.api.deps import (
    assert_trusted_origin_and_json,
    get_client_ip_dep,
    get_container,
    get_current_user,
    get_db,
)
from app.core.authorization import CurrentUser
from app.core.container import AppContainer
from app.models.procurement import PurchaseRequestStatus
from app.schemas.approval import (
    ApprovedCancelRequest,
    PurchaseRequestSubmitRequest,
    RequestApprovalHistoryRead,
    SubmitRequestResponse,
)
from app.schemas.evaluation import EvaluateRequestPayload, RuleEvaluationRead
from app.schemas.procurement import (
    PurchaseRequestCancelRequest,
    PurchaseRequestCreateRequest,
    PurchaseRequestRead,
    PurchaseRequestUpdateRequest,
)

router = APIRouter(prefix="/requests", tags=["requests"])


@router.post("", response_model=PurchaseRequestRead, status_code=status.HTTP_201_CREATED)
def create_purchase_request(
    payload: PurchaseRequestCreateRequest,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> PurchaseRequestRead:
    req = container.request_service.create_request(
        actor=actor, payload=payload, client_ip=client_ip
    )
    return PurchaseRequestRead.model_validate(req)


@router.get("", response_model=list[PurchaseRequestRead])
def list_purchase_requests(
    department_id: uuid.UUID | None = Query(default=None),
    status_filter: PurchaseRequestStatus | None = Query(default=None, alias="status"),
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[PurchaseRequestRead]:
    rows = container.request_service.list_requests(
        db,
        actor=actor,
        requested_department_id=department_id,
        status_filter=status_filter,
    )
    return [PurchaseRequestRead.model_validate(r) for r in rows]


@router.get("/{request_id}", response_model=PurchaseRequestRead)
def get_purchase_request(
    request_id: uuid.UUID,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> PurchaseRequestRead:
    req = container.request_service.get_request(db, actor=actor, request_id=request_id)
    return PurchaseRequestRead.model_validate(req)


@router.patch("/{request_id}", response_model=PurchaseRequestRead)
def update_purchase_request(
    request_id: uuid.UUID,
    payload: PurchaseRequestUpdateRequest,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> PurchaseRequestRead:
    req = container.request_service.update_request(
        actor=actor,
        request_id=request_id,
        payload=payload,
        client_ip=client_ip,
    )
    return PurchaseRequestRead.model_validate(req)


@router.post("/{request_id}/cancel", response_model=PurchaseRequestRead)
def cancel_purchase_request(
    request_id: uuid.UUID,
    payload: PurchaseRequestCancelRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> PurchaseRequestRead:
    req = container.request_service.cancel_request(
        actor=actor,
        request_id=request_id,
        payload=payload,
        client_ip=client_ip,
        idempotency_key=idempotency_key,
    )
    return PurchaseRequestRead.model_validate(req)


@router.post(
    "/{request_id}/submit",
    response_model=SubmitRequestResponse,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def submit_purchase_request(
    request_id: uuid.UUID,
    payload: PurchaseRequestSubmitRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> SubmitRequestResponse:
    return container.approval_service.submit_request(
        actor=actor,
        request_id=request_id,
        expected_version=payload.expected_version,
        idempotency_key=idempotency_key,
        client_ip=client_ip,
    )


@router.post(
    "/{request_id}/cancel-approved",
    response_model=PurchaseRequestRead,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def cancel_approved_purchase_request(
    request_id: uuid.UUID,
    payload: ApprovedCancelRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> PurchaseRequestRead:
    req = container.approval_service.cancel_approved_request(
        actor=actor,
        request_id=request_id,
        payload=payload,
        idempotency_key=idempotency_key,
        client_ip=client_ip,
    )
    return PurchaseRequestRead.model_validate(req)


@router.get("/{request_id}/approvals", response_model=RequestApprovalHistoryRead)
def get_purchase_request_approvals(
    request_id: uuid.UUID,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> RequestApprovalHistoryRead:
    return container.approval_service.get_request_approval_history(
        db, actor=actor, request_id=request_id
    )


@router.post("/{request_id}/evaluate", response_model=RuleEvaluationRead)
def evaluate_purchase_request(
    request_id: uuid.UUID,
    payload: EvaluateRequestPayload | None = Body(default=None),
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> RuleEvaluationRead:
    expected_version = payload.expected_version if payload is not None else None
    return container.evaluation_service.evaluate_request(
        actor=actor,
        request_id=request_id,
        expected_version=expected_version,
        client_ip=client_ip,
    )


@router.get("/{request_id}/evaluations", response_model=list[RuleEvaluationRead])
def list_purchase_request_evaluations(
    request_id: uuid.UUID,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[RuleEvaluationRead]:
    return container.evaluation_service.list_evaluations(
        db, actor=actor, request_id=request_id
    )
