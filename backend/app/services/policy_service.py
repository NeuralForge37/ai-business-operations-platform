"""Versioned immutable policy document lifecycle and FTS5 / tsvector scoped search service."""

from __future__ import annotations

import uuid
from typing import Any, cast

from sqlalchemy import (
    ColumnElement,
    CursorResult,
    Engine,
    Select,
    bindparam,
    func,
    literal_column,
    or_,
    select,
    table,
    text,
    update,
)
from sqlalchemy.orm import Session

from app.core.authorization import (
    CurrentUser,
    PolicyReadScope,
    assert_can_include_inactive_policy_search,
    assert_can_manage_policy_documents,
    assert_can_read_policy_document,
    can_read_policy_document,
    resolve_policy_search_scope,
)
from app.core.config import Settings
from app.core.database import run_locked_write_transaction, with_row_lock
from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError, ValidationDomainError
from app.core.types import utc_now
from app.models.audit import AuditActorType, AuditEventCategory
from app.models.department import Department
from app.models.phase5_ddl import assert_sqlite_fts5_available
from app.models.policy import PolicyChunk, PolicyDocument, PolicyLanguage
from app.schemas.policy import (
    PolicyChunkRead,
    PolicyDocumentCreateRequest,
    PolicyDocumentRead,
    PolicySearchHit,
    PolicySearchResponse,
    PolicyVersionPublishRequest,
)
from app.services.audit_service import AuditService
from app.services.policy_chunking import (
    PreparedPolicyPayload,
    build_safe_postgres_tsquery_input,
    build_safe_sqlite_fts5_match_expr,
    compute_chunk_sha256,
    extract_safe_search_tokens,
    prepare_policy_chunks_from_sections,
    prepare_policy_chunks_from_text,
)

MAX_SEARCH_LIMIT = 50


def _prepare_policy_payload(
    *,
    policy_code: str,
    title: str,
    raw_content: str | None,
    sections: list[Any] | None,
    max_chunk_chars: int,
) -> PreparedPolicyPayload:
    if sections:
        return prepare_policy_chunks_from_sections(
            policy_code=policy_code,
            sections=sections,
            max_chunk_chars=max_chunk_chars,
        )
    if raw_content is None:  # pragma: no cover
        raise ValidationDomainError(
            "Either sections or raw_content must be provided.",
            error_code="INVALID_POLICY_CONTENT",
        )
    return prepare_policy_chunks_from_text(
        policy_code=policy_code,
        title=title,
        raw_content=raw_content,
        max_chunk_chars=max_chunk_chars,
    )


def _to_policy_document_read(doc: PolicyDocument) -> PolicyDocumentRead:
    ordered_chunks = sorted(doc.chunks, key=lambda c: c.chunk_order)
    return PolicyDocumentRead(
        id=doc.id,
        policy_code=doc.policy_code,
        version=doc.version,
        title=doc.title,
        language=PolicyLanguage(doc.language),
        effective_date=doc.effective_date,
        department_id=doc.department_id,
        is_active=doc.is_active,
        superseded_at=doc.superseded_at,
        sha256_hash=doc.sha256_hash,
        created_by=doc.created_by,
        created_at=doc.created_at,
        chunks=[PolicyChunkRead.model_validate(c) for c in ordered_chunks],
    )


def _row_to_search_hit(row: Any) -> PolicySearchHit:
    return PolicySearchHit(
        policy_document_id=uuid.UUID(str(row.policy_document_id)),
        policy_chunk_id=uuid.UUID(str(row.policy_chunk_id)),
        policy_code=str(row.policy_code),
        policy_version=int(row.policy_version),
        policy_title=str(row.policy_title),
        department_id=(
            uuid.UUID(str(row.department_id))
            if row.department_id is not None
            else None
        ),
        section_ref=str(row.section_ref),
        heading=str(row.heading),
        content=str(row.content),
        chunk_sha256=str(row.chunk_sha256),
        language=PolicyLanguage(str(row.language)),
        chunk_order=int(row.chunk_order),
        is_active=bool(row.is_active),
        rank_score=float(row.rank_score),
    )


