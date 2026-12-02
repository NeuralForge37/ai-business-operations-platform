"""Integration tests for AIAnalysisService E2E worker flows and PRECHECK submit gate."""

from __future__ import annotations

import hashlib
import io
import shutil
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from app.ai.document_processor import DocumentExtractionResult, DocumentProcessor
from app.ai.exceptions import AIProviderError
from app.ai.providers import AIProviderResponse, MockAIProvider
from app.core.authorization import CurrentUser
from app.core.config import Settings
from app.core.database import (
    create_db_engine,
    create_session_factory,
    run_locked_write_transaction,
)
from app.core.exceptions import ConflictError
from app.core.storage import LocalIsolatedStorage
from app.models.ai import (
    AIAnalysisJob,
    AIJobStatus,
    AIJobType,
    DocumentAIAnalysis,
    DocumentDiscrepancy,
    DocumentTextArtifact,
    RequestAISummary,
    RequestAISummaryCitation,
)
from app.models.approval import ApprovalEvent, ApprovalStep, ApprovalWorkflow
from app.models.audit import AuditLog
from app.models.department import Department
from app.models.document import Document, DocumentType
from app.models.evaluation import RuleEvaluation
from app.models.policy import PolicyLanguage
from app.models.procurement import (
    DepartmentBudget,
    PurchaseRequest,
    PurchaseRequestItem,
    PurchaseRequestStatus,
)
from app.models.user import Role, User
from app.schemas.document import DocumentMetadataUpdateRequest
from app.schemas.policy import (
    AIPrecheckGateConfig,
    AIPrecheckGateUpsertRequest,
    PolicyDocumentCreateRequest,
    PolicySectionInput,
)
from app.services.ai_analysis_service import AIAnalysisService
from app.services.ai_job_queue import AIJobQueueService
from app.services.ai_result_publisher import AIResultPublisherService
from app.services.approval_service import ApprovalService
from app.services.audit_service import AuditService
from app.services.document_service import DocumentService
from app.services.policy_service import PolicyService
from app.services.reference_service import ReferenceService
from pydantic import SecretStr
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.datastructures import Headers, UploadFile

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


def _build_digital_quote_pdf(*, declared_total_str: str = "12.000,00 TRY") -> bytes:
    vkn = _valid_tr_vkn()
    lines = [
        "Tedarikci: Anadolu Teknoloji A.S.",
        f"VKN: {vkn}",
        "Teklif No: TK-2026-900",
        "Belge Tarihi: 15.06.2026",
        "Vade Tarihi: 15.07.2026",
        "Para Birimi: TRY",
        "Ara Toplam: 10.000,00 TRY",
        "KDV %20",
        "KDV Tutari: 2.000,00 TRY",
        f"Genel Toplam: {declared_total_str}",
        "Odeme Kosulu: 30 gun vadeli banka havalesi ile odeme yapilacaktir.",
    ]
    writer = PdfWriter()
    page = writer.add_blank_page(width=600, height=800)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
    )
    ops: list[bytes] = [b"BT /F1 11 Tf 40 760 Td "]
    for idx, line in enumerate(lines):
        escaped = (
            line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        ).encode("latin-1", "replace")
        if idx > 0:
            ops.append(b"0 -18 Td ")
        ops.append(b"(" + escaped + b") Tj ")
    ops.append(b"ET")
    stream = DecodedStreamObject()
    stream.set_data(b"".join(ops))
    page[NameObject("/Contents")] = writer._add_object(stream)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_upload_file(filename: str, content: bytes) -> UploadFile:
    return UploadFile(
        file=io.BytesIO(content),
        filename=filename,
        headers=Headers({"content-type": "application/pdf"}),
    )


def _settings_for(db_url: str, upload_dir: Path) -> Settings:
    return Settings(
        APP_ENV="test",
        DATABASE_URL=db_url,
        UPLOAD_STORAGE_DIR=str(upload_dir),
        JWT_SECRET_KEY=SecretStr("K9!mP4#xQ8@zL2$vN7^wR5&tY1*bC6(fD3)hJ0+s"),
        ARGON2_MEMORY_COST=1024,
        ARGON2_TIME_COST=1,
        ARGON2_PARALLELISM=1,
        ARGON2_MAX_CONCURRENT=2,
        SQLITE_AUDIT_RETRY_ATTEMPTS=16,
        AI_PROVIDER="mock",
        AI_MODEL_NAME="mock-deterministic-v1",
        OCR_BACKEND="disabled",
        AI_WORKER_LEASE_TTL_SEC=20.0,
        AI_WORKER_HEARTBEAT_INTERVAL_SEC=6.0,
        AI_JOB_HARD_TIMEOUT_SEC=60.0,
        AI_JOB_MAX_ATTEMPTS=3,
    )


@dataclass
class _WorldHarness:
    settings: Settings
    engine: Any
    sf: Any
    clock: _MutableClock
    storage: LocalIsolatedStorage
    doc_service: DocumentService
    approval_service: ApprovalService
    ref_service: ReferenceService
    policy_service: PolicyService
    queue: AIJobQueueService
    publisher: AIResultPublisherService
    doc_processor: DocumentProcessor
    ai_service: AIAnalysisService
    emp_actor: CurrentUser
    mgr_actor: CurrentUser
    admin_actor: CurrentUser
    request_id: uuid.UUID
    dept_id: uuid.UUID


