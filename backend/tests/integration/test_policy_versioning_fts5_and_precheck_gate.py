"""Integration tests covering all 19 FAZ 5 ADIM 5 policy, FTS5, and PRECHECK gate scenarios."""

from __future__ import annotations

import threading
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from app.core.authorization import CurrentUser
from app.core.config import Settings
from app.core.database import create_db_engine, create_session_factory, run_locked_write_transaction
from app.core.exceptions import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationDomainError,
)
from app.models.ai import (
    AIAnalysisJob,
    AIJobStatus,
    AIJobType,
    DocumentAIAnalysis,
    DocumentClassification,
    DocumentTextArtifact,
)
from app.models.audit import AuditLog
from app.models.department import Department
from app.models.document import Document, DocumentMetadataSource, DocumentType
from app.models.policy import PolicyDocument, PolicyLanguage
from app.models.procurement import PolicyRule, PolicyRuleType, PurchaseRequest
from app.models.user import Role, User
from app.schemas.policy import (
    AIPrecheckGateConfig,
    AIPrecheckGateUpsertRequest,
    PolicyDocumentCreateRequest,
    PolicySectionInput,
    PolicyVersionPublishRequest,
)
from app.schemas.procurement import PolicyRuleUpdateRequest
from app.seeds.demo_seed import seed_demo_data, seed_phase5_policy_data
from app.services.audit_service import AuditService
from app.services.policy_service import PolicyService
from app.services.precheck_gate import (
    POL_AI_PRECHECK_RULE_CODE,
    evaluate_precheck_gate_in_tx,
    is_precheck_gate_active_for_request,
    load_ai_precheck_gate_state,
)
from app.services.reference_service import ReferenceService
from pydantic import SecretStr
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tests.conftest import run_alembic_upgrade


def _test_settings(db_url: str) -> Settings:
    return Settings(
        APP_ENV="test",
        DATABASE_URL=db_url,
        JWT_SECRET_KEY=SecretStr("K9!mP4#xQ8@zL2$vN7^wR5&tY1*bC6(fD3)hJ0+s"),
        ARGON2_MEMORY_COST=1024,
        ARGON2_TIME_COST=1,
        ARGON2_PARALLELISM=1,
        ARGON2_MAX_CONCURRENT=2,
        SQLITE_AUDIT_RETRY_ATTEMPTS=10,
    )


def _as_actor(u: User) -> CurrentUser:
    return CurrentUser(
        id=u.id,
        email=u.email,
        full_name=u.full_name,
        role=Role(u.role),
        department_id=u.department_id,
        token_version=u.token_version,
        is_active=u.is_active,
    )


def _seed_actors(engine: Any) -> dict[str, Any]:
    def _tx(db: Session) -> dict[str, Any]:
        dept_eng = Department(code="ENG", name="Engineering", cost_center="CC-100")
        dept_fin = Department(code="FIN", name="Finance", cost_center="CC-200")
        db.add_all([dept_eng, dept_fin])
        db.flush()

        users = {
            "admin": User(
                email="admin@p5step5.example",
                full_name="System Admin",
                password_hash="argon2-hash",
                role=Role.SYSTEM_ADMIN.value,
                department_id=dept_eng.id,
                is_active=True,
            ),
            "emp_eng": User(
                email="emp.eng@p5step5.example",
                full_name="Eng Employee",
                password_hash="argon2-hash",
                role=Role.EMPLOYEE.value,
                department_id=dept_eng.id,
                is_active=True,
            ),
            "mgr_eng": User(
                email="mgr.eng@p5step5.example",
                full_name="Eng Manager",
                password_hash="argon2-hash",
                role=Role.DEPARTMENT_MANAGER.value,
                department_id=dept_eng.id,
                is_active=True,
            ),
            "emp_fin": User(
                email="emp.fin@p5step5.example",
                full_name="Fin Employee",
                password_hash="argon2-hash",
                role=Role.EMPLOYEE.value,
                department_id=dept_fin.id,
                is_active=True,
            ),
            "proc": User(
                email="proc@p5step5.example",
                full_name="Procurement Officer",
                password_hash="argon2-hash",
                role=Role.PROCUREMENT_OFFICER.value,
                department_id=dept_eng.id,
                is_active=True,
            ),
            "fin": User(
                email="fin@p5step5.example",
                full_name="Finance Officer",
                password_hash="argon2-hash",
                role=Role.FINANCE_OFFICER.value,
                department_id=dept_fin.id,
                is_active=True,
            ),
        }
        db.add_all(list(users.values()))
        db.flush()
        return {
            "dept_eng": dept_eng.id,
            "dept_fin": dept_fin.id,
            "actors": {k: _as_actor(v) for k, v in users.items()},
        }

    return run_locked_write_transaction(engine, _tx)


