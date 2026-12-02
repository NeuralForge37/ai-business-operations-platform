"""Integration tests covering all ADIM 6.2 result publishing and stale-analysis guards."""

from __future__ import annotations

import hashlib
import shutil
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from app.ai.document_processor import DocumentExtractionResult, ExtractedPage
from app.ai.reconciler import ExtractionReconciler
from app.core.authorization import CurrentUser
from app.core.config import Settings
from app.core.database import (
    create_db_engine,
    create_session_factory,
    run_locked_write_transaction,
)
from app.core.exceptions import ConflictError, ValidationDomainError
from app.models.ai import (
    AIAnalysisJob,
    AIJobStatus,
    AIJobType,
    DetectedLanguage,
    DocumentAIAnalysis,
    DocumentClassification,
    DocumentDiscrepancy,
    DocumentTextArtifact,
    RequestAISummary,
    RequestAISummaryCitation,
    TextExtractorBackend,
)
from app.models.department import Department
from app.models.document import Document, DocumentMetadataSource, DocumentType
from app.models.evaluation import RuleEvaluation
from app.models.policy import PolicyChunk, PolicyDocument, PolicyLanguage
from app.models.procurement import PurchaseRequest, PurchaseRequestStatus, RiskLevel
from app.models.user import Role, User
from app.schemas.ai import RawAIDocumentExtraction, TokenUsage, UserDeclaredDocumentSnapshot
from app.schemas.ai_jobs import AIJobEnqueueRequest
from app.schemas.ai_results import (
    DocumentAnalysisPublishInput,
    RequestSummaryPublishInput,
    SummaryCitationPublishInput,
    TextArtifactPublishInput,
)
from app.services.ai_job_queue import AIJobQueueService
from app.services.ai_result_publisher import (
    AIResultPublisherService,
    capture_request_summary_snapshot,
)
from app.services.audit_service import AuditService
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from tests.conftest import run_alembic_upgrade


class _MutableClock:
    def __init__(self, initial: datetime) -> None:
        self._lock = threading.Lock()
        self.now = initial

    def __call__(self) -> datetime:
        with self._lock:
            return self.now

    def advance(self, **kwargs: float) -> datetime:
        with self._lock:
            self.now = self.now + timedelta(**kwargs)
            return self.now


@dataclass
class _Harness:
    engine: Any
    sf: Any
    clock: _MutableClock
    queue: AIJobQueueService
    publisher: AIResultPublisherService
    emp_actor: CurrentUser
    emp_id: uuid.UUID
    dept_id: uuid.UUID
    request_id: uuid.UUID
    document_id: uuid.UUID
    doc_sha256: str
    eval_id: uuid.UUID
    policy_doc_id: uuid.UUID
    policy_chunk_id: uuid.UUID
    policy_chunk_sha256: str


def _make_settings(db_url: str) -> Settings:
    return Settings(
        APP_ENV="test",
        DATABASE_URL=db_url,
        JWT_SECRET_KEY=SecretStr("K9!mP4#xQ8@zL2$vN7^wR5&tY1*bC6(fD3)hJ0+s"),
        ARGON2_MEMORY_COST=1024,
        ARGON2_TIME_COST=1,
        ARGON2_PARALLELISM=1,
        ARGON2_MAX_CONCURRENT=2,
        SQLITE_AUDIT_RETRY_ATTEMPTS=12,
        AI_PROVIDER="mock",
        AI_WORKER_LEASE_TTL_SEC=20.0,
        AI_WORKER_HEARTBEAT_INTERVAL_SEC=6.0,
        AI_JOB_HARD_TIMEOUT_SEC=60.0,
        AI_JOB_MAX_ATTEMPTS=3,
    )


def _valid_tr_vkn(prefix_9: str = "123456789") -> str:
    nums = [int(ch) for ch in prefix_9]
    total = 0
    for idx in range(9):
        step1 = (nums[idx] + (9 - idx)) % 10
        step2 = (step1 * (2 ** (9 - idx))) % 9
        if step1 != 0 and step2 == 0:
            step2 = 9
        total += step2
    return f"{prefix_9}{(10 - (total % 10)) % 10}"


