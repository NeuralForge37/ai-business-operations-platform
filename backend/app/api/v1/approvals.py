"""Approval inbox and human-in-the-loop decision endpoints."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Header, Query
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
from app.schemas.approval import (
    ApprovalDecisionActionResponse,
    ApprovalDecisionCreateRequest,
    PendingApprovalItemRead,
)

router = APIRouter(prefix="/approvals", tags=["approvals"])


@router.get("/pending", response_model=list[PendingApprovalItemRead])
def list_pending_approvals(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[PendingApprovalItemRead]:
    return container.approval_service.list_pending_steps(
        db, actor=actor, limit=limit, offset=offset
    )


@router.post(
    "/steps/{step_id}/decide",
    response_model=ApprovalDecisionActionResponse,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def decide_approval_step(
    step_id: uuid.UUID,
    payload: ApprovalDecisionCreateRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> ApprovalDecisionActionResponse:
    return container.approval_service.decide_step(
        actor=actor,
        step_id=step_id,
        payload=payload,
        idempotency_key=idempotency_key,
        client_ip=client_ip,
    )
