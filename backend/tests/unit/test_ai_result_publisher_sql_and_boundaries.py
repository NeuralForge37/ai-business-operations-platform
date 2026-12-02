"""Unit tests for PostgreSQL publish lock SQL, AST write boundaries, digests, and DTOs."""

from __future__ import annotations

import ast
import re
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.ai.document_processor import DocumentExtractionResult, ExtractedPage
from app.models.ai import DetectedLanguage, DocumentAIAnalysis, TextExtractorBackend
from app.models.policy import PolicyLanguage
from app.schemas.ai import TokenUsage
from app.schemas.ai_results import (
    RequestSummaryPublishInput,
    SummaryCitationPublishInput,
    TextArtifactPublishInput,
)
from app.services.ai_job_queue import build_lock_job_by_id_stmt
from app.services.ai_result_publisher import (
    DOCUMENT_PUBLISH_LOCK_ORDER,
    SUMMARY_PUBLISH_LOCK_ORDER,
    build_lock_document_analyses_stmt,
    build_lock_document_by_id_stmt,
    build_lock_purchase_request_stmt,
    build_lock_request_active_documents_stmt,
    build_lock_request_latest_analyses_stmt,
    build_lock_request_summaries_stmt,
    compute_analyses_digest,
)
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql, sqlite


def test_postgresql_and_sqlite_publish_lock_sql_and_canonical_order() -> None:
    assert DOCUMENT_PUBLISH_LOCK_ORDER == (
        "purchase_requests",
        "documents",
        "document_ai_analyses",
        "ai_analysis_jobs",
        "audit_chain_state",
    )
    assert SUMMARY_PUBLISH_LOCK_ORDER == (
        "purchase_requests",
        "documents",
        "document_ai_analyses",
        "ai_analysis_jobs",
        "request_ai_summaries",
        "audit_chain_state",
    )

    pg = postgresql.dialect()
    sq = sqlite.dialect()
    req_id = uuid.uuid4()
    doc_id = uuid.uuid4()
    job_id = uuid.uuid4()

    stmts = [
        build_lock_purchase_request_stmt(request_id=req_id, dialect_name="postgresql"),
        build_lock_document_by_id_stmt(
            document_id=doc_id, request_id=req_id, dialect_name="postgresql"
        ),
        build_lock_request_active_documents_stmt(
            request_id=req_id, dialect_name="postgresql"
        ),
        build_lock_document_analyses_stmt(document_id=doc_id, dialect_name="postgresql"),
        build_lock_request_latest_analyses_stmt(
            request_id=req_id, dialect_name="postgresql"
        ),
        build_lock_job_by_id_stmt(job_id=job_id, dialect_name="postgresql"),
        build_lock_request_summaries_stmt(request_id=req_id, dialect_name="postgresql"),
    ]
    for stmt in stmts:
        compiled = str(stmt.compile(dialect=pg))
        assert compiled.endswith("FOR UPDATE")

    sq_stmts = [
        build_lock_purchase_request_stmt(request_id=req_id, dialect_name="sqlite"),
        build_lock_document_by_id_stmt(
            document_id=doc_id, request_id=req_id, dialect_name="sqlite"
        ),
        build_lock_request_active_documents_stmt(request_id=req_id, dialect_name="sqlite"),
        build_lock_document_analyses_stmt(document_id=doc_id, dialect_name="sqlite"),
        build_lock_request_latest_analyses_stmt(request_id=req_id, dialect_name="sqlite"),
        build_lock_request_summaries_stmt(request_id=req_id, dialect_name="sqlite"),
    ]
    for stmt in sq_stmts:
        assert "FOR UPDATE" not in str(stmt.compile(dialect=sq))


def test_worker_publish_static_ast_forbids_operational_table_writes() -> None:
    backend_dir = Path(__file__).resolve().parents[2]
    for rel in ("app/services/ai_result_publisher.py", "app/schemas/ai_results.py"):
        source = (backend_dir / rel).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported_names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    imported_names.add(alias.name)
            elif isinstance(node, ast.Name):
                imported_names.add(node.id)

        forbidden_symbols = {
            "ApprovalWorkflow",
            "ApprovalStep",
            "ApprovalDecision",
            "DepartmentBudget",
            "PolicyRule",
            "ApprovalService",
            "evaluate_precheck_gate_in_tx",
            "RequestService",
            "DocumentService",
        }
        assert imported_names.isdisjoint(forbidden_symbols), (
            f"Forbidden operational symbol in {rel}: {imported_names & forbidden_symbols}"
        )
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn_name = (
                    node.func.id
                    if isinstance(node.func, ast.Name)
                    else (
                        node.func.attr
                        if isinstance(node.func, ast.Attribute)
                        else ""
                    )
                )
                if fn_name == "update" and node.args and isinstance(node.args[0], ast.Name):
                    assert node.args[0].id in {
                        "AIAnalysisJob",
                        "DocumentAIAnalysis",
                        "RequestAISummary",
                    }, f"Unexpected update target in {rel}: {node.args[0].id}"
        assert not re.search(
            r"(?:insert|update|delete)\(\s*(?:PurchaseRequest|Document\b|PolicyRule|"
            r"DepartmentBudget|ApprovalWorkflow|ApprovalStep|ApprovalDecision)",
            source,
        )