def _build_reconciled_doc_payload(
    *,
    doc_id: uuid.UUID,
    doc_sha256: str,
    metadata_version: int = 1,
    declared_amount: Decimal = Decimal("12000.00"),
) -> DocumentAnalysisPublishInput:
    vkn = _valid_tr_vkn()
    page_text = (
        f"Tedarikci: Anadolu Teknoloji A.S. VKN: {vkn} "
        "Teklif No: TK-2026-100 Belge Tarihi: 10.05.2026 "
        "Ara Toplam: 10.000,00 TRY KDV %20 KDV Tutari: 2.000,00 TRY "
        "Genel Toplam: 12.000,00 TRY"
    )
    extraction_src = DocumentExtractionResult(
        document_sha256=doc_sha256,
        mime_type="application/pdf",
        extractor_backend=TextExtractorBackend.PYPDF_TEXT,
        extractor_version="phase5-extractor-v1",
        detected_language=DetectedLanguage.TR,
        ocr_used=False,
        page_count=1,
        pages_processed=1,
        truncated=False,
        char_count=len(page_text),
        mean_ocr_confidence=None,
        pages=(
            ExtractedPage(
                page_number=1,
                text=page_text,
                alnum_count=sum(1 for ch in page_text if ch.isalnum()),
                ocr_used=False,
            ),
        ),
        injection_signals=(),
        full_text=page_text,
    )
    raw = RawAIDocumentExtraction.model_validate(
        {
            "schema_version": "1.0",
            "document_classification": DocumentClassification.QUOTE.value,
            "detected_language": DetectedLanguage.TR.value,
            "supplier_name": {
                "raw_value": "Anadolu Teknoloji A.S.",
                "evidence_quote": "Tedarikci: Anadolu Teknoloji A.S.",
                "evidence_page": 1,
                "confidence": "0.9500",
            },
            "supplier_tax_id": {
                "raw_value": f"VKN: {vkn}",
                "evidence_quote": f"VKN: {vkn}",
                "evidence_page": 1,
                "confidence": "0.9500",
            },
            "document_number": {
                "raw_value": "TK-2026-100",
                "evidence_quote": "Teklif No: TK-2026-100",
                "evidence_page": 1,
                "confidence": "0.9500",
            },
            "document_date": {
                "raw_value": "10.05.2026",
                "evidence_quote": "Belge Tarihi: 10.05.2026",
                "evidence_page": 1,
                "confidence": "0.9500",
            },
            "currency": {
                "raw_value": "TRY",
                "evidence_quote": "Genel Toplam: 12.000,00 TRY",
                "evidence_page": 1,
                "confidence": "0.9600",
            },
            "vat_rate": {
                "raw_value": "%20",
                "evidence_quote": "KDV %20",
                "evidence_page": 1,
                "confidence": "0.9500",
            },
            "vat_amount": {
                "raw_value": "2.000,00 TRY",
                "claimed_numeric_value": "2000.00",
                "evidence_quote": "KDV Tutari: 2.000,00 TRY",
                "evidence_page": 1,
                "confidence": "0.9500",
            },
            "subtotal": {
                "raw_value": "10.000,00 TRY",
                "claimed_numeric_value": "10000.00",
                "evidence_quote": "Ara Toplam: 10.000,00 TRY",
                "evidence_page": 1,
                "confidence": "0.9500",
            },
            "grand_total": {
                "raw_value": "12.000,00 TRY",
                "claimed_numeric_value": "12000.00",
                "evidence_quote": "Genel Toplam: 12.000,00 TRY",
                "evidence_page": 1,
                "confidence": "0.9500",
            },
            "overall_confidence": "0.9500",
        }
    )
    reconciled = ExtractionReconciler.reconcile(
        raw_extraction=raw,
        extraction_source=extraction_src,
        user_declared_metadata=UserDeclaredDocumentSnapshot(
            document_amount=declared_amount,
            document_currency="TRY",
        ),
        date_locale_hint="tr",
    )
    return DocumentAnalysisPublishInput(
        document_id=doc_id,
        document_sha256=doc_sha256,
        document_metadata_version=metadata_version,
        text_artifact=TextArtifactPublishInput.from_extraction_result(extraction_src),
        reconciled_extraction=reconciled,
        token_usage=TokenUsage(input_tokens=120, output_tokens=80, total_tokens=200),
        latency_ms=42,
    )


def _enqueue_and_claim_doc_job(
    h: _Harness, *, worker_id: str = "worker-doc-1"
) -> Any:
    enq = h.queue.enqueue_job(
        h.emp_actor,
        AIJobEnqueueRequest(
            job_type=AIJobType.DOCUMENT_ANALYSIS,
            request_id=h.request_id,
            document_id=h.document_id,
        ),
    )
    claimed = h.queue.claim_next_job(worker_id=worker_id)
    assert claimed is not None and claimed.id == enq.job.id
    return claimed


def _enqueue_and_claim_summary_job(
    h: _Harness, *, worker_id: str = "worker-sum-1"
) -> tuple[Any, RequestSummaryPublishInput]:
    with h.sf() as db:
        snap = capture_request_summary_snapshot(db, request_id=h.request_id)

    enq = h.queue.enqueue_job(
        h.emp_actor,
        AIJobEnqueueRequest(
            job_type=AIJobType.REQUEST_SUMMARY,
            request_id=h.request_id,
            rule_evaluation_id_at_enqueue=snap.latest_rule_evaluation_id,
            analyses_digest_at_enqueue=snap.analyses_digest,
        ),
    )
    claimed = h.queue.claim_next_job(
        worker_id=worker_id, job_type=AIJobType.REQUEST_SUMMARY
    )
    assert claimed is not None and claimed.id == enq.job.id

    payload = RequestSummaryPublishInput(
        request_id=h.request_id,
        request_version_at_run=snap.request_version,
        documents_digest_at_run=snap.documents_digest,
        rule_evaluation_id=snap.latest_rule_evaluation_id,
        analyses_digest_at_run=snap.analyses_digest,
        language=PolicyLanguage.TR,
        summary_text="Talep ve ekli teklif tutarlidir; yonetici incelemesine hazirdir.",
        key_findings=["Teklif toplami 12.000,00 TRY ile talep ile uyumlu."],
        discrepancy_highlights=[],
        recommended_human_checks=["Tedarikci VKN dogrulamasini teyit edin."],
        disclaimer="Bu ozet yalnizca danisma amaclidir; baglayici onay yerine gecmez.",
        citations=[
            SummaryCitationPublishInput(
                policy_document_id=h.policy_doc_id,
                policy_chunk_id=h.policy_chunk_id,
                policy_code="POL-PROC-01",
                policy_version=1,
                section_ref="Madde 2.1",
                heading="Teklif Dogrulama Ilkesi",
                chunk_sha256=h.policy_chunk_sha256,
                quoted_excerpt="Tum tekliflerde VKN ve toplam tutar eslesmesi kontrol edilir.",
                citation_order=0,
            )
        ],
    )
    return claimed, payload


