"""Integration tests for Phase 5 SQLite schema integrity, FTS5 sync, and DB triggers."""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from app.core.database import create_db_engine, create_session_factory, run_locked_write_transaction
from app.models.ai import (
    AIAnalysisJob,
    AIJobStatus,
    AIJobType,
    DocumentAIAnalysis,
    DocumentDiscrepancy,
    DocumentExtractionReview,
    DocumentTextArtifact,
    ExtractionReviewProvenance,
    ExtractionReviewStatus,
    RequestAISummary,
    RequestAISummaryCitation,
    ReviewerScope,
)
from app.models.audit import AuditActorType, AuditEventCategory
from app.models.department import Department
from app.models.document import Document, DocumentType
from app.models.policy import (
    PolicyChunk,
    PolicyDocument,
    normalize_turkish_search_text,
)
from app.models.procurement import PolicyRule, PolicyRuleType, PurchaseRequest
from app.models.user import Role, User
from app.services.audit_service import AuditService
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tests.conftest import run_alembic_upgrade


def _sha(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _seed_base_entities(engine) -> dict[str, uuid.UUID]:
    def _tx(db: Session) -> dict[str, uuid.UUID]:
        dept = Department(code="ENG", name="Engineering", cost_center="CC-10")
        db.add(dept)
        db.flush()

        emp = User(
            email="emp.p5@corp-test.example",
            full_name="Emp P5",
            password_hash="argon2-test-hash",
            role=Role.EMPLOYEE.value,
            department_id=dept.id,
            is_active=True,
        )
        reviewer = User(
            email="proc.p5@corp-test.example",
            full_name="Proc P5",
            password_hash="argon2-test-hash",
            role=Role.PROCUREMENT_OFFICER.value,
            department_id=dept.id,
            is_active=True,
        )
        db.add_all([emp, reviewer])
        db.flush()

        req = PurchaseRequest(
            request_number="PR-2026-000901",
            requester_id=emp.id,
            department_id=dept.id,
            title="GPU Server Quote",
            description="Phase 5 schema integrity test request",
            category="IT_EQUIPMENT",
            currency="TRY",
            declared_amount=Decimal("50000.00"),
            computed_subtotal=Decimal("50000.00"),
            computed_tax_total=Decimal("0.00"),
            computed_total=Decimal("50000.00"),
            base_currency="TRY",
            fx_rate_used=Decimal("1.000000"),
            fx_rate_date=date(2026, 11, 30),
            base_currency_amount=Decimal("50000.00"),
            fiscal_year=2026,
            fiscal_quarter=4,
            status="DRAFT",
            version=1,
        )
        db.add(req)
        db.flush()

        doc = Document(
            request_id=req.id,
            uploaded_by=emp.id,
            doc_type=DocumentType.QUOTE.value,
            original_filename_sanitized="teklif_1.pdf",
            storage_key=f"2026/11/{uuid.uuid4()}.pdf",
            mime_type_verified="application/pdf",
            size_bytes=2048,
            sha256_hash=_sha("doc-1"),
            page_count=1,
            is_active=True,
        )
        db.add(doc)
        db.flush()

        audit = AuditService.record_in_tx(
            db,
            event_category=AuditEventCategory.BUSINESS_OPERATIONS,
            event_type="SCHEMA_TEST_SEEDED",
            actor_type=AuditActorType.USER,
            actor_id=emp.id,
            actor_role=emp.role,
            entity_type="purchase_request",
            entity_id=str(req.id),
        )
        return {
            "dept": dept.id,
            "emp": emp.id,
            "reviewer": reviewer.id,
            "req": req.id,
            "doc": doc.id,
            "audit": audit.id,
        }

    return run_locked_write_transaction(engine, _tx)


def test_phase5_constraints_foreign_keys_uniques_and_triggers(tmp_path: Path) -> None:
    db_file = tmp_path / "p5_integrity.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    run_alembic_upgrade(db_url)
    engine = create_db_engine(db_url)
    sf = create_session_factory(engine)
    try:
        ids = _seed_base_entities(engine)

        # 1. Verify documents.metadata_version default == 1 and CHECK >= 1
        with sf() as db:
            doc = db.query(Document).filter(Document.id == ids["doc"]).one()
            assert doc.metadata_version == 1

        with pytest.raises(IntegrityError), sf() as db:
            doc = db.query(Document).filter(Document.id == ids["doc"]).one()
            doc.metadata_version = 0
            db.commit()

        # 2. Verify policy_rules accepts AI_PRECHECK_GATE and rejects invalid rule_type
        with sf() as db:
            rule = PolicyRule(
                rule_code="POL-AI-PRECHECK",
                name="AI Document Precheck Gate",
                rule_type=PolicyRuleType.AI_PRECHECK_GATE.value,
                config_json='{"min_base_amount":"0.00","required_doc_types":["QUOTE"]}',
                is_active=False,
                updated_by=ids["reviewer"],
            )
            db.add(rule)
            db.commit()

        with pytest.raises(IntegrityError), sf() as db:
            db.add(
                PolicyRule(
                    rule_code="POL-INVALID",
                    name="Bad Type",
                    rule_type="NON_EXISTENT_RULE",
                    config_json="{}",
                    is_active=False,
                    updated_by=ids["reviewer"],
                )
            )
            db.commit()

        # 3. Verify FK enforcement rejects bogus foreign key
        with pytest.raises(IntegrityError), sf() as db:
            db.add(
                AIAnalysisJob(
                    job_type=AIJobType.DOCUMENT_ANALYSIS.value,
                    request_id=ids["req"],
                    document_id=uuid.uuid4(),  # nonexistent FK
                    request_version_at_enqueue=1,
                    documents_digest_at_enqueue=_sha("dig"),
                    status=AIJobStatus.QUEUED.value,
                    provider_name="mock",
                    model_name="mock-v1",
                    prompt_version="v1",
                    requested_by=ids["emp"],
                )
            )
            db.commit()

        # 4. Populate all 9 new tables cleanly and test partial unique indexes & unique rules
        with sf() as db:
            pol_v1 = PolicyDocument(
                policy_code="POL-PROC-2026",
                version=1,
                title="Satin Alma Politikasi v1",
                language="tr",
                effective_date=date(2026, 1, 1),
                is_active=True,
                sha256_hash=_sha("pol-v1"),
                created_by=ids["reviewer"],
            )
            db.add(pol_v1)
            db.flush()

            chunk_v1 = PolicyChunk(
                policy_document_id=pol_v1.id,
                policy_code="POL-PROC-2026",
                policy_version=1,
                section_ref="Madde 3.1",
                heading="Teklif Sayisi ve Bolunmus Alim Yasagi",
                content="Bölünmüş alım yasaktır; teklif sınırı 100.000 TRY üzeri 3 teklif.",
                search_text_normalized=normalize_turkish_search_text(
                    "Bölünmüş alım yasaktır; teklif sınırı 100.000 TRY üzeri 3 teklif."
                ),
                chunk_sha256=_sha("chunk-v1"),
                language="tr",
                chunk_order=0,
                is_active=True,
            )
            db.add(chunk_v1)
            db.flush()

            job_doc_1 = AIAnalysisJob(
                job_type=AIJobType.DOCUMENT_ANALYSIS.value,
                request_id=ids["req"],
                document_id=ids["doc"],
                document_sha256=_sha("doc-1"),
                document_metadata_version=1,
                request_version_at_enqueue=1,
                documents_digest_at_enqueue=_sha("dig-1"),
                status=AIJobStatus.COMPLETED.value,
                provider_name="mock",
                model_name="mock-v1",
                prompt_version="v1",
                idempotency_key="idem-doc-001",
                payload_hash=_sha("p1"),
                requested_by=ids["emp"],
                lease_generation=1,
            )
            job_sum_1 = AIAnalysisJob(
                job_type=AIJobType.REQUEST_SUMMARY.value,
                request_id=ids["req"],
                document_id=None,
                request_version_at_enqueue=1,
                documents_digest_at_enqueue=_sha("dig-1"),
                status=AIJobStatus.COMPLETED.value,
                provider_name="mock",
                model_name="mock-v1",
                prompt_version="v1",
                idempotency_key="idem-sum-001",
                payload_hash=_sha("p2"),
                requested_by=ids["emp"],
                lease_generation=1,
            )
            db.add_all([job_doc_1, job_sum_1])
            db.flush()

            art = DocumentTextArtifact(
                document_id=ids["doc"],
                document_sha256=_sha("doc-1"),
                extractor_backend="PYPDF_TEXT",
                extractor_version="pypdf-1.0",
                detected_language="tr",
                ocr_used=False,
                page_count=1,
                pages_processed=1,
                truncated=False,
                char_count=120,
                pages_json='{"1":"Örnek teklif metni"}',
                injection_signals_json="[]",
            )
            db.add(art)
            db.flush()

            ana_1 = DocumentAIAnalysis(
                job_id=job_doc_1.id,
                document_id=ids["doc"],
                request_id=ids["req"],
                text_artifact_id=art.id,
                document_sha256=_sha("doc-1"),
                document_metadata_version=1,
                analysis_seq=1,
                is_latest=True,
                provider_name="mock",
                model_name="mock-v1",
                prompt_version="v1",
                schema_version="1.0",
                detected_language="tr",
                document_classification="QUOTE",
                overall_confidence=Decimal("0.9100"),
                extracted_payload_json='{"grand_total":"50000.00"}',
                normalized_totals_json='{"grand_total":"50000.00"}',
                prompt_injection_flagged=False,
                prompt_injection_details_json="[]",
                token_usage_json='{"input_tokens":100,"output_tokens":50}',
                latency_ms=42,
            )
            db.add(ana_1)
            db.flush()

            disc = DocumentDiscrepancy(
                analysis_id=ana_1.id,
                request_id=ids["req"],
                document_id=ids["doc"],
                discrepancy_code="VENDOR_TAX_ID_MISMATCH",
                severity="WARNING",
                field_path="vendor_tax_id",
                user_declared_value="1234567890",
                ai_extracted_value="0987654321",
                evidence_quote="VKN: 0987654321",
                evidence_page=1,
                ai_confidence=Decimal("0.8800"),
                data_source="AI_EXTRACTED_VS_DOC_META",
                detail="Tax ID differs",
            )
            rev = DocumentExtractionReview(
                analysis_id=ana_1.id,
                document_id=ids["doc"],
                request_id=ids["req"],
                request_version_at_review=1,
                request_status_at_review="DRAFT",
                previous_review_status=ExtractionReviewStatus.UNVERIFIED.value,
                new_review_status=ExtractionReviewStatus.HUMAN_CONFIRMED.value,
                previous_provenance=ExtractionReviewProvenance.AI_EXTRACTED_UNVERIFIED.value,
                provenance=ExtractionReviewProvenance.HUMAN_VERIFIED.value,
                reviewer_scope=ReviewerScope.GLOBAL_PROCUREMENT.value,
                reviewer_department_id=ids["dept"],
                corrected_fields_json=None,
                review_note="Verified extracted totals match PDF quote.",
                reviewed_by=ids["reviewer"],
                reviewer_role=Role.PROCUREMENT_OFFICER.value,
                audit_log_id=ids["audit"],
            )
            summary_1 = RequestAISummary(
                job_id=job_sum_1.id,
                request_id=ids["req"],
                request_version_at_run=1,
                documents_digest_at_run=_sha("dig-1"),
                rule_evaluation_id=None,
                analyses_digest_at_run=_sha("ana-1"),
                summary_seq=1,
                is_latest=True,
                provider_name="mock",
                model_name="mock-v1",
                prompt_version="v1",
                language="tr",
                summary_text="Talep teknik inceleme özeti.",
                key_findings_json="[]",
                discrepancy_highlights_json="[]",
                recommended_human_checks_json="[]",
                disclaimer="Danışman özetidir.",
            )
            db.add_all([disc, rev, summary_1])
            db.flush()

            cit = RequestAISummaryCitation(
                summary_id=summary_1.id,
                policy_document_id=pol_v1.id,
                policy_chunk_id=chunk_v1.id,
                policy_code="POL-PROC-2026",
                policy_version=1,
                section_ref="Madde 3.1",
                heading="Teklif Sayisi",
                chunk_sha256=_sha("chunk-v1"),
                quoted_excerpt="teklif sınırı 100.000 TRY",
                citation_order=0,
            )
            db.add(cit)
            db.commit()

            pol_v1_id = pol_v1.id
            chunk_v1_id = chunk_v1.id
            art_id = art.id
            ana_1_id = ana_1.id
            disc_id = disc.id
            rev_id = rev.id
            sum_1_id = summary_1.id
            cit_id = cit.id

        # 5. Enforce unique & partial unique constraints:
        # 5a. Second active job for same document blocked; second idempotency key blocked
        with sf() as db:
            active_job = AIAnalysisJob(
                job_type=AIJobType.DOCUMENT_ANALYSIS.value,
                request_id=ids["req"],
                document_id=ids["doc"],
                request_version_at_enqueue=1,
                documents_digest_at_enqueue=_sha("dig-1"),
                status=AIJobStatus.QUEUED.value,
                provider_name="mock",
                model_name="mock-v1",
                prompt_version="v1",
                requested_by=ids["emp"],
            )
            db.add(active_job)
            db.commit()

        with pytest.raises(IntegrityError), sf() as db:
            db.add(
                AIAnalysisJob(
                    job_type=AIJobType.DOCUMENT_ANALYSIS.value,
                    request_id=ids["req"],
                    document_id=ids["doc"],
                    request_version_at_enqueue=1,
                    documents_digest_at_enqueue=_sha("dig-1"),
                    status=AIJobStatus.RUNNING_AI.value,
                    provider_name="mock",
                    model_name="mock-v1",
                    prompt_version="v1",
                    requested_by=ids["emp"],
                )
            )
            db.commit()

        with pytest.raises(IntegrityError), sf() as db:
            db.add(
                AIAnalysisJob(
                    job_type=AIJobType.DOCUMENT_ANALYSIS.value,
                    request_id=ids["req"],
                    document_id=ids["doc"],
                    request_version_at_enqueue=1,
                    documents_digest_at_enqueue=_sha("dig-1"),
                    status=AIJobStatus.FAILED.value,
                    provider_name="mock",
                    model_name="mock-v1",
                    prompt_version="v1",
                    idempotency_key="idem-doc-001",
                    requested_by=ids["emp"],
                )
            )
            db.commit()

        # 5b. Second is_latest=True DocumentAIAnalysis blocked by partial unique index
        with sf() as db:
            job_doc_2 = AIAnalysisJob(
                job_type=AIJobType.DOCUMENT_ANALYSIS.value,
                request_id=ids["req"],
                document_id=ids["doc"],
                request_version_at_enqueue=1,
                documents_digest_at_enqueue=_sha("dig-1"),
                status=AIJobStatus.COMPLETED.value,
                provider_name="mock",
                model_name="mock-v1",
                prompt_version="v1",
                requested_by=ids["emp"],
            )
            db.add(job_doc_2)
            db.commit()
            job_doc_2_id = job_doc_2.id

        with pytest.raises(IntegrityError), sf() as db:
            db.add(
                DocumentAIAnalysis(
                    job_id=job_doc_2_id,
                    document_id=ids["doc"],
                    request_id=ids["req"],
                    text_artifact_id=art_id,
                    document_sha256=_sha("doc-1"),
                    document_metadata_version=1,
                    analysis_seq=2,
                    is_latest=True,
                    provider_name="mock",
                    model_name="mock-v1",
                    prompt_version="v1",
                    schema_version="1.0",
                    detected_language="tr",
                    document_classification="QUOTE",
                    overall_confidence=Decimal("0.9200"),
                    extracted_payload_json="{}",
                    normalized_totals_json="{}",
                    prompt_injection_flagged=False,
                    prompt_injection_details_json="[]",
                    token_usage_json="{}",
                    latency_ms=10,
                )
            )
            db.commit()

        # 5c. Policy version uniqueness & single active policy partial unique index
        with pytest.raises(IntegrityError), sf() as db:
            db.add(
                PolicyDocument(
                    policy_code="POL-PROC-2026",
                    version=1,
                    title="Duplicate v1",
                    language="tr",
                    effective_date=date(2026, 2, 1),
                    is_active=False,
                    sha256_hash=_sha("dup-v1"),
                    created_by=ids["reviewer"],
                )
            )
            db.commit()

        with pytest.raises(IntegrityError), sf() as db:
            db.add(
                PolicyDocument(
                    policy_code="POL-PROC-2026",
                    version=2,
                    title="Second active blocked",
                    language="tr",
                    effective_date=date(2026, 2, 1),
                    is_active=True,
                    sha256_hash=_sha("active-v2"),
                    created_by=ids["reviewer"],
                )
            )
            db.commit()

        # 6. Strict append-only UPDATE/DELETE rejection on all 4 append-only tables
        append_only_mutations = (
            (
                art_id.hex,
                "UPDATE document_text_artifacts SET char_count = 999 WHERE id = :id",
                "DELETE FROM document_text_artifacts WHERE id = :id",
            ),
            (
                disc_id.hex,
                "UPDATE document_discrepancies SET detail = 'tampered' WHERE id = :id",
                "DELETE FROM document_discrepancies WHERE id = :id",
            ),
            (
                rev_id.hex,
                "UPDATE document_extraction_reviews SET provenance = 'HUMAN_PROVIDED' "
                "WHERE id = :id",
                "DELETE FROM document_extraction_reviews WHERE id = :id",
            ),
            (
                cit_id.hex,
                "UPDATE request_ai_summary_citations SET quoted_excerpt = 'fake' WHERE id = :id",
                "DELETE FROM request_ai_summary_citations WHERE id = :id",
            ),
        )
        for row_id, upd_sql, del_sql in append_only_mutations:
            with pytest.raises(IntegrityError, match="immutable"), engine.begin() as wconn:
                wconn.execute(text(upd_sql), {"id": row_id})
            with pytest.raises(IntegrityError, match="immutable"), engine.begin() as wconn:
                wconn.execute(text(del_sql), {"id": row_id})

        # 7. Controlled 1->0 transitions vs blocked mutations on all 4 versioned tables
        ts_now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        controlled_mutations = (
            (
                ana_1_id.hex,
                "DELETE FROM document_ai_analyses WHERE id = :id",
                "UPDATE document_ai_analyses SET extracted_payload_json = 'tampered_payload' "
                "WHERE id = :id",
                "UPDATE document_ai_analyses SET is_latest = 0, extracted_payload_json = 'bad' "
                "WHERE id = :id",
            ),
            (
                sum_1_id.hex,
                "DELETE FROM request_ai_summaries WHERE id = :id",
                "UPDATE request_ai_summaries SET summary_text = 'tampered' WHERE id = :id",
                "UPDATE request_ai_summaries SET is_latest = 0, summary_text = 'bad' "
                "WHERE id = :id",
            ),
            (
                pol_v1_id.hex,
                "DELETE FROM policy_documents WHERE id = :id",
                "UPDATE policy_documents SET title = 'Tampered Policy Title' WHERE id = :id",
                "UPDATE policy_documents SET is_active = 0, title = 'bad' WHERE id = :id",
            ),
            (
                chunk_v1_id.hex,
                "DELETE FROM policy_chunks WHERE id = :id",
                "UPDATE policy_chunks SET content = 'Tampered chunk body' WHERE id = :id",
                "UPDATE policy_chunks SET is_active = 0, content = 'bad' WHERE id = :id",
            ),
        )
        for row_id, del_sql, bad_upd_sql, sneaky_upd_sql in controlled_mutations:
            with pytest.raises(IntegrityError, match="immutable"), engine.begin() as wconn:
                wconn.execute(text(del_sql), {"id": row_id})
            with pytest.raises(IntegrityError, match="immutable"), engine.begin() as wconn:
                wconn.execute(text(bad_upd_sql), {"id": row_id})
            with pytest.raises(IntegrityError, match="immutable"), engine.begin() as wconn:
                wconn.execute(text(sneaky_upd_sql), {"id": row_id})

        # Controlled 1 -> 0 supersedes succeed cleanly, AND 0 -> 1 resurrection is blocked!
        with engine.begin() as wconn:
            wconn.execute(
                text(
                    "UPDATE document_ai_analyses "
                    "SET is_latest = 0, superseded_at = :ts, superseded_reason = 'NEW_RUN' "
                    "WHERE id = :id"
                ),
                {"id": ana_1_id.hex, "ts": ts_now},
            )
            wconn.execute(
                text(
                    "UPDATE request_ai_summaries "
                    "SET is_latest = 0, superseded_at = :ts, superseded_reason = 'NEW_RUN' "
                    "WHERE id = :id"
                ),
                {"id": sum_1_id.hex, "ts": ts_now},
            )
            wconn.execute(
                text(
                    "UPDATE policy_documents SET is_active = 0, superseded_at = :ts "
                    "WHERE id = :id"
                ),
                {"id": pol_v1_id.hex, "ts": ts_now},
            )
            wconn.execute(
                text("UPDATE policy_chunks SET is_active = 0 WHERE id = :id"),
                {"id": chunk_v1_id.hex},
            )

        with pytest.raises(IntegrityError, match="immutable"), engine.begin() as wconn:
            wconn.execute(
                text("UPDATE document_ai_analyses SET is_latest = 1 WHERE id = :id"),
                {"id": ana_1_id.hex},
            )
        with pytest.raises(IntegrityError, match="immutable"), engine.begin() as wconn:
            wconn.execute(
                text("UPDATE policy_chunks SET is_active = 1 WHERE id = :id"),
                {"id": chunk_v1_id.hex},
            )

        # Now inserting replacement is_latest=True analysis & active policy v2 succeeds!
        with sf() as db:
            db.add(
                DocumentAIAnalysis(
                    job_id=job_doc_2_id,
                    document_id=ids["doc"],
                    request_id=ids["req"],
                    text_artifact_id=art_id,
                    document_sha256=_sha("doc-1"),
                    document_metadata_version=1,
                    analysis_seq=2,
                    is_latest=True,
                    provider_name="mock",
                    model_name="mock-v1",
                    prompt_version="v1",
                    schema_version="1.0",
                    detected_language="tr",
                    document_classification="QUOTE",
                    overall_confidence=Decimal("0.9400"),
                    extracted_payload_json='{"grand_total":"50000.00"}',
                    normalized_totals_json='{"grand_total":"50000.00"}',
                    prompt_injection_flagged=False,
                    prompt_injection_details_json="[]",
                    token_usage_json="{}",
                    latency_ms=15,
                )
            )
            pol_v2 = PolicyDocument(
                policy_code="POL-PROC-2026",
                version=2,
                title="Satin Alma Politikasi v2",
                language="tr",
                effective_date=date(2026, 6, 1),
                is_active=True,
                sha256_hash=_sha("pol-v2"),
                created_by=ids["reviewer"],
            )
            db.add(pol_v2)
            db.flush()
            chunk_v2 = PolicyChunk(
                policy_document_id=pol_v2.id,
                policy_code="POL-PROC-2026",
                policy_version=2,
                section_ref="Madde 4.2",
                heading="Butce Asimi ve Split Purchase Politikasi",
                content="Bütçe kontrolü ve bölünmüş alım / split purchase denetimi zorunludur.",
                search_text_normalized=normalize_turkish_search_text(
                    "Bütçe kontrolü ve bölünmüş alım / split purchase denetimi zorunludur."
                ),
                chunk_sha256=_sha("chunk-v2"),
                language="tr",
                chunk_order=0,
                is_active=True,
            )
            db.add(chunk_v2)
            db.commit()
    finally:
        engine.dispose()


def test_sqlite_fts5_sync_turkish_search_and_delete_cleanup(tmp_path: Path) -> None:
    """Verify SQLite FTS5 triggers keep index consistent across INSERT, UPDATE, and DELETE."""
    db_file = tmp_path / "p5_fts5.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    run_alembic_upgrade(db_url)
    engine = create_db_engine(db_url)
    sf = create_session_factory(engine)
    try:
        ids = _seed_base_entities(engine)
        with sf() as db:
            p1 = PolicyDocument(
                policy_code="POL-TR-01",
                version=1,
                title="Satinalma",
                language="tr",
                effective_date=date(2026, 1, 1),
                is_active=True,
                sha256_hash=_sha("tr-01"),
                created_by=ids["reviewer"],
            )
            db.add(p1)
            db.flush()
            c1 = PolicyChunk(
                policy_document_id=p1.id,
                policy_code="POL-TR-01",
                policy_version=1,
                section_ref="Madde 1",
                heading="Bölünmüş Alım ve TEKLİF SINIRI",
                content=(
                    "Aynı tedarikçiye yapılan bölünmüş alım talepleri bütçe ve "
                    "teklif sınırı kapsamında birleştirilir."
                ),
                search_text_normalized=normalize_turkish_search_text(
                    "Bölünmüş Alım ve TEKLİF SINIRI: Aynı tedarikçiye yapılan "
                    "bölünmüş alım talepleri bütçe ve teklif sınırı kapsamında birleştirilir."
                ),
                chunk_sha256=_sha("c1"),
                language="tr",
                chunk_order=0,
                is_active=True,
            )
            c2 = PolicyChunk(
                policy_document_id=p1.id,
                policy_code="POL-TR-01",
                policy_version=1,
                section_ref="Madde 2",
                heading="Eşzamanlı İşlem Eski Kayıt",
                content="Bu eski madde pasif edildiğinde aktif aramadan çıkmalıdır.",
                search_text_normalized=normalize_turkish_search_text(
                    "Eşzamanlı İşlem Eski Kayıt: pasif madde."
                ),
                chunk_sha256=_sha("c2"),
                language="tr",
                chunk_order=1,
                is_active=True,
            )
            db.add_all([c1, c2])
            db.commit()
            c2_id = c2.id

        with engine.begin() as conn:
            # FTS5 integrity-check validates trigger sync correctness
            conn.execute(
                text("INSERT INTO policy_chunks_fts(policy_chunks_fts) VALUES('integrity-check')")
            )

            # Search with both Turkish diacritics and ASCII-folded equivalents
            for raw_q in (
                "bölünmüş alım",
                "bolunmus alim",
                "TEKLİF SINIRI",
                "teklif siniri",
                "bütçe",
            ):
                folded_q = normalize_turkish_search_text(raw_q)
                tokens = " ".join(folded_q.split())
                rows = conn.execute(
                    text(
                        "SELECT pc.section_ref "
                        "FROM policy_chunks_fts fts "
                        "JOIN policy_chunks pc ON pc.rowid = fts.rowid "
                        "WHERE policy_chunks_fts MATCH :q AND pc.is_active = 1 "
                        "ORDER BY bm25(policy_chunks_fts) ASC"
                    ),
                    {"q": tokens},
                ).fetchall()
                assert rows and rows[0][0] == "Madde 1"

            # Controlled UPDATE (is_active 1 -> 0) runs trg_policy_chunks_fts_au and hides inactive
            conn.execute(
                text("UPDATE policy_chunks SET is_active = 0 WHERE id = :id"),
                {"id": c2_id.hex},
            )
            active_rows = conn.execute(
                text(
                    "SELECT pc.id FROM policy_chunks_fts fts "
                    "JOIN policy_chunks pc ON pc.rowid = fts.rowid "
                    "WHERE policy_chunks_fts MATCH 'pasif' AND pc.is_active = 1"
                )
            ).fetchall()
            assert active_rows == []
            conn.execute(
                text("INSERT INTO policy_chunks_fts(policy_chunks_fts) VALUES('integrity-check')")
            )

            # Verify DELETE sync trigger works cleanly too (bypass immutability trigger temporarily)
            conn.execute(text("DROP TRIGGER trg_policy_chunks_prevent_delete"))
            conn.execute(
                text("DELETE FROM policy_chunks WHERE id = :id"),
                {"id": c2_id.hex},
            )
            deleted_hits = conn.execute(
                text("SELECT rowid FROM policy_chunks_fts WHERE policy_chunks_fts MATCH 'pasif'")
            ).fetchall()
            assert deleted_hits == []
            conn.execute(
                text("INSERT INTO policy_chunks_fts(policy_chunks_fts) VALUES('integrity-check')")
            )
    finally:
        engine.dispose()