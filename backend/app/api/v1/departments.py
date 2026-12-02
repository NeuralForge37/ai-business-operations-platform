"""Department endpoints with server-side RBAC and department scoping."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.api.deps import get_client_ip_dep, get_container, get_current_user, get_db
from app.core.authorization import CurrentUser
from app.core.container import AppContainer
from app.schemas.department import DepartmentCreate, DepartmentRead

router = APIRouter(prefix="/departments", tags=["departments"])


@router.get("", response_model=list[DepartmentRead])
def list_departments(
    department_id: uuid.UUID | None = Query(default=None),
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[DepartmentRead]:
    departments = container.user_service.list_departments(
        db, actor=actor, requested_department_id=department_id
    )
    return [DepartmentRead.model_validate(d) for d in departments]


@router.get("/{department_id}", response_model=DepartmentRead)
def get_department(
    department_id: uuid.UUID,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> DepartmentRead:
    dept = container.user_service.get_department(
        db, actor=actor, department_id=department_id
    )
    return DepartmentRead.model_validate(dept)


@router.post("", response_model=DepartmentRead, status_code=status.HTTP_201_CREATED)
def create_department(
    payload: DepartmentCreate,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> DepartmentRead:
    dept = container.user_service.create_department(
        actor=actor, payload=payload, client_ip=client_ip
    )
    return DepartmentRead.model_validate(dept)
