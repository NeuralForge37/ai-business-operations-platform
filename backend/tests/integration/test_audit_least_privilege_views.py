"""Integration tests for least-privilege audit log projections and chain verification."""

from __future__ import annotations

from app.core.database import run_locked_write_transaction
from app.models.audit import AuditActorType, AuditEventCategory
from app.services.audit_service import AuditService
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.conftest import SeededTestWorld, login_as


def test_audit_log_least_privilege_projection_by_role(
    test_app: FastAPI, client: TestClient, seeded_world: SeededTestWorld
) -> None:
    container = test_app.state.container
    # Record a sample BUSINESS_OPERATIONS event alongside existing IDENTITY_ADMIN and AUTH_SECURITY
    run_locked_write_transaction(
        container.engine,
        lambda db: AuditService.record_in_tx(
            db,
            event_category=AuditEventCategory.BUSINESS_OPERATIONS,
            event_type="PURCHASE_REQUEST_DRAFTED",
            actor_type=AuditActorType.USER,
            actor_id=seeded_world.employee_eng.id,
            actor_role=seeded_world.employee_eng.role,
            entity_type="purchase_request",
            entity_id="PR-SAMPLE-1",
            payload={"amount_try": "45000.00", "vendor": "Acme Cloud Ltd"},
            ip_address="198.51.100.77",
            correlation_id="biz-sample-1",
        ),
    )

    # Employee, department_manager, procurement_officer are barred from global audit logs & verify
    for restricted_user in (
        seeded_world.employee_eng,
        seeded_world.manager_eng,
        seeded_world.procurement,
    ):
        client.cookies.clear()
        tok, _ = login_as(client, restricted_user.email)
        assert (
            client.get(
                "/api/v1/audit/logs", headers={"Authorization": f"Bearer {tok}"}
            ).status_code
            == 403
        )
        assert (
            client.get(
                "/api/v1/audit/verify", headers={"Authorization": f"Bearer {tok}"}
            ).status_code
            == 403
        )

    # Finance officer: sees BUSINESS_OPERATIONS + IDENTITY_ADMIN with ip_address hidden;
    # cannot query AUTH_SECURITY
    client.cookies.clear()
    fin_tok, _ = login_as(client, seeded_world.finance.email)
    fin_logs = client.get(
        "/api/v1/audit/logs", headers={"Authorization": f"Bearer {fin_tok}"}
    )
    assert fin_logs.status_code == 200
    fin_items = fin_logs.json()["items"]
    assert all(
        item["event_category"] in {"BUSINESS_OPERATIONS", "IDENTITY_ADMIN"}
        for item in fin_items
    )
    assert all(item["ip_address"] is None for item in fin_items)
    biz_for_fin = next(
        item for item in fin_items if item["event_type"] == "PURCHASE_REQUEST_DRAFTED"
    )
    assert biz_for_fin["payload"]["vendor"] == "Acme Cloud Ltd"

    fin_sec_attempt = client.get(
        "/api/v1/audit/logs?event_category=AUTH_SECURITY",
        headers={"Authorization": f"Bearer {fin_tok}"},
    )
    assert fin_sec_attempt.status_code == 403
    assert fin_sec_attempt.json()["error"]["code"] == "SCOPE_FORBIDDEN"

    fin_verify = client.get(
        "/api/v1/audit/verify", headers={"Authorization": f"Bearer {fin_tok}"}
    )
    assert fin_verify.status_code == 200
    assert fin_verify.json()["valid"] is True

    # System admin: sees AUTH_SECURITY + IDENTITY_ADMIN with technical IP details,
    # while BUSINESS_OPERATIONS commercial payload is redacted to summary-only
    client.cookies.clear()
    admin_tok, _ = login_as(client, seeded_world.admin.email)
    admin_logs = client.get(
        "/api/v1/audit/logs", headers={"Authorization": f"Bearer {admin_tok}"}
    )
    assert admin_logs.status_code == 200
    admin_items = admin_logs.json()["items"]
    assert any(item["event_category"] == "AUTH_SECURITY" for item in admin_items)
    biz_for_admin = next(
        item for item in admin_items if item["event_type"] == "PURCHASE_REQUEST_DRAFTED"
    )
    assert biz_for_admin["ip_address"] == "198.51.100.77"
    assert biz_for_admin["payload"] == {"summary_only": True, "field_count": 2}

    admin_verify = client.get(
        "/api/v1/audit/verify", headers={"Authorization": f"Bearer {admin_tok}"}
    )
    assert admin_verify.status_code == 200
    assert admin_verify.json()["valid"] is True