@pytest.fixture(scope="module")
def _migrated_template_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    tpl_dir = tmp_path_factory.mktemp("adim62_tpl")
    tpl_file = tpl_dir / "template_head.db"
    run_alembic_upgrade(f"sqlite:///{tpl_file.as_posix()}")
    return tpl_file


@pytest.fixture
def harness(tmp_path: Path, _migrated_template_db: Path) -> Any:
    db_file = tmp_path / "adim62.db"
    shutil.copyfile(_migrated_template_db, db_file)
    db_url = f"sqlite:///{db_file.as_posix()}"
    settings = _make_settings(db_url)
    engine = create_db_engine(db_url, busy_timeout_ms=settings.SQLITE_BUSY_TIMEOUT_MS)
    sf = create_session_factory(engine)
    clock = _MutableClock(datetime(2026, 7, 1, 9, 0, 0, tzinfo=UTC))

    def _seed(db: Session) -> dict[str, Any]:
        dept = Department(code="ENG", name="Engineering", cost_center="CC-100")
        db.add(dept)
        db.flush()

        emp = User(
            email="emp@p5s62.example",
            full_name="Eng Requester",
            password_hash="argon2-hash",
            role=Role.EMPLOYEE.value,
            department_id=dept.id,
            is_active=True,
        )
        admin = User(
            email="admin@p5s62.example",
            full_name="Sys Admin",
            password_hash="argon2-hash",
            role=Role.SYSTEM_ADMIN.value,
            department_id=dept.id,
            is_active=True,
        )
        db.add_all([emp, admin])
        db.flush()

        req = PurchaseRequest(
            request_number="PR-2026-000620",
            requester_id=emp.id,
            department_id=dept.id,
            title="Rack Server Acquisition",
            description="Purchase request for ADIM 6.2 publish tests.",
            category="IT_EQUIPMENT",
            currency="TRY",
            declared_amount=Decimal("12000.00"),
            computed_subtotal=Decimal("10000.00"),
            computed_tax_total=Decimal("2000.00"),
            computed_total=Decimal("12000.00"),
            base_currency="TRY",
            fiscal_year=2026,
            fiscal_quarter=3,
            status=PurchaseRequestStatus.DRAFT.value,
            version=1,
        )
        db.add(req)
        db.flush()

        doc_sha = hashlib.sha256(b"initial-quote-pdf-v1").hexdigest()
        doc = Document(
            request_id=req.id,
            uploaded_by=emp.id,
            doc_type=DocumentType.QUOTE.value,
            metadata_source=DocumentMetadataSource.USER_DECLARED.value,
            original_filename_sanitized="quote_v1.pdf",
            storage_key=f"isolated/{req.id}/quote_{uuid.uuid4().hex}.pdf",
            mime_type_verified="application/pdf",
            size_bytes=8192,
            sha256_hash=doc_sha,
            document_amount=Decimal("12000.00"),
            document_currency="TRY",
            metadata_version=1,
            is_active=True,
        )
        db.add(doc)
        db.flush()

        ev = RuleEvaluation(
            request_id=req.id,
            triggered_by=emp.id,
            request_version=1,
            documents_digest=hashlib.sha256(b"eval-docs-v1").hexdigest(),
            input_snapshot_json="{}",
            has_blocking_findings=False,
            risk_score=10,
            risk_level=RiskLevel.LOW.value,
            recommended_approval_chain_json='["DEPARTMENT_MANAGER"]',
            evaluated_at=clock(),
        )
        db.add(ev)
        db.flush()

        pol_doc = PolicyDocument(
            policy_code="POL-PROC-01",
            version=1,
            title="Kurumsal Teklif Dogrulama Politikasi",
            language=PolicyLanguage.TR.value,
            effective_date=datetime(2026, 1, 1, tzinfo=UTC).date(),
            is_active=True,
            sha256_hash=hashlib.sha256(b"pol-proc-01-v1").hexdigest(),
            department_id=None,
            created_by=admin.id,
            created_at=clock(),
        )
        db.add(pol_doc)
        db.flush()

        chunk_content = "Tum tekliflerde VKN ve toplam tutar eslesmesi kontrol edilir."
        chunk_sha = hashlib.sha256(chunk_content.encode("utf-8")).hexdigest()
        pol_chunk = PolicyChunk(
            policy_document_id=pol_doc.id,
            policy_code="POL-PROC-01",
            policy_version=1,
            section_ref="Madde 2.1",
            heading="Teklif Dogrulama Ilkesi",
            content=chunk_content,
            search_text_normalized="tum tekliflerde vkn ve toplam tutar eslesmesi",
            chunk_sha256=chunk_sha,
            language=PolicyLanguage.TR.value,
            chunk_order=0,
            is_active=True,
            created_at=clock(),
        )
        db.add(pol_chunk)
        db.flush()

        return {
            "emp_actor": CurrentUser(
                id=emp.id,
                email=emp.email,
                full_name=emp.full_name,
                role=Role.EMPLOYEE,
                department_id=dept.id,
                token_version=1,
                is_active=True,
            ),
            "emp_id": emp.id,
            "dept_id": dept.id,
            "request_id": req.id,
            "document_id": doc.id,
            "doc_sha256": doc_sha,
            "eval_id": ev.id,
            "policy_doc_id": pol_doc.id,
            "policy_chunk_id": pol_chunk.id,
            "policy_chunk_sha256": chunk_sha,
        }

    seeded = run_locked_write_transaction(engine, _seed)
    h = _Harness(
        engine=engine,
        sf=sf,
        clock=clock,
        queue=AIJobQueueService(settings=settings, engine=engine, clock=clock),
        publisher=AIResultPublisherService(settings=settings, engine=engine, clock=clock),
        **seeded,
    )
    try:
        yield h
    finally:
        engine.dispose()