def test_policy_versioning_immutability_sha256_fts5_and_rbac_scope(tmp_path: Path) -> None:
    """Covers scenarios 1-12 and 19 (versioning, immutability, FTS5, injection, RBAC, audit)."""
    db_url = f"sqlite:///{(tmp_path / 'policy_v_fts5.db').as_posix()}"
    run_alembic_upgrade(db_url)
    settings = _test_settings(db_url)
    engine = create_db_engine(db_url, busy_timeout_ms=settings.SQLITE_BUSY_TIMEOUT_MS)
    sf = create_session_factory(engine)
    policy_svc = PolicyService(settings=settings, engine=engine)

    try:
        world = _seed_actors(engine)
        actors: dict[str, CurrentUser] = world["actors"]
        admin = actors["admin"]
        emp_eng = actors["emp_eng"]
        mgr_eng = actors["mgr_eng"]
        emp_fin = actors["emp_fin"]
        proc = actors["proc"]
        dept_fin: uuid.UUID = world["dept_fin"]

        # Scenario 12: Non-admin roles cannot create policies
        for unauth_actor in (emp_eng, mgr_eng, actors["proc"], actors["fin"]):
            with pytest.raises(ForbiddenError) as auth_exc:
                policy_svc.create_policy_document(
                    actor=unauth_actor,
                    payload=PolicyDocumentCreateRequest(
                        policy_code="POL-UNAUTH",
                        title="Unauthorized Policy",
                        language=PolicyLanguage.TR,
                        effective_date=date(2026, 1, 1),
                        raw_content="Yetkisiz kullanici denemesi en az on karakter.",
                        reason="Attempt by unauthorized actor",
                    ),
                    client_ip="127.0.0.1",
                )
            assert auth_exc.value.error_code == "INSUFFICIENT_ROLE"

        # Scenario 1 & 5 & 6: First version creation, chunk order, SHA-256 verification
        v1 = policy_svc.create_policy_document(
            actor=admin,
            payload=PolicyDocumentCreateRequest(
                policy_code="POL-TR-PROC",
                title="Kurumsal Satın Alma Politikası v1",
                language=PolicyLanguage.TR,
                effective_date=date(2026, 1, 1),
                sections=[
                    PolicySectionInput(
                        section_ref="Madde 1.1",
                        heading="Bölünmüş Alım ve Teklif Sınırı",
                        content=(
                            "Bölünmüş alım yasaktır; 100.000 TRY üstü taleplerde IĞDIR ve "
                            "çevre tedarikçilerden en az üç geçerli teklif alınmalıdır."
                        ),
                    ),
                    PolicySectionInput(
                        section_ref="Madde 1.2",
                        heading="Eski Kural Referansı",
                        content="Sadece birinci sürümde geçerli arşivterimi yer almaktadır.",
                    ),
                ],
                reason="Initial approval of procurement policy v1",
            ),
            client_ip="127.0.0.1",
        )
        assert v1.version == 1
        assert v1.is_active is True
        assert v1.superseded_at is None
        assert len(v1.sha256_hash) == 64
        assert [c.chunk_order for c in v1.chunks] == [0, 1]
        assert all(c.policy_version == 1 and c.is_active for c in v1.chunks)

        # Scenario 2: Cannot create same policy_code again or reuse version number
        with pytest.raises(ConflictError) as dup_code_exc:
            policy_svc.create_policy_document(
                actor=admin,
                payload=PolicyDocumentCreateRequest(
                    policy_code="POL-TR-PROC",
                    title="Duplicate Code",
                    language=PolicyLanguage.TR,
                    effective_date=date(2026, 1, 1),
                    raw_content="Yinelenen kodlu politika metni kabul edilmez.",
                    reason="Duplicate create attempt",
                ),
                client_ip="127.0.0.1",
            )
        assert dup_code_exc.value.error_code == "POLICY_ALREADY_EXISTS"

        with pytest.raises(ConflictError) as dup_ver_exc:
            policy_svc.publish_policy_version(
                actor=admin,
                policy_code="POL-TR-PROC",
                payload=PolicyVersionPublishRequest(
                    title="Cannot overwrite v1",
                    language=PolicyLanguage.TR,
                    effective_date=date(2026, 2, 1),
                    version=1,
                    raw_content="Sürüm 1 numarası ikinci kez oluşturulamaz.",
                    reason="Duplicate version 1 attempt",
                ),
                client_ip="127.0.0.1",
            )
        assert dup_ver_exc.value.error_code == "POLICY_VERSION_ALREADY_EXISTS"

        # Unchanged content & non-sequential version skip rejected
        with pytest.raises(ValidationDomainError) as skip_ver_exc:
            policy_svc.publish_policy_version(
                actor=admin,
                policy_code="POL-TR-PROC",
                payload=PolicyVersionPublishRequest(
                    title="Skip v2",
                    language=PolicyLanguage.TR,
                    effective_date=date(2026, 2, 1),
                    version=3,
                    raw_content="Sürüm atlanarak 3 oluşturulmaya çalışılıyor.",
                    reason="Attempt to skip version 2",
                ),
                client_ip="127.0.0.1",
            )
        assert skip_ver_exc.value.error_code == "INVALID_POLICY_VERSION"

        with pytest.raises(ValidationDomainError) as same_content_exc:
            policy_svc.publish_policy_version(
                actor=admin,
                policy_code="POL-TR-PROC",
                payload=PolicyVersionPublishRequest(
                    title="Kurumsal Satın Alma Politikası v1",
                    language=PolicyLanguage.TR,
                    effective_date=date(2026, 1, 1),
                    sections=[
                        PolicySectionInput(
                            section_ref="Madde 1.1",
                            heading="Bölünmüş Alım ve Teklif Sınırı",
                            content=(
                                "Bölünmüş alım yasaktır; 100.000 TRY üstü taleplerde "
                                "IĞDIR ve çevre tedarikçilerden en az üç geçerli "
                                "teklif alınmalıdır."
                            ),
                        ),
                        PolicySectionInput(
                            section_ref="Madde 1.2",
                            heading="Eski Kural Referansı",
                            content="Sadece birinci sürümde geçerli arşivterimi yer almaktadır.",
                        ),
                    ],
                    reason="No content or metadata changes made",
                ),
                client_ip="127.0.0.1",
            )
        assert same_content_exc.value.error_code == "POLICY_CONTENT_UNCHANGED"

        # Scenario 12 again: non-admin cannot publish new version
        with pytest.raises(ForbiddenError):
            policy_svc.publish_policy_version(
                actor=proc,
                policy_code="POL-TR-PROC",
                payload=PolicyVersionPublishRequest(
                    title="Unauthorized v2",
                    language=PolicyLanguage.TR,
                    effective_date=date(2026, 2, 1),
                    raw_content="Yetkisiz sürüm yayımlama denemesi.",
                    reason="Unauthorized publish attempt",
                ),
                client_ip="127.0.0.1",
            )

        # Scenario 3 & 5 & 6: Publish v2 -> v1 atomically deactivated, v2 active
        v2 = policy_svc.publish_policy_version(
            actor=admin,
            policy_code="POL-TR-PROC",
            payload=PolicyVersionPublishRequest(
                title="Kurumsal Satın Alma Politikası v2",
                language=PolicyLanguage.TR,
                effective_date=date(2026, 6, 1),
                expected_version=1,
                sections=[
                    PolicySectionInput(
                        section_ref="Madde 2.1",
                        heading="Güncel Bütçe ve Bölünmüş Alım Denetimi",
                        content=(
                            "Bölünmüş alım denetimi zorunludur; IĞDIR şubesi teklif sınırı ve "
                            "bütçe kontrolü yenilenmiş ikinci sürümde aktifken uygulanır."
                        ),
                    ),
                    PolicySectionInput(
                        section_ref="Madde 2.2",
                        heading="Yeni İnsan Onayı İlkesi",
                        content="İkinci sürümde güncelsürümözel maddesi devrededir.",
                    ),
                ],
                reason="Publish updated Q2 procurement rules v2",
            ),
            client_ip="127.0.0.1",
        )
        assert v2.version == 2
        assert v2.is_active is True
        assert v2.sha256_hash != v1.sha256_hash
        assert [c.chunk_order for c in v2.chunks] == [0, 1]
        assert all(c.policy_version == 2 and c.is_active for c in v2.chunks)

        with sf() as db:
            v1_reloaded = policy_svc.get_policy_document(
                db, actor=emp_eng, policy_document_id=v1.id
            )
            assert v1_reloaded.is_active is False
            assert v1_reloaded.superseded_at is not None
            assert all(not c.is_active for c in v1_reloaded.chunks)
            assert policy_svc.verify_policy_integrity(db, actor=emp_eng, policy_document_id=v1.id)
            assert policy_svc.verify_policy_integrity(db, actor=emp_eng, policy_document_id=v2.id)

            versions = policy_svc.list_policy_versions(
                db, actor=emp_eng, policy_code="POL-TR-PROC"
            )
            assert [item.version for item in versions] == [2, 1]

        # Scenario 4: Immutability — old version/chunks cannot be altered or deleted or resurrected
        for bad_sql, params in (
            (
                "UPDATE policy_documents SET title = 'Tampered' WHERE id = :id",
                {"id": v1.id.hex},
            ),
            (
                "UPDATE policy_documents SET sha256_hash = :sha WHERE id = :id",
                {"id": v1.id.hex, "sha": "f" * 64},
            ),
            (
                "UPDATE policy_documents SET department_id = :did WHERE id = :id",
                {"id": v1.id.hex, "did": dept_fin.hex},
            ),
            (
                "UPDATE policy_documents SET is_active = 1 WHERE id = :id",
                {"id": v1.id.hex},
            ),
            (
                "DELETE FROM policy_documents WHERE id = :id",
                {"id": v1.id.hex},
            ),
            (
                "UPDATE policy_chunks SET content = 'Tampered clause' WHERE id = :id",
                {"id": v1.chunks[0].id.hex},
            ),
            (
                "DELETE FROM policy_chunks WHERE id = :id",
                {"id": v1.chunks[0].id.hex},
            ),
        ):
            with pytest.raises(IntegrityError, match="immutable"), engine.begin() as wconn:
                wconn.execute(text(bad_sql), params)

        # Scenario 11: Department-scoped secret policy for Finance only
        fin_secret = policy_svc.create_policy_document(
            actor=admin,
            payload=PolicyDocumentCreateRequest(
                policy_code="POL-FIN-PRIV",
                title="Finans Departmanı Hazine Politikası",
                language=PolicyLanguage.TR,
                effective_date=date(2026, 3, 1),
                department_id=dept_fin,
                raw_content=(
                    "# Madde 9: Özel Hazine Denetimi\n"
                    "GizliFinansKodu yalnızca finans departmanı bütçe işlemlerinde geçerlidir."
                ),
                reason="Publish finance department confidential policy",
            ),
            client_ip="127.0.0.1",
        )
        assert fin_secret.department_id == dept_fin

        with sf() as db:
            # Scenario 7 & 8: Turkish diacritics & ASCII-folded search produce identical hits
            res_tr = policy_svc.search_policies(
                db, actor=emp_eng, query="Bölünmüş alım IĞDIR bütçe"
            )
            res_ascii = policy_svc.search_policies(
                db, actor=emp_eng, query="bolunmus alim igdir butce"
            )
            assert res_tr.match_count == 1
            assert res_ascii.match_count == 1
            assert [h.policy_chunk_id for h in res_tr.hits] == [
                h.policy_chunk_id for h in res_ascii.hits
            ]
            assert res_tr.hits[0].policy_code == "POL-TR-PROC"
            assert res_tr.hits[0].policy_version == 2
            assert res_tr.hits[0].chunk_order == 0
            assert "Bölünmüş alım" in res_tr.hits[0].content

            # Scenario 9: Inactive v1-only term hidden from default search
            res_old_default = policy_svc.search_policies(db, actor=proc, query="arşivterimi")
            assert res_old_default.match_count == 0
            assert res_old_default.hits == []

            res_old_inc = policy_svc.search_policies(
                db, actor=proc, query="arşivterimi", include_inactive=True
            )
            assert res_old_inc.match_count == 1
            assert res_old_inc.hits[0].policy_version == 1
            assert res_old_inc.hits[0].is_active is False

            # Scenario 10: FTS5 operator manipulation cannot leak v1 or match arbitrary syntax
            inj_res = policy_svc.search_policies(
                db,
                actor=proc,
                query='güncelsürümözel OR arşivterimi NOT bogus NEAR/2 heading:"Tampered"*',
            )
            # Token-tokenized AND search finds 0 rows rather than interpreting OR/NOT/column tricks
            assert inj_res.match_count == 0
            assert inj_res.hits == []

            # Scenario 11: Unauthorized ENG user gets ZERO hits & match_count==0 for FIN policy
            leak_check = policy_svc.search_policies(db, actor=emp_eng, query="GizliFinansKodu")
            assert leak_check.match_count == 0
            assert leak_check.hits == []

            with pytest.raises(ForbiddenError) as cross_dept_search:
                policy_svc.search_policies(
                    db, actor=emp_eng, query="GizliFinansKodu", department_id=dept_fin
                )
            assert cross_dept_search.value.error_code == "SCOPE_FORBIDDEN"

            with pytest.raises(ForbiddenError):
                policy_svc.get_policy_document(
                    db, actor=emp_eng, policy_document_id=fin_secret.id
                )
            with pytest.raises(ForbiddenError):
                policy_svc.list_policy_versions(
                    db, actor=mgr_eng, policy_code="POL-FIN-PRIV"
                )

            # FIN employee and company-wide Procurement Officer CAN find POL-FIN-PRIV
            fin_search = policy_svc.search_policies(db, actor=emp_fin, query="GizliFinansKodu")
            assert fin_search.match_count == 1
            assert fin_search.hits[0].policy_code == "POL-FIN-PRIV"

            proc_search = policy_svc.search_policies(
                db,
                actor=proc,
                query="GizliFinansKodu",
                department_id=dept_fin,
                language=PolicyLanguage.TR,
                policy_code="POL-FIN-PRIV",
            )
            assert proc_search.match_count == 1

            # Additional service branch coverage: listing, 404s, search limit, dept reassignment
            active_list = policy_svc.list_active_policies(
                db, actor=emp_eng, language=PolicyLanguage.TR
            )
            assert any(item.policy_code == "POL-TR-PROC" for item in active_list)
            for fn in (
                lambda: policy_svc.get_policy_document(
                    db, actor=proc, policy_document_id=uuid.uuid4()
                ),
                lambda: policy_svc.list_policy_versions(
                    db, actor=proc, policy_code="POL-MISSING"
                ),
                lambda: policy_svc.verify_policy_integrity(
                    db, actor=proc, policy_document_id=uuid.uuid4()
                ),
            ):
                with pytest.raises(NotFoundError):
                    fn()
            with pytest.raises(ValidationDomainError) as lim_exc:
                policy_svc.search_policies(db, actor=proc, query="bolunmus", limit=0)
            assert lim_exc.value.error_code == "INVALID_SEARCH_LIMIT"
            with pytest.raises(ForbiddenError):
                policy_svc.search_policies(
                    db, actor=emp_eng, query="bolunmus", include_inactive=True
                )

            # FTS5 integrity check passes completely
            db.execute(
                text("INSERT INTO policy_chunks_fts(policy_chunks_fts) VALUES('integrity-check')")
            )

            # Scenario 19: Verify complete audit hash chain
            audit_res = AuditService.verify_chain(db)
            assert audit_res.valid is True
            assert audit_res.checked_count >= 3

        # Nonexistent department & policy checks on writes + sequential version=3 publish
        with pytest.raises(NotFoundError):
            policy_svc.create_policy_document(
                actor=admin,
                payload=PolicyDocumentCreateRequest(
                    policy_code="POL-BAD-DEPT",
                    title="Missing Dept",
                    language=PolicyLanguage.EN,
                    effective_date=date(2026, 1, 1),
                    department_id=uuid.uuid4(),
                    raw_content="Department does not exist here.",
                    reason="Missing dept test",
                ),
                client_ip="127.0.0.1",
            )
        with pytest.raises(NotFoundError):
            policy_svc.publish_policy_version(
                actor=admin,
                policy_code="POL-NO-SUCH-CODE",
                payload=PolicyVersionPublishRequest(
                    title="Missing Policy",
                    language=PolicyLanguage.EN,
                    effective_date=date(2026, 1, 1),
                    raw_content="Cannot publish for unknown code.",
                    reason="Missing policy test",
                ),
                client_ip="127.0.0.1",
            )
        with pytest.raises(NotFoundError):
            policy_svc.publish_policy_version(
                actor=admin,
                policy_code="POL-TR-PROC",
                payload=PolicyVersionPublishRequest(
                    title="Bad Dept Publish",
                    language=PolicyLanguage.TR,
                    effective_date=date(2026, 7, 1),
                    department_id=uuid.uuid4(),
                    raw_content="Unknown dept id on version publish.",
                    reason="Bad dept publish test",
                ),
                client_ip="127.0.0.1",
            )
        v3 = policy_svc.publish_policy_version(
            actor=admin,
            policy_code="POL-TR-PROC",
            payload=PolicyVersionPublishRequest(
                title="Kurumsal Satın Alma Politikası v3",
                language=PolicyLanguage.TR,
                effective_date=date(2026, 7, 1),
                version=3,
                keep_existing_department=False,
                raw_content=(
                    "# Madde 3: Üçüncü Sürüm Bölünmüş Alım Kuralı\n"
                    "Bölünmüş alım yasaktır; üçüncü sürüm aktif politika olarak yayımlandı."
                ),
                reason="Explicit sequential v3 publish without department",
            ),
            client_ip="127.0.0.1",
        )
        assert v3.version == 3 and v3.department_id is None
    finally:
        engine.dispose()


