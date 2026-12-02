"""Deterministic FX rate reference endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.api.deps import get_client_ip_dep, get_container, get_current_user, get_db
from app.core.authorization import CurrentUser
from app.core.container import AppContainer
from app.schemas.procurement import FXRateRead, FXRateUpsertRequest

router = APIRouter(prefix="/fx-rates", tags=["fx-rates"])


@router.get("", response_model=list[FXRateRead])
def list_fx_rates(
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[FXRateRead]:
    _ = actor
    rows = container.reference_service.list_fx_rates(db)
    return [FXRateRead.model_validate(r) for r in rows]


@router.post("", response_model=FXRateRead, status_code=status.HTTP_201_CREATED)
def upsert_fx_rate(
    payload: FXRateUpsertRequest,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> FXRateRead:
    rate = container.reference_service.upsert_fx_rate(
        actor=actor, payload=payload, client_ip=client_ip
    )
    return FXRateRead.model_validate(rate)