def _scope_predicate(scope: PolicyReadScope) -> ColumnElement[bool] | None:
    if scope.allow_all_departments:
        return None
    if scope.allowed_department_id is not None and scope.include_company_wide:
        return or_(
            PolicyDocument.department_id.is_(None),
            PolicyDocument.department_id == scope.allowed_department_id,
        )
    if scope.allowed_department_id is not None:
        return PolicyDocument.department_id == scope.allowed_department_id
    return PolicyDocument.department_id.is_(None)  # pragma: no cover


def _build_common_search_filters(
    *,
    match_predicate: Any,
    scope: PolicyReadScope,
    language: PolicyLanguage | None,
    policy_code: str | None,
    active_only: bool,
) -> list[Any]:
    filters: list[Any] = [match_predicate]
    if active_only:
        filters.extend([PolicyChunk.is_active.is_(True), PolicyDocument.is_active.is_(True)])
    if language is not None:
        filters.append(PolicyDocument.language == language.value)
    if policy_code is not None:
        filters.append(PolicyDocument.policy_code == policy_code.strip().upper())
    scope_pred = _scope_predicate(scope)
    if scope_pred is not None:
        filters.append(scope_pred)
    return filters


def _search_projection_columns(rank_expr: ColumnElement[Any]) -> tuple[Any, ...]:
    return (
        PolicyDocument.id.label("policy_document_id"),
        PolicyChunk.id.label("policy_chunk_id"),
        PolicyDocument.policy_code.label("policy_code"),
        PolicyDocument.version.label("policy_version"),
        PolicyDocument.title.label("policy_title"),
        PolicyDocument.department_id.label("department_id"),
        PolicyChunk.section_ref.label("section_ref"),
        PolicyChunk.heading.label("heading"),
        PolicyChunk.content.label("content"),
        PolicyChunk.chunk_sha256.label("chunk_sha256"),
        PolicyChunk.language.label("language"),
        PolicyChunk.chunk_order.label("chunk_order"),
        PolicyChunk.is_active.label("is_active"),
        rank_expr.label("rank_score"),
    )


def build_postgres_policy_search_queries(
    *,
    tokens: tuple[str, ...],
    scope: PolicyReadScope,
    language: PolicyLanguage | None,
    policy_code: str | None,
    active_only: bool,
    limit: int,
) -> tuple[Select[Any], Select[Any]]:
    """Build parameterized PostgreSQL tsvector COUNT and ranked search SELECT queries."""
    pg_query = build_safe_postgres_tsquery_input(tokens)
    tsvec = func.to_tsvector("simple", PolicyChunk.search_text_normalized)
    tsq = func.plainto_tsquery("simple", pg_query)
    rank_expr: ColumnElement[Any] = func.ts_rank_cd(tsvec, tsq)
    filters = _build_common_search_filters(
        match_predicate=tsvec.op("@@")(tsq),
        scope=scope,
        language=language,
        policy_code=policy_code,
        active_only=active_only,
    )

    count_stmt: Select[Any] = (
        select(func.count(PolicyChunk.id))
        .select_from(PolicyChunk)
        .join(PolicyDocument, PolicyChunk.policy_document_id == PolicyDocument.id)
        .where(*filters)
    )
    select_stmt: Select[Any] = cast(
        Select[Any],
        select(*_search_projection_columns(rank_expr))
        .select_from(PolicyChunk)
        .join(PolicyDocument, PolicyChunk.policy_document_id == PolicyDocument.id)
        .where(*filters)
        .order_by(
            rank_expr.desc(),
            PolicyDocument.policy_code.asc(),
            PolicyDocument.version.desc(),
            PolicyChunk.chunk_order.asc(),
            PolicyChunk.id.asc(),
        )
        .limit(limit),
    )
    return count_stmt, select_stmt