def test_publish_document_analysis_success(harness: _Harness) -> None:
    claimed = _enqueue_and_claim_doc_job(harness)
    payload = _build_reconciled_doc_payload(
        doc_id=harness.document_id, doc_sha256=harness.doc_sha256
    )

    res = harness.publisher.publish_document_analysis(
        job_id=claimed.id,
        worker_id="worker-doc-1",
        lease_generation=claimed.lease_generation,
        payload=payload,
    )

    assert res.published is True
    assert res.outcome == "PUBLISHED"
    assert res.stale_reason is None
    assert res.job.status == AIJobStatus.COMPLETED
    assert res.job.worker_lease_owner is None
    assert res.job.lease_expires_at is None
    assert res.analysis is not None
    assert res.analysis.is_latest is True
    assert res.analysis.analysis_seq == 1
    assert res.analysis.document_sha256 == harness.doc_sha256
    assert res.analysis.document_metadata_version == 1

    with harness.sf() as db:
        req_row = db.execute(
            select(PurchaseRequest).where(PurchaseRequest.id == harness.request_id)
        ).scalar_one()
        assert req_row.version == 1
        assert req_row.status == PurchaseRequestStatus.DRAFT.value
        assert AuditService.verify_chain(db).valid is True


def test_publish_document_analysis_rejects_changed_document_sha256(
    harness: _Harness,
) -> None:
    claimed = _enqueue_and_claim_doc_job(harness)
    payload = _build_reconciled_doc_payload(
        doc_id=harness.document_id, doc_sha256=harness.doc_sha256
    )

    def _mutate_sha(db: Session) -> None:
        doc = db.execute(
            select(Document).where(Document.id == harness.document_id)
        ).scalar_one()
        doc.sha256_hash = hashlib.sha256(b"replaced-pdf-content").hexdigest()

    run_locked_write_transaction(harness.engine, _mutate_sha)

    res = harness.publisher.publish_document_analysis(
        job_id=claimed.id,
        worker_id="worker-doc-1",
        lease_generation=claimed.lease_generation,
        payload=payload,
    )
    assert res.published is False
    assert res.outcome == "STALE"
    assert res.stale_reason == "DOCUMENT_SHA256_MISMATCH"
    assert res.job.status == AIJobStatus.STALE

    with harness.sf() as db:
        assert db.execute(select(DocumentAIAnalysis)).scalars().all() == []
        assert AuditService.verify_chain(db).valid is True


def test_publish_document_analysis_rejects_changed_metadata_version(
    harness: _Harness,
) -> None:
    claimed = _enqueue_and_claim_doc_job(harness)
    payload = _build_reconciled_doc_payload(
        doc_id=harness.document_id, doc_sha256=harness.doc_sha256
    )

    def _bump_meta(db: Session) -> None:
        doc = db.execute(
            select(Document).where(Document.id == harness.document_id)
        ).scalar_one()
        doc.metadata_version = 2

    run_locked_write_transaction(harness.engine, _bump_meta)

    res = harness.publisher.publish_document_analysis(
        job_id=claimed.id,
        worker_id="worker-doc-1",
        lease_generation=claimed.lease_generation,
        payload=payload,
    )
    assert res.published is False
    assert res.outcome == "STALE"
    assert res.stale_reason == "DOCUMENT_METADATA_VERSION_MISMATCH"
    assert res.job.status == AIJobStatus.STALE

    with harness.sf() as db:
        assert db.execute(select(DocumentAIAnalysis)).scalars().all() == []


def test_publish_document_analysis_rejects_inactive_document(harness: _Harness) -> None:
    claimed = _enqueue_and_claim_doc_job(harness)
    payload = _build_reconciled_doc_payload(
        doc_id=harness.document_id, doc_sha256=harness.doc_sha256
    )

    def _deactivate(db: Session) -> None:
        doc = db.execute(
            select(Document).where(Document.id == harness.document_id)
        ).scalar_one()
        doc.is_active = False

    run_locked_write_transaction(harness.engine, _deactivate)

    res = harness.publisher.publish_document_analysis(
        job_id=claimed.id,
        worker_id="worker-doc-1",
        lease_generation=claimed.lease_generation,
        payload=payload,
    )
    assert res.published is False
    assert res.outcome == "STALE"
    assert res.stale_reason == "DOCUMENT_INACTIVE"
    assert res.job.status == AIJobStatus.STALE

    with harness.sf() as db:
        assert db.execute(select(DocumentAIAnalysis)).scalars().all() == []


def test_publish_document_analysis_rejects_cancelled_job(harness: _Harness) -> None:
    claimed = _enqueue_and_claim_doc_job(harness)
    payload = _build_reconciled_doc_payload(
        doc_id=harness.document_id, doc_sha256=harness.doc_sha256
    )
    harness.queue.cancel_job(harness.emp_actor, job_id=claimed.id, reason="User cancelled")

    with pytest.raises(ConflictError) as exc:
        harness.publisher.publish_document_analysis(
            job_id=claimed.id,
            worker_id="worker-doc-1",
            lease_generation=claimed.lease_generation,
            payload=payload,
        )
    assert exc.value.error_code == "JOB_FENCING_CANCELLED"

    with harness.sf() as db:
        assert db.execute(select(DocumentAIAnalysis)).scalars().all() == []


