"""Evaluation service: builds reproducible snapshots and persists deterministic findings."""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any, cast

from sqlalchemy import CursorResult, Engine, select, update
from sqlalchemy.orm import Session

from app.core.authorization import (
    CurrentUser,
    assert_can_evaluate_request,
    assert_can_read_purchase_request,
    project_finding_evidence_and_detail_for_actor,
)
from app.core.config import Settings
from app.core.database import run_locked_write_transaction, with_row_lock
from app.core.exceptions import ConflictError, NotFoundError
from app.core.types import utc_now
from app.models.audit import AuditActorType, AuditEventCategory
from app.models.document import Document, DocumentType
from app.models.evaluation import (
    FindingDataSource,
    FindingSeverity,
    RuleEvaluation,
    ValidationFinding,
)
from app.models.procurement import (
    EDITABLE_REQUEST_STATUSES,
    DepartmentBudget,
    PurchaseRequest,
    PurchaseRequestStatus,
    RiskLevel,
    Vendor,
)
from app.rules import (
    DeterministicRuleEngine,
    RuleBudgetSnapshot,
    RuleContext,
    RuleDocumentSnapshot,
    RuleFXSnapshot,
    RuleItemSnapshot,
    RulePeerRequestSnapshot,
    RuleRequestSnapshot,
    RuleVendorSnapshot,
)
from app.schemas.evaluation import RuleEvaluationRead, ValidationFindingRead
from app.services.audit_service import AuditService, canonical_json
from app.services.reference_service import ReferenceService


def compute_documents_digest(docs: list[Document]) -> str:
    """Compute canonical SHA-256 digest over active attached documents and their metadata."""
    ordered = sorted(docs, key=lambda d: str(d.id))
    payload = [
        {
            "id": str(d.id),
            "doc_type": d.doc_type,
            "metadata_source": d.metadata_source,
            "sha256_hash": d.sha256_hash,
            "document_number_normalized": d.document_number_normalized,
            "vendor_tax_id_declared": d.vendor_tax_id_declared,
            "document_amount": str(d.document_amount) if d.document_amount is not None else None,
            "document_currency": d.document_currency,
            "document_date": d.document_date.isoformat() if d.document_date else None,
            "valid_until": d.valid_until.isoformat() if d.valid_until else None,
        }
        for d in ordered
    ]
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


