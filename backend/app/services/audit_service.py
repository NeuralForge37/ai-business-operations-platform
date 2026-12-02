"""Two-channel tamper-evident SHA-256 hash-chained audit service."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from sqlalchemy import CursorResult, Engine, select, update
from sqlalchemy.orm import Session

from app.core.database import AUDIT_GENESIS_HASH, run_locked_write_transaction
from app.core.exceptions import ValidationDomainError
from app.core.logging import correlation_id_ctx, sanitize_data
from app.core.types import ensure_utc, format_utc_canonical, utc_now
from app.models.audit import (
    AuditActorType,
    AuditChainState,
    AuditEventCategory,
    AuditLog,
)


def canonical_json(obj: Any) -> str:
    """Serialize any JSON-compatible value canonically without whitespace variance."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def validate_idempotency_key(raw_key: str | None) -> str | None:
    """Validate optional Idempotency-Key header cleanly before DB work."""
    if raw_key is None:
        return None
    stripped = raw_key.strip()
    if not stripped:
        return None
    if not _IDEMPOTENCY_KEY_RE.fullmatch(stripped):
        raise ValidationDomainError(
            "Idempotency-Key must be 8..64 alphanumeric, dash, or underscore characters.",
            error_code="INVALID_IDEMPOTENCY_KEY",
        )
    return stripped