def test_compute_analyses_digest_is_deterministic_and_sensitive_to_changes() -> None:
    doc_a = uuid.uuid4()
    doc_b = uuid.uuid4()
    ana_1 = SimpleNamespace(
        id=uuid.uuid4(),
        job_id=uuid.uuid4(),
        document_id=doc_a,
        document_sha256="a" * 64,
        document_metadata_version=1,
        analysis_seq=1,
        text_artifact_id=uuid.uuid4(),
        schema_version="1.0",
        provider_name="mock",
        model_name="mock-v1",
        prompt_version="v1",
        created_at=datetime(2026, 6, 1, tzinfo=UTC),
    )
    ana_2 = SimpleNamespace(
        id=uuid.uuid4(),
        job_id=uuid.uuid4(),
        document_id=doc_b,
        document_sha256="b" * 64,
        document_metadata_version=1,
        analysis_seq=1,
        text_artifact_id=uuid.uuid4(),
        schema_version="1.0",
        provider_name="mock",
        model_name="mock-v1",
        prompt_version="v1",
        created_at=datetime(2026, 6, 1, tzinfo=UTC),
    )
    typed_pair: list[DocumentAIAnalysis] = [ana_1, ana_2]  # type: ignore[list-item]
    typed_rev: list[DocumentAIAnalysis] = [ana_2, ana_1]  # type: ignore[list-item]
    d1 = compute_analyses_digest(typed_pair)
    d2 = compute_analyses_digest(typed_rev)
    assert d1 == d2
    assert len(d1) == 64

    ana_2.analysis_seq = 2
    assert compute_analyses_digest(typed_pair) != d1


def test_publish_schemas_strict_validation_forbids_extras_and_invalid_inputs() -> None:
    extraction_res = DocumentExtractionResult(
        document_sha256="A" * 64,
        mime_type="application/pdf",
        extractor_backend=TextExtractorBackend.PYPDF_TEXT,
        extractor_version="v1",
        detected_language=DetectedLanguage.TR,
        ocr_used=False,
        page_count=1,
        pages_processed=1,
        truncated=False,
        char_count=45,
        mean_ocr_confidence=Decimal("0.91234"),
        pages=(ExtractedPage(page_number=1, text="Ornek metin", alnum_count=10, ocr_used=False),),
        injection_signals=(),
        full_text="Ornek metin",
    )
    dto = TextArtifactPublishInput.from_extraction_result(extraction_res)
    assert dto.document_sha256 == "a" * 64
    assert dto.mean_ocr_confidence == Decimal("0.9123")

    with pytest.raises(ValidationError):
        TextArtifactPublishInput.model_validate(
            {
                "document_sha256": "a" * 64,
                "extractor_backend": "PYPDF_TEXT",
                "extractor_version": "v1",
                "detected_language": "tr",
                "ocr_used": False,
                "page_count": 1,
                "pages_processed": 2,
                "char_count": 10,
                "pages_json": '{"1":"hi"}',
            }
        )

    with pytest.raises(ValidationError):
        TextArtifactPublishInput.model_validate(
            {
                "document_sha256": "a" * 64,
                "extractor_backend": "PYPDF_TEXT",
                "extractor_version": "v1",
                "detected_language": "tr",
                "ocr_used": False,
                "page_count": 1,
                "pages_processed": 1,
                "char_count": 10,
                "mean_ocr_confidence": 0.9,
                "pages_json": '{"1":"hi"}',
            }
        )

    with pytest.raises(ValidationError):
        TokenUsage.model_validate({"input_tokens": 1, "unexpected": True})

    chunk_id = uuid.uuid4()
    cit = SummaryCitationPublishInput(
        policy_document_id=uuid.uuid4(),
        policy_chunk_id=chunk_id,
        policy_code="POL-01",
        policy_version=1,
        section_ref="Madde 1",
        heading="Teklif Kurali",
        chunk_sha256="c" * 64,
        quoted_excerpt="En az uc teklif alinmalidir.",
        citation_order=0,
    )
    with pytest.raises(ValidationError):
        RequestSummaryPublishInput(
            request_id=uuid.uuid4(),
            request_version_at_run=1,
            documents_digest_at_run="d" * 64,
            analyses_digest_at_run="e" * 64,
            language=PolicyLanguage.TR,
            summary_text="Bu ozet test amacli hazirlanmistir.",
            disclaimer="Yapay zeka ozeti yalnızca danisma amaclidir.",
            citations=[cit, cit.model_copy(update={"citation_order": 1})],
        )