def test_publish_document_analysis_rejects_stale_lease_generation(
    harness: _Harness,
) -> None:
    claimed = _enqueue_and_claim_doc_job(harness)
    payload = _build_reconciled_doc_payload(
        doc_id=harness.document_id, doc_sha256=harness.doc_sha256
    )

    with pytest.raises(ConflictError) as exc:
        harness.publisher.publish_document_analysis(
            job_id=claimed.id,
            worker_id="worker-doc-1",
            lease_generation=claimed.lease_generation - 1,
            payload=payload,
        )
    assert exc.value.error_code == "JOB_FENCING_STALE_GENERATION"

    with harness.sf() as db:
        assert db.execute(select(DocumentAIAnalysis)).scalars().all() == []


def test_publish_document_analysis_rejects_wrong_worker_owner(
    harness: _Harness,
) -> None:
    claimed = _enqueue_and_claim_doc_job(harness, worker_id="worker-real")
    payload = _build_reconciled_doc_payload(
        doc_id=harness.document_id, doc_sha256=harness.doc_sha256
    )

    with pytest.raises(ConflictError) as exc:
        harness.publisher.publish_document_analysis(
            job_id=claimed.id,
            worker_id="worker-imposter",
            lease_generation=claimed.lease_generation,
            payload=payload,
        )
    assert exc.value.error_code == "JOB_FENCING_OWNER_MISMATCH"

    with harness.sf() as db:
        assert db.execute(select(DocumentAIAnalysis)).scalars().all() == []


def test_publish_document_analysis_rejects_expired_lease(harness: _Harness) -> None:
    claimed = _enqueue_and_claim_doc_job(harness)
    payload = _build_reconciled_doc_payload(
        doc_id=harness.document_id, doc_sha256=harness.doc_sha256
    )
    harness.clock.advance(seconds=21)

    with pytest.raises(ConflictError) as exc:
        harness.publisher.publish_document_analysis(
            job_id=claimed.id,
            worker_id="worker-doc-1",
            lease_generation=claimed.lease_generation,
            payload=payload,
        )
    assert exc.value.error_code == "JOB_LEASE_EXPIRED"

    with harness.sf() as db:
        assert db.execute(select(DocumentAIAnalysis)).scalars().all() == []


def test_publish_document_analysis_rejects_exceeded_hard_deadline(
    harness: _Harness,
) -> None:
    claimed = _enqueue_and_claim_doc_job(harness)
    payload = _build_reconciled_doc_payload(
        doc_id=harness.document_id, doc_sha256=harness.doc_sha256
    )
    for _ in range(3):
        harness.clock.advance(seconds=15)
        harness.queue.heartbeat_job(
            job_id=claimed.id,
            worker_id="worker-doc-1",
            lease_generation=claimed.lease_generation,
        )
    harness.clock.advance(seconds=15)

    with pytest.raises(ConflictError) as exc:
        harness.publisher.publish_document_analysis(
            job_id=claimed.id,
            worker_id="worker-doc-1",
            lease_generation=claimed.lease_generation,
            payload=payload,
        )
    assert exc.value.error_code == "JOB_HARD_DEADLINE_EXCEEDED"

    with harness.sf() as db:
        assert db.execute(select(DocumentAIAnalysis)).scalars().all() == []


def test_publish_document_analysis_old_worker_cannot_overwrite_newer_latest_analysis(
    harness: _Harness,
) -> None:
    # Job 1 claimed at T+0 while Worker 2 eventually supersedes it before Worker 1 publishes.
    old_job = _enqueue_and_claim_doc_job(harness, worker_id="worker-old")
    payload = _build_reconciled_doc_payload(
        doc_id=harness.document_id, doc_sha256=harness.doc_sha256
    )

    # 1) Lease expires -> reaper requeues -> Worker 2 publishes (gen=3) -> Worker 1 fenced.
    harness.clock.advance(seconds=21)
    harness.queue.reap_expired_jobs(reaper_id="reaper-1")
    harness.clock.advance(seconds=6)
    newer_claim = harness.queue.claim_next_job(worker_id="worker-new")
    assert newer_claim is not None and newer_claim.lease_generation == 3

    pub_new = harness.publisher.publish_document_analysis(
        job_id=newer_claim.id,
        worker_id="worker-new",
        lease_generation=newer_claim.lease_generation,
        payload=payload,
    )
    assert pub_new.published is True
    assert pub_new.analysis is not None

    with pytest.raises(ConflictError) as old_exc:
        harness.publisher.publish_document_analysis(
            job_id=old_job.id,
            worker_id="worker-old",
            lease_generation=old_job.lease_generation,
            payload=payload,
        )
    assert old_exc.value.error_code == "JOB_FENCING_STALE_GENERATION"

    # 2) Older job (created_at < latest analysis created_at) with live lease is marked STALE.
    def _insert_older_running_job(db: Session) -> uuid.UUID:
        older_id = uuid.uuid4()
        t_before = datetime(2026, 6, 30, 23, 0, 0, tzinfo=UTC)
        j = AIAnalysisJob(
            id=older_id,
            job_type=AIJobType.DOCUMENT_ANALYSIS.value,
            request_id=harness.request_id,
            document_id=harness.document_id,
            document_sha256=harness.doc_sha256,
            document_metadata_version=1,
            request_version_at_enqueue=1,
            documents_digest_at_enqueue="0" * 64,
            status=AIJobStatus.VALIDATING.value,
            provider_name="mock",
            model_name="mock-deterministic-v1",
            prompt_version="v1",
            attempt_count=1,
            max_attempts=3,
            cancel_requested=False,
            requested_by=harness.emp_id,
            worker_lease_owner="worker-legacy",
            lease_generation=1,
            lease_expires_at=harness.clock() + timedelta(seconds=20),
            deadline_at=harness.clock() + timedelta(seconds=60),
            started_at=t_before,
            created_at=t_before,
            updated_at=t_before,
        )
        db.add(j)
        return older_id

    older_job_id = run_locked_write_transaction(harness.engine, _insert_older_running_job)
    stale_res = harness.publisher.publish_document_analysis(
        job_id=older_job_id,
        worker_id="worker-legacy",
        lease_generation=1,
        payload=payload,
    )
    assert stale_res.published is False
    assert stale_res.outcome == "STALE"
    assert stale_res.stale_reason == "NEWER_ANALYSIS_ALREADY_PUBLISHED"

    with harness.sf() as db:
        analyses = list(
            db.execute(
                select(DocumentAIAnalysis).where(
                    DocumentAIAnalysis.document_id == harness.document_id
                )
            )
            .scalars()
            .all()
        )
        assert len(analyses) == 1
        assert analyses[0].id == pub_new.analysis.id
        assert analyses[0].is_latest is True