def _seed_request_and_doc(
    engine: Any,
    *,
    requester_id: uuid.UUID,
    department_id: uuid.UUID,
    doc_type: DocumentType = DocumentType.QUOTE,
    with_completed_analysis: bool = True,
    make_stale_meta: bool = False,
) -> dict[str, uuid.UUID]:
    def _tx(db: Session) -> dict[str, uuid.UUID]:
        req = PurchaseRequest(
            request_number=f"PR-2026-{uuid.uuid4().hex[:6].upper()}",
            requester_id=requester_id,
            department_id=department_id,
            title="Server Hardware",
            description="Precheck gate test purchase request",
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

        sha = "c" * 64
        doc = Document(
            request_id=req.id,
            uploaded_by=requester_id,
            doc_type=doc_type.value,
            metadata_source=DocumentMetadataSource.USER_DECLARED.value,
            original_filename_sanitized="quote.pdf",
            storage_key=f"2026/12/{uuid.uuid4()}.pdf",
            mime_type_verified="application/pdf",
            size_bytes=1024,
            sha256_hash=sha,
            page_count=1,
            metadata_version=2 if make_stale_meta else 1,
            is_active=True,
        )
        db.add(doc)
        db.flush()

        if with_completed_analysis:
            job = AIAnalysisJob(
                job_type=AIJobType.DOCUMENT_ANALYSIS.value,
                request_id=req.id,
                document_id=doc.id,
                document_sha256=sha,
                document_metadata_version=1,
                request_version_at_enqueue=1,
                documents_digest_at_enqueue="d" * 64,
                status=AIJobStatus.COMPLETED.value,
                provider_name="mock",
                model_name="mock-v1",
                prompt_version="doc-extract-v1",
                requested_by=requester_id,
                lease_generation=1,
            )
            art = DocumentTextArtifact(
                document_id=doc.id,
                document_sha256=sha,
                extractor_backend="PYPDF_TEXT",
                extractor_version="phase5-extractor-v1",
                detected_language="tr",
                ocr_used=False,
                page_count=1,
                pages_processed=1,
                truncated=False,
                char_count=120,
                pages_json='[{"page_number":1,"text":"Teklif: 50.000 TL"}]',
                injection_signals_json="[]",
            )
            db.add_all([job, art])
            db.flush()
            ana = DocumentAIAnalysis(
                job_id=job.id,
                document_id=doc.id,
                request_id=req.id,
                text_artifact_id=art.id,
                document_sha256=sha,
                document_metadata_version=1,
                analysis_seq=1,
                is_latest=True,
                provider_name="mock",
                model_name="mock-v1",
                prompt_version="doc-extract-v1",
                schema_version="1.0",
                detected_language="tr",
                document_classification=DocumentClassification.QUOTE.value,
                overall_confidence=Decimal("0.9000"),
                extracted_payload_json="{}",
                normalized_totals_json="{}",
                prompt_injection_flagged=False,
                prompt_injection_details_json="[]",
                token_usage_json="{}",
                latency_ms=10,
            )
            db.add(ana)
            db.flush()
        return {"req_id": req.id, "doc_id": doc.id}

    return run_locked_write_transaction(engine, _tx)


def test_precheck_gate_lifecycle_rbac_atomicity_and_evaluation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers scenarios 13-17 and 19 (absent/inactive defaults, bad config, RBAC, atomicity)."""
    db_url = f"sqlite:///{(tmp_path / 'precheck_gate.db').as_posix()}"
    run_alembic_upgrade(db_url)
    settings = _test_settings(db_url)
    engine = create_db_engine(db_url, busy_timeout_ms=settings.SQLITE_BUSY_TIMEOUT_MS)
    sf = create_session_factory(engine)
    ref_svc = ReferenceService(settings=settings, engine=engine)

    try:
        world = _seed_actors(engine)
        actors: dict[str, CurrentUser] = world["actors"]
        admin = actors["admin"]
        emp_eng = actors["emp_eng"]
        req_ok = _seed_request_and_doc(
            engine,
            requester_id=emp_eng.id,
            department_id=world["dept_eng"],
            with_completed_analysis=True,
        )
        req_unanalyzed = _seed_request_and_doc(
            engine,
            requester_id=emp_eng.id,
            department_id=world["dept_eng"],
            with_completed_analysis=False,
        )
        req_stale = _seed_request_and_doc(
            engine,
            requester_id=emp_eng.id,
            department_id=world["dept_eng"],
            with_completed_analysis=True,
            make_stale_meta=True,
        )

        # Scenario 13: Absent POL-AI-PRECHECK row => fail closed (gate inactive)
        with sf() as db:
            absent = load_ai_precheck_gate_state(db)
            assert absent.exists is False
            assert absent.is_active is False
            assert is_precheck_gate_active_for_request(
                absent, base_currency_amount=Decimal("50000.00")
            ) is False

        dec_absent = run_locked_write_transaction(
            engine,
            lambda tx_db: evaluate_precheck_gate_in_tx(
                tx_db, request_id=req_unanalyzed["req_id"], base_currency_amount=Decimal("50000.00")
            ),
        )
        assert dec_absent.gate_active is False
        assert dec_absent.satisfied is True

        # Scenario 16: Only system_admin can upsert or update POL-AI-PRECHECK
        valid_cfg = AIPrecheckGateConfig(
            min_base_amount=Decimal("10000.00"),
            required_doc_types=[DocumentType.QUOTE],
        )
        for non_admin in (emp_eng, actors["mgr_eng"], actors["proc"], actors["fin"]):
            with pytest.raises(ForbiddenError) as role_exc:
                ref_svc.upsert_ai_precheck_gate(
                    actor=non_admin,
                    payload=AIPrecheckGateUpsertRequest(
                        config=valid_cfg,
                        is_active=True,
                        reason="Non-admin attempt to enable precheck gate",
                    ),
                    client_ip="127.0.0.1",
                )
            assert role_exc.value.error_code == "INSUFFICIENT_ROLE"

        # Scenario 14: Created default is_active=False -> gate inactive regardless of request
        rule_v1 = ref_svc.upsert_ai_precheck_gate(
            actor=admin,
            payload=AIPrecheckGateUpsertRequest(
                config=valid_cfg,
                is_active=False,
                reason="Create POL-AI-PRECHECK disabled by default",
            ),
            client_ip="127.0.0.1",
        )
        assert rule_v1.rule_code == POL_AI_PRECHECK_RULE_CODE
        assert rule_v1.rule_type == PolicyRuleType.AI_PRECHECK_GATE.value
        assert rule_v1.is_active is False
        assert rule_v1.version == 1

        # Scenario 17: Atomicity — if audit fails during update, rule mutation rolls back cleanly
        audit_fail_called = False

        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            nonlocal audit_fail_called
            audit_fail_called = True
            raise RuntimeError("Simulated audit write failure")

        monkeypatch.setattr(AuditService, "record_in_tx", _boom)
        with pytest.raises(RuntimeError, match="Simulated audit"):
            ref_svc.upsert_ai_precheck_gate(
                actor=admin,
                payload=AIPrecheckGateUpsertRequest(
                    config=valid_cfg,
                    is_active=True,
                    expected_version=1,
                    reason="Should rollback atomically with audit failure",
                ),
                client_ip="127.0.0.1",
            )
        monkeypatch.undo()
        assert audit_fail_called is True

        with sf() as db:
            reloaded = ReferenceService.get_ai_precheck_gate_state(db)
            assert reloaded.is_active is False
            assert reloaded.version == 1

        # Scenario 15: Reject invalid config_json on update_policy_rule ('enabled', float, dup)
        for bad_cfg in (
            {"enabled": True, "min_base_amount": "0.00", "required_doc_types": ["QUOTE"]},
            {"min_base_amount": 500.5, "required_doc_types": ["QUOTE"]},
            {"min_base_amount": "0.00", "required_doc_types": []},
            {"min_base_amount": "0.00", "required_doc_types": ["QUOTE", "QUOTE"]},
        ):
            with pytest.raises(ValidationDomainError) as bad_exc:
                ref_svc.update_policy_rule(
                    actor=admin,
                    rule_code=POL_AI_PRECHECK_RULE_CODE,
                    payload=PolicyRuleUpdateRequest(
                        config=bad_cfg,
                        is_active=True,
                        expected_version=1,
                        reason="Attempt invalid POL-AI-PRECHECK config",
                    ),
                    client_ip="127.0.0.1",
                )
            assert bad_exc.value.error_code == "INVALID_PRECHECK_GATE_CONFIG"

        # Enable POL-AI-PRECHECK cleanly via update_policy_rule and verify read-only evaluator
        rule_v2 = ref_svc.update_policy_rule(
            actor=admin,
            rule_code=POL_AI_PRECHECK_RULE_CODE,
            payload=PolicyRuleUpdateRequest(
                config={"min_base_amount": "10000.00", "required_doc_types": ["QUOTE"]},
                is_active=True,
                expected_version=1,
                reason="Enable POL-AI-PRECHECK above 10k TRY",
            ),
            client_ip="127.0.0.1",
        )
        assert rule_v2.version == 2
        assert rule_v2.is_active is True

        dec_below = run_locked_write_transaction(
            engine,
            lambda tx_db: evaluate_precheck_gate_in_tx(
                tx_db, request_id=req_unanalyzed["req_id"], base_currency_amount=Decimal("9999.99")
            ),
        )
        assert dec_below.gate_active is False and dec_below.satisfied is True

        dec_ok = run_locked_write_transaction(
            engine,
            lambda tx_db: evaluate_precheck_gate_in_tx(
                tx_db, request_id=req_ok["req_id"], base_currency_amount=Decimal("50000.00")
            ),
        )
        assert dec_ok.gate_active is True and dec_ok.satisfied is True

        dec_unana = run_locked_write_transaction(
            engine,
            lambda tx_db: evaluate_precheck_gate_in_tx(
                tx_db, request_id=req_unanalyzed["req_id"], base_currency_amount=Decimal("50000.00")
            ),
        )
        assert dec_unana.gate_active is True and dec_unana.satisfied is False
        assert dec_unana.unanalyzed_or_stale_doc_ids == (req_unanalyzed["doc_id"],)

        dec_stale = run_locked_write_transaction(
            engine,
            lambda tx_db: evaluate_precheck_gate_in_tx(
                tx_db, request_id=req_stale["req_id"], base_currency_amount=Decimal("50000.00")
            ),
        )
        assert dec_stale.gate_active is True and dec_stale.satisfied is False
        assert dec_stale.unanalyzed_or_stale_doc_ids == (req_stale["doc_id"],)

        # Scenario 19: Audit chain & atomic audit metadata check
        with sf() as db:
            logs = db.execute(select(AuditLog).order_by(AuditLog.sequence_no.asc())).scalars().all()
            assert any(log.event_type == "POLICY_RULE_UPDATED" for log in logs)
            assert AuditService.verify_chain(db).valid is True
    finally:
        engine.dispose()


def test_concurrent_policy_version_and_precheck_gate_serialization(tmp_path: Path) -> None:
    """Covers scenarios 18 & 19: concurrent version publishes & gate updates never corrupt state."""
    db_url = f"sqlite:///{(tmp_path / 'concurrent_policy_gate.db').as_posix()}"
    run_alembic_upgrade(db_url)
    settings = _test_settings(db_url)
    engine = create_db_engine(db_url, busy_timeout_ms=settings.SQLITE_BUSY_TIMEOUT_MS)
    sf = create_session_factory(engine)
    policy_svc = PolicyService(settings=settings, engine=engine)
    ref_svc = ReferenceService(settings=settings, engine=engine)

    try:
        world = _seed_actors(engine)
        admin: CurrentUser = world["actors"]["admin"]
        emp_eng: CurrentUser = world["actors"]["emp_eng"]

        policy_svc.create_policy_document(
            actor=admin,
            payload=PolicyDocumentCreateRequest(
                policy_code="POL-CONC",
                title="Concurrent Policy v1",
                language=PolicyLanguage.TR,
                effective_date=date(2026, 1, 1),
                raw_content="Başlangıç politika metni sürüm bir.",
                reason="Initial concurrent test version",
            ),
            client_ip="127.0.0.1",
        )
        req_quote_only = _seed_request_and_doc(
            engine,
            requester_id=emp_eng.id,
            department_id=world["dept_eng"],
            doc_type=DocumentType.QUOTE,
            with_completed_analysis=True,
        )
        ref_svc.upsert_ai_precheck_gate(
            actor=admin,
            payload=AIPrecheckGateUpsertRequest(
                config=AIPrecheckGateConfig(
                    min_base_amount=Decimal("0.00"),
                    required_doc_types=[DocumentType.QUOTE],
                ),
                is_active=True,
                reason="Start enabled with QUOTE only",
            ),
            client_ip="127.0.0.1",
        )

        # Part A: Two admins race with expected_version=1 -> 1 succeeds, 1 conflicts
        barrier_v = threading.Barrier(2)
        outcomes_v: list[str] = []

        def _publish_with_expected(idx: int) -> None:
            barrier_v.wait()
            try:
                res = policy_svc.publish_policy_version(
                    actor=admin,
                    policy_code="POL-CONC",
                    payload=PolicyVersionPublishRequest(
                        title=f"Race v2-{idx}",
                        language=PolicyLanguage.TR,
                        effective_date=date(2026, 5, 1),
                        expected_version=1,
                        raw_content=f"Eşzamanlı güncelleme metni aday numara {idx}.",
                        reason="Concurrent publish race test",
                    ),
                    client_ip="127.0.0.1",
                )
                outcomes_v.append(f"OK:{res.version}")
            except ConflictError as exc:
                outcomes_v.append(f"CONFLICT:{exc.error_code}")

        t1 = threading.Thread(target=_publish_with_expected, args=(1,))
        t2 = threading.Thread(target=_publish_with_expected, args=(2,))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        assert sorted(outcomes_v) == ["CONFLICT:POLICY_VERSION_CONFLICT", "OK:2"]

        # Part B: Concurrent auto-version publishes -> serialized cleanly with 1 active version
        barrier_auto = threading.Barrier(3)
        auto_versions: list[int] = []

        def _publish_auto(idx: int) -> None:
            barrier_auto.wait()
            doc = policy_svc.publish_policy_version(
                actor=admin,
                policy_code="POL-CONC",
                payload=PolicyVersionPublishRequest(
                    title=f"Auto Race {idx}",
                    language=PolicyLanguage.TR,
                    effective_date=date(2026, 6, 1),
                    raw_content=f"Serileşmiş otomatik sürüm metni {idx}.",
                    reason="Concurrent auto version serialization test",
                ),
                client_ip="127.0.0.1",
            )
            auto_versions.append(doc.version)

        threads_auto = [threading.Thread(target=_publish_auto, args=(i,)) for i in range(3)]
        for th in threads_auto:
            th.start()
        for th in threads_auto:
            th.join()
        assert sorted(auto_versions) == [3, 4, 5]

        # Part C: Concurrent gate update (adding INVOICE) racing with locked gate evaluations
        barrier_g = threading.Barrier(4)
        eval_verdicts: list[tuple[bool, tuple[str, ...]]] = []

        def _update_gate_strict() -> None:
            barrier_g.wait()
            ref_svc.update_policy_rule(
                actor=admin,
                rule_code=POL_AI_PRECHECK_RULE_CODE,
                payload=PolicyRuleUpdateRequest(
                    config={
                        "min_base_amount": "0.00",
                        "required_doc_types": ["QUOTE", "INVOICE"],
                    },
                    is_active=True,
                    reason="Require INVOICE as well under concurrency",
                ),
                client_ip="127.0.0.1",
            )

        def _evaluate_req() -> None:
            barrier_g.wait()
            def _eval_tx(tx_db: Session) -> tuple[bool, tuple[str, ...]]:
                _ = tx_db.execute(
                    select(PurchaseRequest).where(PurchaseRequest.id == req_quote_only["req_id"])
                ).scalar_one()
                d = evaluate_precheck_gate_in_tx(
                    tx_db,
                    request_id=req_quote_only["req_id"],
                    base_currency_amount=Decimal("50000.00"),
                )
                return d.satisfied, d.missing_doc_types

            eval_verdicts.append(run_locked_write_transaction(engine, _eval_tx))

        gate_threads = [threading.Thread(target=_update_gate_strict)] + [
            threading.Thread(target=_evaluate_req) for _ in range(3)
        ]
        for th in gate_threads:
            th.start()
        for th in gate_threads:
            th.join()

        # Every verdict MUST see either old rule (True, ()) OR new rule (False, ('INVOICE',))
        for sat, missing in eval_verdicts:
            assert (sat, missing) in {(True, ()), (False, ("INVOICE",))}

        with sf() as db:
            all_docs = (
                db.execute(
                    select(PolicyDocument)
                    .where(PolicyDocument.policy_code == "POL-CONC")
                    .order_by(PolicyDocument.version.asc())
                )
                .scalars()
                .all()
            )
            assert len(all_docs) == 5
            active_docs = [d for d in all_docs if d.is_active]
            assert len(active_docs) == 1
            assert active_docs[0].version == 5
            assert AuditService.verify_chain(db).valid is True
            db.execute(
                text("INSERT INTO policy_chunks_fts(policy_chunks_fts) VALUES('integrity-check')")
            )
    finally:
        engine.dispose()


def test_migration_0005_downgrade_reupgrade_and_phase5_demo_seed(tmp_path: Path) -> None:
    """Verify migration 0004 <-> 0005 preserves policies and seed_phase5_policy_data is safe."""
    db_file = tmp_path / "mig_0005_seed.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    backend_dir = Path(__file__).resolve().parents[2]
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)

    import os

    old_env = os.environ.pop("DATABASE_URL", None)
    try:
        command.upgrade(cfg, "0004_phase5_ai_policy")
        command.upgrade(cfg, "head")
        engine = create_db_engine(db_url)
        try:
            with engine.connect() as conn:
                cols = {c["name"] for c in inspect(conn).get_columns("policy_documents")}
                assert "department_id" in cols
                idxs = {i["name"] for i in inspect(conn).get_indexes("policy_documents")}
                assert "uq_policy_documents_single_active" in idxs
                assert "ix_policy_documents_department_id" in idxs
        finally:
            engine.dispose()

        command.downgrade(cfg, "0004_phase5_ai_policy")
        engine_down = create_db_engine(db_url)
        try:
            with engine_down.connect() as conn:
                cols_down = {c["name"] for c in inspect(conn).get_columns("policy_documents")}
                assert "department_id" not in cols_down
                idxs_down = {i["name"] for i in inspect(conn).get_indexes("policy_documents")}
                assert "uq_policy_documents_single_active" in idxs_down
        finally:
            engine_down.dispose()

        command.upgrade(cfg, "head")

        settings = _test_settings(db_url)
        seed_demo_data(settings)
        s1 = seed_phase5_policy_data(settings)
        assert s1.created_policy_documents == 2
        assert s1.created_policy_chunks == 4
        assert s1.created_precheck_gate == 1
        assert s1.skipped_existing == 0

        s2 = seed_phase5_policy_data(settings)
        assert s2.created_policy_documents == 0
        assert s2.created_precheck_gate == 0
        assert s2.skipped_existing == 3

        prod_cfg = Settings(
            APP_ENV="production",
            DATABASE_URL=db_url,
            JWT_SECRET_KEY=SecretStr("K9!mP4#xQ8@zL2$vN7^wR5&tY1*bC6(fD3)hJ0+s"),
            COOKIE_SECURE=True,
        )
        with pytest.raises(RuntimeError, match="forbidden in production"):
            seed_phase5_policy_data(prod_cfg)

        engine_final = create_db_engine(db_url)
        sf_final = create_session_factory(engine_final)
        try:
            with sf_final() as db:
                gate = load_ai_precheck_gate_state(db)
                assert gate.exists is True and gate.is_active is False
                stored_gate = db.execute(
                    select(PolicyRule).where(PolicyRule.rule_code == POL_AI_PRECHECK_RULE_CODE)
                ).scalar_one()
                assert stored_gate.is_active is False
                assert AuditService.verify_chain(db).valid is True
        finally:
            engine_final.dispose()
    finally:
        if old_env is not None:
            os.environ["DATABASE_URL"] = old_env
