"""In-app database-backed notification endpoints."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import (
    assert_trusted_origin_and_json,
    get_container,
    get_current_user,
    get_db,
)
from app.core.authorization import CurrentUser
from app.core.container import AppContainer
from app.schemas.approval import NotificationRead

router = APIRouter(prefix="/notifications", tags=["notifications"])


@router.get("", response_model=list[NotificationRead])
def list_my_notifications(
    unread_only: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[NotificationRead]:
    rows = container.approval_service.list_notifications(
        db, actor=actor, unread_only=unread_only, limit=limit
    )
    return [NotificationRead.model_validate(n) for n in rows]


@router.post(
    "/{notification_id}/read",
    response_model=NotificationRead,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def mark_notification_read(
    notification_id: uuid.UUID,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
) -> NotificationRead:
    notif = container.approval_service.mark_notification_read(
        actor=actor, notification_id=notification_id
    )
    return NotificationRead.model_validate(notif)
