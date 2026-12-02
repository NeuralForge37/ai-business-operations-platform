"""Least-privilege audit query and cryptographic integrity verification endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db
from app.core.authorization import (
    CurrentUser,
    assert_can_verify_audit_chain,
    project_audit_log_for_actor,
    resolve_audit_categories_for_actor,
)
from app.models.audit import AuditEventCategory, AuditLog
from app.schemas.audit import AuditLogListResponse, AuditLogRead, AuditVerifyResponse
from app.services.audit_service import AuditService

router = APIRouter(prefix="/audit", tags=["audit"])


@router.get("/logs", response_model=AuditLogListResponse)
def list_audit_logs(
    event_category: AuditEventCategory | None = Query(default=None),
    event_type: str | None = Query(default=None, max_length=64),
    correlation_id: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AuditLogListResponse:
    allowed_categories = resolve_audit_categories_for_actor(actor, event_category)
    category_values = [cat.value for cat in allowed_categories]

    filters: list[ColumnElement[bool]] = [AuditLog.event_category.in_(category_values)]
    if event_type:
        filters.append(AuditLog.event_type == event_type.strip())
    if correlation_id:
        filters.append(AuditLog.correlation_id == correlation_id.strip())

    total = int(
        db.execute(select(func.count(AuditLog.id)).where(*filters)).scalar_one()
    )
    rows = (
        db.execute(
            select(AuditLog)
            .where(*filters)
            .order_by(AuditLog.sequence_no.desc())
            .offset(offset)
            .limit(limit)
        )
        .scalars()
        .all()
    )

    items = [
        AuditLogRead.model_validate(project_audit_log_for_actor(actor, row))
        for row in rows
    ]
    return AuditLogListResponse(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/verify", response_model=AuditVerifyResponse)
def verify_audit_chain(
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AuditVerifyResponse:
    assert_can_verify_audit_chain(actor)
    result = AuditService.verify_chain(db)
    return AuditVerifyResponse(
        valid=result.valid,
        checked_count=result.checked_count,
        last_sequence_no=result.last_sequence_no,
        first_broken_sequence=result.first_broken_sequence,
        reason=result.reason,
        verified_at=result.verified_at,
    )
