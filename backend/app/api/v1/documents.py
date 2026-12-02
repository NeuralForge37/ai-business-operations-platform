"""Secure procurement document upload, metadata, download, and reconciliation endpoints."""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.api.deps import get_client_ip_dep, get_container, get_current_user, get_db
from app.core.authorization import CurrentUser
from app.core.container import AppContainer
from app.core.exceptions import ValidationDomainError
from app.core.types import quantize_money
from app.models.document import DocumentType
from app.models.procurement import CurrencyCode
from app.schemas.document import (
    DocumentDeactivateRequest,
    DocumentMetadataUpdateRequest,
    DocumentRead,
    StorageReconciliationReport,
)

router = APIRouter(tags=["documents"])


def _parse_optional_decimal_amount(raw_amount: str | None) -> Decimal | None:
    if raw_amount is None:
        return None
    stripped = raw_amount.strip()
    if not stripped:
        return None
    try:
        parsed = Decimal(stripped)
        if not parsed.is_finite():
            raise ValidationDomainError(
                "document_amount must be a finite number.",
                error_code="INVALID_DOCUMENT_AMOUNT",
            )
        quantized = quantize_money(parsed)
    except (InvalidOperation, ValueError) as exc:
        raise ValidationDomainError(
            "document_amount must be a valid positive decimal.",
            error_code="INVALID_DOCUMENT_AMOUNT",
        ) from exc

    if quantized <= Decimal("0"):
        raise ValidationDomainError(
            "document_amount must be greater than zero.",
            error_code="INVALID_DOCUMENT_AMOUNT",
        )
    return quantized


@router.get("/documents/reconcile", response_model=StorageReconciliationReport)
def reconcile_document_storage(
    stale_temp_seconds: int = Query(default=300, ge=0, le=86400),
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> StorageReconciliationReport:
    return container.document_service.reconcile_storage(
        db, actor=actor, stale_temp_seconds=stale_temp_seconds
    )


@router.post(
    "/requests/{request_id}/documents",
    response_model=DocumentRead,
    status_code=status.HTTP_201_CREATED,
)
def upload_request_document(
    request_id: uuid.UUID,
    file: UploadFile = File(...),
    doc_type: DocumentType = Form(...),
    document_number: str | None = Form(default=None, max_length=64),
    vendor_tax_id_declared: str | None = Form(default=None, max_length=32),
    document_amount: str | None = Form(default=None, max_length=32),
    document_currency: CurrencyCode | None = Form(default=None),
    document_date: date | None = Form(default=None),
    valid_until: date | None = Form(default=None),
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> DocumentRead:
    parsed_amount = _parse_optional_decimal_amount(document_amount)
    doc = container.document_service.upload_document(
        db,
        actor=actor,
        request_id=request_id,
        upload_file=file,
        doc_type=doc_type,
        document_number=document_number,
        vendor_tax_id_declared=vendor_tax_id_declared,
        document_amount=parsed_amount,
        document_currency=document_currency.value if document_currency else None,
        document_date=document_date,
        valid_until=valid_until,
        client_ip=client_ip,
    )
    return DocumentRead.model_validate(doc)


@router.get("/requests/{request_id}/documents", response_model=list[DocumentRead])
def list_request_documents(
    request_id: uuid.UUID,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[DocumentRead]:
    docs = container.document_service.list_documents_for_request(
        db, actor=actor, request_id=request_id
    )
    return [DocumentRead.model_validate(d) for d in docs]


@router.patch("/documents/{document_id}/metadata", response_model=DocumentRead)
def update_document_metadata(
    document_id: uuid.UUID,
    payload: DocumentMetadataUpdateRequest,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> DocumentRead:
    doc = container.document_service.update_document_metadata(
        actor=actor,
        document_id=document_id,
        payload=payload,
        client_ip=client_ip,
    )
    return DocumentRead.model_validate(doc)


@router.post("/documents/{document_id}/deactivate", response_model=DocumentRead)
def deactivate_document(
    document_id: uuid.UUID,
    payload: DocumentDeactivateRequest,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> DocumentRead:
    doc = container.document_service.deactivate_document(
        actor=actor,
        document_id=document_id,
        payload=payload,
        client_ip=client_ip,
    )
    return DocumentRead.model_validate(doc)


@router.get("/documents/{document_id}/download")
def download_document(
    document_id: uuid.UUID,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> FileResponse:
    prepared = container.document_service.prepare_download(
        db, actor=actor, document_id=document_id, client_ip=client_ip
    )
    return FileResponse(
        path=prepared.file_path,
        media_type=prepared.document.mime_type_verified,
        filename=prepared.document.original_filename_sanitized,
        content_disposition_type="attachment",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )
