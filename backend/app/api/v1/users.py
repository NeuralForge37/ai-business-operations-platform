"""User management endpoints with strict RBAC, scoping, and least privilege."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.api.deps import get_client_ip_dep, get_container, get_current_user, get_db
from app.core.authorization import CurrentUser
from app.core.container import AppContainer
from app.schemas.user import UserCreate, UserDeactivateRequest, UserRead, UserRoleUpdate

router = APIRouter(prefix="/users", tags=["users"])


@router.get("", response_model=list[UserRead])
def list_users(
    department_id: uuid.UUID | None = Query(default=None),
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[UserRead]:
    users = container.user_service.list_users(
        db, actor=actor, requested_department_id=department_id
    )
    return [UserRead.model_validate(u) for u in users]


@router.get("/{user_id}", response_model=UserRead)
def get_user(
    user_id: uuid.UUID,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> UserRead:
    user = container.user_service.get_user(db, actor=actor, user_id=user_id)
    return UserRead.model_validate(user)


@router.post("", response_model=UserRead, status_code=status.HTTP_201_CREATED)
def create_user(
    payload: UserCreate,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> UserRead:
    user = container.user_service.create_user(
        actor=actor, payload=payload, client_ip=client_ip
    )
    return UserRead.model_validate(user)


@router.patch("/{user_id}/role", response_model=UserRead)
def change_user_role(
    user_id: uuid.UUID,
    payload: UserRoleUpdate,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> UserRead:
    user = container.user_service.change_user_role(
        actor=actor,
        target_user_id=user_id,
        payload=payload,
        client_ip=client_ip,
    )
    return UserRead.model_validate(user)


@router.post("/{user_id}/deactivate", response_model=UserRead)
def deactivate_user(
    user_id: uuid.UUID,
    payload: UserDeactivateRequest,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> UserRead:
    user = container.user_service.deactivate_user(
        actor=actor,
        target_user_id=user_id,
        payload=payload,
        client_ip=client_ip,
    )
    return UserRead.model_validate(user)
