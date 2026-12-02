"""Integration & E2E tests for Phase 5 API endpoints, standalone worker CLI, and release gates."""

from __future__ import annotations

import io
import os
import shutil
import subprocess  # noqa: S404
import sys
import threading
import uuid
from collections.abc import Generator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from app.ai.exceptions import AIProviderError
from app.ai.providers import AIProviderResponse
from app.core.authorization import CurrentUser
from app.core.config import Settings
from app.core.database import create_db_engine, run_locked_write_transaction
from app.core.types import utc_now
from app.main import create_app
from app.models.ai import (
    AIAnalysisJob,
    AIJobStatus,
    DocumentAIAnalysis,
    DocumentExtractionReview,
    ExtractionReviewProvenance,
    ExtractionReviewStatus,
    ReviewerScope,
)
from app.models.approval import ApprovalWorkflow
from app.models.audit import AuditActorType, AuditEventCategory, AuditLog
from app.models.document import DocumentType
from app.models.policy import PolicyLanguage
from app.models.procurement import DepartmentBudget, PurchaseRequest, PurchaseRequestStatus
from app.models.user import Role
from app.schemas.policy import (
    AIPrecheckGateConfig,
    AIPrecheckGateUpsertRequest,
    PolicyDocumentCreateRequest,
    PolicySectionInput,
)
from app.services.ai_analysis_service import AIAnalysisService
from app.services.ai_job_queue import AIJobQueueService
from app.services.ai_result_publisher import AIResultPublisherService
from app.services.audit_service import AuditService
from app.worker import AIWorkerRunner
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from sqlalchemy import select
from sqlalchemy.orm import Session

from tests.conftest import (
    SeededTestWorld,
    login_as,
    run_alembic_upgrade,
    seed_world,
)

_ORIGIN_HEADERS = {"Origin": "http://localhost:5173"}


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _auth_json(token: str, **extra: str) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}", "Origin": "http://localhost:5173"}
    headers.update(extra)
    return headers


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


