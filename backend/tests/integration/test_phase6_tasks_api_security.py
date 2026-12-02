"""HTTP API and security integration tests for /api/v1/tasks (Phase 6 Step 1B)."""

from __future__ import annotations

import io
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app.models.audit import AuditLog
from app.models.task import (
    OperationalTask,
    OperationalTaskEvent,
    TaskEventType,
    TaskPriority,
    TaskType,
)
from app.services.audit_service import AuditService
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import NameObject, TextStringObject
from sqlalchemy import func, select

from tests.conftest import SeededTestWorld, login_as

_TRUSTED_ORIGIN = "http://localhost:5173"


def _auth(token: str, **extra: str) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}", "Origin": _TRUSTED_ORIGIN}
    headers.update(extra)
    return headers


def _period() -> tuple[int, int]:
    today = datetime.now(UTC).date()
    return today.year, ((today.month - 1) // 3) + 1


def _clean_pdf(tag: str) -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    page[NameObject("/Tag")] = TextStringObject(tag)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _create_projected_approval_task(
    client: TestClient,
    world: SeededTestWorld,
) -> tuple[str, str]:
    """Create and submit a real purchase request so ApprovalService projects a task."""
    year, quarter = _period()
    fin_tok, _ = login_as(client, world.finance.email)
    proc_tok, _ = login_as(client, world.procurement.email)
    emp_tok, _ = login_as(client, world.employee_eng.email)
    mgr_tok, _ = login_as(client, world.manager_eng.email)

    r_bgt = client.post(
        "/api/v1/budgets",
        headers=_auth(fin_tok),
        json={
            "department_id": str(world.dept_eng.id),
            "fiscal_year": year,
            "fiscal_quarter": quarter,
            "category": "IT_EQUIPMENT",
            "currency": "TRY",
            "allocated_amount": "200000.00",
        },
    )
    assert r_bgt.status_code == 201, r_bgt.text

    r_v = client.post(
        "/api/v1/vendors",
        headers=_auth(proc_tok),
        json={
            "name": f"Vendor-{uuid.uuid4().hex[:6]}",
            "tax_id": str(uuid.uuid4().int % 10**10).zfill(10),
            "status": "APPROVED",
        },
    )
    assert r_v.status_code == 201, r_v.text

    r_pr = client.post(
        "/api/v1/requests",
        headers=_auth(emp_tok),
        json={
            "title": "API Approval Projection Test",
            "description": "Projected procurement approval step.",
            "category": "IT_EQUIPMENT",
            "vendor_id": r_v.json()["id"],
            "currency": "TRY",
            "declared_amount": "15000.00",
            "fiscal_year": year,
            "fiscal_quarter": quarter,
            "items": [
                {
                    "description": "Server rack",
                    "quantity": "1.000",
                    "unit": "unit",
                    "unit_price": "15000.00",
                    "tax_rate": "0.0000",
                }
            ],
        },
    )
    assert r_pr.status_code == 201, r_pr.text
    pr_id = str(r_pr.json()["id"])

    future = (datetime.now(UTC).date() + timedelta(days=30)).isoformat()
    r_doc = client.post(
        f"/api/v1/requests/{pr_id}/documents",
        headers={"Authorization": f"Bearer {emp_tok}"},
        data={
            "doc_type": "QUOTE",
            "document_number": f"Q-{uuid.uuid4().hex[:6]}",
            "document_amount": "15000.00",
            "document_currency": "TRY",
            "valid_until": future,
        },
        files={"file": ("quote.pdf", _clean_pdf(pr_id), "application/pdf")},
    )
    assert r_doc.status_code == 201, r_doc.text

    r_latest = client.get(f"/api/v1/requests/{pr_id}", headers=_auth(emp_tok))
    v_pre = int(r_latest.json()["version"])

    r_sub = client.post(
        f"/api/v1/requests/{pr_id}/submit",
        headers=_auth(emp_tok, **{"Idempotency-Key": f"sub-{uuid.uuid4().hex[:12]}"}),
        json={"expected_version": v_pre},
    )
    assert r_sub.status_code == 200, r_sub.text

    r_list = client.get(
        "/api/v1/tasks",
        headers=_auth(mgr_tok),
        params={"task_type": TaskType.PROCUREMENT_APPROVAL.value},
    )
    assert r_list.status_code == 200, r_list.text
    tasks = r_list.json()
    assert len(tasks) >= 1
    projected = next(t for t in tasks if t["purchase_request_id"] == pr_id)
    return str(projected["id"]), pr_id


def test_tasks_api_requires_authentication_and_blocks_system_admin_and_csrf_origin(
    test_app: FastAPI,
    client: TestClient,
    seeded_world: SeededTestWorld,
) -> None:
    fake_id = str(uuid.uuid4())

    # 1. Unauthenticated requests -> 401 AUTH_REQUIRED across all 6 endpoints
    unauth_calls = [
        client.get("/api/v1/tasks"),
        client.post(
            "/api/v1/tasks",
            json={
                "title": "No auth task",
                "assigned_department_id": str(seeded_world.dept_eng.id),
            },
        ),
        client.get(f"/api/v1/tasks/{fake_id}"),
        client.get(f"/api/v1/tasks/{fake_id}/events"),
        client.patch(
            f"/api/v1/tasks/{fake_id}/status",
            json={"status": "IN_PROGRESS", "expected_version": 1},
        ),
        client.patch(
            f"/api/v1/tasks/{fake_id}/assignment",
            json={"expected_version": 1},
        ),
    ]
    for resp in unauth_calls:
        assert resp.status_code == 401, resp.text
        assert resp.json()["error"]["code"] == "AUTH_REQUIRED"

    # Invalid bearer token -> 401
    r_bad_jwt = client.get(
        "/api/v1/tasks", headers={"Authorization": "Bearer not.a.valid.jwt"}
    )
    assert r_bad_jwt.status_code == 401

    # Create a real task as manager_eng so admin attempts hit a genuine record too
    mgr_tok, _ = login_as(client, seeded_world.manager_eng.email)
    r_created = client.post(
        "/api/v1/tasks",
        headers=_auth(mgr_tok),
        json={
            "title": "Internal engineering checklist",
            "assigned_department_id": str(seeded_world.dept_eng.id),
            "assigned_user_id": str(seeded_world.employee_eng.id),
        },
    )
    assert r_created.status_code == 201, r_created.text
    task_id = str(r_created.json()["id"])

    # 5. system_admin blocked with 403 ADMIN_TASK_ACCESS_PROHIBITED on all 6 endpoints
    admin_tok, _ = login_as(client, seeded_world.admin.email)
    admin_calls = [
        client.get("/api/v1/tasks", headers=_auth(admin_tok)),
        client.post(
            "/api/v1/tasks",
            headers=_auth(admin_tok),
            json={
                "title": "Admin forbidden task",
                "assigned_department_id": str(seeded_world.dept_eng.id),
            },
        ),
        client.get(f"/api/v1/tasks/{task_id}", headers=_auth(admin_tok)),
        client.get(f"/api/v1/tasks/{fake_id}", headers=_auth(admin_tok)),
        client.get(f"/api/v1/tasks/{task_id}/events", headers=_auth(admin_tok)),
        client.patch(
            f"/api/v1/tasks/{task_id}/status",
            headers=_auth(admin_tok),
            json={"status": "IN_PROGRESS", "expected_version": 1},
        ),
        client.patch(
            f"/api/v1/tasks/{task_id}/assignment",
            headers=_auth(admin_tok),
            json={"assigned_user_id": None, "expected_version": 1},
        ),
    ]
    for resp in admin_calls:
        assert resp.status_code == 403, resp.text
        assert resp.json()["error"]["code"] == "ADMIN_TASK_ACCESS_PROHIBITED"

    # Untrusted Origin and invalid Content-Type blocked on mutations
    r_bad_origin = client.post(
        "/api/v1/tasks",
        headers={"Authorization": f"Bearer {mgr_tok}", "Origin": "https://evil.example"},
        json={
            "title": "CSRF attempt",
            "assigned_department_id": str(seeded_world.dept_eng.id),
        },
    )
    assert r_bad_origin.status_code == 403
    assert r_bad_origin.json()["error"]["code"] == "CSRF_ORIGIN_FORBIDDEN"

    r_bad_ct = client.patch(
        f"/api/v1/tasks/{task_id}/status",
        headers={
            "Authorization": f"Bearer {mgr_tok}",
            "Origin": _TRUSTED_ORIGIN,
            "Content-Type": "text/plain",
        },
        content='{"status":"IN_PROGRESS","expected_version":1}',
    )
    assert r_bad_ct.status_code == 422
    assert r_bad_ct.json()["error"]["code"] == "INVALID_CONTENT_TYPE"

    # Events endpoint is strictly read-only (no write methods registered)
    r_mut_evt = client.post(
        f"/api/v1/tasks/{task_id}/events",
        headers=_auth(mgr_tok),
        json={"event_type": "FORGED"},
    )
    assert r_mut_evt.status_code == 405

    with test_app.state.container.session_factory() as db:
        authz_denied_count = db.execute(
            select(func.count(AuditLog.id)).where(
                AuditLog.event_type == "AUTHZ_DENIED",
                AuditLog.actor_id == seeded_world.admin.id,
            )
        ).scalar_one()
        assert authz_denied_count >= 6
        assert AuditService.verify_chain(db).valid is True


def test_employee_scope_cross_department_idor_and_event_access_denial(
    client: TestClient,
    seeded_world: SeededTestWorld,
) -> None:
    emp_eng_tok, _ = login_as(client, seeded_world.employee_eng.email)
    emp_fin_tok, _ = login_as(client, seeded_world.employee_fin.email)
    mgr_eng_tok, _ = login_as(client, seeded_world.manager_eng.email)
    mgr_fin_tok, _ = login_as(client, seeded_world.manager_fin.email)

    # 2. Employee creates own task, lists it, and inspects detail + events
    r_self = client.post(
        "/api/v1/tasks",
        headers=_auth(emp_eng_tok),
        json={
            "title": "Prepare engineering onboarding guide",
            "description": "Draft Q2 runbook.",
            "priority": "NORMAL",
            "assigned_department_id": str(seeded_world.dept_eng.id),
            "assigned_user_id": str(seeded_world.employee_eng.id),
        },
    )
    assert r_self.status_code == 201, r_self.text
    assert r_self.headers["cache-control"] == "private, no-store"
    self_task_id = str(r_self.json()["id"])

    # Manager creates another ENG task unassigned (not assigned to emp_eng)
    r_mgr_only = client.post(
        "/api/v1/tasks",
        headers=_auth(mgr_eng_tok),
        json={
            "title": "Manager confidential capacity review",
            "assigned_department_id": str(seeded_world.dept_eng.id),
            "assigned_user_id": str(seeded_world.manager_eng.id),
        },
    )
    assert r_mgr_only.status_code == 201, r_mgr_only.text
    mgr_task_id = str(r_mgr_only.json()["id"])

    r_emp_list = client.get("/api/v1/tasks", headers=_auth(emp_eng_tok))
    assert r_emp_list.status_code == 200
    assert [t["id"] for t in r_emp_list.json()] == [self_task_id]

    r_emp_detail = client.get(
        f"/api/v1/tasks/{self_task_id}", headers=_auth(emp_eng_tok)
    )
    assert r_emp_detail.status_code == 200
    assert r_emp_detail.json()["title"] == "Prepare engineering onboarding guide"

    r_emp_events = client.get(
        f"/api/v1/tasks/{self_task_id}/events", headers=_auth(emp_eng_tok)
    )
    assert r_emp_events.status_code == 200
    assert len(r_emp_events.json()) == 1
    assert r_emp_events.json()[0]["event_type"] == TaskEventType.TASK_CREATED.value

    # Employee cannot inspect another employee/manager's task in same dept or filter by them
    r_same_dept_idor = client.get(
        f"/api/v1/tasks/{mgr_task_id}", headers=_auth(emp_eng_tok)
    )
    assert r_same_dept_idor.status_code == 403
    assert r_same_dept_idor.json()["error"]["code"] == "SCOPE_FORBIDDEN"

    r_emp_filter_other = client.get(
        "/api/v1/tasks",
        headers=_auth(emp_eng_tok),
        params={"assigned_user_id": str(seeded_world.manager_eng.id)},
    )
    assert r_emp_filter_other.status_code == 403
    assert r_emp_filter_other.json()["error"]["code"] == "SCOPE_FORBIDDEN"

    # 3. Cross-department viewing attempt blocked for both employee_fin and manager_fin
    for foreign_tok in (emp_fin_tok, mgr_fin_tok):
        r_list_all = client.get("/api/v1/tasks", headers=_auth(foreign_tok))
        assert r_list_all.status_code == 200
        assert r_list_all.json() == []

        r_list_eng = client.get(
            "/api/v1/tasks",
            headers=_auth(foreign_tok),
            params={"department_id": str(seeded_world.dept_eng.id)},
        )
        assert r_list_eng.status_code == 403
        assert r_list_eng.json()["error"]["code"] == "SCOPE_FORBIDDEN"

        # 4 & 14. IDOR on existing ENG task ID vs random UUID returns identical 403 (no oracle)
        r_idor_existing = client.get(
            f"/api/v1/tasks/{self_task_id}", headers=_auth(foreign_tok)
        )
        r_idor_random = client.get(
            f"/api/v1/tasks/{uuid.uuid4()}", headers=_auth(foreign_tok)
        )
        assert r_idor_existing.status_code == 403
        assert r_idor_random.status_code == 403
        assert r_idor_existing.json()["error"]["code"] == "SCOPE_FORBIDDEN"
        assert r_idor_random.json()["error"]["code"] == "SCOPE_FORBIDDEN"

        r_evt_idor = client.get(
            f"/api/v1/tasks/{self_task_id}/events", headers=_auth(foreign_tok)
        )
        assert r_evt_idor.status_code == 403
        assert r_evt_idor.json()["error"]["code"] == "SCOPE_FORBIDDEN"

        r_patch_idor = client.patch(
            f"/api/v1/tasks/{self_task_id}/status",
            headers=_auth(foreign_tok),
            json={"status": "IN_PROGRESS", "expected_version": 1},
        )
        assert r_patch_idor.status_code == 403
        assert r_patch_idor.json()["error"]["code"] == "SCOPE_FORBIDDEN"


def test_procurement_approval_projection_readonly_via_api_and_extra_fields_rejected(
    client: TestClient,
    seeded_world: SeededTestWorld,
) -> None:
    mgr_tok, _ = login_as(client, seeded_world.manager_eng.email)
    emp_fin_tok, _ = login_as(client, seeded_world.employee_fin.email)
    approval_task_id, _ = _create_projected_approval_task(client, seeded_world)

    # 6. Direct status/assignment mutation of PROCUREMENT_APPROVAL via API -> 409
    r_status = client.patch(
        f"/api/v1/tasks/{approval_task_id}/status",
        headers=_auth(mgr_tok),
        json={"status": "COMPLETED", "expected_version": 1},
    )
    assert r_status.status_code == 409, r_status.text
    assert r_status.json()["error"]["code"] == "APPROVAL_TASK_SYSTEM_MANAGED"

    r_assign = client.patch(
        f"/api/v1/tasks/{approval_task_id}/assignment",
        headers=_auth(mgr_tok),
        json={
            "assigned_user_id": str(seeded_world.manager_eng.id),
            "expected_version": 1,
        },
    )
    assert r_assign.status_code == 409, r_assign.text
    assert r_assign.json()["error"]["code"] == "APPROVAL_TASK_SYSTEM_MANAGED"

    r_handoff = client.patch(
        f"/api/v1/tasks/{approval_task_id}/assignment",
        headers=_auth(mgr_tok),
        json={
            "target_department_id": str(seeded_world.dept_fin.id),
            "reason": "Trying to hand off system approval task",
            "expected_version": 1,
        },
    )
    assert r_handoff.status_code == 409, r_handoff.text
    assert r_handoff.json()["error"]["code"] == "APPROVAL_TASK_SYSTEM_MANAGED"

    # Out-of-scope user probing approval task gets 403 SCOPE_FORBIDDEN (never 409 oracle)
    r_foreign_probe = client.patch(
        f"/api/v1/tasks/{approval_task_id}/status",
        headers=_auth(emp_fin_tok),
        json={"status": "COMPLETED", "expected_version": 1},
    )
    assert r_foreign_probe.status_code == 403
    assert r_foreign_probe.json()["error"]["code"] == "SCOPE_FORBIDDEN"

    # 16. Server-controlled and extra fields strictly rejected with 422 VALIDATION_ERROR
    forbidden_create_payloads: list[dict[str, Any]] = [
        {
            "title": "Injected task_type",
            "assigned_department_id": str(seeded_world.dept_eng.id),
            "task_type": "PROCUREMENT_APPROVAL",
        },
        {
            "title": "Injected source_domain",
            "assigned_department_id": str(seeded_world.dept_eng.id),
            "source_domain": "PROCUREMENT",
        },
        {
            "title": "Injected task_id",
            "assigned_department_id": str(seeded_world.dept_eng.id),
            "task_id": str(uuid.uuid4()),
        },
        {
            "title": "Injected audit_log_id",
            "assigned_department_id": str(seeded_world.dept_eng.id),
            "audit_log_id": str(uuid.uuid4()),
        },
        {
            "title": "Injected created_by",
            "assigned_department_id": str(seeded_world.dept_eng.id),
            "created_by": str(seeded_world.admin.id),
        },
        {
            "title": "Injected is_system_managed",
            "assigned_department_id": str(seeded_world.dept_eng.id),
            "is_system_managed": True,
        },
        {
            "title": "Injected admin role",
            "assigned_department_id": str(seeded_world.dept_eng.id),
            "assigned_role": "system_admin",
        },
    ]
    for bad_body in forbidden_create_payloads:
        resp = client.post("/api/v1/tasks", headers=_auth(mgr_tok), json=bad_body)
        assert resp.status_code == 422, f"Expected 422 for {bad_body}, got {resp.text}"
        body = resp.json()
        assert body["error"]["code"] == "VALIDATION_ERROR"
        assert "traceback" not in resp.text.lower()
        assert "select " not in resp.text.lower()

    # Extra fields on PATCH /status and PATCH /assignment also rejected with 422
    r_extra_status = client.patch(
        f"/api/v1/tasks/{approval_task_id}/status",
        headers=_auth(mgr_tok),
        json={
            "status": "IN_PROGRESS",
            "expected_version": 1,
            "audit_log_id": str(uuid.uuid4()),
        },
    )
    assert r_extra_status.status_code == 422
    assert r_extra_status.json()["error"]["code"] == "VALIDATION_ERROR"

    r_extra_assign = client.patch(
        f"/api/v1/tasks/{approval_task_id}/assignment",
        headers=_auth(mgr_tok),
        json={
            "expected_version": 1,
            "is_system_managed": False,
        },
    )
    assert r_extra_assign.status_code == 422
    assert r_extra_assign.json()["error"]["code"] == "VALIDATION_ERROR"


def test_status_transitions_version_conflicts_concurrency_idempotency_and_handoff(
    test_app: FastAPI,
    client: TestClient,
    seeded_world: SeededTestWorld,
) -> None:
    mgr_eng_tok, _ = login_as(client, seeded_world.manager_eng.email)
    emp_eng_tok, _ = login_as(client, seeded_world.employee_eng.email)
    mgr_fin_tok, _ = login_as(client, seeded_world.manager_fin.email)
    fin_tok, _ = login_as(client, seeded_world.finance.email)

    # 10 & 11. POST /api/v1/tasks Idempotency-Key replay and conflict
    create_body = {
        "title": "Quarter-end supplier compliance review",
        "description": "Audit vendor certificates and hand off to finance.",
        "priority": "HIGH",
        "assigned_department_id": str(seeded_world.dept_eng.id),
        "assigned_user_id": str(seeded_world.employee_eng.id),
    }
    r_c1 = client.post(
        "/api/v1/tasks",
        headers=_auth(mgr_eng_tok, **{"Idempotency-Key": "api-create-idem-001"}),
        json=create_body,
    )
    assert r_c1.status_code == 201, r_c1.text
    task_id = str(r_c1.json()["id"])

    r_c1_replay = client.post(
        "/api/v1/tasks",
        headers=_auth(mgr_eng_tok, **{"Idempotency-Key": "api-create-idem-001"}),
        json=create_body,
    )
    assert r_c1_replay.status_code == 201
    assert r_c1_replay.json()["id"] == task_id

    r_c1_conflict = client.post(
        "/api/v1/tasks",
        headers=_auth(mgr_eng_tok, **{"Idempotency-Key": "api-create-idem-001"}),
        json={**create_body, "title": "Mutated payload with same key"},
    )
    assert r_c1_conflict.status_code == 409
    assert r_c1_conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"

    # 8. expected_version mismatch -> 409 VERSION_CONFLICT; missing -> 422
    r_missing_ver = client.patch(
        f"/api/v1/tasks/{task_id}/status",
        headers=_auth(emp_eng_tok),
        json={"status": "IN_PROGRESS"},
    )
    assert r_missing_ver.status_code == 422

    r_stale_ver = client.patch(
        f"/api/v1/tasks/{task_id}/status",
        headers=_auth(emp_eng_tok),
        json={"status": "IN_PROGRESS", "expected_version": 99},
    )
    assert r_stale_ver.status_code == 409
    assert r_stale_ver.json()["error"]["code"] == "VERSION_CONFLICT"

    # Status update with Idempotency-Key replay & conflict (v1 -> v2)
    status_body = {
        "status": "IN_PROGRESS",
        "expected_version": 1,
        "note": "Review started.",
    }
    r_st1 = client.patch(
        f"/api/v1/tasks/{task_id}/status",
        headers=_auth(emp_eng_tok, **{"Idempotency-Key": "api-status-idem-001"}),
        json=status_body,
    )
    assert r_st1.status_code == 200, r_st1.text
    assert r_st1.json()["version"] == 2
    assert r_st1.json()["status"] == "IN_PROGRESS"

    r_st1_replay = client.patch(
        f"/api/v1/tasks/{task_id}/status",
        headers=_auth(emp_eng_tok, **{"Idempotency-Key": "api-status-idem-001"}),
        json=status_body,
    )
    assert r_st1_replay.status_code == 200
    assert r_st1_replay.json()["version"] == 2

    r_st1_conflict = client.patch(
        f"/api/v1/tasks/{task_id}/status",
        headers=_auth(emp_eng_tok, **{"Idempotency-Key": "api-status-idem-001"}),
        json={"status": "BLOCKED", "expected_version": 1, "note": "Different status"},
    )
    assert r_st1_conflict.status_code == 409
    assert r_st1_conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"

    # 9. Concurrent status update race over HTTP on expected_version=2
    def _concurrent_patch(idx: int) -> int:
        resp = client.patch(
            f"/api/v1/tasks/{task_id}/status",
            headers=_auth(
                mgr_eng_tok, **{"Idempotency-Key": f"api-race-status-00{idx}"}
            ),
            json={
                "status": "BLOCKED",
                "expected_version": 2,
                "note": f"Concurrent worker {idx}",
            },
        )
        return resp.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        race_codes = sorted(pool.map(_concurrent_patch, (1, 2)))
    assert race_codes == [200, 409]

    # 12. Unauthorized assignment and cross-department direct user assignment rejected
    r_emp_assign = client.patch(
        f"/api/v1/tasks/{task_id}/assignment",
        headers=_auth(emp_eng_tok),
        json={"assigned_user_id": None, "expected_version": 3},
    )
    assert r_emp_assign.status_code == 403
    assert r_emp_assign.json()["error"]["code"] == "INSUFFICIENT_ROLE"

    r_cross_user = client.patch(
        f"/api/v1/tasks/{task_id}/assignment",
        headers=_auth(mgr_eng_tok),
        json={
            "target_department_id": str(seeded_world.dept_fin.id),
            "assigned_user_id": str(seeded_world.employee_fin.id),
            "expected_version": 3,
            "reason": "Illegal direct cross-department user assignment",
        },
    )
    assert r_cross_user.status_code == 403
    assert r_cross_user.json()["error"]["code"] == "SCOPE_FORBIDDEN"

    # Handoff without reason rejected with 422
    r_no_reason = client.patch(
        f"/api/v1/tasks/{task_id}/assignment",
        headers=_auth(mgr_eng_tok),
        json={
            "target_department_id": str(seeded_world.dept_fin.id),
            "expected_version": 3,
        },
    )
    assert r_no_reason.status_code == 422

    # 13. Authorized handoff to Finance queue (v3 -> v4) + idempotent replay after transfer
    handoff_body = {
        "target_department_id": str(seeded_world.dept_fin.id),
        "assigned_user_id": None,
        "assigned_role": "finance_officer",
        "expected_version": 3,
        "reason": "Handing off to finance queue for compliance sign-off.",
    }
    r_ho = client.patch(
        f"/api/v1/tasks/{task_id}/assignment",
        headers=_auth(mgr_eng_tok, **{"Idempotency-Key": "api-handoff-idem-001"}),
        json=handoff_body,
    )
    assert r_ho.status_code == 200, r_ho.text
    assert r_ho.json()["version"] == 4
    assert r_ho.json()["origin_department_id"] == str(seeded_world.dept_eng.id)
    assert r_ho.json()["assigned_department_id"] == str(seeded_world.dept_fin.id)
    assert r_ho.json()["assigned_role"] == "finance_officer"
    assert r_ho.json()["assigned_user_id"] is None

    # Replay same handoff Idempotency-Key AFTER department transfer succeeds cleanly (200)
    r_ho_replay = client.patch(
        f"/api/v1/tasks/{task_id}/assignment",
        headers=_auth(mgr_eng_tok, **{"Idempotency-Key": "api-handoff-idem-001"}),
        json=handoff_body,
    )
    assert r_ho_replay.status_code == 200, r_ho_replay.text
    assert r_ho_replay.json()["version"] == 4

    # Different payload with same handoff key -> 409 IDEMPOTENCY_KEY_CONFLICT
    r_ho_conflict = client.patch(
        f"/api/v1/tasks/{task_id}/assignment",
        headers=_auth(mgr_eng_tok, **{"Idempotency-Key": "api-handoff-idem-001"}),
        json={**handoff_body, "reason": "Mutated handoff reason"},
    )
    assert r_ho_conflict.status_code == 409
    assert r_ho_conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"

    # Finance manager assigns to finance officer within FIN (v4 -> v5)
    r_fin_assign = client.patch(
        f"/api/v1/tasks/{task_id}/assignment",
        headers=_auth(mgr_fin_tok, **{"Idempotency-Key": "api-assign-idem-001"}),
        json={
            "assigned_user_id": str(seeded_world.finance.id),
            "assigned_role": "finance_officer",
            "expected_version": 4,
            "note": "Finance officer sign-off.",
        },
    )
    assert r_fin_assign.status_code == 200, r_fin_assign.text
    assert r_fin_assign.json()["version"] == 5
    assert r_fin_assign.json()["assigned_user_id"] == str(seeded_world.finance.id)

    # Finance officer completes the task (v5 -> v6)
    r_done = client.patch(
        f"/api/v1/tasks/{task_id}/status",
        headers=_auth(fin_tok, **{"Idempotency-Key": "api-complete-idem-001"}),
        json={"status": "COMPLETED", "expected_version": 5, "note": "Verified."},
    )
    assert r_done.status_code == 200, r_done.text
    assert r_done.json()["status"] == "COMPLETED"
    assert r_done.json()["resolution_code"] == "MANUAL_COMPLETED"
    assert r_done.json()["version"] == 6

    # 7. Invalid state transition from terminal COMPLETED -> 409 INVALID_TASK_TRANSITION
    r_invalid = client.patch(
        f"/api/v1/tasks/{task_id}/status",
        headers=_auth(fin_tok),
        json={"status": "OPEN", "expected_version": 6},
    )
    assert r_invalid.status_code == 409
    assert r_invalid.json()["error"]["code"] == "INVALID_TASK_TRANSITION"

    # 17. Audit & event timeline integrity via API and DB
    r_events = client.get(f"/api/v1/tasks/{task_id}/events", headers=_auth(mgr_eng_tok))
    assert r_events.status_code == 200
    events = r_events.json()
    assert [e["event_type"] for e in events] == [
        TaskEventType.TASK_CREATED.value,
        TaskEventType.STATUS_CHANGED.value,
        TaskEventType.STATUS_CHANGED.value,
        TaskEventType.HANDED_OFF.value,
        TaskEventType.ASSIGNED.value,
        TaskEventType.COMPLETED.value,
    ]
    assert all(e["audit_log_id"] is not None for e in events)

    with test_app.state.container.session_factory() as db:
        audit_ids = {uuid.UUID(e["audit_log_id"]) for e in events}
        matched = db.execute(
            select(func.count(AuditLog.id)).where(AuditLog.id.in_(audit_ids))
        ).scalar_one()
        assert matched == len(events)
        assert AuditService.verify_chain(db).valid is True


def test_pagination_filters_error_atomicity_and_openapi_contract(
    test_app: FastAPI,
    client: TestClient,
    seeded_world: SeededTestWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr_tok, _ = login_as(client, seeded_world.manager_eng.email)

    # Create 3 distinct standalone tasks + 1 projected approval task
    past_due = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    t_specs = [
        (
            "Urgent overdue task",
            TaskPriority.URGENT.value,
            str(seeded_world.employee_eng.id),
            past_due,
        ),
        (
            "Low priority manager task",
            TaskPriority.LOW.value,
            str(seeded_world.manager_eng.id),
            None,
        ),
        (
            "High priority queue task",
            TaskPriority.HIGH.value,
            None,
            None,
        ),
    ]
    created_ids: list[str] = []
    for title, prio, assignee, due in t_specs:
        r = client.post(
            "/api/v1/tasks",
            headers=_auth(mgr_tok),
            json={
                "title": title,
                "priority": prio,
                "assigned_department_id": str(seeded_world.dept_eng.id),
                "assigned_user_id": assignee,
                "due_at": due,
            },
        )
        assert r.status_code == 201, r.text
        created_ids.append(str(r.json()["id"]))

    # Move 2nd task to IN_PROGRESS
    r_ip = client.patch(
        f"/api/v1/tasks/{created_ids[1]}/status",
        headers=_auth(mgr_tok),
        json={"status": "IN_PROGRESS", "expected_version": 1},
    )
    assert r_ip.status_code == 200

    approval_task_id, _ = _create_projected_approval_task(client, seeded_world)

    # 15. Verify priority, status, task_type, assigned_user_id, overdue_only, limit & offset
    r_urgent = client.get(
        "/api/v1/tasks", headers=_auth(mgr_tok), params={"priority": "URGENT"}
    )
    assert r_urgent.status_code == 200
    assert [t["id"] for t in r_urgent.json()] == [created_ids[0]]

    r_in_prog = client.get(
        "/api/v1/tasks", headers=_auth(mgr_tok), params={"status": "IN_PROGRESS"}
    )
    assert r_in_prog.status_code == 200
    assert [t["id"] for t in r_in_prog.json()] == [created_ids[1]]

    r_appr = client.get(
        "/api/v1/tasks",
        headers=_auth(mgr_tok),
        params={"task_type": TaskType.PROCUREMENT_APPROVAL.value},
    )
    assert r_appr.status_code == 200
    assert [t["id"] for t in r_appr.json()] == [approval_task_id]

    r_assigned = client.get(
        "/api/v1/tasks",
        headers=_auth(mgr_tok),
        params={"assigned_user_id": str(seeded_world.employee_eng.id)},
    )
    assert r_assigned.status_code == 200
    assert [t["id"] for t in r_assigned.json()] == [created_ids[0]]

    r_overdue = client.get(
        "/api/v1/tasks", headers=_auth(mgr_tok), params={"overdue_only": "true"}
    )
    assert r_overdue.status_code == 200
    assert [t["id"] for t in r_overdue.json()] == [created_ids[0]]

    # Pagination returns non-overlapping full set
    r_all = client.get("/api/v1/tasks", headers=_auth(mgr_tok), params={"limit": 50})
    all_ids = [t["id"] for t in r_all.json()]
    assert len(all_ids) == 4

    r_p1 = client.get(
        "/api/v1/tasks", headers=_auth(mgr_tok), params={"limit": 2, "offset": 0}
    )
    r_p2 = client.get(
        "/api/v1/tasks", headers=_auth(mgr_tok), params={"limit": 2, "offset": 2}
    )
    assert [t["id"] for t in r_p1.json()] + [t["id"] for t in r_p2.json()] == all_ids

    # Invalid pagination bounds -> 422
    assert (
        client.get("/api/v1/tasks", headers=_auth(mgr_tok), params={"limit": 0}).status_code
        == 422
    )
    assert (
        client.get(
            "/api/v1/tasks", headers=_auth(mgr_tok), params={"limit": 201}
        ).status_code
        == 422
    )
    assert (
        client.get(
            "/api/v1/tasks", headers=_auth(mgr_tok), params={"offset": -1}
        ).status_code
        == 422
    )

    # 18. API failure leaves ZERO partial DB writes and leaks ZERO internal details
    with test_app.state.container.session_factory() as db:
        tasks_before = db.execute(select(func.count(OperationalTask.id))).scalar_one()
        events_before = db.execute(select(func.count(OperationalTaskEvent.id))).scalar_one()

    # Domain conflict on mismatched department/assignee -> 409, zero DB writes
    r_mismatch = client.post(
        "/api/v1/tasks",
        headers=_auth(mgr_tok),
        json={
            "title": "Should roll back completely",
            "assigned_department_id": str(seeded_world.dept_eng.id),
            "assigned_user_id": str(seeded_world.employee_fin.id),
        },
    )
    assert r_mismatch.status_code == 409
    assert r_mismatch.json()["error"]["code"] == "ASSIGNEE_DEPARTMENT_MISMATCH"

    # Simulated mid-transaction crash inside AuditService -> 500 safe error, zero partial task row
    def _boom_audit(*args: object, **kwargs: object) -> object:
        raise RuntimeError("sensitive_db_password=super_secret_xyz")

    monkeypatch.setattr(AuditService, "record_in_tx", staticmethod(_boom_audit))
    safe_client = TestClient(test_app, raise_server_exceptions=False)
    r_crash = safe_client.post(
        "/api/v1/tasks",
        headers=_auth(mgr_tok),
        json={
            "title": "Crash after task flush before commit",
            "assigned_department_id": str(seeded_world.dept_eng.id),
        },
    )
    monkeypatch.undo()
    assert r_crash.status_code == 500
    assert r_crash.json()["error"]["code"] == "INTERNAL_ERROR"
    assert "super_secret_xyz" not in r_crash.text
    assert "Traceback" not in r_crash.text

    with test_app.state.container.session_factory() as db:
        assert db.execute(select(func.count(OperationalTask.id))).scalar_one() == tasks_before
        assert (
            db.execute(select(func.count(OperationalTaskEvent.id))).scalar_one()
            == events_before
        )
        assert AuditService.verify_chain(db).valid is True

    # OpenAPI schema validation: all 6 /api/v1/tasks routes + strict additionalProperties: false
    schema = test_app.openapi()
    paths = schema["paths"]
    assert "get" in paths["/api/v1/tasks"]
    assert "post" in paths["/api/v1/tasks"]
    assert "get" in paths["/api/v1/tasks/{task_id}"]
    assert "get" in paths["/api/v1/tasks/{task_id}/events"]
    assert "patch" in paths["/api/v1/tasks/{task_id}/status"]
    assert "patch" in paths["/api/v1/tasks/{task_id}/assignment"]

    # Existing core contracts remain intact in OpenAPI
    assert "/api/v1/requests" in paths
    assert "/api/v1/approvals/pending" in paths
    assert "/api/v1/notifications" in paths

    components = schema["components"]["schemas"]
    for req_schema_name in (
        "OperationalTaskCreateRequest",
        "OperationalTaskStatusUpdateRequest",
        "OperationalTaskAssignmentUpdateRequest",
    ):
        assert components[req_schema_name].get("additionalProperties") is False