def _attach_real_quote_pdf(
    h: _WorldHarness,
    *,
    request_id: uuid.UUID | None = None,
    filename: str = "teklif_real.pdf",
    document_number: str = "TK-2026-900",
    declared_amount: Decimal = Decimal("12000.00"),
    pdf_total_str: str = "12.000,00 TRY",
) -> Document:
    pdf_bytes = _build_digital_quote_pdf(declared_total_str=pdf_total_str)
    with h.sf() as db:
        return h.doc_service.upload_document(
            db,
            actor=h.emp_actor,
            request_id=request_id or h.request_id,
            upload_file=_make_upload_file(filename, pdf_bytes),
            doc_type=DocumentType.QUOTE,
            document_number=document_number,
            vendor_tax_id_declared=_valid_tr_vkn(),
            document_amount=declared_amount,
            document_currency="TRY",
            document_date=date(2026, 6, 15),
            valid_until=date(2026, 7, 15),
            client_ip="127.0.0.1",
        )


def _enable_precheck_gate(
    h: _WorldHarness,
    *,
    is_active: bool = True,
    min_base_amount: Decimal = Decimal("10000.00"),
) -> None:
    h.ref_service.upsert_ai_precheck_gate(
        actor=h.admin_actor,
        payload=AIPrecheckGateUpsertRequest(
            is_active=is_active,
            config=AIPrecheckGateConfig(
                min_base_amount=min_base_amount,
                required_doc_types=[DocumentType.QUOTE],
            ),
            reason="Test control toggle for POL-AI-PRECHECK gate",
        ),
        client_ip="127.0.0.1",
    )


@pytest.fixture(scope="module")
def _migrated_template_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    tpl_dir = tmp_path_factory.mktemp("adim63_tpl")
    tpl_file = tpl_dir / "template_head.db"
    run_alembic_upgrade(f"sqlite:///{tpl_file.as_posix()}")
    return tpl_file


@pytest.fixture
def harness(tmp_path: Path, _migrated_template_db: Path) -> Any:
    db_file = tmp_path / "adim63.db"
    shutil.copyfile(_migrated_template_db, db_file)
    db_url = f"sqlite:///{db_file.as_posix()}"
    upload_dir = tmp_path / "uploads"
    settings = _settings_for(db_url, upload_dir)
    engine = create_db_engine(db_url, busy_timeout_ms=settings.SQLITE_BUSY_TIMEOUT_MS)
    sf = create_session_factory(engine)
    clock = _MutableClock(datetime(2026, 8, 1, 10, 0, 0, tzinfo=UTC))

    def _seed(db: Session) -> dict[str, Any]:
        dept = Department(code="ENG", name="Engineering", cost_center="CC-100")
        db.add(dept)
        db.flush()

        emp = User(
            email="emp@p5s63.example",
            full_name="Eng Employee",
            password_hash="argon2-hash",
            role=Role.EMPLOYEE.value,
            department_id=dept.id,
            is_active=True,
        )
        mgr = User(
            email="mgr@p5s63.example",
            full_name="Eng Manager",
            password_hash="argon2-hash",
            role=Role.DEPARTMENT_MANAGER.value,
            department_id=dept.id,
            is_active=True,
        )
        proc = User(
            email="proc@p5s63.example",
            full_name="Proc Officer",
            password_hash="argon2-hash",
            role=Role.PROCUREMENT_OFFICER.value,
            department_id=dept.id,
            is_active=True,
        )
        fin = User(
            email="fin@p5s63.example",
            full_name="Finance Officer",
            password_hash="argon2-hash",
            role=Role.FINANCE_OFFICER.value,
            department_id=dept.id,
            is_active=True,
        )
        admin = User(
            email="admin@p5s63.example",
            full_name="System Admin",
            password_hash="argon2-hash",
            role=Role.SYSTEM_ADMIN.value,
            department_id=dept.id,
            is_active=True,
        )
        db.add_all([emp, mgr, proc, fin, admin])
        db.flush()

        budget = DepartmentBudget(
            department_id=dept.id,
            fiscal_year=2026,
            fiscal_quarter=3,
            category="IT_EQUIPMENT",
            currency="TRY",
            allocated_amount=Decimal("200000.00"),
            committed_amount=Decimal("0.00"),
            spent_amount=Decimal("0.00"),
            version=1,
        )
        db.add(budget)

        req = PurchaseRequest(
            request_number="PR-2026-000630",
            requester_id=emp.id,
            department_id=dept.id,
            title="High Performance Compute Cluster",
            description="IT_EQUIPMENT servers needed for Q3 capacity expansion.",
            category="IT_EQUIPMENT",
            currency="TRY",
            declared_amount=Decimal("12000.00"),
            computed_subtotal=Decimal("10000.00"),
            computed_tax_total=Decimal("2000.00"),
            computed_total=Decimal("12000.00"),
            base_currency="TRY",
            fx_rate_used=Decimal("1.000000"),
            fx_rate_date=date(2026, 8, 1),
            base_currency_amount=Decimal("12000.00"),
            fiscal_year=2026,
            fiscal_quarter=3,
            status=PurchaseRequestStatus.DRAFT.value,
            version=1,
        )
        db.add(req)
        db.flush()

        db.add(
            PurchaseRequestItem(
                request_id=req.id,
                sort_order=0,
                description="Rack Compute Node",
                quantity=Decimal("1.000"),
                unit="unit",
                unit_price=Decimal("10000.00"),
                tax_rate=Decimal("0.2000"),
                line_subtotal=Decimal("10000.00"),
                line_tax=Decimal("2000.00"),
                line_total=Decimal("12000.00"),
            )
        )
        db.flush()

        def _actor(u: User, role: Role) -> CurrentUser:
            return CurrentUser(
                id=u.id,
                email=u.email,
                full_name=u.full_name,
                role=role,
                department_id=u.department_id,
                token_version=1,
                is_active=True,
            )

        return {
            "emp_actor": _actor(emp, Role.EMPLOYEE),
            "mgr_actor": _actor(mgr, Role.DEPARTMENT_MANAGER),
            "admin_actor": _actor(admin, Role.SYSTEM_ADMIN),
            "request_id": req.id,
            "dept_id": dept.id,
        }

    seeded = run_locked_write_transaction(engine, _seed)
    storage = LocalIsolatedStorage(str(upload_dir))
    queue = AIJobQueueService(settings=settings, engine=engine, clock=clock)
    publisher = AIResultPublisherService(settings=settings, engine=engine, clock=clock)
    doc_processor = DocumentProcessor(settings=settings, storage=storage)
    provider = MockAIProvider(
        model_name=settings.AI_MODEL_NAME,
        max_input_chars=settings.AI_MAX_INPUT_CHARS,
    )
    ai_service = AIAnalysisService(
        settings=settings,
        engine=engine,
        job_queue=queue,
        result_publisher=publisher,
        document_processor=doc_processor,
        ai_provider=provider,
        clock=clock,
    )
    h = _WorldHarness(
        settings=settings,
        engine=engine,
        sf=sf,
        clock=clock,
        storage=storage,
        doc_service=DocumentService(settings=settings, engine=engine, storage=storage),
        approval_service=ApprovalService(settings=settings, engine=engine),
        ref_service=ReferenceService(settings=settings, engine=engine),
        policy_service=PolicyService(settings=settings, engine=engine),
        queue=queue,
        publisher=publisher,
        doc_processor=doc_processor,
        ai_service=ai_service,
        **seeded,
    )
    try:
        yield h
    finally:
        engine.dispose()


