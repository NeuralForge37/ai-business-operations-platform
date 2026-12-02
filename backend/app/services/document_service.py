"""Document service: safe upload, atomic disk-DB lifecycle, authorized download, reconcile."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

from fastapi import UploadFile
from sqlalchemy import CursorResult, Engine, func, select, update
from sqlalchemy.orm import Session

from app.core.authorization import (
    CurrentUser,
    assert_can_download_document,
    assert_can_edit_purchase_request,
    assert_can_read_purchase_request,
    assert_roles,
)
from app.core.config import Settings
from app.core.database import run_locked_write_transaction, with_row_lock
from app.core.exceptions import (
    AppError,
    ConflictError,
    NotFoundError,
    ValidationDomainError,
)
from app.core.file_validation import MalwareScanner, validate_and_inspect_upload
from app.core.storage import DocumentStorage
from app.core.types import quantize_money, utc_now
from app.models.audit import AuditActorType, AuditEventCategory
from app.models.document import Document, DocumentMetadataSource, DocumentType
from app.models.procurement import EDITABLE_REQUEST_STATUSES, PurchaseRequest
from app.models.user import Role
from app.schemas.document import (
    DocumentDeactivateRequest,
    DocumentMetadataUpdateRequest,
    StorageReconciliationReport,
)
from app.services.audit_service import AuditService


def normalize_document_number(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = "".join(ch for ch in raw.strip().upper() if ch.isalnum())
    return cleaned or None


def normalize_tax_id(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = "".join(ch for ch in raw.strip().upper() if ch.isalnum())
    return cleaned or None


@dataclass(frozen=True)
class PreparedDownload:
    document: Document
    file_path: Path


class DocumentService:
    """Coordinates isolated file validation, atomic storage/DB writes, and reconciliation."""

    def __init__(
        self,
        *,
        settings: Settings,
        engine: Engine,
        storage: DocumentStorage,
        malware_scanner: MalwareScanner | None = None,
    ) -> None:
        self._settings = settings
        self._engine = engine
        self._storage = storage
        self._scanner = malware_scanner

    def upload_document(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        request_id: uuid.UUID,
        upload_file: UploadFile,
        doc_type: DocumentType,
        document_number: str | None,
        vendor_tax_id_declared: str | None,
        document_amount: Decimal | None,
        document_currency: str | None,
        document_date: date | None,
        valid_until: date | None,
        client_ip: str,
    ) -> Document:
        # Step 0: Pre-check ownership & DRAFT status before storing bytes
        req_check = db.execute(
            select(PurchaseRequest).where(PurchaseRequest.id == request_id)
        ).scalar_one_or_none()
        if req_check is None:
            assert_can_edit_purchase_request(actor, requester_id=uuid.UUID(int=0))
            raise NotFoundError(
                "Purchase request not found.", error_code="REQUEST_NOT_FOUND"
            )
        assert_can_edit_purchase_request(actor, requester_id=req_check.requester_id)
        if req_check.status not in EDITABLE_REQUEST_STATUSES:
            raise ConflictError(
                f"Cannot upload documents to request in status {req_check.status}.",
                error_code="REQUEST_NOT_EDITABLE",
            )
        if db.in_transaction():
            db.rollback()

        # Step 1 & 2: Stream to isolated .tmp, compute SHA-256, verify magic bytes/PDF/Pillow
        tmp_path = self._storage.create_temp_path()
        try:
            validated = validate_and_inspect_upload(
                upload_file,
                tmp_path=tmp_path,
                settings=self._settings,
                scanner=self._scanner,
            )
        except AppError as exc:
            AuditService.record_security_event(
                self._engine,
                event_category=AuditEventCategory.AUTH_SECURITY,
                event_type="DOCUMENT_UPLOAD_REJECTED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="purchase_request",
                entity_id=str(request_id),
                payload={"error_code": exc.error_code, "message": exc.message},
                ip_address=client_ip,
                retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
            )
            raise

        # Step 3: Atomically move validated file into final YYYY/MM/<uuid>.<ext> location
        now = utc_now()
        storage_key = self._storage.build_storage_key(validated.verified_ext, now)
        final_path = self._storage.commit_temp_file(tmp_path, storage_key)

        norm_doc_num = normalize_document_number(document_number)
        norm_tax_id = normalize_tax_id(vendor_tax_id_declared)
        norm_amount = (
            quantize_money(document_amount) if document_amount is not None else None
        )

        # Step 4 & 5: Locked DB transaction; clean up final_path on ANY DB failure
        def _tx(tx_db: Session) -> Document:
            req = tx_db.execute(
                with_row_lock(
                    select(PurchaseRequest).where(PurchaseRequest.id == request_id),
                    tx_db,
                )
            ).scalar_one_or_none()
            if req is None:
                raise NotFoundError(
                    "Purchase request not found.", error_code="REQUEST_NOT_FOUND"
                )
            assert_can_edit_purchase_request(actor, requester_id=req.requester_id)
            if req.status not in EDITABLE_REQUEST_STATUSES:
                raise ConflictError(
                    "Purchase request is no longer in an editable status.",
                    error_code="REQUEST_NOT_EDITABLE",
                )

            active_count = int(
                tx_db.execute(
                    select(func.count(Document.id)).where(
                        Document.request_id == request_id,
                        Document.is_active.is_(True),
                    )
                ).scalar_one()
            )
            if active_count >= self._settings.MAX_DOCUMENTS_PER_REQUEST:
                raise ValidationDomainError(
                    f"Maximum {self._settings.MAX_DOCUMENTS_PER_REQUEST} active "
                    "documents allowed per request.",
                    error_code="MAX_DOCUMENTS_EXCEEDED",
                )

            dup_in_req = tx_db.execute(
                select(Document).where(
                    Document.request_id == request_id,
                    Document.sha256_hash == validated.sha256_hash,
                    Document.is_active.is_(True),
                )
            ).scalar_one_or_none()
            if dup_in_req is not None:
                raise ConflictError(
                    "Identical document (same SHA-256) is already attached to this request.",
                    error_code="DUPLICATE_DOCUMENT_IN_REQUEST",
                )

            doc = Document(
                request_id=request_id,
                uploaded_by=actor.id,
                doc_type=doc_type.value,
                metadata_source=DocumentMetadataSource.USER_DECLARED.value,
                original_filename_sanitized=validated.original_filename_sanitized,
                storage_key=storage_key,
                mime_type_verified=validated.mime_type_verified,
                size_bytes=validated.size_bytes,
                sha256_hash=validated.sha256_hash,
                page_count=validated.page_count,
                image_width=validated.image_width,
                image_height=validated.image_height,
                document_number=document_number.strip() if document_number else None,
                document_number_normalized=norm_doc_num,
                vendor_tax_id_declared=norm_tax_id,
                document_amount=norm_amount,
                document_currency=document_currency,
                document_date=document_date,
                valid_until=valid_until,
                is_active=True,
                uploaded_at=now,
            )
            tx_db.add(doc)
            tx_db.flush()

            # Bump request version on document attachment so cached evaluations invalidate
            res = cast(
                CursorResult[Any],
                tx_db.execute(
                    update(PurchaseRequest)
                    .where(
                        PurchaseRequest.id == request_id,
                        PurchaseRequest.version == req.version,
                        PurchaseRequest.status.in_(tuple(EDITABLE_REQUEST_STATUSES)),
                    )
                    .values(version=req.version + 1, updated_at=now)
                ),
            )
            if res.rowcount != 1:
                raise ConflictError(
                    "Purchase request was modified concurrently during upload.",
                    error_code="VERSION_CONFLICT",
                )

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="DOCUMENT_UPLOADED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="document",
                entity_id=str(doc.id),
                payload={
                    "request_id": str(request_id),
                    "doc_type": doc.doc_type,
                    "metadata_source": doc.metadata_source,
                    "mime_type_verified": doc.mime_type_verified,
                    "size_bytes": doc.size_bytes,
                    "sha256_hash": doc.sha256_hash,
                },
                ip_address=client_ip,
            )
            return doc

        try:
            return run_locked_write_transaction(
                self._engine,
                _tx,
                retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
            )
        except Exception:
            self._storage.delete_path(final_path)
            raise

    def update_document_metadata(
        self,
        *,
        actor: CurrentUser,
        document_id: uuid.UUID,
        payload: DocumentMetadataUpdateRequest,
        client_ip: str,
    ) -> Document:
        def _tx(tx_db: Session) -> Document:
            doc_req_id = tx_db.execute(
                select(Document.request_id).where(Document.id == document_id)
            ).scalar_one_or_none()
            if doc_req_id is None:
                assert_can_edit_purchase_request(actor, requester_id=uuid.UUID(int=0))
                raise NotFoundError("Document not found.", error_code="DOCUMENT_NOT_FOUND")

            # Canonical lock order: purchase_requests (Step 1) -> documents (Step 3)
            req = tx_db.execute(
                with_row_lock(
                    select(PurchaseRequest).where(PurchaseRequest.id == doc_req_id),
                    tx_db,
                )
            ).scalar_one()
            doc = tx_db.execute(
                with_row_lock(select(Document).where(Document.id == document_id), tx_db)
            ).scalar_one()
            assert_can_edit_purchase_request(actor, requester_id=req.requester_id)
            if req.status not in EDITABLE_REQUEST_STATUSES:
                raise ConflictError(
                    "Documents cannot be modified after request leaves editable status.",
                    error_code="REQUEST_NOT_EDITABLE",
                )
            if req.version != payload.expected_request_version:
                raise ConflictError(
                    "Purchase request version conflict; reload and retry.",
                    error_code="VERSION_CONFLICT",
                )
            if not doc.is_active:
                raise ConflictError(
                    "Inactive document metadata cannot be edited.",
                    error_code="DOCUMENT_INACTIVE",
                )

            now = utc_now()
            doc.doc_type = payload.doc_type.value
            doc.metadata_source = DocumentMetadataSource.USER_DECLARED.value
            doc.document_number = (
                payload.document_number.strip() if payload.document_number else None
            )
            doc.document_number_normalized = normalize_document_number(
                payload.document_number
            )
            doc.vendor_tax_id_declared = normalize_tax_id(payload.vendor_tax_id_declared)
            doc.document_amount = (
                quantize_money(payload.document_amount)
                if payload.document_amount is not None
                else None
            )
            doc.document_currency = (
                payload.document_currency.value if payload.document_currency else None
            )
            doc.document_date = payload.document_date
            doc.valid_until = payload.valid_until
            doc.metadata_version = doc.metadata_version + 1
            tx_db.flush()

            res = cast(
                CursorResult[Any],
                tx_db.execute(
                    update(PurchaseRequest)
                    .where(
                        PurchaseRequest.id == req.id,
                        PurchaseRequest.version == payload.expected_request_version,
                    )
                    .values(
                        version=payload.expected_request_version + 1, updated_at=now
                    )
                ),
            )
            if res.rowcount != 1:
                raise ConflictError("Version conflict.", error_code="VERSION_CONFLICT")

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="DOCUMENT_METADATA_UPDATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="document",
                entity_id=str(doc.id),
                payload={
                    "request_id": str(req.id),
                    "metadata_source": doc.metadata_source,
                    "new_metadata_version": doc.metadata_version,
                    "new_request_version": payload.expected_request_version + 1,
                },
                ip_address=client_ip,
            )
            return doc

        return run_locked_write_transaction(
            self._engine, _tx, retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS
        )

    def deactivate_document(
        self,
        *,
        actor: CurrentUser,
        document_id: uuid.UUID,
        payload: DocumentDeactivateRequest,
        client_ip: str,
    ) -> Document:
        def _tx(tx_db: Session) -> Document:
            doc_req_id = tx_db.execute(
                select(Document.request_id).where(Document.id == document_id)
            ).scalar_one_or_none()
            if doc_req_id is None:
                assert_can_edit_purchase_request(actor, requester_id=uuid.UUID(int=0))
                raise NotFoundError("Document not found.", error_code="DOCUMENT_NOT_FOUND")

            # Canonical lock order: purchase_requests (Step 1) -> documents (Step 3)
            req = tx_db.execute(
                with_row_lock(
                    select(PurchaseRequest).where(PurchaseRequest.id == doc_req_id),
                    tx_db,
                )
            ).scalar_one()
            doc = tx_db.execute(
                with_row_lock(select(Document).where(Document.id == document_id), tx_db)
            ).scalar_one()
            assert_can_edit_purchase_request(actor, requester_id=req.requester_id)
            if req.status not in EDITABLE_REQUEST_STATUSES:
                raise ConflictError(
                    "Documents cannot be deactivated after request leaves editable status.",
                    error_code="REQUEST_NOT_EDITABLE",
                )
            if req.version != payload.expected_request_version:
                raise ConflictError(
                    "Purchase request version conflict.",
                    error_code="VERSION_CONFLICT",
                )
            if not doc.is_active:
                return doc

            now = utc_now()
            doc.is_active = False
            tx_db.flush()

            res = cast(
                CursorResult[Any],
                tx_db.execute(
                    update(PurchaseRequest)
                    .where(
                        PurchaseRequest.id == req.id,
                        PurchaseRequest.version == payload.expected_request_version,
                    )
                    .values(
                        version=payload.expected_request_version + 1, updated_at=now
                    )
                ),
            )
            if res.rowcount != 1:
                raise ConflictError("Version conflict.", error_code="VERSION_CONFLICT")

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="DOCUMENT_DEACTIVATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="document",
                entity_id=str(doc.id),
                payload={
                    "request_id": str(req.id),
                    "reason": payload.reason.strip(),
                    "new_request_version": payload.expected_request_version + 1,
                },
                ip_address=client_ip,
            )
            return doc

        return run_locked_write_transaction(
            self._engine, _tx, retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS
        )

    @staticmethod
    def list_documents_for_request(
        db: Session,
        *,
        actor: CurrentUser,
        request_id: uuid.UUID,
    ) -> list[Document]:
        req = db.execute(
            select(PurchaseRequest).where(PurchaseRequest.id == request_id)
        ).scalar_one_or_none()
        if req is None:
            assert_can_read_purchase_request(
                actor, requester_id=uuid.UUID(int=0), department_id=uuid.UUID(int=0)
            )
            raise NotFoundError(
                "Purchase request not found.", error_code="REQUEST_NOT_FOUND"
            )
        assert_can_read_purchase_request(
            actor, requester_id=req.requester_id, department_id=req.department_id
        )
        return list(
            db.execute(
                select(Document)
                .where(Document.request_id == request_id)
                .order_by(Document.uploaded_at.asc())
            )
            .scalars()
            .all()
        )

    def prepare_download(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        document_id: uuid.UUID,
        client_ip: str,
    ) -> PreparedDownload:
        doc = db.execute(
            select(Document).where(Document.id == document_id)
        ).scalar_one_or_none()
        if doc is None:
            assert_can_download_document(
                actor, requester_id=uuid.UUID(int=0), department_id=uuid.UUID(int=0)
            )
            raise NotFoundError("Document not found.", error_code="DOCUMENT_NOT_FOUND")

        req = db.execute(
            select(PurchaseRequest).where(PurchaseRequest.id == doc.request_id)
        ).scalar_one()
        assert_can_download_document(
            actor, requester_id=req.requester_id, department_id=req.department_id
        )
        if db.in_transaction():
            db.rollback()

        safe_path = self._storage.resolve_safe_path(doc.storage_key)
        if not safe_path.is_file():
            raise NotFoundError(
                "Document binary is missing from isolated storage.",
                error_code="DOCUMENT_FILE_MISSING",
            )

        run_locked_write_transaction(
            self._engine,
            lambda tx_db: AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="DOCUMENT_DOWNLOADED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="document",
                entity_id=str(doc.id),
                payload={
                    "request_id": str(doc.request_id),
                    "sha256_hash": doc.sha256_hash,
                },
                ip_address=client_ip,
            ),
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )
        return PreparedDownload(document=doc, file_path=safe_path)

    def reconcile_storage(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        stale_temp_seconds: int = 300,
    ) -> StorageReconciliationReport:
        """Read-only diagnostic detecting stale temp files, orphan disk files, and missing files."""
        assert_roles(actor, (Role.SYSTEM_ADMIN,))
        stale_temps, disk_keys = self._storage.scan_storage(
            stale_temp_seconds=stale_temp_seconds
        )
        db_keys = set(db.execute(select(Document.storage_key)).scalars().all())

        orphan_files = sorted(disk_keys - db_keys)
        missing_files = sorted(db_keys - disk_keys)
        return StorageReconciliationReport(
            stale_temp_files=stale_temps,
            orphan_files=orphan_files,
            missing_files=missing_files,
            checked_at=utc_now(),
        )