class PolicyService:
    """Manages immutable policy versions, SHA-256 verification, and FTS5 scoped search."""

    def __init__(self, *, settings: Settings, engine: Engine) -> None:
        self._settings = settings
        self._engine = engine

    def create_policy_document(
        self,
        *,
        actor: CurrentUser,
        payload: PolicyDocumentCreateRequest,
        client_ip: str,
    ) -> PolicyDocumentRead:
        assert_can_manage_policy_documents(actor)
        prepared = _prepare_policy_payload(
            policy_code=payload.policy_code,
            title=payload.title,
            raw_content=payload.raw_content,
            sections=payload.sections,
            max_chunk_chars=payload.max_chunk_chars,
        )

        def _tx(tx_db: Session) -> PolicyDocumentRead:
            if payload.department_id is not None:
                dept = tx_db.execute(
                    select(Department).where(Department.id == payload.department_id)
                ).scalar_one_or_none()
                if dept is None:
                    raise NotFoundError(
                        "Department not found.",
                        error_code="DEPARTMENT_NOT_FOUND",
                    )

            existing = tx_db.execute(
                with_row_lock(
                    select(PolicyDocument)
                    .where(PolicyDocument.policy_code == payload.policy_code)
                    .order_by(PolicyDocument.version.asc()),
                    tx_db,
                )
            ).scalars().all()
            if existing:
                raise ConflictError(
                    "Policy code already exists; publish a new immutable version instead.",
                    error_code="POLICY_ALREADY_EXISTS",
                )

            now = utc_now()
            doc = PolicyDocument(
                policy_code=payload.policy_code,
                version=1,
                title=payload.title.strip(),
                language=payload.language.value,
                effective_date=payload.effective_date,
                department_id=payload.department_id,
                is_active=True,
                superseded_at=None,
                sha256_hash=prepared.content_sha256,
                created_by=actor.id,
                created_at=now,
            )
            tx_db.add(doc)
            tx_db.flush()

            for ch in prepared.chunks:
                tx_db.add(
                    PolicyChunk(
                        policy_document_id=doc.id,
                        policy_code=doc.policy_code,
                        policy_version=1,
                        section_ref=ch.section_ref,
                        heading=ch.heading,
                        content=ch.content,
                        search_text_normalized=ch.search_text_normalized,
                        chunk_sha256=ch.chunk_sha256,
                        language=doc.language,
                        chunk_order=ch.chunk_order,
                        is_active=True,
                        created_at=now,
                    )
                )
            tx_db.flush()

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.IDENTITY_ADMIN,
                event_type="POLICY_DOCUMENT_CREATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="policy_document",
                entity_id=str(doc.id),
                payload={
                    "policy_code": doc.policy_code,
                    "version": 1,
                    "sha256_hash": doc.sha256_hash,
                    "chunk_count": len(prepared.chunks),
                    "department_id": str(doc.department_id) if doc.department_id else None,
                    "reason": payload.reason.strip(),
                },
                ip_address=client_ip,
            )
            tx_db.refresh(doc)
            return _to_policy_document_read(doc)

        return run_locked_write_transaction(
            self._engine, _tx, retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS
        )

    def publish_policy_version(
        self,
        *,
        actor: CurrentUser,
        policy_code: str,
        payload: PolicyVersionPublishRequest,
        client_ip: str,
    ) -> PolicyDocumentRead:
        assert_can_manage_policy_documents(actor)
        norm_code = policy_code.strip().upper()
        prepared = _prepare_policy_payload(
            policy_code=norm_code,
            title=payload.title,
            raw_content=payload.raw_content,
            sections=payload.sections,
            max_chunk_chars=payload.max_chunk_chars,
        )

        def _tx(tx_db: Session) -> PolicyDocumentRead:
            existing = list(
                tx_db.execute(
                    with_row_lock(
                        select(PolicyDocument)
                        .where(PolicyDocument.policy_code == norm_code)
                        .order_by(PolicyDocument.version.asc()),
                        tx_db,
                    )
                )
                .scalars()
                .all()
            )
            if not existing:
                raise NotFoundError(
                    "Policy document not found.",
                    error_code="POLICY_NOT_FOUND",
                )

            max_version = existing[-1].version
            active_doc = next((d for d in existing if d.is_active), None)
            ref_doc = active_doc or existing[-1]

            if (
                payload.expected_version is not None
                and payload.expected_version != max_version
            ):
                raise ConflictError(
                    "Policy version conflict; reload latest version and retry.",
                    error_code="POLICY_VERSION_CONFLICT",
                )

            if payload.version is not None:
                if payload.version <= max_version or any(
                    d.version == payload.version for d in existing
                ):
                    raise ConflictError(
                        f"Policy version {payload.version} already exists.",
                        error_code="POLICY_VERSION_ALREADY_EXISTS",
                    )
                if payload.version != max_version + 1:
                    raise ValidationDomainError(
                        f"Next policy version must be {max_version + 1}.",
                        error_code="INVALID_POLICY_VERSION",
                    )
                new_version = payload.version
            else:
                new_version = max_version + 1

            target_dept_id: uuid.UUID | None
            if payload.department_id is not None:
                dept = tx_db.execute(
                    select(Department).where(Department.id == payload.department_id)
                ).scalar_one_or_none()
                if dept is None:
                    raise NotFoundError(
                        "Department not found.",
                        error_code="DEPARTMENT_NOT_FOUND",
                    )
                target_dept_id = payload.department_id
            elif payload.keep_existing_department:
                target_dept_id = ref_doc.department_id
            else:
                target_dept_id = None

            if (
                active_doc is not None
                and prepared.content_sha256 == active_doc.sha256_hash
                and payload.title.strip() == active_doc.title
                and payload.language.value == active_doc.language
                and payload.effective_date == active_doc.effective_date
                and target_dept_id == active_doc.department_id
            ):
                raise ValidationDomainError(
                    "Policy content and metadata are unchanged; increment requires a change.",
                    error_code="POLICY_CONTENT_UNCHANGED",
                )

            now = utc_now()
            if active_doc is not None:
                # Lock chunks deterministically before controlled 1 -> 0 transition
                _ = tx_db.execute(
                    with_row_lock(
                        select(PolicyChunk.id)
                        .where(
                            PolicyChunk.policy_document_id == active_doc.id,
                            PolicyChunk.is_active.is_(True),
                        )
                        .order_by(PolicyChunk.id.asc()),
                        tx_db,
                    )
                ).all()

                res_doc = cast(
                    CursorResult[Any],
                    tx_db.execute(
                        update(PolicyDocument)
                        .where(
                            PolicyDocument.id == active_doc.id,
                            PolicyDocument.is_active.is_(True),
                        )
                        .values(is_active=False, superseded_at=now)
                    ),
                )
                if res_doc.rowcount != 1:
                    raise ConflictError(
                        "Active policy version modified concurrently.",
                        error_code="POLICY_VERSION_CONFLICT",
                    )
                tx_db.execute(
                    update(PolicyChunk)
                    .where(
                        PolicyChunk.policy_document_id == active_doc.id,
                        PolicyChunk.is_active.is_(True),
                    )
                    .values(is_active=False)
                )
                tx_db.flush()

            new_doc = PolicyDocument(
                policy_code=norm_code,
                version=new_version,
                title=payload.title.strip(),
                language=payload.language.value,
                effective_date=payload.effective_date,
                department_id=target_dept_id,
                is_active=True,
                superseded_at=None,
                sha256_hash=prepared.content_sha256,
                created_by=actor.id,
                created_at=now,
            )
            tx_db.add(new_doc)
            tx_db.flush()

            for ch in prepared.chunks:
                tx_db.add(
                    PolicyChunk(
                        policy_document_id=new_doc.id,
                        policy_code=norm_code,
                        policy_version=new_version,
                        section_ref=ch.section_ref,
                        heading=ch.heading,
                        content=ch.content,
                        search_text_normalized=ch.search_text_normalized,
                        chunk_sha256=ch.chunk_sha256,
                        language=new_doc.language,
                        chunk_order=ch.chunk_order,
                        is_active=True,
                        created_at=now,
                    )
                )
            tx_db.flush()

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.IDENTITY_ADMIN,
                event_type="POLICY_VERSION_PUBLISHED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="policy_document",
                entity_id=str(new_doc.id),
                payload={
                    "policy_code": norm_code,
                    "previous_version": active_doc.version if active_doc else max_version,
                    "previous_document_id": str(active_doc.id) if active_doc else None,
                    "new_version": new_version,
                    "sha256_hash": new_doc.sha256_hash,
                    "chunk_count": len(prepared.chunks),
                    "department_id": (
                        str(new_doc.department_id) if new_doc.department_id else None
                    ),
                    "reason": payload.reason.strip(),
                },
                ip_address=client_ip,
            )
            tx_db.refresh(new_doc)
            return _to_policy_document_read(new_doc)

        return run_locked_write_transaction(
            self._engine, _tx, retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS
        )

    @staticmethod
    def get_policy_document(
        db: Session,
        *,
        actor: CurrentUser,
        policy_document_id: uuid.UUID,
    ) -> PolicyDocumentRead:
        doc = db.execute(
            select(PolicyDocument).where(PolicyDocument.id == policy_document_id)
        ).scalar_one_or_none()
        if doc is None:
            raise NotFoundError(
                "Policy document not found.",
                error_code="POLICY_NOT_FOUND",
            )
        assert_can_read_policy_document(actor, target_department_id=doc.department_id)
        return _to_policy_document_read(doc)

    @staticmethod
    def list_policy_versions(
        db: Session,
        *,
        actor: CurrentUser,
        policy_code: str,
    ) -> list[PolicyDocumentRead]:
        norm_code = policy_code.strip().upper()
        docs = list(
            db.execute(
                select(PolicyDocument)
                .where(PolicyDocument.policy_code == norm_code)
                .order_by(PolicyDocument.version.desc())
            )
            .scalars()
            .all()
        )
        if not docs:
            raise NotFoundError(
                "Policy document not found.",
                error_code="POLICY_NOT_FOUND",
            )
        visible = [
            doc
            for doc in docs
            if can_read_policy_document(actor, target_department_id=doc.department_id)
        ]
        if not visible:
            raise ForbiddenError(
                "You do not have access to this department's policy document.",
                error_code="SCOPE_FORBIDDEN",
            )
        return [_to_policy_document_read(doc) for doc in visible]

    @staticmethod
    def list_active_policies(
        db: Session,
        *,
        actor: CurrentUser,
        department_id: uuid.UUID | None = None,
        language: PolicyLanguage | None = None,
    ) -> list[PolicyDocumentRead]:
        scope = resolve_policy_search_scope(actor, department_id)
        stmt = (
            select(PolicyDocument)
            .where(PolicyDocument.is_active.is_(True))
            .order_by(PolicyDocument.policy_code.asc(), PolicyDocument.version.desc())
        )
        if language is not None:
            stmt = stmt.where(PolicyDocument.language == language.value)
        scope_pred = _scope_predicate(scope)
        if scope_pred is not None:
            stmt = stmt.where(scope_pred)
        docs = list(db.execute(stmt).scalars().all())
        return [_to_policy_document_read(d) for d in docs]

    @staticmethod
    def verify_policy_integrity(
        db: Session,
        *,
        actor: CurrentUser,
        policy_document_id: uuid.UUID,
    ) -> bool:
        """Verify chunk order contiguity, version binding, and SHA-256 hashes."""
        doc = db.execute(
            select(PolicyDocument).where(PolicyDocument.id == policy_document_id)
        ).scalar_one_or_none()
        if doc is None:
            raise NotFoundError(
                "Policy document not found.",
                error_code="POLICY_NOT_FOUND",
            )
        assert_can_read_policy_document(actor, target_department_id=doc.department_id)
        chunks = sorted(doc.chunks, key=lambda c: c.chunk_order)
        if not chunks:
            return False
        if len(doc.sha256_hash) != 64:
            return False
        for expected_order, chunk in enumerate(chunks):
            if chunk.chunk_order != expected_order:
                return False
            if (
                chunk.policy_document_id != doc.id
                or chunk.policy_code != doc.policy_code
                or chunk.policy_version != doc.version
                or chunk.language != doc.language
                or chunk.is_active != doc.is_active
            ):
                return False
            if compute_chunk_sha256(chunk.content) != chunk.chunk_sha256:
                return False
        return True

    @staticmethod
    def search_policies(
        db: Session,
        *,
        actor: CurrentUser,
        query: str,
        department_id: uuid.UUID | None = None,
        language: PolicyLanguage | None = None,
        policy_code: str | None = None,
        include_inactive: bool = False,
        limit: int = 10,
    ) -> PolicySearchResponse:
        scope = resolve_policy_search_scope(actor, department_id)
        if include_inactive:
            assert_can_include_inactive_policy_search(actor)
        if limit < 1 or limit > MAX_SEARCH_LIMIT:
            raise ValidationDomainError(
                f"limit must be between 1 and {MAX_SEARCH_LIMIT}.",
                error_code="INVALID_SEARCH_LIMIT",
            )

        tokens = extract_safe_search_tokens(query)
        active_only = not include_inactive
        conn = db.connection()

        if conn.dialect.name == "sqlite":
            return PolicyService._search_sqlite_fts5(
                conn_or_db=db,
                tokens=tokens,
                scope=scope,
                language=language,
                policy_code=policy_code,
                active_only=active_only,
                limit=limit,
            )

        count_stmt, search_stmt = build_postgres_policy_search_queries(
            tokens=tokens,
            scope=scope,
            language=language,
            policy_code=policy_code,
            active_only=active_only,
            limit=limit,
        )
        total_count = int(db.execute(count_stmt).scalar_one())
        rows = db.execute(search_stmt).all()
        hits = [_row_to_search_hit(row) for row in rows]
        return PolicySearchResponse(
            query_normalized=" ".join(tokens),
            match_count=total_count,
            hits=hits,
            active_only=active_only,
        )

    @staticmethod
    def _search_sqlite_fts5(
        *,
        conn_or_db: Session,
        tokens: tuple[str, ...],
        scope: PolicyReadScope,
        language: PolicyLanguage | None,
        policy_code: str | None,
        active_only: bool,
        limit: int,
    ) -> PolicySearchResponse:
        assert_sqlite_fts5_available(conn_or_db.connection())
        match_expr = build_safe_sqlite_fts5_match_expr(tokens)
        fts_tbl = table("policy_chunks_fts")
        fts_match = text("policy_chunks_fts MATCH :fts_query").bindparams(
            bindparam("fts_query", value=match_expr)
        )
        rank_expr: ColumnElement[Any] = literal_column("bm25(policy_chunks_fts)")
        filters = _build_common_search_filters(
            match_predicate=fts_match,
            scope=scope,
            language=language,
            policy_code=policy_code,
            active_only=active_only,
        )

        rowid_join = literal_column("policy_chunks.rowid") == literal_column(
            "policy_chunks_fts.rowid"
        )
        count_stmt: Select[Any] = (
            select(func.count(PolicyChunk.id))
            .select_from(fts_tbl)
            .join(PolicyChunk, rowid_join)
            .join(PolicyDocument, PolicyChunk.policy_document_id == PolicyDocument.id)
            .where(*filters)
        )
        scoped_count = int(conn_or_db.execute(count_stmt).scalar_one())

        search_stmt: Select[Any] = cast(
            Select[Any],
            select(*_search_projection_columns(rank_expr))
            .select_from(fts_tbl)
            .join(PolicyChunk, rowid_join)
            .join(PolicyDocument, PolicyChunk.policy_document_id == PolicyDocument.id)
            .where(*filters)
            .order_by(
                rank_expr.asc(),
                PolicyDocument.policy_code.asc(),
                PolicyDocument.version.desc(),
                PolicyChunk.chunk_order.asc(),
                PolicyChunk.id.asc(),
            )
            .limit(limit),
        )

        rows = conn_or_db.execute(search_stmt).all()
        hits = [_row_to_search_hit(row) for row in rows]
        return PolicySearchResponse(
            query_normalized=" ".join(tokens),
            match_count=scoped_count,
            hits=hits,
            active_only=active_only,
        )