def test_e2e_document_analysis_enqueue_claim_extract_reconcile_and_publish(
    harness: _WorldHarness,
) -> None:
    doc = _attach_real_quote_pdf(
        harness,
        declared_amount=Decimal("9000.00"),  # intentionally differs from PDF 12000.00
    )
    enq = harness.ai_service.enqueue_document_analysis(
        harness.emp_actor,
        request_id=harness.request_id,
        document_id=doc.id,
        idempotency_key="e2e-doc-run-001",
    )
    assert enq.created is True

    result = harness.ai_service.process_next_job(worker_id="worker-e2e-1")
    assert result is not None
    assert result.outcome == "COMPLETED"
    assert result.job.status == AIJobStatus.COMPLETED
    assert result.document_publish is not None
    assert result.document_publish.analysis is not None
    assert result.document_publish.analysis.is_latest is True
    assert result.document_publish.discrepancy_count >= 1

    with harness.sf() as db:
        art = db.execute(
            select(DocumentTextArtifact).where(
                DocumentTextArtifact.document_id == doc.id
            )
        ).scalar_one()
        assert art.extractor_backend == "PYPDF_TEXT"
        assert art.ocr_used is False
        discs = list(
            db.execute(select(DocumentDiscrepancy).where(DocumentDiscrepancy.document_id == doc.id))
            .scalars()
            .all()
        )
        assert len(discs) >= 1
        assert AuditService.verify_chain(db).valid is True


def test_e2e_request_summary_orchestration_publishes_with_policy_citations(
    harness: _WorldHarness,
) -> None:
    harness.policy_service.create_policy_document(
        actor=harness.admin_actor,
        payload=PolicyDocumentCreateRequest(
            policy_code="POL-IT-EQUIP",
            title="IT_EQUIPMENT Satinalma Politikasi",
            language=PolicyLanguage.TR,
            effective_date=date(2026, 1, 1),
            sections=[
                PolicySectionInput(
                    section_ref="Madde 4.1",
                    heading="IT_EQUIPMENT Teklif Kontrolu",
                    content=(
                        "IT_EQUIPMENT kapsamindaki High Performance Compute Cluster "
                        "talepleri icin VKN ve toplam tutar dogrulanir."
                    ),
                )
            ],
            reason="Publish active policy for summary citations",
        ),
        client_ip="127.0.0.1",
    )
    doc = _attach_real_quote_pdf(harness)
    harness.ai_service.enqueue_document_analysis(
        harness.emp_actor,
        request_id=harness.request_id,
        document_id=doc.id,
    )
    doc_res = harness.ai_service.process_next_job(worker_id="worker-doc")
    assert doc_res is not None and doc_res.outcome == "COMPLETED"

    harness.clock.advance(seconds=2)
    sum_enq = harness.ai_service.enqueue_request_summary(
        harness.emp_actor,
        request_id=harness.request_id,
    )
    assert sum_enq.created is True

    sum_res = harness.ai_service.process_next_job(
        worker_id="worker-sum",
        job_type=AIJobType.REQUEST_SUMMARY,
    )
    assert sum_res is not None
    assert sum_res.outcome == "COMPLETED"
    assert sum_res.summary_publish is not None
    assert sum_res.summary_publish.summary is not None
    assert sum_res.summary_publish.citation_count >= 1

    with harness.sf() as db:
        summary = db.execute(
            select(RequestAISummary).where(RequestAISummary.request_id == harness.request_id)
        ).scalar_one()
        assert summary.is_latest is True
        cits = list(
            db.execute(
                select(RequestAISummaryCitation).where(
                    RequestAISummaryCitation.summary_id == summary.id
                )
            )
            .scalars()
            .all()
        )
        assert len(cits) >= 1
        req = db.execute(
            select(PurchaseRequest).where(PurchaseRequest.id == harness.request_id)
        ).scalar_one()
        assert req.status == PurchaseRequestStatus.DRAFT.value
        assert AuditService.verify_chain(db).valid is True