def test_publish_document_analysis_atomic_supersede_of_previous_latest(
    harness: _Harness,
) -> None:
    claim_1 = _enqueue_and_claim_doc_job(harness, worker_id="worker-1")
    payload_1 = _build_reconciled_doc_payload(
        doc_id=harness.document_id, doc_sha256=harness.doc_sha256
    )
    res_1 = harness.publisher.publish_document_analysis(
        job_id=claim_1.id,
        worker_id="worker-1",
        lease_generation=claim_1.lease_generation,
        payload=payload_1,
    )
    assert res_1.published is True and res_1.analysis is not None

    # Advance time & publish second analysis (metadata_version stays 1, model/re-run later)
    harness.clock.advance(seconds=5)
    claim_2 = _enqueue_and_claim_doc_job(harness, worker_id="worker-2")
    payload_2 = _build_reconciled_doc_payload(
        doc_id=harness.document_id, doc_sha256=harness.doc_sha256
    )
    res_2 = harness.publisher.publish_document_analysis(
        job_id=claim_2.id,
        worker_id="worker-2",
        lease_generation=claim_2.lease_generation,
        payload=payload_2,
    )
    assert res_2.published is True and res_2.analysis is not None
    assert res_2.superseded_analysis_id == res_1.analysis.id
    assert res_2.analysis.analysis_seq == 2
    assert res_2.analysis.is_latest is True
    # Reuses append-only DocumentTextArtifact on identical (doc_id, sha256, extractor_version)
    assert res_2.text_artifact_id == res_1.text_artifact_id

    with harness.sf() as db:
        rows = list(
            db.execute(
                select(DocumentAIAnalysis)
                .where(DocumentAIAnalysis.document_id == harness.document_id)
                .order_by(DocumentAIAnalysis.analysis_seq.asc())
            )
            .scalars()
            .all()
        )
        assert len(rows) == 2
        assert rows[0].is_latest is False
        assert rows[0].superseded_at is not None
        assert rows[0].superseded_reason == "SUPERSEDED_BY_NEWER_ANALYSIS"
        assert rows[1].is_latest is True
        assert rows[1].superseded_at is None
        assert AuditService.verify_chain(db).valid is True


