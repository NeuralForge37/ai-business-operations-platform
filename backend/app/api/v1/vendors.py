"""Vendor registry and status governance endpoints."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.api.deps import get_client_ip_dep, get_container, get_current_user, get_db
from app.core.authorization import CurrentUser
from app.core.container import AppContainer
from app.schemas.procurement import (
    VendorCreateRequest,
    VendorRead,
    VendorStatusUpdateRequest,
)

router = APIRouter(prefix="/vendors", tags=["vendors"])


@router.get("", response_model=list[VendorRead])
def list_vendors(
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[VendorRead]:
    _ = actor
    rows = container.reference_service.list_vendors(db)
    return [VendorRead.model_validate(v) for v in rows]


@router.get("/{vendor_id}", response_model=VendorRead)
def get_vendor(
    vendor_id: uuid.UUID,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> VendorRead:
    _ = actor
    vendor = container.reference_service.get_vendor(db, vendor_id=vendor_id)
    return VendorRead.model_validate(vendor)


@router.post("", response_model=VendorRead, status_code=status.HTTP_201_CREATED)
def create_vendor(
    payload: VendorCreateRequest,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> VendorRead:
    vendor = container.reference_service.create_vendor(
        actor=actor, payload=payload, client_ip=client_ip
    )
    return VendorRead.model_validate(vendor)


@router.patch("/{vendor_id}/status", response_model=VendorRead)
def update_vendor_status(
    vendor_id: uuid.UUID,
    payload: VendorStatusUpdateRequest,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> VendorRead:
    vendor = container.reference_service.update_vendor_status(
        actor=actor,
        vendor_id=vendor_id,
        payload=payload,
        client_ip=client_ip,
    )
    return VendorRead.model_validate(vendor)