def test_worker_claim_heartbeat_stage_progression_and_lease_enforcement(
    harness: _WorldHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = _attach_real_quote_pdf(harness)
    enq = harness.ai_service.enqueue_document_analysis(
        harness.emp_actor,
        request_id=harness.request_id,
        document_id=doc.id,
    )

    observed_stages: list[tuple[str, str | None, int]] = []
    orig_extract = harness.doc_processor.extract_document_text
    orig_ai = harness.ai_service.ai_provider.extract_document_fields

    def _spy_extract(**kwargs: Any) -> DocumentExtractionResult:
        with harness.sf() as db:
            row = db.execute(
                select(AIAnalysisJob).where(AIAnalysisJob.id == enq.job.id)
            ).scalar_one()
            observed_stages.append((row.status, row.worker_lease_owner, row.lease_generation))
        return orig_extract(**kwargs)

    def _spy_ai(src: DocumentExtractionResult, **kwargs: Any) -> AIProviderResponse:
        with harness.sf() as db:
            row = db.execute(
                select(AIAnalysisJob).where(AIAnalysisJob.id == enq.job.id)
            ).scalar_one()
            observed_stages.append((row.status, row.worker_lease_owner, row.lease_generation))
        return orig_ai(src, **kwargs)

    monkeypatch.setattr(harness.doc_processor, "extract_document_text", _spy_extract)
    monkeypatch.setattr(harness.ai_service.ai_provider, "extract_document_fields", _spy_ai)

    res = harness.ai_service.process_next_job(worker_id="worker-stage-check")
    assert res is not None and res.outcome == "COMPLETED"
    assert observed_stages == [
        (AIJobStatus.EXTRACTING_TEXT.value, "worker-stage-check", 1),
        (AIJobStatus.RUNNING_AI.value, "worker-stage-check", 1),
    ]
    assert res.job.worker_lease_owner is None
    assert res.job.lease_expires_at is None
    assert res.job.lease_generation == 1


def test_worker_cancelled_mid_execution_cannot_publish(
    harness: _WorldHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = _attach_real_quote_pdf(harness)
    enq = harness.ai_service.enqueue_document_analysis(
        harness.emp_actor,
        request_id=harness.request_id,
        document_id=doc.id,
    )
    orig_extract = harness.doc_processor.extract_document_text

    def _extract_then_cancel(**kwargs: Any) -> DocumentExtractionResult:
        out = orig_extract(**kwargs)
        harness.ai_service.cancel_job(
            harness.emp_actor, job_id=enq.job.id, reason="Cancelled while extracting"
        )
        return out

    monkeypatch.setattr(harness.doc_processor, "extract_document_text", _extract_then_cancel)

    res = harness.ai_service.process_next_job(worker_id="worker-cancel-race")
    assert res is not None
    assert res.outcome == "FENCED"
    assert res.error_code == "JOB_FENCING_CANCELLED"
    assert res.job.status == AIJobStatus.CANCELLED

    with harness.sf() as db:
        assert db.execute(select(DocumentAIAnalysis)).scalars().all() == []
        assert AuditService.verify_chain(db).valid is True


def test_worker_transient_timeout_error_triggers_retry_and_reaper_recovery(
    harness: _WorldHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = _attach_real_quote_pdf(harness)
    enq = harness.ai_service.enqueue_document_analysis(
        harness.emp_actor,
        request_id=harness.request_id,
        document_id=doc.id,
    )
    orig_ai = harness.ai_service.ai_provider.extract_document_fields
    call_state = {"count": 0}

    def _flaky_ai(src: DocumentExtractionResult, **kwargs: Any) -> AIProviderResponse:
        call_state["count"] += 1
        if call_state["count"] == 1:
            raise AIProviderError(
                "Temporary timeout talking to LLM",
                error_code="AI_TIMEOUT",
                retryable=True,
            )
        return orig_ai(src, **kwargs)

    monkeypatch.setattr(harness.ai_service.ai_provider, "extract_document_fields", _flaky_ai)

    # Attempt 1 fails transiently -> requeued with deterministic backoff
    res_1 = harness.ai_service.process_next_job(worker_id="worker-retry-1")
    assert res_1 is not None
    assert res_1.outcome == "REQUEUED"
    assert res_1.job.status == AIJobStatus.QUEUED
    assert res_1.job.attempt_count == 1
    assert res_1.job.lease_generation == 2
    assert res_1.job.next_retry_at is not None

    # Advance past backoff -> attempt 2 claimed, let lease expire without completion -> reaper
    harness.clock.advance(seconds=6)
    claimed_2 = harness.queue.claim_next_job(worker_id="worker-stalled-2")
    assert claimed_2 is not None and claimed_2.id == enq.job.id and claimed_2.attempt_count == 2

    harness.clock.advance(seconds=21)
    reap = harness.ai_service.reap_expired_jobs(reaper_id="reaper-e2e")
    assert reap.requeued_ids == [enq.job.id]

    # Advance past 2nd attempt backoff (12s) -> worker 3 succeeds
    harness.clock.advance(seconds=12)
    res_3 = harness.ai_service.process_next_job(worker_id="worker-retry-3")
    assert res_3 is not None
    assert res_3.outcome == "COMPLETED"
    assert res_3.job.attempt_count == 3
    assert res_3.job.status == AIJobStatus.COMPLETED


def test_worker_non_retryable_error_marks_failed_and_redacts_secrets(
    harness: _WorldHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = _attach_real_quote_pdf(harness)
    harness.ai_service.enqueue_document_analysis(
        harness.emp_actor,
        request_id=harness.request_id,
        document_id=doc.id,
    )

    def _fatal_ai(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError(
            "Fatal crash reading C:\\secrets\\prod.key with sk-proj-supersecret1234567890 "
            "and alice@corp.example TCKN 12345678901"
        )

    monkeypatch.setattr(harness.ai_service.ai_provider, "extract_document_fields", _fatal_ai)

    res = harness.ai_service.process_next_job(worker_id="worker-fatal")
    assert res is not None
    assert res.outcome == "FAILED"
    assert res.job.status == AIJobStatus.FAILED
    assert res.job.error_detail_safe is not None
    for secret in ("C:\\secrets", "sk-proj-supersecret", "alice@corp.example", "12345678901"):
        assert secret not in res.job.error_detail_safe

    with harness.sf() as db:
        logs = "\n".join(
            log.payload_json
            for log in db.execute(select(AuditLog)).scalars().all()
        )
        assert "sk-proj-supersecret" not in logs
        assert "alice@corp.example" not in logs
        assert AuditService.verify_chain(db).valid is True


def test_worker_old_generation_cannot_overwrite_newer_published_analysis(
    harness: _WorldHarness,
) -> None:
    doc = _attach_real_quote_pdf(harness)
    harness.ai_service.enqueue_document_analysis(
        harness.emp_actor,
        request_id=harness.request_id,
        document_id=doc.id,
    )
    stale_claim = harness.queue.claim_next_job(worker_id="worker-slow")
    assert stale_claim is not None and stale_claim.lease_generation == 1

    # Lease expires -> reaper requeues -> new worker completes and publishes analysis_seq=1
    harness.clock.advance(seconds=21)
    harness.ai_service.reap_expired_jobs(reaper_id="reaper-fast")
    harness.clock.advance(seconds=6)
    fast_res = harness.ai_service.process_next_job(worker_id="worker-fast")
    assert fast_res is not None and fast_res.outcome == "COMPLETED"
    assert fast_res.document_publish is not None and fast_res.document_publish.analysis is not None
    winning_id = fast_res.document_publish.analysis.id

    # Stalled worker wakes up with old generation=1 -> immediately fenced, cannot overwrite
    late_res = harness.ai_service.execute_claimed_job(
        job=stale_claim,
        worker_id="worker-slow",
    )
    assert late_res.outcome == "FENCED"
    assert late_res.error_code == "JOB_FENCING_STALE_GENERATION"

    with harness.sf() as db:
        analyses = list(
            db.execute(
                select(DocumentAIAnalysis).where(DocumentAIAnalysis.document_id == doc.id)
            )
            .scalars()
            .all()
        )
        assert len(analyses) == 1
        assert analyses[0].id == winning_id
        assert analyses[0].is_latest is True


def test_worker_mid_flight_metadata_change_results_in_stale_job(
    harness: _WorldHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = _attach_real_quote_pdf(harness)
    harness.ai_service.enqueue_document_analysis(
        harness.emp_actor,
        request_id=harness.request_id,
        document_id=doc.id,
    )
    orig_extract = harness.doc_processor.extract_document_text

    def _extract_then_bump_meta(**kwargs: Any) -> DocumentExtractionResult:
        out = orig_extract(**kwargs)
        harness.doc_service.update_document_metadata(
            actor=harness.emp_actor,
            document_id=doc.id,
            payload=DocumentMetadataUpdateRequest(
                expected_request_version=2,
                doc_type=DocumentType.QUOTE,
                document_amount=Decimal("15000.00"),
                document_currency="TRY",
            ),
            client_ip="127.0.0.1",
        )
        return out

    monkeypatch.setattr(
        harness.doc_processor, "extract_document_text", _extract_then_bump_meta
    )

    res = harness.ai_service.process_next_job(worker_id="worker-mid-stale")
    assert res is not None
    assert res.outcome == "STALE"
    assert res.job.status == AIJobStatus.STALE
    assert res.error_code == "DOCUMENT_METADATA_VERSION_MISMATCH"

    with harness.sf() as db:
        assert db.execute(select(DocumentAIAnalysis)).scalars().all() == []
        assert AuditService.verify_chain(db).valid is True


def test_submit_request_preserves_phase2_to_4_behavior_when_precheck_absent_or_inactive(
    harness: _WorldHarness,
) -> None:
    # 1) No POL-AI-PRECHECK row exists: request with QUOTE PDF (and NO AI analysis)
    #    passes deterministic FAZ 2-4 rules cleanly without triggering AI gate.
    _attach_real_quote_pdf(harness)  # request version is now 2
    sub_1 = harness.approval_service.submit_request(
        actor=harness.emp_actor,
        request_id=harness.request_id,
        expected_version=2,
        idempotency_key="submit-no-precheck",
        client_ip="127.0.0.1",
    )
    assert sub_1.status == PurchaseRequestStatus.IN_REVIEW
    assert sub_1.workflow.total_steps >= 1

    # 2) Explicitly inactive POL-AI-PRECHECK (is_active=False) preserves FAZ 2-4 submit
    _enable_precheck_gate(harness, is_active=False, min_base_amount=Decimal("1.00"))

    def _create_draft(
        db: Session,
        *,
        req_num: str,
        amount: Decimal,
        subtotal: Decimal,
        tax: Decimal,
    ) -> uuid.UUID:
        req_new = PurchaseRequest(
            request_number=req_num,
            requester_id=harness.emp_actor.id,
            department_id=harness.dept_id,
            title="Backup Array Expansion",
            description="Draft request verifying inactive/below-threshold precheck bypass.",
            category="IT_EQUIPMENT",
            currency="TRY",
            declared_amount=amount,
            computed_subtotal=subtotal,
            computed_tax_total=tax,
            computed_total=amount,
            base_currency="TRY",
            fx_rate_used=Decimal("1.000000"),
            fx_rate_date=date(2026, 8, 1),
            base_currency_amount=amount,
            fiscal_year=2026,
            fiscal_quarter=3,
            status=PurchaseRequestStatus.DRAFT.value,
            version=1,
        )
        db.add(req_new)
        db.flush()
        db.add(
            PurchaseRequestItem(
                request_id=req_new.id,
                sort_order=0,
                description="Backup Array",
                quantity=Decimal("1.000"),
                unit="unit",
                unit_price=subtotal,
                tax_rate=Decimal("0.0000"),
                line_subtotal=subtotal,
                line_tax=tax,
                line_total=amount,
            )
        )
        return req_new.id

    req2_id = run_locked_write_transaction(
        harness.engine,
        lambda db: _create_draft(
            db,
            req_num="PR-2026-000631",
            amount=Decimal("4000.00"),
            subtotal=Decimal("4000.00"),
            tax=Decimal("0.00"),
        ),
    )
    _attach_real_quote_pdf(
        harness,
        request_id=req2_id,
        filename="teklif_real_2.pdf",
        document_number="TK-2026-901",
        declared_amount=Decimal("4000.00"),
        pdf_total_str="4.000,00 TRY",
    )
    sub_2 = harness.approval_service.submit_request(
        actor=harness.emp_actor,
        request_id=req2_id,
        expected_version=2,
        idempotency_key="submit-inactive-precheck",
        client_ip="127.0.0.1",
    )
    assert sub_2.status == PurchaseRequestStatus.IN_REVIEW

    # 3) Active POL-AI-PRECHECK with min_base_amount=10000 still bypasses < 10000 requests
    _enable_precheck_gate(harness, is_active=True, min_base_amount=Decimal("10000.00"))
    req3_id = run_locked_write_transaction(
        harness.engine,
        lambda db: _create_draft(
            db,
            req_num="PR-2026-000632",
            amount=Decimal("5000.00"),
            subtotal=Decimal("5000.00"),
            tax=Decimal("0.00"),
        ),
    )
    _attach_real_quote_pdf(
        harness,
        request_id=req3_id,
        filename="teklif_real_3.pdf",
        document_number="TK-2026-902",
        declared_amount=Decimal("5000.00"),
        pdf_total_str="5.000,00 TRY",
    )
    sub_3 = harness.approval_service.submit_request(
        actor=harness.emp_actor,
        request_id=req3_id,
        expected_version=2,
        idempotency_key="submit-below-threshold",
        client_ip="127.0.0.1",
    )
    assert sub_3.status == PurchaseRequestStatus.IN_REVIEW


def test_submit_request_precheck_blocks_when_required_document_missing(
    harness: _WorldHarness,
) -> None:
    _enable_precheck_gate(harness, is_active=True, min_base_amount=Decimal("10000.00"))

    with pytest.raises(ConflictError) as exc:
        harness.approval_service.submit_request(
            actor=harness.emp_actor,
            request_id=harness.request_id,
            expected_version=1,
            idempotency_key="submit-missing-doc",
            client_ip="127.0.0.1",
        )
    assert exc.value.error_code == "AI_PRECHECK_GATE_FAILED"
    assert "QUOTE" in exc.value.message


def test_submit_request_precheck_blocks_when_document_has_no_analysis(
    harness: _WorldHarness,
) -> None:
    _attach_real_quote_pdf(harness)  # upload bumps request version to 2
    _enable_precheck_gate(harness, is_active=True, min_base_amount=Decimal("10000.00"))

    with pytest.raises(ConflictError) as exc:
        harness.approval_service.submit_request(
            actor=harness.emp_actor,
            request_id=harness.request_id,
            expected_version=2,
            idempotency_key="submit-no-analysis",
            client_ip="127.0.0.1",
        )
    assert exc.value.error_code == "AI_PRECHECK_GATE_FAILED"
    assert "current completed AI analysis" in exc.value.message


def test_submit_request_precheck_blocks_when_analysis_is_stale_or_non_completed(
    harness: _WorldHarness,
) -> None:
    doc = _attach_real_quote_pdf(harness)  # request version is now 2
    _enable_precheck_gate(harness, is_active=True, min_base_amount=Decimal("10000.00"))

    enq = harness.ai_service.enqueue_document_analysis(
        harness.emp_actor,
        request_id=harness.request_id,
        document_id=doc.id,
    )
    res = harness.ai_service.process_next_job(worker_id="worker-ok-then-stale")
    assert res is not None and res.outcome == "COMPLETED"

    # Mutate linked job status to STALE to simulate non-COMPLETED linked job check
    def _mark_job_stale_direct(db: Session) -> None:
        job = db.execute(
            select(AIAnalysisJob).where(AIAnalysisJob.id == enq.job.id)
        ).scalar_one()
        job.status = AIJobStatus.STALE.value

    run_locked_write_transaction(harness.engine, _mark_job_stale_direct)

    with pytest.raises(ConflictError) as exc:
        harness.approval_service.submit_request(
            actor=harness.emp_actor,
            request_id=harness.request_id,
            expected_version=2,
            idempotency_key="submit-stale-job",
            client_ip="127.0.0.1",
        )
    assert exc.value.error_code == "AI_PRECHECK_GATE_FAILED"


def test_submit_request_precheck_blocks_when_document_sha256_or_metadata_version_changed(
    harness: _WorldHarness,
) -> None:
    doc = _attach_real_quote_pdf(harness)  # request version is now 2
    _enable_precheck_gate(harness, is_active=True, min_base_amount=Decimal("10000.00"))

    harness.ai_service.enqueue_document_analysis(
        harness.emp_actor,
        request_id=harness.request_id,
        document_id=doc.id,
    )
    pub_res = harness.ai_service.process_next_job(worker_id="worker-precheck-v1")
    assert pub_res is not None and pub_res.outcome == "COMPLETED"

    # Metadata update bumps doc.metadata_version (1 -> 2) and request.version (2 -> 3)
    updated_doc = harness.doc_service.update_document_metadata(
        actor=harness.emp_actor,
        document_id=doc.id,
        payload=DocumentMetadataUpdateRequest(
            expected_request_version=2,
            doc_type=DocumentType.QUOTE,
            document_amount=Decimal("12500.00"),
            document_currency="TRY",
        ),
        client_ip="127.0.0.1",
    )
    assert updated_doc.metadata_version == 2

    with pytest.raises(ConflictError) as exc_meta:
        harness.approval_service.submit_request(
            actor=harness.emp_actor,
            request_id=harness.request_id,
            expected_version=3,
            idempotency_key="submit-meta-bump",
            client_ip="127.0.0.1",
        )
    assert exc_meta.value.error_code == "AI_PRECHECK_GATE_FAILED"

    # Re-analyze metadata_version=2 cleanly, then alter document sha256_hash directly -> blocked!
    harness.clock.advance(seconds=3)
    harness.ai_service.enqueue_document_analysis(
        harness.emp_actor,
        request_id=harness.request_id,
        document_id=doc.id,
    )
    pub_res2 = harness.ai_service.process_next_job(worker_id="worker-precheck-v2")
    assert pub_res2 is not None and pub_res2.outcome == "COMPLETED"

    def _tamper_sha(db: Session) -> None:
        d = db.execute(select(Document).where(Document.id == doc.id)).scalar_one()
        d.sha256_hash = hashlib.sha256(b"modified-file-bytes").hexdigest()

    run_locked_write_transaction(harness.engine, _tamper_sha)

    with pytest.raises(ConflictError) as exc_sha:
        harness.approval_service.submit_request(
            actor=harness.emp_actor,
            request_id=harness.request_id,
            expected_version=3,
            idempotency_key="submit-sha-mismatch",
            client_ip="127.0.0.1",
        )
    assert exc_sha.value.error_code == "AI_PRECHECK_GATE_FAILED"


def test_submit_request_precheck_succeeds_after_valid_e2e_document_analysis(
    harness: _WorldHarness,
) -> None:
    doc = _attach_real_quote_pdf(harness)  # request version is now 2
    _enable_precheck_gate(harness, is_active=True, min_base_amount=Decimal("10000.00"))

    enq = harness.ai_service.enqueue_document_analysis(
        harness.emp_actor,
        request_id=harness.request_id,
        document_id=doc.id,
    )
    assert enq.created is True
    worker_res = harness.ai_service.process_next_job(worker_id="worker-valid-precheck")
    assert worker_res is not None and worker_res.outcome == "COMPLETED"

    sub = harness.approval_service.submit_request(
        actor=harness.emp_actor,
        request_id=harness.request_id,
        expected_version=2,
        idempotency_key="submit-after-valid-ai",
        client_ip="127.0.0.1",
    )
    assert sub.status == PurchaseRequestStatus.IN_REVIEW
    assert sub.version == 3
    assert sub.workflow.status.value == "ACTIVE"
    assert sub.workflow.total_steps >= 1

    with harness.sf() as db:
        sub_log = db.execute(
            select(AuditLog).where(AuditLog.event_type == "PURCHASE_REQUEST_SUBMITTED")
        ).scalar_one()
        assert '"ai_precheck_gate_active":true' in sub_log.payload_json
        assert AuditService.verify_chain(db).valid is True


def test_submit_request_failed_precheck_rolls_back_all_operational_writes_and_keeps_audit(
    harness: _WorldHarness,
) -> None:
    _attach_real_quote_pdf(harness)  # request version is now 2
    _enable_precheck_gate(harness, is_active=True, min_base_amount=Decimal("10000.00"))

    with pytest.raises(ConflictError) as exc:
        harness.approval_service.submit_request(
            actor=harness.emp_actor,
            request_id=harness.request_id,
            expected_version=2,
            idempotency_key="submit-rollback-check",
            client_ip="127.0.0.1",
        )
    assert exc.value.error_code == "AI_PRECHECK_GATE_FAILED"

    with harness.sf() as db:
        req = db.execute(
            select(PurchaseRequest).where(PurchaseRequest.id == harness.request_id)
        ).scalar_one()
        assert req.status == PurchaseRequestStatus.DRAFT.value
        assert req.version == 2
        assert req.submitted_at is None
        assert db.execute(select(RuleEvaluation)).scalars().all() == []
        assert db.execute(select(ApprovalWorkflow)).scalars().all() == []
        assert db.execute(select(ApprovalStep)).scalars().all() == []
        assert db.execute(select(ApprovalEvent)).scalars().all() == []

        blocked_log = db.execute(
            select(AuditLog).where(
                AuditLog.event_type == "PURCHASE_REQUEST_SUBMIT_BLOCKED_AI_PRECHECK"
            )
        ).scalar_one()
        assert "POL-AI-PRECHECK" in blocked_log.payload_json
        assert AuditService.verify_chain(db).valid is True


def test_concurrent_precheck_submit_and_document_metadata_update_race(
    harness: _WorldHarness,
) -> None:
    doc = _attach_real_quote_pdf(harness)  # request version is now 2
    _enable_precheck_gate(harness, is_active=True, min_base_amount=Decimal("10000.00"))
    harness.ai_service.enqueue_document_analysis(
        harness.emp_actor,
        request_id=harness.request_id,
        document_id=doc.id,
    )
    res = harness.ai_service.process_next_job(worker_id="worker-race-doc")
    assert res is not None and res.outcome == "COMPLETED"

    barrier = threading.Barrier(2)

    def _race_submit() -> str:
        barrier.wait(timeout=10)
        try:
            sub = harness.approval_service.submit_request(
                actor=harness.emp_actor,
                request_id=harness.request_id,
                expected_version=2,
                idempotency_key="race-submit-doc-meta",
                client_ip="127.0.0.1",
            )
            return f"SUBMIT_OK:{sub.status.value}"
        except ConflictError as exc:
            return f"SUBMIT_ERR:{exc.error_code}"

    def _race_doc_update() -> str:
        barrier.wait(timeout=10)
        try:
            upd = harness.doc_service.update_document_metadata(
                actor=harness.emp_actor,
                document_id=doc.id,
                payload=DocumentMetadataUpdateRequest(
                    expected_request_version=2,
                    doc_type=DocumentType.QUOTE,
                    document_amount=Decimal("19999.00"),
                    document_currency="TRY",
                ),
                client_ip="127.0.0.1",
            )
            return f"DOC_OK:meta_v{upd.metadata_version}"
        except ConflictError as exc:
            return f"DOC_ERR:{exc.error_code}"

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_sub = pool.submit(_race_submit)
        f_doc = pool.submit(_race_doc_update)
        out_sub = f_sub.result(timeout=15)
        out_doc = f_doc.result(timeout=15)

    with harness.sf() as db:
        req = db.execute(
            select(PurchaseRequest).where(PurchaseRequest.id == harness.request_id)
        ).scalar_one()
        wfs = list(db.execute(select(ApprovalWorkflow)).scalars().all())
        if out_sub == "SUBMIT_OK:IN_REVIEW":
            assert out_doc == "DOC_ERR:REQUEST_NOT_EDITABLE"
            assert req.status == PurchaseRequestStatus.IN_REVIEW.value
            assert len(wfs) == 1
        else:
            assert out_doc == "DOC_OK:meta_v2"
            assert out_sub in {
                "SUBMIT_ERR:VERSION_CONFLICT",
                "SUBMIT_ERR:AI_PRECHECK_GATE_FAILED",
            }
            assert req.status == PurchaseRequestStatus.DRAFT.value
            assert wfs == []
        assert AuditService.verify_chain(db).valid is True


def test_concurrent_precheck_submit_and_policy_toggle_race(
    harness: _WorldHarness,
) -> None:
    _attach_real_quote_pdf(harness)  # attached (version=2), NO AI analysis exists
    barrier = threading.Barrier(2)

    def _race_submit() -> str:
        barrier.wait(timeout=10)
        try:
            sub = harness.approval_service.submit_request(
                actor=harness.emp_actor,
                request_id=harness.request_id,
                expected_version=2,
                idempotency_key="race-submit-policy",
                client_ip="127.0.0.1",
            )
            return f"SUBMIT_OK:{sub.status.value}"
        except ConflictError as exc:
            return f"SUBMIT_ERR:{exc.error_code}"

    def _race_toggle() -> str:
        barrier.wait(timeout=10)
        _enable_precheck_gate(harness, is_active=True, min_base_amount=Decimal("10000.00"))
        return "POLICY_ENABLED"

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_sub = pool.submit(_race_submit)
        f_pol = pool.submit(_race_toggle)
        out_sub = f_sub.result(timeout=15)
        out_pol = f_pol.result(timeout=15)

    assert out_pol == "POLICY_ENABLED"
    with harness.sf() as db:
        req = db.execute(
            select(PurchaseRequest).where(PurchaseRequest.id == harness.request_id)
        ).scalar_one()
        wfs = list(db.execute(select(ApprovalWorkflow)).scalars().all())
        if out_sub == "SUBMIT_OK:IN_REVIEW":
            assert req.status == PurchaseRequestStatus.IN_REVIEW.value
            assert len(wfs) == 1
            sub_log = db.execute(
                select(AuditLog).where(AuditLog.event_type == "PURCHASE_REQUEST_SUBMITTED")
            ).scalar_one()
            assert '"ai_precheck_gate_active":false' in sub_log.payload_json
        else:
            assert out_sub == "SUBMIT_ERR:AI_PRECHECK_GATE_FAILED"
            assert req.status == PurchaseRequestStatus.DRAFT.value
            assert wfs == []
        assert AuditService.verify_chain(db).valid is True


def test_concurrent_two_workers_process_next_job_never_double_complete(
    harness: _WorldHarness,
) -> None:
    doc = _attach_real_quote_pdf(harness)
    harness.ai_service.enqueue_document_analysis(
        harness.emp_actor,
        request_id=harness.request_id,
        document_id=doc.id,
    )
    barrier = threading.Barrier(2)

    def _run_worker(worker_name: str) -> str | None:
        barrier.wait(timeout=10)
        res = harness.ai_service.process_next_job(worker_id=worker_name)
        return res.outcome if res is not None else None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(_run_worker, ["worker-p1", "worker-p2"]))

    assert outcomes.count("COMPLETED") == 1
    assert outcomes.count(None) == 1

    with harness.sf() as db:
        analyses = list(
            db.execute(
                select(DocumentAIAnalysis).where(DocumentAIAnalysis.document_id == doc.id)
            )
            .scalars()
            .all()
        )
        assert len(analyses) == 1
        assert analyses[0].is_latest is True
        assert AuditService.verify_chain(db).valid is True
