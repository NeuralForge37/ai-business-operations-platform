"""Append-only audit log and singleton hash-chain state ORM models."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Integer, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.types import UTCDateTime, utc_now
from app.models.base import Base


class AuditEventCategory(StrEnum):
    """Audit event categories used for least-privilege role projection."""

    AUTH_SECURITY = "AUTH_SECURITY"
    IDENTITY_ADMIN = "IDENTITY_ADMIN"
    BUSINESS_OPERATIONS = "BUSINESS_OPERATIONS"


class AuditActorType(StrEnum):
    """Actor origin for audit trail entries."""

    USER = "USER"
    SYSTEM = "SYSTEM"


class AuditChainState(Base):
    """Single-row lockable state table serializing audit hash-chain updates."""

    __tablename__ = "audit_chain_state"
    __table_args__ = (CheckConstraint("id = 1", name="ck_audit_chain_singleton"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    last_sequence_no: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    last_entry_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )


class AuditLog(Base):
    """Immutable, SHA-256 hash-chained audit record."""

    __tablename__ = "audit_logs"
    __table_args__ = (
        CheckConstraint(
            "event_category IN ('AUTH_SECURITY', 'IDENTITY_ADMIN', 'BUSINESS_OPERATIONS')",
            name="ck_audit_event_category",
        ),
        CheckConstraint(
            "actor_type IN ('USER', 'SYSTEM')",
            name="ck_audit_actor_type",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    sequence_no: Mapped[int] = mapped_column(
        BigInteger, unique=True, nullable=False, index=True
    )
    event_category: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    actor_type: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    actor_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    entity_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    correlation_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    prev_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    entry_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now, index=True
    )