class EvaluationService:
    """Runs deterministic evaluations on editable/submitting requests with snapshots."""

    def __init__(self, *, settings: Settings, engine: Engine) -> None:
        self._settings = settings
        self._engine = engine

    @staticmethod
    def evaluate_in_tx(
        tx_db: Session,
        *,
        actor: CurrentUser,
        req: PurchaseRequest,
        client_ip: str,
        evaluation_request_version: int | None = None,
        allowed_statuses: frozenset[str] = EDITABLE_REQUEST_STATUSES,
    ) -> RuleEvaluation:
        """Run deterministic rule checks inside an already-locked transaction."""
        eval_ver = (
            evaluation_request_version
            if evaluation_request_version is not None
            else req.version
        )
        if req.status not in allowed_statuses:
            raise ConflictError(
                f"Only editable requests can be evaluated (current status: {req.status}).",
                error_code="REQUEST_NOT_EVALUABLE",
            )

        now = utc_now()
        eval_date = now.date()

        active_docs = list(
            tx_db.execute(
                select(Document)
                .where(Document.request_id == req.id, Document.is_active.is_(True))
                .order_by(Document.uploaded_at.asc())
            )
            .scalars()
            .all()
        )
        docs_digest = compute_documents_digest(active_docs)

        fx_snapshot: RuleFXSnapshot | None = None
        if req.currency != req.base_currency:
            fx_row = ReferenceService.find_effective_fx_rate(
                tx_db,
                from_currency=req.currency,
                to_currency=req.base_currency,
                as_of_date=req.created_at.date(),
            )
            if fx_row is not None:
                fx_snapshot = RuleFXSnapshot(
                    from_currency=fx_row.from_currency,
                    to_currency=fx_row.to_currency,
                    rate=fx_row.rate,
                    effective_date=fx_row.effective_date,
                    source=fx_row.source,
                )

        doc_fx_rates: dict[str, RuleFXSnapshot] = {}
        for d in active_docs:
            cur = d.document_currency or req.currency
            if cur != req.base_currency and cur not in doc_fx_rates:
                dfx = ReferenceService.find_effective_fx_rate(
                    tx_db,
                    from_currency=cur,
                    to_currency=req.base_currency,
                    as_of_date=eval_date,
                )
                if dfx is not None:
                    doc_fx_rates[cur] = RuleFXSnapshot(
                        from_currency=dfx.from_currency,
                        to_currency=dfx.to_currency,
                        rate=dfx.rate,
                        effective_date=dfx.effective_date,
                        source=dfx.source,
                    )

        budget_row = tx_db.execute(
            select(DepartmentBudget).where(
                DepartmentBudget.department_id == req.department_id,
                DepartmentBudget.fiscal_year == req.fiscal_year,
                DepartmentBudget.fiscal_quarter == req.fiscal_quarter,
                DepartmentBudget.category == req.category,
            )
        ).scalar_one_or_none()
        budget_snapshot = (
            RuleBudgetSnapshot(
                id=budget_row.id,
                allocated_amount=budget_row.allocated_amount,
                committed_amount=budget_row.committed_amount,
                spent_amount=budget_row.spent_amount,
                version=budget_row.version,
            )
            if budget_row is not None
            else None
        )

        vendor_snapshot: RuleVendorSnapshot | None = None
        if req.vendor_id is not None:
            v_row = tx_db.execute(
                select(Vendor).where(Vendor.id == req.vendor_id)
            ).scalar_one_or_none()
            if v_row is not None:
                vendor_snapshot = RuleVendorSnapshot(
                    id=v_row.id,
                    name=v_row.name,
                    tax_id=v_row.tax_id,
                    status=v_row.status,
                )

        policy_config, policy_snapshot_rules = (
            ReferenceService.load_effective_policy_config(tx_db)
        )

        peer_rows = (
            tx_db.execute(
                select(PurchaseRequest).where(
                    PurchaseRequest.id != req.id,
                    PurchaseRequest.status != PurchaseRequestStatus.CANCELLED.value,
                )
            )
            .scalars()
            .all()
        )
        peer_ids = [p.id for p in peer_rows]
        peer_docs_by_req: dict[uuid.UUID, list[Document]] = {}
        if peer_ids:
            p_docs = (
                tx_db.execute(
                    select(Document).where(
                        Document.request_id.in_(peer_ids),
                        Document.is_active.is_(True),
                    )
                )
                .scalars()
                .all()
            )
            for pd in p_docs:
                peer_docs_by_req.setdefault(pd.request_id, []).append(pd)

        peer_snapshots: list[RulePeerRequestSnapshot] = []
        for peer in peer_rows:
            p_active = peer_docs_by_req.get(peer.id, [])
            hashes = tuple(d.sha256_hash for d in p_active)
            inv_keys: list[tuple[str, str]] = []
            for d in p_active:
                if (
                    d.doc_type == DocumentType.INVOICE.value
                    and d.document_number_normalized
                ):
                    v_key = d.vendor_tax_id_declared or (
                        str(peer.vendor_id) if peer.vendor_id is not None else ""
                    )
                    if v_key:
                        inv_keys.append((v_key, d.document_number_normalized))
            peer_snapshots.append(
                RulePeerRequestSnapshot(
                    id=peer.id,
                    request_number=peer.request_number,
                    requester_id=peer.requester_id,
                    department_id=peer.department_id,
                    vendor_id=peer.vendor_id,
                    currency=peer.currency,
                    declared_amount=peer.declared_amount,
                    base_currency_amount=peer.base_currency_amount,
                    created_date=peer.created_at.date(),
                    active_document_hashes=hashes,
                    active_invoice_keys=tuple(inv_keys),
                )
            )

        req_snapshot = RuleRequestSnapshot(
            id=req.id,
            request_number=req.request_number,
            requester_id=req.requester_id,
            department_id=req.department_id,
            vendor_id=req.vendor_id,
            category=req.category,
            currency=req.currency,
            declared_amount=req.declared_amount,
            computed_total=req.computed_total,
            base_currency=req.base_currency,
            fx_rate_used=req.fx_rate_used,
            fx_rate_date=req.fx_rate_date,
            base_currency_amount=req.base_currency_amount,
            fiscal_year=req.fiscal_year,
            fiscal_quarter=req.fiscal_quarter,
            created_date=req.created_at.date(),
            version=eval_ver,
        )

        ctx = RuleContext(
            request=req_snapshot,
            items=tuple(
                RuleItemSnapshot(
                    id=it.id,
                    description=it.description,
                    quantity=it.quantity,
                    unit_price=it.unit_price,
                    tax_rate=it.tax_rate,
                    line_total=it.line_total,
                )
                for it in req.items
            ),
            active_documents=tuple(
                RuleDocumentSnapshot(
                    id=d.id,
                    doc_type=d.doc_type,
                    metadata_source=d.metadata_source,
                    sha256_hash=d.sha256_hash,
                    document_number_normalized=d.document_number_normalized,
                    vendor_tax_id_declared=d.vendor_tax_id_declared,
                    document_amount=d.document_amount,
                    document_currency=d.document_currency,
                    document_date=d.document_date,
                    valid_until=d.valid_until,
                )
                for d in active_docs
            ),
            fx_rate=fx_snapshot,
            budget=budget_snapshot,
            vendor=vendor_snapshot,
            peer_requests=tuple(peer_snapshots),
            policy_config=policy_config,
            evaluation_date=eval_date,
            doc_fx_rates=doc_fx_rates,
        )

        output = DeterministicRuleEngine.evaluate(ctx)

        input_snapshot = {
            "request": {
                "id": str(req.id),
                "request_number": req.request_number,
                "version": eval_ver,
                "currency": req.currency,
                "declared_amount": str(req.declared_amount),
                "computed_total": str(req.computed_total),
                "base_currency_amount": (
                    str(req.base_currency_amount)
                    if req.base_currency_amount is not None
                    else None
                ),
                "fiscal_year": req.fiscal_year,
                "fiscal_quarter": req.fiscal_quarter,
                "category": req.category,
            },
            "items_count": len(req.items),
            "documents_digest": docs_digest,
            "active_documents": [
                {
                    "id": str(d.id),
                    "doc_type": d.doc_type,
                    "metadata_source": d.metadata_source,
                    "sha256_hash": d.sha256_hash,
                }
                for d in active_docs
            ],
            "fx_rate": (
                {
                    "rate": str(fx_snapshot.rate),
                    "effective_date": fx_snapshot.effective_date.isoformat(),
                }
                if fx_snapshot is not None
                else None
            ),
            "budget": (
                {
                    "id": str(budget_snapshot.id),
                    "version": budget_snapshot.version,
                    "allocated": str(budget_snapshot.allocated_amount),
                    "committed": str(budget_snapshot.committed_amount),
                    "spent": str(budget_snapshot.spent_amount),
                }
                if budget_snapshot is not None
                else None
            ),
            "vendor": (
                {
                    "id": str(vendor_snapshot.id),
                    "status": vendor_snapshot.status,
                }
                if vendor_snapshot is not None
                else None
            ),
            "policy_rules": policy_snapshot_rules,
            "evaluation_date": eval_date.isoformat(),
        }

        res = cast(
            CursorResult[Any],
            tx_db.execute(
                update(PurchaseRequest)
                .where(
                    PurchaseRequest.id == req.id,
                    PurchaseRequest.version == eval_ver,
                    PurchaseRequest.status.in_(tuple(allowed_statuses)),
                )
                .values(
                    risk_level=output.risk_level.value,
                    risk_score=output.risk_score,
                    updated_at=now,
                )
            ),
        )
        if res.rowcount != 1:
            raise ConflictError(
                "Purchase request state changed during evaluation.",
                error_code="VERSION_CONFLICT",
            )

        evaluation = RuleEvaluation(
            request_id=req.id,
            triggered_by=actor.id,
            request_version=eval_ver,
            documents_digest=docs_digest,
            input_snapshot_json=canonical_json(input_snapshot),
            has_blocking_findings=output.has_blocking_findings,
            risk_score=output.risk_score,
            risk_level=output.risk_level.value,
            recommended_approval_chain_json=canonical_json(
                list(output.recommended_approval_chain)
            ),
            evaluated_at=now,
        )
        for f in output.findings:
            evaluation.findings.append(
                ValidationFinding(
                    request_id=req.id,
                    rule_code=f.rule_code,
                    passed=f.passed,
                    severity=f.severity.value,
                    data_source=f.data_source.value,
                    title=f.title,
                    detail=f.detail,
                    policy_ref=f.policy_ref,
                    field_path=f.field_path,
                    evidence_json=canonical_json(f.evidence),
                    created_at=now,
                )
            )

        tx_db.add(evaluation)
        tx_db.flush()

        AuditService.record_in_tx(
            tx_db,
            event_category=AuditEventCategory.BUSINESS_OPERATIONS,
            event_type="RULE_EVALUATION_COMPLETED",
            actor_type=AuditActorType.USER,
            actor_id=actor.id,
            actor_role=actor.role.value,
            entity_type="rule_evaluation",
            entity_id=str(evaluation.id),
            payload={
                "request_id": str(req.id),
                "request_version": evaluation.request_version,
                "documents_digest": evaluation.documents_digest,
                "has_blocking_findings": evaluation.has_blocking_findings,
                "risk_score": evaluation.risk_score,
                "risk_level": evaluation.risk_level,
            },
            ip_address=client_ip,
        )
        return evaluation

    def evaluate_request(
        self,
        *,
        actor: CurrentUser,
        request_id: uuid.UUID,
        expected_version: int | None,
        client_ip: str,
    ) -> RuleEvaluationRead:
        def _tx(tx_db: Session) -> RuleEvaluation:
            req = tx_db.execute(
                with_row_lock(
                    select(PurchaseRequest).where(PurchaseRequest.id == request_id), tx_db
                )
            ).scalar_one_or_none()
            if req is None:
                assert_can_evaluate_request(
                    actor, requester_id=uuid.UUID(int=0), department_id=uuid.UUID(int=0)
                )
                raise NotFoundError(
                    "Purchase request not found.", error_code="REQUEST_NOT_FOUND"
                )
            assert_can_evaluate_request(
                actor, requester_id=req.requester_id, department_id=req.department_id
            )

            if req.status not in EDITABLE_REQUEST_STATUSES:
                raise ConflictError(
                    f"Only editable requests can be evaluated (current status: {req.status}).",
                    error_code="REQUEST_NOT_EVALUABLE",
                )
            if expected_version is not None and req.version != expected_version:
                raise ConflictError(
                    "Purchase request version changed before evaluation; reload and retry.",
                    error_code="VERSION_CONFLICT",
                )

            return self.evaluate_in_tx(
                tx_db,
                actor=actor,
                req=req,
                client_ip=client_ip,
                evaluation_request_version=req.version,
                allowed_statuses=EDITABLE_REQUEST_STATUSES,
            )

        evaluation = run_locked_write_transaction(
            self._engine, _tx, retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS
        )
        return self._to_projected_read(actor=actor, evaluation=evaluation)

    @staticmethod
    def list_evaluations(
        db: Session,
        *,
        actor: CurrentUser,
        request_id: uuid.UUID,
    ) -> list[RuleEvaluationRead]:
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
        rows = (
            db.execute(
                select(RuleEvaluation)
                .where(RuleEvaluation.request_id == request_id)
                .order_by(RuleEvaluation.evaluated_at.desc())
            )
            .scalars()
            .all()
        )
        return [
            EvaluationService._to_projected_read(actor=actor, evaluation=ev)
            for ev in rows
        ]

    @staticmethod
    def _to_projected_read(
        *, actor: CurrentUser, evaluation: RuleEvaluation
    ) -> RuleEvaluationRead:
        projected_findings: list[ValidationFindingRead] = []
        for f in evaluation.findings:
            safe_detail, safe_evidence = project_finding_evidence_and_detail_for_actor(
                actor,
                rule_code=f.rule_code,
                detail=f.detail,
                evidence_json=f.evidence_json,
            )
            projected_findings.append(
                ValidationFindingRead(
                    id=f.id,
                    rule_code=f.rule_code,
                    passed=f.passed,
                    severity=FindingSeverity(f.severity),
                    data_source=FindingDataSource(f.data_source),
                    title=f.title,
                    detail=safe_detail,
                    policy_ref=f.policy_ref,
                    field_path=f.field_path,
                    evidence=safe_evidence,
                    created_at=f.created_at,
                )
            )

        chain = json.loads(evaluation.recommended_approval_chain_json)
        return RuleEvaluationRead(
            id=evaluation.id,
            request_id=evaluation.request_id,
            triggered_by=evaluation.triggered_by,
            request_version=evaluation.request_version,
            documents_digest=evaluation.documents_digest,
            has_blocking_findings=evaluation.has_blocking_findings,
            risk_score=evaluation.risk_score,
            risk_level=RiskLevel(evaluation.risk_level),
            recommended_approval_chain=list(chain),
            evaluated_at=evaluation.evaluated_at,
            findings=projected_findings,
        )
