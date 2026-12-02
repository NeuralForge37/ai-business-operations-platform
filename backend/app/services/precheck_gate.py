"""POL-AI-PRECHECK gate schema enforcement, Revizyon 2.3 locking, and read-only evaluator."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from pydantic import ValidationError
from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from app.core.database import with_row_lock
from app.core.exceptions import ValidationDomainError
from app.models.ai import AIAnalysisJob, AIJobStatus, DocumentAIAnalysis
from app.models.document import Document, DocumentType
from app.models.procurement import PolicyRule, PolicyRuleType
from app.schemas.ai import parse_strict_json_object
from app.schemas.policy import AIPrecheckGateConfig

POL_AI_PRECHECK_RULE_CODE = "POL-AI-PRECHECK"
DEFAULT_PRECHECK_GATE_CONFIG: dict[str, Any] = {
    "min_base_amount": "0.00",
    "required_doc_types": [DocumentType.QUOTE.value],
}


@dataclass(frozen=True)
class AIPrecheckGateState:
    """Resolved runtime POL-AI-PRECHECK policy state (missing row => closed)."""

    exists: bool
    rule_code: str
    rule_id: uuid.UUID | None
    version: int
    is_active: bool
    config: AIPrecheckGateConfig | None


@dataclass(frozen=True)
class AIPrecheckGateDecision:
    """Read-only gate evaluation verdict under Revizyon 2.3 transactional locks."""

    gate_active: bool
    satisfied: bool
    missing_doc_types: tuple[str, ...]
    unanalyzed_or_stale_doc_ids: tuple[uuid.UUID, ...]
    rule_version: int


def validate_precheck_gate_config(raw: dict[str, Any] | str) -> AIPrecheckGateConfig:
    """Parse and strictly validate POL-AI-PRECHECK config_json (forbids 'enabled'/floats)."""
    try:
        parsed_obj = parse_strict_json_object(raw) if isinstance(raw, str) else raw
        return AIPrecheckGateConfig.model_validate(parsed_obj)
    except (ValueError, ValidationError) as exc:
        raise ValidationDomainError(
            f"Invalid POL-AI-PRECHECK configuration: {exc}",
            error_code="INVALID_PRECHECK_GATE_CONFIG",
        ) from exc


def build_lock_policy_rule_by_code_stmt(rule_code: str, db: Session) -> Select[Any]:
    """Canonical Step 2 row-lock statement for ReferenceService rule mutations."""
    return with_row_lock(
        select(PolicyRule).where(PolicyRule.rule_code == rule_code),
        db,
    )


def build_lock_precheck_gate_rules_stmt(db: Session) -> Select[Any]:
    """Canonical Step 2 row-lock statement for AI_PRECHECK_GATE policy reads."""
    return with_row_lock(
        select(PolicyRule)
        .where(PolicyRule.rule_type == PolicyRuleType.AI_PRECHECK_GATE.value)
        .order_by(PolicyRule.id.asc()),
        db,
    )


def build_lock_active_documents_stmt(request_id: uuid.UUID, db: Session) -> Select[Any]:
    """Canonical Step 3 row-lock statement for active request documents."""
    return with_row_lock(
        select(Document)
        .where(Document.request_id == request_id, Document.is_active.is_(True))
        .order_by(Document.id.asc()),
        db,
    )


def build_lock_latest_analyses_stmt(
    document_ids: Sequence[uuid.UUID], db: Session
) -> Select[Any]:
    """Canonical Step 4 row-lock statement for latest document AI analyses."""
    return with_row_lock(
        select(DocumentAIAnalysis)
        .where(
            DocumentAIAnalysis.document_id.in_(tuple(document_ids)),
            DocumentAIAnalysis.is_latest.is_(True),
        )
        .order_by(DocumentAIAnalysis.id.asc()),
        db,
    )


def build_lock_ai_jobs_stmt(job_ids: Sequence[uuid.UUID], db: Session) -> Select[Any]:
    """Canonical Step 5 row-lock statement for analysis jobs."""
    return with_row_lock(
        select(AIAnalysisJob)
        .where(AIAnalysisJob.id.in_(tuple(job_ids)))
        .order_by(AIAnalysisJob.id.asc()),
        db,
    )


def load_ai_precheck_gate_state(
    db: Session, *, lock_row: bool = False
) -> AIPrecheckGateState:
    """Load POL-AI-PRECHECK from DB (authoritative is_active; missing row => closed)."""
    stmt = (
        build_lock_precheck_gate_rules_stmt(db)
        if lock_row
        else select(PolicyRule)
        .where(PolicyRule.rule_type == PolicyRuleType.AI_PRECHECK_GATE.value)
        .order_by(PolicyRule.id.asc())
    )
    rules: list[PolicyRule] = list(db.execute(stmt).scalars().all())
    if not rules:
        return AIPrecheckGateState(
            exists=False,
            rule_code=POL_AI_PRECHECK_RULE_CODE,
            rule_id=None,
            version=0,
            is_active=False,
            config=None,
        )

    rule = next((r for r in rules if r.rule_code == POL_AI_PRECHECK_RULE_CODE), rules[0])
    parsed_cfg = validate_precheck_gate_config(rule.config_json)
    return AIPrecheckGateState(
        exists=True,
        rule_code=rule.rule_code,
        rule_id=rule.id,
        version=rule.version,
        is_active=bool(rule.is_active),
        config=parsed_cfg,
    )


def is_precheck_gate_active_for_request(
    gate: AIPrecheckGateState,
    *,
    base_currency_amount: Decimal | None,
) -> bool:
    """Revizyon 2.3 AI_PRECHECK_GATE_ACTIVE(request) predicate using DB is_active only."""
    return bool(
        gate.exists
        and gate.is_active
        and gate.config is not None
        and base_currency_amount is not None
        and base_currency_amount >= gate.config.min_base_amount
    )


def evaluate_precheck_gate_in_tx(
    tx_db: Session,
    *,
    request_id: uuid.UUID,
    base_currency_amount: Decimal | None,
) -> AIPrecheckGateDecision:
    """Evaluate AI_PRECHECK_GATE inside caller tx using canonical locks (2 -> 3 -> 4 -> 5).

    Caller holding Step 1 lock on `purchase_requests` acquires `policy_rules` (Step 2) first,
    then active `documents` (Step 3), latest `document_ai_analyses` (Step 4), and linked
    `ai_analysis_jobs` (Step 5), and keeps all locks until commit or rollback.
    """
    gate = load_ai_precheck_gate_state(tx_db, lock_row=True)
    if (
        not is_precheck_gate_active_for_request(gate, base_currency_amount=base_currency_amount)
        or gate.config is None
    ):
        return AIPrecheckGateDecision(
            gate_active=False,
            satisfied=True,
            missing_doc_types=(),
            unanalyzed_or_stale_doc_ids=(),
            rule_version=gate.version,
        )

    required_types = [dt.value for dt in gate.config.required_doc_types]

    active_docs: list[Document] = list(
        tx_db.execute(build_lock_active_documents_stmt(request_id, tx_db)).scalars().all()
    )
    docs_by_type: dict[str, list[Document]] = {dt: [] for dt in required_types}
    target_docs: list[Document] = []
    for doc in active_docs:
        if doc.doc_type in docs_by_type:
            docs_by_type[doc.doc_type].append(doc)
            target_docs.append(doc)

    missing_types = tuple(dt for dt in required_types if not docs_by_type[dt])
    target_doc_ids = [doc.id for doc in target_docs]

    latest_by_doc: dict[uuid.UUID, DocumentAIAnalysis] = {}
    jobs_by_id: dict[uuid.UUID, AIAnalysisJob] = {}
    if target_doc_ids:
        analyses: list[DocumentAIAnalysis] = list(
            tx_db.execute(build_lock_latest_analyses_stmt(target_doc_ids, tx_db))
            .scalars()
            .all()
        )
        latest_by_doc = {ana.document_id: ana for ana in analyses}
        job_ids = [ana.job_id for ana in analyses]
        if job_ids:
            jobs: list[AIAnalysisJob] = list(
                tx_db.execute(build_lock_ai_jobs_stmt(job_ids, tx_db)).scalars().all()
            )
            jobs_by_id = {job.id: job for job in jobs}

    stale_or_missing_ids: list[uuid.UUID] = []
    for doc in target_docs:
        ana = latest_by_doc.get(doc.id)
        if ana is None or not ana.is_latest:
            stale_or_missing_ids.append(doc.id)
            continue
        job = jobs_by_id.get(ana.job_id)
        if (
            job is None
            or job.cancel_requested
            or job.status != AIJobStatus.COMPLETED.value
            or ana.document_sha256 != doc.sha256_hash
            or ana.document_metadata_version != doc.metadata_version
        ):
            stale_or_missing_ids.append(doc.id)

    satisfied = (not missing_types) and (not stale_or_missing_ids)
    return AIPrecheckGateDecision(
        gate_active=True,
        satisfied=satisfied,
        missing_doc_types=missing_types,
        unanalyzed_or_stale_doc_ids=tuple(stale_or_missing_ids),
        rule_version=gate.version,
    )