def _build_digital_quote_pdf(
    *,
    declared_total_str: str = "12.000,00 TRY",
    quote_no: str = "TK-2026-900",
    doc_date: date | None = None,
    valid_until: date | None = None,
) -> bytes:
    d_doc = doc_date or utc_now().date()
    d_val = valid_until or (d_doc + timedelta(days=30))
    vkn = _valid_tr_vkn()
    lines = [
        "Tedarikci: Anadolu Teknoloji A.S.",
        f"VKN: {vkn}",
        f"Teklif No: {quote_no}",
        f"Belge Tarihi: {d_doc.strftime('%d.%m.%Y')}",
        f"Vade Tarihi: {d_val.strftime('%d.%m.%Y')}",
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


def _make_settings(
    db_url: str,
    upload_dir: Path,
    *,
    ai_provider: str = "mock",
    rate_limit_ai: int = 100,
) -> Settings:
    return Settings(
        APP_ENV="test",
        DATABASE_URL=db_url,
        UPLOAD_STORAGE_DIR=str(upload_dir),
        JWT_SECRET_KEY=SecretStr("K9!mP4#xQ8@zL2$vN7^wR5&tY1*bC6(fD3)hJ0+s"),
        COOKIE_SECURE=False,
        COOKIE_SAMESITE="lax",
        ALLOWED_ORIGINS=["http://localhost:5173", "http://testserver"],
        TRUSTED_PROXIES=[],
        ARGON2_MEMORY_COST=1024,
        ARGON2_TIME_COST=1,
        ARGON2_PARALLELISM=1,
        ARGON2_MAX_CONCURRENT=2,
        ARGON2_ACQUIRE_TIMEOUT_SEC=3.0,
        RATE_LIMIT_LOGIN_PER_MINUTE=200,
        RATE_LIMIT_REFRESH_PER_MINUTE=200,
        RATE_LIMIT_API_PER_MINUTE=2000,
        RATE_LIMIT_AI_PER_MINUTE=rate_limit_ai,
        SQLITE_AUDIT_RETRY_ATTEMPTS=16,
        LOG_LEVEL="WARNING",
        AI_PROVIDER=ai_provider,  # type: ignore[arg-type]
        AI_MODEL_NAME="mock-deterministic-v1",
        OCR_BACKEND="disabled",
        AI_WORKER_LEASE_TTL_SEC=20.0,
        AI_WORKER_HEARTBEAT_INTERVAL_SEC=6.0,
        AI_JOB_HARD_TIMEOUT_SEC=300.0,
        AI_JOB_MAX_ATTEMPTS=3,
    )


@dataclass
class _ApiHarness:
    app: FastAPI
    client: TestClient
    world: SeededTestWorld
    db_file: Path
    upload_dir: Path
    settings: Settings
    worker: AIWorkerRunner
    emp_eng_tok: str
    emp_fin_tok: str
    mgr_eng_tok: str
    mgr_fin_tok: str
    proc_tok: str
    fin_tok: str
    admin_tok: str

    def admin_actor(self) -> CurrentUser:
        u = self.world.admin
        return CurrentUser(
            id=u.id,
            email=u.email,
            full_name=u.full_name,
            role=Role(u.role),
            department_id=u.department_id,
            token_version=u.token_version,
            is_active=u.is_active,
        )

    def emp_eng_actor(self) -> CurrentUser:
        u = self.world.employee_eng
        return CurrentUser(
            id=u.id,
            email=u.email,
            full_name=u.full_name,
            role=Role(u.role),
            department_id=u.department_id,
            token_version=u.token_version,
            is_active=u.is_active,
        )


def _seed_budgets(app: FastAPI, world: SeededTestWorld) -> None:
    today = utc_now().date()
    quarter = ((today.month - 1) // 3) + 1

    def _tx(db: Session) -> None:
        db.add_all(
            [
                DepartmentBudget(
                    department_id=world.dept_eng.id,
                    fiscal_year=today.year,
                    fiscal_quarter=quarter,
                    category="IT_EQUIPMENT",
                    currency="TRY",
                    allocated_amount=Decimal("250000.00"),
                    committed_amount=Decimal("0.00"),
                    spent_amount=Decimal("0.00"),
                    version=1,
                ),
                DepartmentBudget(
                    department_id=world.dept_fin.id,
                    fiscal_year=today.year,
                    fiscal_quarter=quarter,
                    category="CONSULTING",
                    currency="TRY",
                    allocated_amount=Decimal("180000.00"),
                    committed_amount=Decimal("0.00"),
                    spent_amount=Decimal("0.00"),
                    version=1,
                ),
            ]
        )

    run_locked_write_transaction(app.state.container.engine, _tx)


def _create_draft(
    client: TestClient,
    token: str,
    *,
    title: str = "High Performance Compute Cluster",
    category: str = "IT_EQUIPMENT",
    amount: str = "12000.00",
) -> dict[str, Any]:
    today = utc_now().date()
    quarter = ((today.month - 1) // 3) + 1
    resp = client.post(
        "/api/v1/requests",
        headers=_auth_json(token),
        json={
            "title": title,
            "description": f"{category} procurement request for release verification.",
            "category": category,
            "currency": "TRY",
            "declared_amount": amount,
            "fiscal_year": today.year,
            "fiscal_quarter": quarter,
            "items": [
                {
                    "description": title,
                    "quantity": "1.000",
                    "unit": "unit",
                    "unit_price": amount,
                    "tax_rate": "0.0000",
                }
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    return dict(resp.json())


def _upload_quote_pdf(
    client: TestClient,
    token: str,
    *,
    request_id: str,
    filename: str = "teklif_real.pdf",
    document_amount: str = "12000.00",
    pdf_total_str: str = "12.000,00 TRY",
    quote_no: str = "TK-2026-900",
) -> dict[str, Any]:
    today = utc_now().date()
    valid_until = today + timedelta(days=30)
    pdf_bytes = _build_digital_quote_pdf(
        declared_total_str=pdf_total_str,
        quote_no=quote_no,
        doc_date=today,
        valid_until=valid_until,
    )
    resp = client.post(
        f"/api/v1/requests/{request_id}/documents",
        headers=_auth(token),
        files={"file": (filename, pdf_bytes, "application/pdf")},
        data={
            "doc_type": "QUOTE",
            "document_number": quote_no,
            "vendor_tax_id_declared": _valid_tr_vkn(),
            "document_amount": document_amount,
            "document_currency": "TRY",
            "document_date": today.isoformat(),
            "valid_until": valid_until.isoformat(),
        },
    )
    assert resp.status_code == 201, resp.text
    return dict(resp.json())


class _MutableClock:
    def __init__(self, initial: datetime) -> None:
        self.now = initial

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> datetime:
        self.now = self.now + timedelta(**kwargs)
        return self.now


@pytest.fixture(scope="module")
def _migrated_api_template_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    tpl_dir = tmp_path_factory.mktemp("adim7_tpl")
    tpl_file = tpl_dir / "template.db"
    run_alembic_upgrade(f"sqlite:///{tpl_file.as_posix()}")
    return tpl_file


@pytest.fixture
def api_harness(
    tmp_path: Path,
    _migrated_api_template_db: Path,
) -> Generator[_ApiHarness, None, None]:
    db_file = tmp_path / "adim7.db"
    shutil.copyfile(_migrated_api_template_db, db_file)
    db_url = f"sqlite:///{db_file.as_posix()}"
    upload_dir = tmp_path / "uploads"
    settings = _make_settings(db_url, upload_dir)
    app = create_app(settings)
    world = seed_world(app)
    _seed_budgets(app, world)

    try:
        with TestClient(app) as client:
            emp_eng_tok, _ = login_as(client, world.employee_eng.email)
            emp_fin_tok, _ = login_as(client, world.employee_fin.email)
            mgr_eng_tok, _ = login_as(client, world.manager_eng.email)
            mgr_fin_tok, _ = login_as(client, world.manager_fin.email)
            proc_tok, _ = login_as(client, world.procurement.email)
            fin_tok, _ = login_as(client, world.finance.email)
            admin_tok, _ = login_as(client, world.admin.email)
            worker = AIWorkerRunner(
                settings=settings,
                analysis_service=app.state.container.ai_analysis_service,
                worker_id="api-test-worker-1",
            )
            yield _ApiHarness(
                app=app,
                client=client,
                world=world,
                db_file=db_file,
                upload_dir=upload_dir,
                settings=settings,
                worker=worker,
                emp_eng_tok=emp_eng_tok,
                emp_fin_tok=emp_fin_tok,
                mgr_eng_tok=mgr_eng_tok,
                mgr_fin_tok=mgr_fin_tok,
                proc_tok=proc_tok,
                fin_tok=fin_tok,
                admin_tok=admin_tok,
            )
    finally:
        app.state.container.engine.dispose()


def test_api_ai_endpoints_require_authentication_and_enforce_rbac(
    api_harness: _ApiHarness,
) -> None:
    c = api_harness.client
    pr = _create_draft(c, api_harness.emp_eng_tok)
    req_id = str(pr["id"])
    doc = _upload_quote_pdf(c, api_harness.emp_eng_tok, request_id=req_id)
    doc_id = str(doc["id"])

    # Unauthenticated access must fail with 401 across all 9 AI routes
    fake_job = str(uuid.uuid4())
    for method, url in (
        ("POST", f"/api/v1/requests/{req_id}/documents/{doc_id}/ai-analysis"),
        ("POST", f"/api/v1/requests/{req_id}/ai-summary"),
        ("GET", f"/api/v1/requests/{req_id}/ai-jobs"),
        ("GET", f"/api/v1/ai/jobs/{fake_job}"),
        ("POST", f"/api/v1/ai/jobs/{fake_job}/cancel"),
        ("GET", f"/api/v1/documents/{doc_id}/ai-analysis"),
        ("GET", f"/api/v1/requests/{req_id}/ai-analyses"),
        ("GET", f"/api/v1/requests/{req_id}/ai-summary"),
        ("GET", "/api/v1/ai/reviews/pending"),
    ):
        resp = c.request(method, url, headers=_ORIGIN_HEADERS)
        assert resp.status_code == 401, (method, url, resp.text)

    # Employee triggers a job so a real job_id exists
    trig = c.post(
        f"/api/v1/requests/{req_id}/documents/{doc_id}/ai-analysis",
        headers=_auth_json(api_harness.emp_eng_tok),
    )
    assert trig.status_code == 202
    job_id = trig.json()["job"]["id"]

    # system_admin has strict prohibition from AI triggers, cancel & commercial reads
    admin_hdr = _auth_json(api_harness.admin_tok)
    assert (
        c.post(
            f"/api/v1/requests/{req_id}/documents/{doc_id}/ai-analysis", headers=admin_hdr
        ).status_code
        == 403
    )
    assert c.post(f"/api/v1/requests/{req_id}/ai-summary", headers=admin_hdr).status_code == 403
    assert c.post(f"/api/v1/ai/jobs/{job_id}/cancel", headers=admin_hdr).status_code == 403
    assert c.get(f"/api/v1/documents/{doc_id}/ai-analysis", headers=admin_hdr).status_code == 403
    assert c.get(f"/api/v1/requests/{req_id}/ai-analyses", headers=admin_hdr).status_code == 403
    assert c.get(f"/api/v1/requests/{req_id}/ai-summary", headers=admin_hdr).status_code == 403
    assert c.get("/api/v1/ai/reviews/pending", headers=admin_hdr).status_code == 403


def test_api_ai_department_scope_and_ownership_isolation(
    api_harness: _ApiHarness,
) -> None:
    c = api_harness.client
    pr = _create_draft(c, api_harness.emp_eng_tok)
    req_id = str(pr["id"])
    doc = _upload_quote_pdf(c, api_harness.emp_eng_tok, request_id=req_id)
    doc_id = str(doc["id"])

    enq_doc = c.post(
        f"/api/v1/requests/{req_id}/documents/{doc_id}/ai-analysis",
        headers=_auth_json(api_harness.emp_eng_tok),
    )
    assert enq_doc.status_code == 202
    doc_job_id = enq_doc.json()["job"]["id"]
    assert api_harness.worker.run_once() is not None

    enq_sum = c.post(
        f"/api/v1/requests/{req_id}/ai-summary",
        headers=_auth_json(api_harness.emp_eng_tok),
    )
    assert enq_sum.status_code == 202
    assert api_harness.worker.run_once() is not None

    # Cross-department employee & manager must be denied across trigger/read/cancel/review scope
    for outsider_tok in (api_harness.emp_fin_tok, api_harness.mgr_fin_tok):
        hdr = _auth_json(outsider_tok)
        assert (
            c.post(
                f"/api/v1/requests/{req_id}/documents/{doc_id}/ai-analysis", headers=hdr
            ).status_code
            == 403
        )
        assert c.post(f"/api/v1/requests/{req_id}/ai-summary", headers=hdr).status_code == 403
        assert c.get(f"/api/v1/requests/{req_id}/ai-jobs", headers=hdr).status_code == 403
        assert c.get(f"/api/v1/ai/jobs/{doc_job_id}", headers=hdr).status_code == 403
        assert c.post(f"/api/v1/ai/jobs/{doc_job_id}/cancel", headers=hdr).status_code == 403
        assert c.get(f"/api/v1/documents/{doc_id}/ai-analysis", headers=hdr).status_code == 403
        assert c.get(f"/api/v1/requests/{req_id}/ai-analyses", headers=hdr).status_code == 403
        assert c.get(f"/api/v1/requests/{req_id}/ai-summary", headers=hdr).status_code == 403
        assert c.get("/api/v1/ai/reviews/pending", headers=hdr).json() == []

    # Finance manager filtering explicitly to ENG department hits 403 SCOPE_FORBIDDEN
    eng_dept_id = str(api_harness.world.dept_eng.id)
    assert (
        c.get(
            f"/api/v1/ai/reviews/pending?department_id={eng_dept_id}",
            headers=_auth(api_harness.mgr_fin_tok),
        ).status_code
        == 403
    )

    # Same-dept ENG manager + company-wide procurement & finance officers can inspect ENG results
    for authorized_tok in (api_harness.mgr_eng_tok, api_harness.proc_tok, api_harness.fin_tok):
        hdr = _auth(authorized_tok)
        assert c.get(f"/api/v1/documents/{doc_id}/ai-analysis", headers=hdr).status_code == 200
        assert c.get(f"/api/v1/requests/{req_id}/ai-summary", headers=hdr).status_code == 200
        pending = c.get("/api/v1/ai/reviews/pending", headers=hdr)
        assert pending.status_code == 200
        assert any(item["document_id"] == doc_id for item in pending.json())


def test_api_enqueue_document_analysis_idempotency_and_csrf_origin_guard(
    api_harness: _ApiHarness,
    tmp_path: Path,
    _migrated_api_template_db: Path,
) -> None:
    c = api_harness.client
    pr = _create_draft(c, api_harness.emp_eng_tok)
    req_id = str(pr["id"])
    doc = _upload_quote_pdf(c, api_harness.emp_eng_tok, request_id=req_id)
    doc_id = str(doc["id"])

    # Disallowed Origin header -> 403 CSRF_ORIGIN_FORBIDDEN
    evil = c.post(
        f"/api/v1/requests/{req_id}/documents/{doc_id}/ai-analysis",
        headers={"Authorization": f"Bearer {api_harness.emp_eng_tok}", "Origin": "https://evil.example"},
        json={"prompt_version": "v1"},
    )
    assert evil.status_code == 403
    assert evil.json()["error"]["code"] == "CSRF_ORIGIN_FORBIDDEN"

    # First enqueue with Idempotency-Key -> created=True
    r1 = c.post(
        f"/api/v1/requests/{req_id}/documents/{doc_id}/ai-analysis",
        headers=_auth_json(api_harness.emp_eng_tok, **{"Idempotency-Key": "doc-idem-001"}),
        json={"prompt_version": "v1"},
    )
    assert r1.status_code == 202
    assert r1.json()["created"] is True
    assert r1.json()["deduplicated_by"] == "NONE"
    job_id = r1.json()["job"]["id"]

    # Replay same key + same payload -> deduplicated by IDEMPOTENCY_KEY
    r2 = c.post(
        f"/api/v1/requests/{req_id}/documents/{doc_id}/ai-analysis",
        headers=_auth_json(api_harness.emp_eng_tok, **{"Idempotency-Key": "doc-idem-001"}),
        json={"prompt_version": "v1"},
    )
    assert r2.status_code == 202
    assert r2.json()["created"] is False
    assert r2.json()["deduplicated_by"] == "IDEMPOTENCY_KEY"
    assert r2.json()["job"]["id"] == job_id

    # Same key + DIFFERENT payload -> 409 IDEMPOTENCY_KEY_CONFLICT
    r_conflict = c.post(
        f"/api/v1/requests/{req_id}/documents/{doc_id}/ai-analysis",
        headers=_auth_json(api_harness.emp_eng_tok, **{"Idempotency-Key": "doc-idem-001"}),
        json={"prompt_version": "v2"},
    )
    assert r_conflict.status_code == 409
    assert r_conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"

    # Distinct key while queued with matching snapshot -> deduplicated by ACTIVE_JOB
    r3 = c.post(
        f"/api/v1/requests/{req_id}/documents/{doc_id}/ai-analysis",
        headers=_auth_json(api_harness.emp_eng_tok),
        json={"prompt_version": "v1"},
    )
    assert r3.status_code == 202
    assert r3.json()["created"] is False
    assert r3.json()["deduplicated_by"] == "ACTIVE_JOB"

    # Dedicated low-limit rate limiter test (RATE_LIMIT_AI_PER_MINUTE=1)
    rl_db = tmp_path / "ai_rl.db"
    shutil.copyfile(_migrated_api_template_db, rl_db)
    rl_app = create_app(
        _make_settings(
            f"sqlite:///{rl_db.as_posix()}",
            tmp_path / "rl_up",
            rate_limit_ai=1,
        )
    )
    rl_world = seed_world(rl_app)
    try:
        with TestClient(rl_app) as rl_c:
            tok, _ = login_as(rl_c, rl_world.employee_eng.email)
            rl_pr = _create_draft(rl_c, tok)
            rl_doc = _upload_quote_pdf(rl_c, tok, request_id=str(rl_pr["id"]))
            ok = rl_c.post(
                f"/api/v1/requests/{rl_pr['id']}/documents/{rl_doc['id']}/ai-analysis",
                headers=_auth_json(tok),
            )
            assert ok.status_code == 202
            blocked = rl_c.post(
                f"/api/v1/requests/{rl_pr['id']}/documents/{rl_doc['id']}/ai-analysis",
                headers=_auth_json(tok),
            )
            assert blocked.status_code == 429
            assert blocked.json()["error"]["code"] == "AI_RATE_LIMIT_EXCEEDED"
            with rl_app.state.container.session_factory() as db:
                rl_audit = db.execute(
                    select(AuditLog).where(AuditLog.event_type == "AI_RATE_LIMIT_EXCEEDED")
                ).scalar_one_or_none()
                assert rl_audit is not None
                assert AuditService.verify_chain(db).valid is True
    finally:
        rl_app.state.container.engine.dispose()


def test_api_enqueue_request_summary_and_read_advisory_summary_with_citations(
    api_harness: _ApiHarness,
) -> None:
    c = api_harness.client
    container = api_harness.app.state.container
    container.policy_service.create_policy_document(
        actor=api_harness.admin_actor(),
        payload=PolicyDocumentCreateRequest(
            policy_code="POL-IT-SUM-01",
            title="IT_EQUIPMENT Satinalma ve Teklif Politikasi",
            language=PolicyLanguage.TR,
            effective_date=date(2026, 1, 1),
            sections=[
                PolicySectionInput(
                    section_ref="Madde 2.1",
                    heading="IT_EQUIPMENT Onay ve Belge Kontrolu",
                    content=(
                        "IT_EQUIPMENT alimlarinda High Performance Compute Cluster benzeri "
                        "taleplerde teklif tutari onayci tarafindan dogrulanir."
                    ),
                )
            ],
            reason="Seed policy document for request summary citation API test",
        ),
        client_ip="127.0.0.1",
    )

    pr = _create_draft(c, api_harness.emp_eng_tok)
    req_id = str(pr["id"])
    doc = _upload_quote_pdf(c, api_harness.emp_eng_tok, request_id=req_id)
    doc_id = str(doc["id"])

    eval_resp = c.post(
        f"/api/v1/requests/{req_id}/evaluate",
        headers=_auth_json(api_harness.emp_eng_tok),
    )
    assert eval_resp.status_code == 200

    assert (
        c.post(
            f"/api/v1/requests/{req_id}/documents/{doc_id}/ai-analysis",
            headers=_auth_json(api_harness.emp_eng_tok),
        ).status_code
        == 202
    )
    assert api_harness.worker.run_once() is not None

    trig_sum = c.post(
        f"/api/v1/requests/{req_id}/ai-summary",
        headers=_auth_json(api_harness.emp_eng_tok),
        json={"prompt_version": "v1"},
    )
    assert trig_sum.status_code == 202
    assert trig_sum.json()["job"]["job_type"] == "REQUEST_SUMMARY"

    worker_res = api_harness.worker.run_once()
    assert worker_res is not None and worker_res.outcome == "COMPLETED"

    get_sum = c.get(f"/api/v1/requests/{req_id}/ai-summary", headers=_auth(api_harness.emp_eng_tok))
    assert get_sum.status_code == 200
    assert get_sum.headers["cache-control"] == "private, no-store"
    body = get_sum.json()
    assert body["is_current"] is True
    assert body["advisory_only"] is True
    assert body["is_binding_decision"] is False
    assert "yerine gecmez" in body["disclaimer"]
    assert len(body["citations"]) >= 1
    assert body["citations"][0]["policy_code"] == "POL-IT-SUM-01"

    with container.session_factory() as db:
        assert AuditService.verify_chain(db).valid is True


def test_api_job_status_list_safe_error_detail_and_secret_non_leakage(
    api_harness: _ApiHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = api_harness.client
    pr = _create_draft(c, api_harness.emp_eng_tok)
    req_id = str(pr["id"])
    doc = _upload_quote_pdf(c, api_harness.emp_eng_tok, request_id=req_id)
    doc_id = str(doc["id"])

    enq = c.post(
        f"/api/v1/requests/{req_id}/documents/{doc_id}/ai-analysis",
        headers=_auth_json(api_harness.emp_eng_tok),
    )
    assert enq.status_code == 202
    job_id = enq.json()["job"]["id"]

    def _boom_ai(*_args: Any, **_kwargs: Any) -> AIProviderResponse:
        raise AIProviderError(
            "Provider rejected Bearer eyJhbGciOi.fake.token and sk-proj-supersecretkey12345678 "
            "at C:\\private\\keys\\api.key TCKN 12345678901",
            error_code="AI_AUTH_INVALID",
            retryable=False,
        )

    monkeypatch.setattr(
        api_harness.app.state.container.ai_analysis_service.ai_provider,
        "extract_document_fields",
        _boom_ai,
    )
    res = api_harness.worker.run_once()
    assert res is not None and res.outcome == "FAILED"

    job_resp = c.get(f"/api/v1/ai/jobs/{job_id}", headers=_auth(api_harness.emp_eng_tok))
    assert job_resp.status_code == 200
    assert job_resp.headers["cache-control"] == "private, no-store"
    job_body = job_resp.json()
    assert job_body["status"] == "FAILED"
    assert job_body["error_code"] == "AI_AUTH_INVALID"
    safe_detail = job_body["error_detail_safe"] or ""
    assert "sk-proj-supersecretkey" not in safe_detail
    assert "eyJhbGciOi" not in safe_detail
    assert "C:\\private" not in safe_detail
    assert "12345678901" not in safe_detail
    assert "worker_lease_owner" not in job_body

    jobs_list = c.get(f"/api/v1/requests/{req_id}/ai-jobs", headers=_auth(api_harness.emp_eng_tok))
    assert jobs_list.status_code == 200
    assert len(jobs_list.json()) == 1
    assert jobs_list.json()[0]["id"] == job_id


def test_api_cancel_ai_job_and_prevent_cancelled_publish(
    api_harness: _ApiHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = api_harness.client
    pr = _create_draft(c, api_harness.emp_eng_tok)
    req_id = str(pr["id"])
    doc = _upload_quote_pdf(c, api_harness.emp_eng_tok, request_id=req_id)
    doc_id = str(doc["id"])

    # 1) Cancel queued job via API before worker claims
    enq1 = c.post(
        f"/api/v1/requests/{req_id}/documents/{doc_id}/ai-analysis",
        headers=_auth_json(api_harness.emp_eng_tok),
    )
    job1_id = enq1.json()["job"]["id"]
    cancel1 = c.post(
        f"/api/v1/ai/jobs/{job1_id}/cancel",
        headers=_auth_json(api_harness.emp_eng_tok),
        json={"reason": "No longer needed"},
    )
    assert cancel1.status_code == 200
    assert cancel1.json()["status"] == "CANCELLED"
    assert cancel1.json()["cancel_requested"] is True
    assert api_harness.worker.run_once() is None

    # 2) Cancel mid-execution via API while worker runs -> fencing blocks publish
    enq2 = c.post(
        f"/api/v1/requests/{req_id}/documents/{doc_id}/ai-analysis",
        headers=_auth_json(api_harness.emp_eng_tok),
    )
    assert enq2.status_code == 202
    job2_id = enq2.json()["job"]["id"]
    svc = api_harness.app.state.container.ai_analysis_service
    orig_extract = svc.document_processor.extract_document_text

    def _extract_then_api_cancel(**kwargs: Any) -> Any:
        out = orig_extract(**kwargs)
        resp = c.post(
            f"/api/v1/ai/jobs/{job2_id}/cancel",
            headers=_auth_json(api_harness.emp_eng_tok),
            json={"reason": "Aborted mid extraction"},
        )
        assert resp.status_code == 200
        return out

    monkeypatch.setattr(svc.document_processor, "extract_document_text", _extract_then_api_cancel)
    res2 = api_harness.worker.run_once()
    assert res2 is not None
    assert res2.outcome == "FENCED"
    assert res2.job.status == AIJobStatus.CANCELLED
    assert (
        c.get(f"/api/v1/documents/{doc_id}/ai-analysis", headers=_auth(api_harness.emp_eng_tok))
        .status_code
        == 404
    )
    with api_harness.app.state.container.session_factory() as db:
        assert AuditService.verify_chain(db).valid is True


def test_api_document_analysis_results_show_unverified_and_human_review_queue(
    api_harness: _ApiHarness,
) -> None:
    c = api_harness.client
    pr = _create_draft(c, api_harness.emp_eng_tok)
    req_id = str(pr["id"])
    # Declare 9000.00 while PDF states 12.000,00 TRY -> triggers reconciliation discrepancy
    doc = _upload_quote_pdf(
        c,
        api_harness.emp_eng_tok,
        request_id=req_id,
        document_amount="9000.00",
    )
    doc_id = str(doc["id"])

    assert (
        c.post(
            f"/api/v1/requests/{req_id}/documents/{doc_id}/ai-analysis",
            headers=_auth_json(api_harness.emp_eng_tok),
        ).status_code
        == 202
    )
    res = api_harness.worker.run_once()
    assert res is not None and res.outcome == "COMPLETED"

    single = c.get(
        f"/api/v1/documents/{doc_id}/ai-analysis",
        headers=_auth(api_harness.emp_eng_tok),
    )
    assert single.status_code == 200
    assert single.headers["cache-control"] == "private, no-store"
    body = single.json()
    assert body["is_current"] is True
    assert body["advisory_only"] is True
    assert body["human_review_status"] == "UNVERIFIED"
    assert body["human_verified"] is False
    assert body["needs_human_review"] is True
    assert "UNVERIFIED_AI_EXTRACTION" in body["review_reasons"]
    assert len(body["discrepancies"]) >= 1
    assert "dogrulanmamistir" in body["advisory_disclaimer"]

    req_list = c.get(
        f"/api/v1/requests/{req_id}/ai-analyses", headers=_auth(api_harness.emp_eng_tok)
    )
    assert req_list.status_code == 200
    assert len(req_list.json()) == 1 and req_list.json()[0]["document_id"] == doc_id

    pending = c.get("/api/v1/ai/reviews/pending", headers=_auth(api_harness.emp_eng_tok))
    assert pending.status_code == 200
    assert any(item["document_id"] == doc_id for item in pending.json())


def test_api_stale_document_analysis_and_stale_summary_never_served_as_current(
    api_harness: _ApiHarness,
) -> None:
    c = api_harness.client
    pr = _create_draft(c, api_harness.emp_eng_tok)
    req_id = str(pr["id"])
    doc = _upload_quote_pdf(c, api_harness.emp_eng_tok, request_id=req_id)
    doc_id = str(doc["id"])

    assert (
        c.post(
            f"/api/v1/requests/{req_id}/documents/{doc_id}/ai-analysis",
            headers=_auth_json(api_harness.emp_eng_tok),
        ).status_code
        == 202
    )
    assert api_harness.worker.run_once() is not None
    assert (
        c.post(
            f"/api/v1/requests/{req_id}/ai-summary",
            headers=_auth_json(api_harness.emp_eng_tok),
        ).status_code
        == 202
    )
    assert api_harness.worker.run_once() is not None

    assert (
        c.get(f"/api/v1/documents/{doc_id}/ai-analysis", headers=_auth(api_harness.emp_eng_tok))
        .status_code
        == 200
    )
    assert (
        c.get(f"/api/v1/requests/{req_id}/ai-summary", headers=_auth(api_harness.emp_eng_tok))
        .status_code
        == 200
    )

    # Mutate document metadata -> metadata_version & request.version bump -> AI results become STALE
    patch = c.patch(
        f"/api/v1/documents/{doc_id}/metadata",
        headers=_auth_json(api_harness.emp_eng_tok),
        json={
            "doc_type": "QUOTE",
            "document_number": "TK-2026-900-REV2",
            "document_amount": "12000.00",
            "document_currency": "TRY",
            "expected_request_version": 2,
        },
    )
    assert patch.status_code == 200
    assert patch.json()["document_number"] == "TK-2026-900-REV2"

    stale_doc = c.get(
        f"/api/v1/documents/{doc_id}/ai-analysis", headers=_auth(api_harness.emp_eng_tok)
    )
    assert stale_doc.status_code == 404
    assert stale_doc.json()["error"]["code"] == "AI_ANALYSIS_STALE"

    stale_list = c.get(
        f"/api/v1/requests/{req_id}/ai-analyses", headers=_auth(api_harness.emp_eng_tok)
    )
    assert stale_list.status_code == 200
    assert stale_list.json() == []

    stale_sum = c.get(
        f"/api/v1/requests/{req_id}/ai-summary", headers=_auth(api_harness.emp_eng_tok)
    )
    assert stale_sum.status_code == 404
    assert stale_sum.json()["error"]["code"] == "AI_SUMMARY_STALE"

    pending = c.get("/api/v1/ai/reviews/pending", headers=_auth(api_harness.emp_eng_tok))
    assert pending.status_code == 200
    assert all(item["document_id"] != doc_id for item in pending.json())


def test_api_precheck_failure_returns_safe_409_and_succeeds_after_worker_run(
    api_harness: _ApiHarness,
) -> None:
    c = api_harness.client
    container = api_harness.app.state.container

    # Seed POL-AI-PRECHECK inactive first, then activate via system_admin API endpoint
    container.reference_service.upsert_ai_precheck_gate(
        actor=api_harness.admin_actor(),
        payload=AIPrecheckGateUpsertRequest(
            is_active=False,
            config=AIPrecheckGateConfig(
                min_base_amount=Decimal("10000.00"),
                required_doc_types=[DocumentType.QUOTE],
            ),
            reason="Initial disabled precheck rule setup",
        ),
        client_ip="127.0.0.1",
    )
    activate = c.patch(
        "/api/v1/policy-rules/POL-AI-PRECHECK",
        headers=_auth_json(api_harness.admin_tok),
        json={
            "config": {"min_base_amount": "10000.00", "required_doc_types": ["QUOTE"]},
            "is_active": True,
            "expected_version": 1,
            "reason": "Enable POL-AI-PRECHECK gate for release verification",
        },
    )
    assert activate.status_code == 200

    pr = _create_draft(c, api_harness.emp_eng_tok)
    req_id = str(pr["id"])
    doc = _upload_quote_pdf(c, api_harness.emp_eng_tok, request_id=req_id)
    doc_id = str(doc["id"])

    # Submit before AI analysis -> 409 AI_PRECHECK_GATE_FAILED + zero partial workflow writes
    blocked = c.post(
        f"/api/v1/requests/{req_id}/submit",
        headers=_auth_json(api_harness.emp_eng_tok, **{"Idempotency-Key": "sub-precheck-1"}),
        json={"expected_version": 2},
    )
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "AI_PRECHECK_GATE_FAILED"
    assert "lack a current completed AI analysis" in blocked.json()["error"]["message"]

    with container.session_factory() as db:
        req_row = db.execute(
            select(PurchaseRequest).where(PurchaseRequest.id == uuid.UUID(req_id))
        ).scalar_one()
        assert req_row.status == PurchaseRequestStatus.DRAFT.value
        assert req_row.version == 2
        assert (
            db.execute(
                select(ApprovalWorkflow).where(ApprovalWorkflow.request_id == req_row.id)
            ).scalar_one_or_none()
            is None
        )

    # Enqueue and complete AI analysis via worker, then submit succeeds cleanly
    assert (
        c.post(
            f"/api/v1/requests/{req_id}/documents/{doc_id}/ai-analysis",
            headers=_auth_json(api_harness.emp_eng_tok),
        ).status_code
        == 202
    )
    res = api_harness.worker.run_once()
    assert res is not None and res.outcome == "COMPLETED"

    ok = c.post(
        f"/api/v1/requests/{req_id}/submit",
        headers=_auth_json(api_harness.emp_eng_tok, **{"Idempotency-Key": "sub-precheck-2"}),
        json={"expected_version": 2},
    )
    assert ok.status_code == 200
    assert ok.json()["status"] == "IN_REVIEW"


def test_api_core_procurement_documents_and_approvals_work_when_ai_disabled(
    tmp_path: Path,
    _migrated_api_template_db: Path,
) -> None:
    db_file = tmp_path / "ai_disabled.db"
    shutil.copyfile(_migrated_api_template_db, db_file)
    db_url = f"sqlite:///{db_file.as_posix()}"
    settings = _make_settings(db_url, tmp_path / "disabled_uploads", ai_provider="disabled")
    app = create_app(settings)
    world = seed_world(app)
    _seed_budgets(app, world)

    try:
        with TestClient(app) as client:
            emp_tok, _ = login_as(client, world.employee_eng.email)
            mgr_tok, _ = login_as(client, world.manager_eng.email)
            proc_tok, _ = login_as(client, world.procurement.email)
            fin_tok, _ = login_as(client, world.finance.email)
            role_tokens = {
                Role.DEPARTMENT_MANAGER.value: mgr_tok,
                Role.PROCUREMENT_OFFICER.value: proc_tok,
                Role.FINANCE_OFFICER.value: fin_tok,
            }

            pr = _create_draft(client, emp_tok, amount="12000.00")
            req_id = str(pr["id"])
            doc = _upload_quote_pdf(client, emp_tok, request_id=req_id, document_amount="12000.00")
            doc_id = str(doc["id"])

            # AI trigger returns clean 503 and worker exits cleanly when disabled
            trig = client.post(
                f"/api/v1/requests/{req_id}/documents/{doc_id}/ai-analysis",
                headers=_auth_json(emp_tok),
            )
            assert trig.status_code == 503
            assert trig.json()["error"]["code"] == "AI_PROVIDER_DISABLED"
            sum_trig = client.post(
                f"/api/v1/requests/{req_id}/ai-summary",
                headers=_auth_json(emp_tok),
            )
            assert sum_trig.status_code == 503
            assert sum_trig.json()["error"]["code"] == "AI_PROVIDER_DISABLED"

            worker = AIWorkerRunner(
                settings=settings,
                analysis_service=app.state.container.ai_analysis_service,
                worker_id="disabled-worker",
            )
            stats = worker.run_forever()
            assert stats.stop_reason == "AI_PROVIDER_DISABLED"

            # Core procurement -> document -> submit -> multi-step approval -> budget reserve
            sub = client.post(
                f"/api/v1/requests/{req_id}/submit",
                headers=_auth_json(emp_tok, **{"Idempotency-Key": "core-sub-1"}),
                json={"expected_version": 2},
            )
            assert sub.status_code == 200
            req_ver = sub.json()["version"]
            steps = sub.json()["workflow"]["steps"]
            assert len(steps) >= 1

            last_dec: dict[str, Any] = {}
            for idx, step in enumerate(steps):
                approver_tok = role_tokens[step["required_role"]]
                dec = client.post(
                    f"/api/v1/approvals/steps/{step['id']}/decide",
                    headers=_auth_json(approver_tok, **{"Idempotency-Key": f"core-app-{idx}"}),
                    json={
                        "decision": "APPROVE",
                        "reason": "Core approval continues normally when AI is disabled.",
                        "expected_request_version": req_ver,
                    },
                )
                assert dec.status_code == 200, dec.text
                last_dec = dec.json()
                req_ver = last_dec["new_request_version"]

            assert last_dec["request_status"] == "APPROVED"
            assert last_dec["reservation_status"] == "COMMITTED"
    finally:
        app.state.container.engine.dispose()


def test_worker_two_concurrent_runners_never_double_claim_same_job(
    api_harness: _ApiHarness,
) -> None:
    c = api_harness.client
    pr = _create_draft(c, api_harness.emp_eng_tok)
    req_id = str(pr["id"])
    doc = _upload_quote_pdf(c, api_harness.emp_eng_tok, request_id=req_id)
    doc_id = str(doc["id"])

    enq = c.post(
        f"/api/v1/requests/{req_id}/documents/{doc_id}/ai-analysis",
        headers=_auth_json(api_harness.emp_eng_tok),
    )
    job_id = uuid.UUID(enq.json()["job"]["id"])

    svc = api_harness.app.state.container.ai_analysis_service
    r1 = AIWorkerRunner(settings=api_harness.settings, analysis_service=svc, worker_id="race-w1")
    r2 = AIWorkerRunner(settings=api_harness.settings, analysis_service=svc, worker_id="race-w2")
    barrier = threading.Barrier(2)
    results: list[Any] = []
    lock = threading.Lock()

    def _run(runner: AIWorkerRunner) -> None:
        barrier.wait(timeout=5.0)
        res = runner.run_once(run_reaper=False)
        with lock:
            results.append(res)

    t1 = threading.Thread(target=_run, args=(r1,))
    t2 = threading.Thread(target=_run, args=(r2,))
    t1.start()
    t2.start()
    t1.join(timeout=15.0)
    t2.join(timeout=15.0)

    claimed = [r for r in results if r is not None]
    assert len(claimed) == 1
    assert claimed[0].outcome == "COMPLETED"

    with api_harness.app.state.container.session_factory() as db:
        job_row = db.execute(select(AIAnalysisJob).where(AIAnalysisJob.id == job_id)).scalar_one()
        assert job_row.status == AIJobStatus.COMPLETED.value
        assert job_row.attempt_count == 1
        analyses = (
            db.execute(
                select(DocumentAIAnalysis).where(
                    DocumentAIAnalysis.document_id == uuid.UUID(doc_id)
                )
            )
            .scalars()
            .all()
        )
        assert len(analyses) == 1


def test_worker_reaper_recovers_expired_lease_and_worker_completes_retry(
    api_harness: _ApiHarness,
) -> None:
    c = api_harness.client
    pr = _create_draft(c, api_harness.emp_eng_tok)
    req_id = str(pr["id"])
    doc = _upload_quote_pdf(c, api_harness.emp_eng_tok, request_id=req_id)
    doc_id = str(doc["id"])

    clock = _MutableClock(datetime(2026, 8, 1, 10, 0, 0, tzinfo=UTC))
    container = api_harness.app.state.container
    queue = AIJobQueueService(settings=api_harness.settings, engine=container.engine, clock=clock)
    publisher = AIResultPublisherService(
        settings=api_harness.settings, engine=container.engine, clock=clock
    )
    svc = AIAnalysisService(
        settings=api_harness.settings,
        engine=container.engine,
        job_queue=queue,
        result_publisher=publisher,
        document_processor=container.ai_analysis_service.document_processor,
        ai_provider=container.ai_analysis_service.ai_provider,
        clock=clock,
    )
    svc.enqueue_document_analysis(
        api_harness.emp_eng_actor(),
        request_id=uuid.UUID(req_id),
        document_id=uuid.UUID(doc_id),
    )

    # Worker #1 claims and crashes before completing
    crashed_claim = queue.claim_next_job(worker_id="crashed-worker-1")
    assert crashed_claim is not None
    assert crashed_claim.attempt_count == 1

    # Advance past 20s lease -> worker #2 reaps/requeues -> advance past 6s backoff -> completes
    clock.advance(seconds=25)
    recovery_runner = AIWorkerRunner(
        settings=api_harness.settings,
        analysis_service=svc,
        worker_id="recovery-worker-2",
        clock=clock,
    )
    assert recovery_runner.run_once(run_reaper=True) is None  # Requeued with 6s backoff

    clock.advance(seconds=7)
    recovered = recovery_runner.run_once(run_reaper=False)
    assert recovered is not None
    assert recovered.outcome == "COMPLETED"
    assert recovered.job.attempt_count == 2

    with container.session_factory() as db:
        assert AuditService.verify_chain(db).valid is True


def test_worker_subprocess_cli_once_mode_exits_cleanly_on_windows(
    tmp_path: Path,
    _migrated_api_template_db: Path,
) -> None:
    db_file = tmp_path / "cli_subproc.db"
    shutil.copyfile(_migrated_api_template_db, db_file)
    db_url = f"sqlite:///{db_file.as_posix()}"
    upload_dir = tmp_path / "cli_uploads"
    settings = _make_settings(db_url, upload_dir)
    app = create_app(settings)
    world = seed_world(app)

    try:
        with TestClient(app) as client:
            tok, _ = login_as(client, world.employee_eng.email)
            pr = _create_draft(client, tok)
            req_id = str(pr["id"])
            doc = _upload_quote_pdf(client, tok, request_id=req_id)
            doc_id = str(doc["id"])
            enq = client.post(
                f"/api/v1/requests/{req_id}/documents/{doc_id}/ai-analysis",
                headers=_auth_json(tok),
            )
            assert enq.status_code == 202
            job_id = enq.json()["job"]["id"]
    finally:
        app.state.container.engine.dispose()

    backend_dir = Path(__file__).resolve().parents[2]
    env = dict(os.environ)
    env["APP_ENV"] = "test"
    env["DATABASE_URL"] = db_url
    env["UPLOAD_STORAGE_DIR"] = str(upload_dir)
    env["JWT_SECRET_KEY"] = "K9!mP4#xQ8@zL2$vN7^wR5&tY1*bC6(fD3)hJ0+s"
    env["AI_PROVIDER"] = "mock"
    env["OCR_BACKEND"] = "disabled"
    env["LOG_LEVEL"] = "WARNING"

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.worker",
            "--once",
            "--worker-id",
            "win-cli-worker-1",
        ],
        cwd=str(backend_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    verify_engine = create_db_engine(db_url)
    try:
        with Session(verify_engine) as db:
            job_row = db.execute(
                select(AIAnalysisJob).where(AIAnalysisJob.id == uuid.UUID(job_id))
            ).scalar_one()
            assert job_row.status == AIJobStatus.COMPLETED.value
            assert job_row.worker_lease_owner is None
            ana = db.execute(
                select(DocumentAIAnalysis).where(
                    DocumentAIAnalysis.document_id == uuid.UUID(doc_id)
                )
            ).scalar_one_or_none()
            assert ana is not None and ana.is_latest is True
            assert AuditService.verify_chain(db).valid is True
    finally:
        verify_engine.dispose()


def test_api_human_verified_analysis_leaves_pending_review_queue(
    api_harness: _ApiHarness,
) -> None:
    c = api_harness.client
    pr = _create_draft(c, api_harness.emp_eng_tok)
    req_id = str(pr["id"])
    doc = _upload_quote_pdf(c, api_harness.emp_eng_tok, request_id=req_id)
    doc_id = str(doc["id"])

    assert (
        c.post(
            f"/api/v1/requests/{req_id}/documents/{doc_id}/ai-analysis",
            headers=_auth_json(api_harness.emp_eng_tok),
        ).status_code
        == 202
    )
    res = api_harness.worker.run_once()
    assert res is not None and res.outcome == "COMPLETED"
    assert res.document_publish is not None and res.document_publish.analysis is not None
    ana_id = res.document_publish.analysis.id

    pending_before = c.get("/api/v1/ai/reviews/pending", headers=_auth(api_harness.emp_eng_tok))
    assert any(item["document_id"] == doc_id for item in pending_before.json())

    # Persist an append-only human confirmation review linked to an immutable audit entry
    def _verify_tx(db: Session) -> None:
        audit_entry = AuditService.record_in_tx(
            db,
            event_category=AuditEventCategory.BUSINESS_OPERATIONS,
            event_type="AI_EXTRACTION_HUMAN_CONFIRMED",
            actor_type=AuditActorType.USER,
            actor_id=api_harness.world.employee_eng.id,
            actor_role=Role.EMPLOYEE.value,
            entity_type="document_ai_analysis",
            entity_id=str(ana_id),
            payload={"document_id": doc_id, "new_status": "HUMAN_CONFIRMED"},
        )
        db.add(
            DocumentExtractionReview(
                analysis_id=ana_id,
                document_id=uuid.UUID(doc_id),
                request_id=uuid.UUID(req_id),
                request_version_at_review=2,
                request_status_at_review=PurchaseRequestStatus.DRAFT.value,
                previous_review_status=ExtractionReviewStatus.UNVERIFIED.value,
                new_review_status=ExtractionReviewStatus.HUMAN_CONFIRMED.value,
                previous_provenance=ExtractionReviewProvenance.AI_EXTRACTED_UNVERIFIED.value,
                provenance=ExtractionReviewProvenance.HUMAN_VERIFIED.value,
                reviewer_scope=ReviewerScope.SELF_REQUESTER.value,
                reviewer_department_id=api_harness.world.dept_eng.id,
                corrected_fields_json=None,
                review_note="Tum AI alanlari manuel olarak belgeyle karsilastirilip onaylandi.",
                reviewed_by=api_harness.world.employee_eng.id,
                reviewer_role=Role.EMPLOYEE.value,
                audit_log_id=audit_entry.id,
            )
        )

    run_locked_write_transaction(api_harness.app.state.container.engine, _verify_tx)

    view = c.get(f"/api/v1/documents/{doc_id}/ai-analysis", headers=_auth(api_harness.emp_eng_tok))
    assert view.status_code == 200
    body = view.json()
    assert body["human_review_status"] == "HUMAN_CONFIRMED"
    assert body["human_verified"] is True
    assert body["needs_human_review"] is False
    assert body["advisory_only"] is True
    assert "incelemesinden" in body["advisory_disclaimer"]

    pending_after = c.get("/api/v1/ai/reviews/pending", headers=_auth(api_harness.emp_eng_tok))
    assert all(item["document_id"] != doc_id for item in pending_after.json())
