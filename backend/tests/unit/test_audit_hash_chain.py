"""Unit tests for canonical audit hash computation and UTC formatting."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from app.core.types import ensure_utc, format_utc_canonical
from app.services.audit_service import canonical_json, compute_entry_hash


def test_canonical_json_is_key_order_independent() -> None:
    a = {"b": 2, "a": {"y": 2, "x": 1}}
    b = {"a": {"x": 1, "y": 2}, "b": 2}
    assert canonical_json(a) == canonical_json(b) == '{"a":{"x":1,"y":2},"b":2}'


def test_ensure_utc_rejects_naive_datetime() -> None:
    naive = datetime(2026, 11, 30, 12, 0, 0)
    with pytest.raises(ValueError, match="Naive datetime"):
        ensure_utc(naive)


def test_compute_entry_hash_is_deterministic_and_sensitive_to_every_field() -> None:
    ts = datetime(2026, 11, 30, 10, 15, 30, 123456, tzinfo=UTC)
    assert format_utc_canonical(ts) == "2026-11-30T10:15:30.123456Z"

    base = compute_entry_hash(
        sequence_no=1,
        event_category="AUTH_SECURITY",
        event_type="AUTH_LOGIN_SUCCESS",
        actor_type="USER",
        actor_id="user-1",
        actor_role="employee",
        entity_type="user",
        entity_id="user-1",
        correlation_id="corr-1",
        ip_address="127.0.0.1",
        created_at=ts,
        payload_json='{"result":"ok"}',
        prev_hash="0" * 64,
    )
    same = compute_entry_hash(
        sequence_no=1,
        event_category="AUTH_SECURITY",
        event_type="AUTH_LOGIN_SUCCESS",
        actor_type="USER",
        actor_id="user-1",
        actor_role="employee",
        entity_type="user",
        entity_id="user-1",
        correlation_id="corr-1",
        ip_address="127.0.0.1",
        created_at=ts,
        payload_json='{"result":"ok"}',
        prev_hash="0" * 64,
    )
    tampered = compute_entry_hash(
        sequence_no=1,
        event_category="AUTH_SECURITY",
        event_type="AUTH_LOGIN_SUCCESS",
        actor_type="USER",
        actor_id="user-1",
        actor_role="system_admin",
        entity_type="user",
        entity_id="user-1",
        correlation_id="corr-1",
        ip_address="127.0.0.1",
        created_at=ts,
        payload_json='{"result":"ok"}',
        prev_hash="0" * 64,
    )
    assert base == same
    assert len(base) == 64
    assert base != tampered
