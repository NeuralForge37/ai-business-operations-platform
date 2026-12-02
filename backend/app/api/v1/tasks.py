"""Central operational task REST API endpoints (Phase 6 Step 1B)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Header, Query, Response, status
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
from app.models.task import TaskPriority, TaskStatus, TaskType
from app.schemas.task import (
    OperationalTaskAssignmentUpdateRequest,
    OperationalTaskCreateRequest,
    OperationalTaskEventRead,
    OperationalTaskRead,
    OperationalTaskStatusUpdateRequest,
)

router = APIRouter(prefix="/tasks", tags=["tasks"])

_NO_STORE_HEADER = "private, no-store"


@router.get("", response_model=list[OperationalTaskRead])
def list_operational_tasks(
    response: Response,
    status_filter: TaskStatus | None = Query(default=None, alias="status"),
    priority: TaskPriority | None = Query(default=None),
    task_type: TaskType | None = Query(default=None),
    assigned_user_id: uuid.UUID | None = Query(default=None),
    department_id: uuid.UUID | None = Query(default=None),
    overdue_only: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[OperationalTaskRead]:
    """List operational tasks strictly within the caller's RBAC, department, and SoD scope."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.task_workflow_service.list_tasks(
        db,
        actor=actor,
        status=status_filter,
        priority=priority,
        task_type=task_type,
        assigned_user_id=assigned_user_id,
        department_id=department_id,
        overdue_only=overdue_only,
        limit=limit,
        offset=offset,
    )


@router.post(
    "",
    response_model=OperationalTaskRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def create_operational_task(
    payload: OperationalTaskCreateRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> OperationalTaskRead:
    """Create a standalone OPERATIONAL_TASK with idempotency and least-privilege checks."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.task_workflow_service.create_task(
        actor=actor,
        payload=payload,
        client_ip=client_ip,
        idempotency_key=idempotency_key,
    )


@router.get("/{task_id}", response_model=OperationalTaskRead)
def get_operational_task(
    task_id: uuid.UUID,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> OperationalTaskRead:
    """Read a single operational task after RBAC, department/owner scope, and SoD checks."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.task_workflow_service.get_task(
        db,
        actor=actor,
        task_id=task_id,
    )


@router.get("/{task_id}/events", response_model=list[OperationalTaskEventRead])
def list_operational_task_events(
    task_id: uuid.UUID,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[OperationalTaskEventRead]:
    """Read the immutable audit-linked event history of an authorized operational task."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.task_workflow_service.list_task_events(
        db,
        actor=actor,
        task_id=task_id,
    )


@router.patch(
    "/{task_id}/status",
    response_model=OperationalTaskRead,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def update_operational_task_status(
    task_id: uuid.UUID,
    payload: OperationalTaskStatusUpdateRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> OperationalTaskRead:
    """Transition status on a standalone OPERATIONAL_TASK with optimistic locking & idempotency."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.task_workflow_service.update_task_status(
        actor=actor,
        task_id=task_id,
        payload=payload,
        client_ip=client_ip,
        idempotency_key=idempotency_key,
    )


@router.patch(
    "/{task_id}/assignment",
    response_model=OperationalTaskRead,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def update_operational_task_assignment(
    task_id: uuid.UUID,
    payload: OperationalTaskAssignmentUpdateRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> OperationalTaskRead:
    """Assign a task within its department or hand off to another department queue."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.task_workflow_service.update_task_assignment(
        actor=actor,
        task_id=task_id,
        payload=payload,
        client_ip=client_ip,
        idempotency_key=idempotency_key,
    )