def hash_idempotency_payload(payload: Any) -> str:
    """Compute SHA-256 over canonical JSON payload for idempotency conflict detection."""
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def compute_entry_hash(
    *,
    sequence_no: int,
    event_category: str,
    event_type: str,
    actor_type: str,
    actor_id: uuid.UUID | str | None,
    actor_role: str | None,
    entity_type: str,
    entity_id: str,
    correlation_id: str,
    ip_address: str | None,
    created_at: datetime,
    payload_json: str,
    prev_hash: str,
) -> str:
    """Compute the SHA-256 digest linking an audit entry to its predecessor."""
    canonical_input = {
        "sequence_no": sequence_no,
        "event_category": event_category,
        "event_type": event_type,
        "actor_type": actor_type,
        "actor_id": str(actor_id) if actor_id is not None else None,
        "actor_role": actor_role,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "correlation_id": correlation_id,
        "ip_address": ip_address,
        "created_at": format_utc_canonical(created_at),
        "payload_json": payload_json,
        "prev_hash": prev_hash,
    }
    return hashlib.sha256(canonical_json(canonical_input).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class AuditVerifyResult:
    """Outcome of cryptographic hash-chain integrity verification."""

    valid: bool
    checked_count: int
    last_sequence_no: int
    first_broken_sequence: int | None
    reason: str | None
    verified_at: datetime


class AuditService:
    """Manages atomic business audit writes, rollback-safe security writes, and verification."""

    @staticmethod
    def record_in_tx(
        db: Session,
        *,
        event_category: AuditEventCategory,
        event_type: str,
        actor_type: AuditActorType,
        actor_id: uuid.UUID | None,
        actor_role: str | None,
        entity_type: str,
        entity_id: str,
        payload: dict[str, Any] | None = None,
        ip_address: str | None = None,
        correlation_id: str | None = None,
        created_at: datetime | None = None,
    ) -> AuditLog:
        """Append an audit record inside an ALREADY-LOCKED write transaction.

        Caller MUST run inside `run_locked_write_transaction(...)` so SQLite holds
        BEGIN IMMEDIATE (and PostgreSQL holds FOR UPDATE) BEFORE reading chain state.
        """
        conn = db.connection()
        if conn.dialect.name == "sqlite" and not conn.info.get("sqlite_begin_immediate"):
            raise RuntimeError(
                "SQLite audit writes must execute inside run_locked_write_transaction "
                "(BEGIN IMMEDIATE) before reading chain state."
            )

        stmt = select(AuditChainState).where(AuditChainState.id == 1)
        if conn.dialect.name != "sqlite":
            stmt = stmt.with_for_update()

        chain_state = db.execute(stmt).scalar_one()
        next_seq = chain_state.last_sequence_no + 1
        prev_hash = chain_state.last_entry_hash

        ts = ensure_utc(created_at) if created_at is not None else utc_now()
        corr_id = correlation_id or correlation_id_ctx.get("-")
        sanitized_payload = sanitize_data(payload or {})
        payload_str = canonical_json(sanitized_payload)

        entry_hash = compute_entry_hash(
            sequence_no=next_seq,
            event_category=event_category.value,
            event_type=event_type,
            actor_type=actor_type.value,
            actor_id=actor_id,
            actor_role=actor_role,
            entity_type=entity_type,
            entity_id=entity_id,
            correlation_id=corr_id,
            ip_address=ip_address,
            created_at=ts,
            payload_json=payload_str,
            prev_hash=prev_hash,
        )

        entry = AuditLog(
            sequence_no=next_seq,
            event_category=event_category.value,
            event_type=event_type,
            actor_type=actor_type.value,
            actor_id=actor_id,
            actor_role=actor_role,
            entity_type=entity_type,
            entity_id=entity_id,
            correlation_id=corr_id,
            ip_address=ip_address,
            payload_json=payload_str,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
            created_at=ts,
        )
        db.add(entry)

        res = cast(
            CursorResult[Any],
            db.execute(
                update(AuditChainState)
                .where(
                    AuditChainState.id == 1,
                    AuditChainState.last_sequence_no == chain_state.last_sequence_no,
                )
                .values(
                    last_sequence_no=next_seq,
                    last_entry_hash=entry_hash,
                    updated_at=ts,
                )
            ),
        )
        if res.rowcount != 1:
            raise RuntimeError("Concurrent audit chain state modification detected.")

        db.flush()
        return entry

    @staticmethod
    def record_security_event(
        engine: Engine,
        *,
        request_db: Session | None = None,
        event_category: AuditEventCategory = AuditEventCategory.AUTH_SECURITY,
        event_type: str,
        actor_type: AuditActorType,
        actor_id: uuid.UUID | None,
        actor_role: str | None,
        entity_type: str,
        entity_id: str,
        payload: dict[str, Any] | None = None,
        ip_address: str | None = None,
        correlation_id: str | None = None,
        retry_attempts: int = 5,
        in_tx_hook: Callable[[Session], None] | None = None,
    ) -> AuditLog:
        """Persist a security event in an isolated transaction that survives HTTP errors.

        Rolls back any open transaction on `request_db` first so SQLite locks do not
        collide and subsequent error responses never discard the security audit trail.
        """
        if request_db is not None and request_db.in_transaction():
            request_db.rollback()

        def _tx(tx_db: Session) -> AuditLog:
            if in_tx_hook is not None:
                in_tx_hook(tx_db)
            return AuditService.record_in_tx(
                tx_db,
                event_category=event_category,
                event_type=event_type,
                actor_type=actor_type,
                actor_id=actor_id,
                actor_role=actor_role,
                entity_type=entity_type,
                entity_id=entity_id,
                payload=payload,
                ip_address=ip_address,
                correlation_id=correlation_id,
            )

        return run_locked_write_transaction(
            engine, _tx, retry_attempts=retry_attempts
        )

    @staticmethod
    def verify_chain(db: Session, *, batch_size: int = 500) -> AuditVerifyResult:
        """Verify continuity, linkage, and SHA-256 hashes across the entire audit ledger."""
        verified_at = utc_now()
        state = db.execute(
            select(AuditChainState).where(AuditChainState.id == 1)
        ).scalar_one_or_none()
        if state is None:
            return AuditVerifyResult(
                valid=False,
                checked_count=0,
                last_sequence_no=0,
                first_broken_sequence=None,
                reason="Missing audit_chain_state singleton row.",
                verified_at=verified_at,
            )

        expected_seq = 1
        expected_prev_hash = AUDIT_GENESIS_HASH
        checked_count = 0
        last_seen_seq = 0

        while True:
            rows = (
                db.execute(
                    select(AuditLog)
                    .where(AuditLog.sequence_no >= expected_seq)
                    .order_by(AuditLog.sequence_no.asc())
                    .limit(batch_size)
                )
                .scalars()
                .all()
            )
            if not rows:
                break

            for row in rows:
                if row.sequence_no != expected_seq:
                    return AuditVerifyResult(
                        valid=False,
                        checked_count=checked_count,
                        last_sequence_no=state.last_sequence_no,
                        first_broken_sequence=expected_seq,
                        reason=(
                            f"Sequence gap detected: expected {expected_seq}, "
                            f"found {row.sequence_no}."
                        ),
                        verified_at=verified_at,
                    )

                if not hmac.compare_digest(row.prev_hash, expected_prev_hash):
                    return AuditVerifyResult(
                        valid=False,
                        checked_count=checked_count,
                        last_sequence_no=state.last_sequence_no,
                        first_broken_sequence=row.sequence_no,
                        reason=f"Previous hash mismatch at sequence {row.sequence_no}.",
                        verified_at=verified_at,
                    )

                recomputed = compute_entry_hash(
                    sequence_no=row.sequence_no,
                    event_category=row.event_category,
                    event_type=row.event_type,
                    actor_type=row.actor_type,
                    actor_id=row.actor_id,
                    actor_role=row.actor_role,
                    entity_type=row.entity_type,
                    entity_id=row.entity_id,
                    correlation_id=row.correlation_id,
                    ip_address=row.ip_address,
                    created_at=row.created_at,
                    payload_json=row.payload_json,
                    prev_hash=row.prev_hash,
                )
                if not hmac.compare_digest(row.entry_hash, recomputed):
                    return AuditVerifyResult(
                        valid=False,
                        checked_count=checked_count,
                        last_sequence_no=state.last_sequence_no,
                        first_broken_sequence=row.sequence_no,
                        reason=f"Entry hash tampering detected at sequence {row.sequence_no}.",
                        verified_at=verified_at,
                    )

                expected_prev_hash = row.entry_hash
                last_seen_seq = row.sequence_no
                expected_seq += 1
                checked_count += 1

        if checked_count != state.last_sequence_no or not hmac.compare_digest(
            expected_prev_hash, state.last_entry_hash
        ):
            return AuditVerifyResult(
                valid=False,
                checked_count=checked_count,
                last_sequence_no=state.last_sequence_no,
                first_broken_sequence=max(1, last_seen_seq + 1),
                reason="Audit chain tail does not match audit_chain_state.",
                verified_at=verified_at,
            )

        return AuditVerifyResult(
            valid=True,
            checked_count=checked_count,
            last_sequence_no=state.last_sequence_no,
            first_broken_sequence=None,
            reason=None,
            verified_at=verified_at,
        )