def test_publish_document_analysis_rolls_back_completely_on_mid_tx_error(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claimed = _enqueue_and_claim_doc_job(harness)
    payload = _build_reconciled_doc_payload(
        doc_id=harness.document_id,
        doc_sha256=harness.doc_sha256,
        declared_amount=Decimal("9999.00"),  # generates real discrepancy rows before rollback
    )

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("Injected failure after flush")

    monkeypatch.setattr(AuditService, "record_in_tx", staticmethod(_boom))

    with pytest.raises(RuntimeError, match="Injected failure"):
        harness.publisher.publish_document_analysis(
            job_id=claimed.id,
            worker_id="worker-doc-1",
            lease_generation=claimed.lease_generation,
            payload=payload,
        )

    with harness.sf() as db:
        assert db.execute(select(DocumentAIAnalysis)).scalars().all() == []
        assert db.execute(select(DocumentDiscrepancy)).scalars().all() == []
        assert db.execute(select(DocumentTextArtifact)).scalars().all() == []
        job_row = db.execute(
            select(AIAnalysisJob).where(AIAnalysisJob.id == claimed.id)
        ).scalar_one()
        assert job_row.status == AIJobStatus.EXTRACTING_TEXT.value


def test_publish_document_analysis_links_text_artifact_and_discrepancies_accurately(
    harness: _Harness,
) -> None:
    claimed = _enqueue_and_claim_doc_job(harness)
    payload = _build_reconciled_doc_payload(
        doc_id=harness.document_id,
        doc_sha256=harness.doc_sha256,
        declared_amount=Decimal("9500.00"),  # differs from extracted 12000.00
    )

    res = harness.publisher.publish_document_analysis(
        job_id=claimed.id,
        worker_id="worker-doc-1",
        lease_generation=claimed.lease_generation,
        payload=payload,
    )
    assert res.published is True and res.analysis is not None
    assert res.discrepancy_count >= 1

    with harness.sf() as db:
        art = db.execute(
            select(DocumentTextArtifact).where(
                DocumentTextArtifact.id == res.text_artifact_id
            )
        ).scalar_one()
        assert art.document_id == harness.document_id
        assert art.document_sha256 == harness.doc_sha256
        assert art.extractor_backend == TextExtractorBackend.PYPDF_TEXT.value

        discs = list(
            db.execute(
                select(DocumentDiscrepancy).where(
                    DocumentDiscrepancy.analysis_id == res.analysis.id
                )
            )
            .scalars()
            .all()
        )
        assert len(discs) == res.discrepancy_count
        assert all(d.request_id == harness.request_id for d in discs)
        assert all(d.document_id == harness.document_id for d in discs)
        assert any("12000" in (d.ai_extracted_value or "") for d in discs)


def test_publish_request_summary_success_and_atomic_supersede(harness: _Harness) -> None:
    claimed_1, payload_1 = _enqueue_and_claim_summary_job(harness, worker_id="w-sum-1")
    res_1 = harness.publisher.publish_request_summary(
        job_id=claimed_1.id,
        worker_id="w-sum-1",
        lease_generation=claimed_1.lease_generation,
        payload=payload_1,
    )
    assert res_1.published is True and res_1.summary is not None
    assert res_1.summary.summary_seq == 1
    assert res_1.summary.is_latest is True
    assert res_1.job.status == AIJobStatus.COMPLETED

    harness.clock.advance(seconds=5)
    claimed_2, payload_2 = _enqueue_and_claim_summary_job(harness, worker_id="w-sum-2")
    res_2 = harness.publisher.publish_request_summary(
        job_id=claimed_2.id,
        worker_id="w-sum-2",
        lease_generation=claimed_2.lease_generation,
        payload=payload_2,
    )
    assert res_2.published is True and res_2.summary is not None
    assert res_2.superseded_summary_id == res_1.summary.id
    assert res_2.summary.summary_seq == 2
    assert res_2.summary.is_latest is True

    with harness.sf() as db:
        rows = list(
            db.execute(
                select(RequestAISummary)
                .where(RequestAISummary.request_id == harness.request_id)
                .order_by(RequestAISummary.summary_seq.asc())
            )
            .scalars()
            .all()
        )
        assert len(rows) == 2
        assert rows[0].is_latest is False
        assert rows[0].superseded_reason == "SUPERSEDED_BY_NEWER_SUMMARY"
        assert rows[1].is_latest is True
        req_row = db.execute(
            select(PurchaseRequest).where(PurchaseRequest.id == harness.request_id)
        ).scalar_one()
        assert req_row.version == 1
        assert req_row.status == PurchaseRequestStatus.DRAFT.value
        assert AuditService.verify_chain(db).valid is True


def test_publish_request_summary_rejects_changed_request_version(
    harness: _Harness,
) -> None:
    claimed, payload = _enqueue_and_claim_summary_job(harness)

    def _bump_req_ver(db: Session) -> None:
        req = db.execute(
            select(PurchaseRequest).where(PurchaseRequest.id == harness.request_id)
        ).scalar_one()
        req.version = 2

    run_locked_write_transaction(harness.engine, _bump_req_ver)

    res = harness.publisher.publish_request_summary(
        job_id=claimed.id,
        worker_id="worker-sum-1",
        lease_generation=claimed.lease_generation,
        payload=payload,
    )
    assert res.published is False
    assert res.outcome == "STALE"
    assert res.stale_reason == "REQUEST_VERSION_MISMATCH"
    assert res.job.status == AIJobStatus.STALE

    with harness.sf() as db:
        assert db.execute(select(RequestAISummary)).scalars().all() == []


def test_publish_request_summary_rejects_changed_documents_digest(
    harness: _Harness,
) -> None:
    claimed, payload = _enqueue_and_claim_summary_job(harness)

    def _change_doc_meta(db: Session) -> None:
        doc = db.execute(
            select(Document).where(Document.id == harness.document_id)
        ).scalar_one()
        doc.document_amount = Decimal("15500.00")

    run_locked_write_transaction(harness.engine, _change_doc_meta)

    res = harness.publisher.publish_request_summary(
        job_id=claimed.id,
        worker_id="worker-sum-1",
        lease_generation=claimed.lease_generation,
        payload=payload,
    )
    assert res.published is False
    assert res.outcome == "STALE"
    assert res.stale_reason == "DOCUMENTS_DIGEST_MISMATCH"
    assert res.job.status == AIJobStatus.STALE

    with harness.sf() as db:
        assert db.execute(select(RequestAISummary)).scalars().all() == []


def test_publish_request_summary_rejects_changed_latest_rule_evaluation_id(
    harness: _Harness,
) -> None:
    claimed, payload = _enqueue_and_claim_summary_job(harness)
    harness.clock.advance(seconds=3)

    def _add_newer_eval(db: Session) -> None:
        new_ev = RuleEvaluation(
            request_id=harness.request_id,
            triggered_by=harness.emp_id,
            request_version=1,
            documents_digest=hashlib.sha256(b"eval-docs-v2").hexdigest(),
            input_snapshot_json="{}",
            has_blocking_findings=False,
            risk_score=15,
            risk_level=RiskLevel.LOW.value,
            recommended_approval_chain_json='["DEPARTMENT_MANAGER"]',
            evaluated_at=harness.clock(),
        )
        db.add(new_ev)

    run_locked_write_transaction(harness.engine, _add_newer_eval)

    res = harness.publisher.publish_request_summary(
        job_id=claimed.id,
        worker_id="worker-sum-1",
        lease_generation=claimed.lease_generation,
        payload=payload,
    )
    assert res.published is False
    assert res.outcome == "STALE"
    assert res.stale_reason == "RULE_EVALUATION_MISMATCH"
    assert res.job.status == AIJobStatus.STALE

    with harness.sf() as db:
        assert db.execute(select(RequestAISummary)).scalars().all() == []


def test_publish_request_summary_rejects_changed_analyses_digest(
    harness: _Harness,
) -> None:
    claimed_sum, payload_sum = _enqueue_and_claim_summary_job(harness)

    # Publish a document analysis AFTER summary job was queued with empty analyses digest
    harness.clock.advance(seconds=2)
    claimed_doc = _enqueue_and_claim_doc_job(harness, worker_id="worker-doc-concurrent")
    doc_payload = _build_reconciled_doc_payload(
        doc_id=harness.document_id, doc_sha256=harness.doc_sha256
    )
    pub_doc = harness.publisher.publish_document_analysis(
        job_id=claimed_doc.id,
        worker_id="worker-doc-concurrent",
        lease_generation=claimed_doc.lease_generation,
        payload=doc_payload,
    )
    assert pub_doc.published is True

    res_sum = harness.publisher.publish_request_summary(
        job_id=claimed_sum.id,
        worker_id="worker-sum-1",
        lease_generation=claimed_sum.lease_generation,
        payload=payload_sum,
    )
    assert res_sum.published is False
    assert res_sum.outcome == "STALE"
    assert res_sum.stale_reason == "ANALYSES_DIGEST_MISMATCH"
    assert res_sum.job.status == AIJobStatus.STALE

    with harness.sf() as db:
        assert db.execute(select(RequestAISummary)).scalars().all() == []


def test_publish_request_summary_binds_citations_to_version_pinned_policy_chunks(
    harness: _Harness,
) -> None:
    claimed, payload = _enqueue_and_claim_summary_job(harness)

    # Corrupt chunk hash -> rejected with ValidationDomainError, ZERO summary saved
    bad_cit = payload.citations[0].model_copy(update={"chunk_sha256": "f" * 64})
    bad_payload = payload.model_copy(update={"citations": [bad_cit]})
    with pytest.raises(ValidationDomainError) as cit_exc:
        harness.publisher.publish_request_summary(
            job_id=claimed.id,
            worker_id="worker-sum-1",
            lease_generation=claimed.lease_generation,
            payload=bad_payload,
        )
    assert cit_exc.value.error_code == "INVALID_SUMMARY_CITATION"

    with harness.sf() as db:
        assert db.execute(select(RequestAISummary)).scalars().all() == []
        assert db.execute(select(RequestAISummaryCitation)).scalars().all() == []

    # Valid pinned citation succeeds & persists foreign keys + citation_order cleanly
    res = harness.publisher.publish_request_summary(
        job_id=claimed.id,
        worker_id="worker-sum-1",
        lease_generation=claimed.lease_generation,
        payload=payload,
    )
    assert res.published is True and res.summary is not None
    assert res.citation_count == 1
    assert len(res.summary.citations) == 1
    cit = res.summary.citations[0]
    assert cit.summary_id == res.summary.id
    assert cit.policy_document_id == harness.policy_doc_id
    assert cit.policy_chunk_id == harness.policy_chunk_id
    assert cit.policy_code == "POL-PROC-01"
    assert cit.policy_version == 1
    assert cit.chunk_sha256 == harness.policy_chunk_sha256


def test_concurrent_cancel_and_publish_race_produces_single_consistent_outcome(
    harness: _Harness,
) -> None:
    claimed = _enqueue_and_claim_doc_job(harness, worker_id="worker-race")
    payload = _build_reconciled_doc_payload(
        doc_id=harness.document_id, doc_sha256=harness.doc_sha256
    )
    barrier = threading.Barrier(2)

    def _run_cancel() -> str:
        barrier.wait(timeout=10)
        try:
            res = harness.queue.cancel_job(
                harness.emp_actor, job_id=claimed.id, reason="Race cancel"
            )
            return f"CANCEL_OK:{res.status.value}"
        except ConflictError as exc:
            return f"CANCEL_ERR:{exc.error_code}"

    def _run_publish() -> str:
        barrier.wait(timeout=10)
        try:
            res = harness.publisher.publish_document_analysis(
                job_id=claimed.id,
                worker_id="worker-race",
                lease_generation=claimed.lease_generation,
                payload=payload,
            )
            return f"PUBLISH_OK:{res.outcome}"
        except ConflictError as exc:
            return f"PUBLISH_ERR:{exc.error_code}"

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_c = pool.submit(_run_cancel)
        f_p = pool.submit(_run_publish)
        out_c = f_c.result(timeout=10)
        out_p = f_p.result(timeout=10)

    with harness.sf() as db:
        job_row = db.execute(
            select(AIAnalysisJob).where(AIAnalysisJob.id == claimed.id)
        ).scalar_one()
        analyses = list(db.execute(select(DocumentAIAnalysis)).scalars().all())

        if out_c == "CANCEL_OK:CANCELLED":
            assert out_p == "PUBLISH_ERR:JOB_FENCING_CANCELLED"
            assert job_row.status == AIJobStatus.CANCELLED.value
            assert analyses == []
        else:
            assert out_c == "CANCEL_ERR:INVALID_JOB_STATE_TRANSITION"
            assert out_p == "PUBLISH_OK:PUBLISHED"
            assert job_row.status == AIJobStatus.COMPLETED.value
            assert len(analyses) == 1
            assert analyses[0].is_latest is True

        assert AuditService.verify_chain(db).valid is True
