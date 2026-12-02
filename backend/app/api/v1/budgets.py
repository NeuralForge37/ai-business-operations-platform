"""Departmental budget management endpoints with server-side RBAC and optimistic locking."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.api.deps import get_client_ip_dep, get_container, get_current_user, get_db
from app.core.authorization import CurrentUser
from app.core.container import AppContainer
from app.models.procurement import CurrencyCode, DepartmentBudget
from app.schemas.procurement import BudgetCreateRequest, BudgetRead, BudgetUpdateRequest
from app.services.reference_service import ReferenceService

router = APIRouter(prefix="/budgets", tags=["budgets"])


def _to_budget_read(budget: DepartmentBudget) -> BudgetRead:
    return BudgetRead(
        id=budget.id,
        department_id=budget.department_id,
        fiscal_year=budget.fiscal_year,
        fiscal_quarter=budget.fiscal_quarter,
        category=budget.category,
        currency=CurrencyCode(budget.currency),
        allocated_amount=budget.allocated_amount,
        committed_amount=budget.committed_amount,
        spent_amount=budget.spent_amount,
        available_amount=ReferenceService.compute_available_budget(budget),
        version=budget.version,
        created_at=budget.created_at,
        updated_at=budget.updated_at,
    )


@router.get("", response_model=list[BudgetRead])
def list_budgets(
    department_id: uuid.UUID | None = Query(default=None),
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[BudgetRead]:
    rows = container.reference_service.list_budgets(
        db, actor=actor, requested_department_id=department_id
    )
    return [_to_budget_read(b) for b in rows]


@router.get("/{budget_id}", response_model=BudgetRead)
def get_budget(
    budget_id: uuid.UUID,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> BudgetRead:
    budget = container.reference_service.get_budget(db, actor=actor, budget_id=budget_id)
    return _to_budget_read(budget)


@router.post("", response_model=BudgetRead, status_code=status.HTTP_201_CREATED)
def create_budget(
    payload: BudgetCreateRequest,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> BudgetRead:
    budget = container.reference_service.create_budget(
        actor=actor, payload=payload, client_ip=client_ip
    )
    return _to_budget_read(budget)


@router.patch("/{budget_id}", response_model=BudgetRead)
def update_budget(
    budget_id: uuid.UUID,
    payload: BudgetUpdateRequest,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> BudgetRead:
    budget = container.reference_service.update_budget(
        actor=actor,
        budget_id=budget_id,
        payload=payload,
        client_ip=client_ip,
    )
    return _to_budget_read(budget)
