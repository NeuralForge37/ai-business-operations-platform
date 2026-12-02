"""HTTP API & security integration tests for /api/v1/hr (Phase 6 Step 2D)."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from pathlib import Path

import pytest
from app.core.database import run_locked_write_transaction
from app.main import create_app
from app.models.audit import AuditLog
from app.models.department import Department
from app.models.hr import LeaveRequest
from app.models.task import TaskType
from app.models.user import Role, User
from app.services.audit_service import AuditService
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tests.conftest import (
    SeededTestWorld,
    login_as,
    make_test_settings,
    run_alembic_upgrade,
    seed_world,
)

_TRUSTED_ORIGIN = "http://localhost:5173"


def _auth(token: str, **extra: str) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}", "Origin": _TRUSTED_ORIGIN}
    headers.update(extra)
    return headers


def _create_hr_officer(app: FastAPI, world: SeededTestWorld) -> User:
    container = app.state.container
    pw_hash = container.password_service.hash_password(world.password)

    def _seed(tx_db: Session) -> User:
        dept_hr = Department(code="HR", name="Human Resources", cost_center="CC-400")
        tx_db.add(dept_hr)
        tx_db.flush()
        hr_user = User(
            id=uuid.uuid4(),
            email="hr.api@corp-test.example",
            full_name="HR API Officer",
            password_hash=pw_hash,
            role=Role.HR_OFFICER.value,
            department_id=dept_hr.id,
            is_active=True,
            token_version=1,
        )
        tx_db.add(hr_user)
        tx_db.flush()
        return hr_user

    return run_locked_write_transaction(container.engine, _seed)


def _assert_hr_security_headers(resp_headers: dict[str, str] | object) -> None:
    # Works with httpx.Headers (case-insensitive mapping)
    headers = resp_headers
    assert headers["cache-control"] == "private, no-store"  # type: ignore[index]
    assert headers["x-content-type-options"] == "nosniff"  # type: ignore[index]
    assert headers["x-frame-options"] == "DENY"  # type: ignore[index]
    assert headers["referrer-policy"] == "no-referrer"  # type: ignore[index]
    assert headers["x-correlation-id"]  # type: ignore[index]


def test_hr_api_requires_auth_blocks_admin_and_enforces_csrf_origin_and_content_type(
    test_app: FastAPI,
    client: TestClient,
    seeded_world: SeededTestWorld,
) -> None:
    hr_user = _create_hr_officer(test_app, seeded_world)
    fake_id = str(uuid.uuid4())

    # 1. Every /api/v1/hr endpoint MUST require authentication (401 AUTH_REQUIRED + no-store)
    unauth_calls = [
        client.get("/api/v1/hr/employees"),
        client.post("/api/v1/hr/employees", json={}),
        client.get("/api/v1/hr/employees/me"),
        client.get(f"/api/v1/hr/employees/{fake_id}"),
        client.patch(f"/api/v1/hr/employees/{fake_id}", json={}),
        client.get("/api/v1/hr/work-calendars"),
        client.post("/api/v1/hr/work-calendars", json={}),
        client.get("/api/v1/hr/work-calendars/TR_STD"),
        client.patch("/api/v1/hr/work-calendars/TR_STD", json={}),
        client.get("/api/v1/hr/holidays", params={"calendar_code": "TR_STD"}),
        client.post("/api/v1/hr/holidays", json={}),
        client.patch(f"/api/v1/hr/holidays/{fake_id}", json={}),
        client.get("/api/v1/hr/leave-types"),
        client.post("/api/v1/hr/leave-types", json={}),
        client.get(f"/api/v1/hr/leave-types/{fake_id}"),
        client.patch(f"/api/v1/hr/leave-types/{fake_id}", json={}),
        client.get("/api/v1/hr/leave-policies"),
        client.post("/api/v1/hr/leave-policies", json={}),
        client.post("/api/v1/hr/leave-policies/POL1/versions", json={}),
        client.post(f"/api/v1/hr/leave-policies/{fake_id}/deactivate", json={}),
        client.post("/api/v1/hr/previews/working-days", json={}),
        client.post("/api/v1/hr/previews/entitlement", json={}),
        client.get("/api/v1/hr/balances"),
        client.get("/api/v1/hr/balances/me"),
        client.post("/api/v1/hr/balances/accrue", json={}),
        client.get(f"/api/v1/hr/balances/{fake_id}"),
        client.get(f"/api/v1/hr/balances/{fake_id}/ledger"),
        client.post(f"/api/v1/hr/balances/{fake_id}/adjust", json={}),
        client.get("/api/v1/hr/leave-requests"),
        client.post("/api/v1/hr/leave-requests", json={}),
        client.get("/api/v1/hr/leave-requests/pending-approvals"),
        client.get(f"/api/v1/hr/leave-requests/{fake_id}"),
        client.patch(f"/api/v1/hr/leave-requests/{fake_id}", json={}),
        client.post(f"/api/v1/hr/leave-requests/{fake_id}/submit", json={}),
        client.post(f"/api/v1/hr/leave-requests/{fake_id}/decide", json={}),
        client.post(f"/api/v1/hr/leave-requests/{fake_id}/cancel", json={}),
        client.get(f"/api/v1/hr/leave-requests/{fake_id}/events"),
    ]
    assert len(unauth_calls) == 37
    for resp in unauth_calls:
        assert resp.status_code == 401, resp.text
        assert resp.json()["error"]["code"] == "AUTH_REQUIRED"
        _assert_hr_security_headers(resp.headers)

    # 2. system_admin strictly barred from HR domain (403 ADMIN_HR_ACCESS_PROHIBITED)
    admin_tok, _ = login_as(client, seeded_world.admin.email)
    admin_calls = [
        client.get("/api/v1/hr/employees", headers=_auth(admin_tok)),
        client.get("/api/v1/hr/employees/me", headers=_auth(admin_tok)),
        client.get(
            f"/api/v1/hr/employees/{seeded_world.employee_eng.id}",
            headers=_auth(admin_tok),
        ),
        client.get("/api/v1/hr/work-calendars", headers=_auth(admin_tok)),
        client.get("/api/v1/hr/leave-types", headers=_auth(admin_tok)),
        client.get("/api/v1/hr/leave-policies", headers=_auth(admin_tok)),
        client.get("/api/v1/hr/balances", headers=_auth(admin_tok)),
        client.get("/api/v1/hr/balances/me", headers=_auth(admin_tok)),
        client.get("/api/v1/hr/leave-requests", headers=_auth(admin_tok)),
        client.get("/api/v1/hr/leave-requests/pending-approvals", headers=_auth(admin_tok)),
        client.post(
            "/api/v1/hr/work-calendars",
            headers=_auth(admin_tok),
            json={"code": "ADM_CAL", "name": "Blocked", "weekend_days": [5, 6]},
        ),
    ]
    for resp in admin_calls:
        assert resp.status_code == 403, resp.text
        assert resp.json()["error"]["code"] == "ADMIN_HR_ACCESS_PROHIBITED"
        _assert_hr_security_headers(resp.headers)

    # 3. CSRF Origin allowlist & Content-Type enforcement on mutating HR endpoints
    hr_tok, _ = login_as(client, hr_user.email)
    r_bad_origin = client.post(
        "/api/v1/hr/work-calendars",
        headers={
            "Authorization": f"Bearer {hr_tok}",
            "Origin": "https://attacker.invalid",
        },
        json={"code": "EVIL_CAL", "name": "Bad Origin", "weekend_days": [5, 6]},
    )
    assert r_bad_origin.status_code == 403
    assert r_bad_origin.json()["error"]["code"] == "CSRF_ORIGIN_FORBIDDEN"
    _assert_hr_security_headers(r_bad_origin.headers)

    r_bad_ct = client.post(
        "/api/v1/hr/work-calendars",
        headers={
            "Authorization": f"Bearer {hr_tok}",
            "Origin": _TRUSTED_ORIGIN,
            "Content-Type": "text/plain",
        },
        content='{"code":"PLAIN_CAL","name":"Plain","weekend_days":[5,6]}',
    )
    assert r_bad_ct.status_code == 422
    assert r_bad_ct.json()["error"]["code"] == "INVALID_CONTENT_TYPE"
    _assert_hr_security_headers(r_bad_ct.headers)


def test_hr_api_rbac_idor_redaction_and_hr_officer_cross_module_isolation(
    test_app: FastAPI,
    client: TestClient,
    seeded_world: SeededTestWorld,
) -> None:
    hr_user = _create_hr_officer(test_app, seeded_world)
    hr_tok, _ = login_as(client, hr_user.email)
    emp_eng_tok, _ = login_as(client, seeded_world.employee_eng.email)
    emp_fin_tok, _ = login_as(client, seeded_world.employee_fin.email)
    mgr_eng_tok, _ = login_as(client, seeded_world.manager_eng.email)
    mgr_fin_tok, _ = login_as(client, seeded_world.manager_fin.email)
    proc_tok, _ = login_as(client, seeded_world.procurement.email)
    fin_tok, _ = login_as(client, seeded_world.finance.email)

    # hr_officer creates work calendar & profiles for emp_eng, emp_fin, mgr_eng, proc, fin
    r_cal = client.post(
        "/api/v1/hr/work-calendars",
        headers=_auth(hr_tok),
        json={
            "code": "TR_STD",
            "name": "Standard Mon-Fri",
            "weekend_days": [5, 6],
            "is_default": True,
        },
    )
    assert r_cal.status_code == 201, r_cal.text
    _assert_hr_security_headers(r_cal.headers)

    # Non-hr roles CANNOT create calendars, profiles, leave types, or policies (403)
    for non_hr_tok in (emp_eng_tok, mgr_eng_tok, proc_tok, fin_tok):
        r_forb = client.post(
            "/api/v1/hr/work-calendars",
            headers=_auth(non_hr_tok),
            json={"code": "UNAUTH", "name": "Blocked", "weekend_days": [5, 6]},
        )
        assert r_forb.status_code == 403
        assert r_forb.json()["error"]["code"] == "INSUFFICIENT_ROLE"

    for uid, num, mgr_id, title in (
        (seeded_world.manager_eng.id, "EMP-100", None, "Eng Manager"),
        (
            seeded_world.employee_eng.id,
            "EMP-101",
            str(seeded_world.manager_eng.id),
            "Software Engineer",
        ),
        (
            seeded_world.employee_fin.id,
            "EMP-102",
            str(seeded_world.manager_fin.id),
            "Financial Analyst",
        ),
        (seeded_world.procurement.id, "EMP-103", None, "Procurement Officer"),
        (seeded_world.finance.id, "EMP-104", None, "Finance Officer"),
    ):
        r_p = client.post(
            "/api/v1/hr/employees",
            headers=_auth(hr_tok),
            json={
                "user_id": str(uid),
                "employee_number": num,
                "manager_user_id": mgr_id,
                "calendar_code": "TR_STD",
                "job_title": title,
                "hire_date": "2023-01-15",
            },
        )
        assert r_p.status_code == 201, r_p.text
        _assert_hr_security_headers(r_p.headers)

    # Employee reads own profile (sees hire_date), denied on colleagues & unknown UUID (IDOR)
    r_me = client.get("/api/v1/hr/employees/me", headers=_auth(emp_eng_tok))
    assert r_me.status_code == 200
    assert r_me.json()["employee_number"] == "EMP-101"
    assert r_me.json()["hire_date"] == "2023-01-15"
    assert r_me.json()["is_restricted_view"] is False
    _assert_hr_security_headers(r_me.headers)

    for forbidden_uid in (
        str(seeded_world.employee_fin.id),
        str(seeded_world.manager_eng.id),
        str(uuid.uuid4()),
    ):
        r_idor = client.get(
            f"/api/v1/hr/employees/{forbidden_uid}", headers=_auth(emp_eng_tok)
        )
        assert r_idor.status_code == 403
        assert r_idor.json()["error"]["code"] == "SCOPE_FORBIDDEN"

    # Employee cannot modify own profile via PATCH
    r_self_patch = client.patch(
        f"/api/v1/hr/employees/{seeded_world.employee_eng.id}",
        headers=_auth(emp_eng_tok),
        json={"expected_version": 1, "job_title": "CEO", "reason": "Self promote"},
    )
    assert r_self_patch.status_code == 403

    # Manager sees own unredacted, same-dept employee REDACTED, denied on other dept
    r_mgr_sub = client.get(
        f"/api/v1/hr/employees/{seeded_world.employee_eng.id}",
        headers=_auth(mgr_eng_tok),
    )
    assert r_mgr_sub.status_code == 200
    assert r_mgr_sub.json()["hire_date"] is None
    assert r_mgr_sub.json()["termination_date"] is None
    assert r_mgr_sub.json()["is_restricted_view"] is True

    r_mgr_cross = client.get(
        f"/api/v1/hr/employees/{seeded_world.employee_fin.id}",
        headers=_auth(mgr_eng_tok),
    )
    assert r_mgr_cross.status_code == 403
    assert r_mgr_cross.json()["error"]["code"] == "SCOPE_FORBIDDEN"

    r_mgr_dept_bypass = client.get(
        "/api/v1/hr/employees",
        headers=_auth(mgr_eng_tok),
        params={"department_id": str(seeded_world.dept_fin.id)},
    )
    assert r_mgr_dept_bypass.status_code == 403

    # Procurement & finance officers: self-only on HR
    assert (
        client.get("/api/v1/hr/employees/me", headers=_auth(proc_tok)).status_code == 200
    )
    assert (
        client.get(
            f"/api/v1/hr/employees/{seeded_world.employee_eng.id}",
            headers=_auth(proc_tok),
        ).status_code
        == 403
    )
    assert (
        client.get(
            f"/api/v1/hr/employees/{seeded_world.employee_fin.id}",
            headers=_auth(fin_tok),
        ).status_code
        == 403
    )

    # hr_officer strictly isolated from procurement, finance, budgets, vendors, approvals, audit
    for resp in (
        client.get("/api/v1/budgets", headers=_auth(hr_tok)),
        client.post(
            "/api/v1/vendors",
            headers=_auth(hr_tok),
            json={"name": "Blocked Vendor", "tax_id": "1234567890", "status": "APPROVED"},
        ),
        client.post(
            "/api/v1/requests",
            headers=_auth(hr_tok),
            json={
                "title": "Blocked PR",
                "description": "HR cannot create PR",
                "category": "IT",
                "currency": "TRY",
                "declared_amount": "1000.00",
                "fiscal_year": 2026,
                "fiscal_quarter": 1,
                "items": [
                    {
                        "description": "Item",
                        "quantity": "1",
                        "unit": "unit",
                        "unit_price": "1000.00",
                        "tax_rate": "0.0000",
                    }
                ],
            },
        ),
        client.get("/api/v1/approvals/pending", headers=_auth(hr_tok)),
        client.get("/api/v1/audit/logs", headers=_auth(hr_tok)),
        client.get("/api/v1/users", headers=_auth(hr_tok)),
        client.get("/api/v1/departments", headers=_auth(hr_tok)),
    ):
        assert resp.status_code == 403, f"Expected 403, got {resp.status_code}: {resp.text}"

    # Verify strict extra="forbid" & float rejection via HTTP -> 422 VALIDATION_ERROR
    r_extra = client.post(
        "/api/v1/hr/employees",
        headers=_auth(hr_tok),
        json={
            "user_id": str(seeded_world.manager_fin.id),
            "employee_number": "EMP-BAD",
            "calendar_code": "TR_STD",
            "job_title": "Fin Mgr",
            "hire_date": "2023-01-01",
            "salary": "99999",
        },
    )
    assert r_extra.status_code == 422
    assert r_extra.json()["error"]["code"] == "VALIDATION_ERROR"

    r_flt = client.post(
        "/api/v1/hr/holidays",
        headers=_auth(hr_tok),
        json={
            "calendar_code": "TR_STD",
            "holiday_date": "2026-05-01",
            "name": "Labor Day",
            "day_fraction": 0.5,
        },
    )
    assert r_flt.status_code == 422
    assert r_flt.json()["error"]["code"] == "VALIDATION_ERROR"

    # Suppress unused variable lint for emp_fin_tok / mgr_fin_tok by testing negative scope
    assert (
        client.get("/api/v1/hr/employees", headers=_auth(emp_fin_tok)).json()[0][
            "user_id"
        ]
        == str(seeded_world.employee_fin.id)
    )
    assert (
        client.get(
            f"/api/v1/hr/employees/{seeded_world.employee_eng.id}",
            headers=_auth(mgr_fin_tok),
        ).status_code
        == 403
    )


def test_hr_api_end_to_end_leave_workflow_tasks_notifications_ledger_and_cancel(
    test_app: FastAPI,
    client: TestClient,
    seeded_world: SeededTestWorld,
) -> None:
    hr_user = _create_hr_officer(test_app, seeded_world)
    hr_tok, _ = login_as(client, hr_user.email)
    emp_tok, _ = login_as(client, seeded_world.employee_eng.email)
    emp_fin_tok, _ = login_as(client, seeded_world.employee_fin.email)
    mgr_tok, _ = login_as(client, seeded_world.manager_eng.email)
    mgr_fin_tok, _ = login_as(client, seeded_world.manager_fin.email)

    # 1. Setup calendar, holiday, 2-step leave type, versioned policy v1->v2, profiles, accrual
    assert (
        client.post(
            "/api/v1/hr/work-calendars",
            headers=_auth(hr_tok),
            json={"code": "TR_STD", "name": "Standard", "weekend_days": [5, 6], "is_default": True},
        ).status_code
        == 201
    )
    # Pick a guaranteed future Monday..Wednesday window in the next calendar year
    next_year = date.today().year + 1
    probe = date(next_year, 6, 1)
    start_monday = probe + timedelta(days=(7 - probe.weekday()) % 7)
    end_wednesday = start_monday + timedelta(days=2)
    holiday_tuesday = start_monday + timedelta(days=1)

    assert (
        client.post(
            "/api/v1/hr/holidays",
            headers=_auth(hr_tok),
            json={
                "calendar_code": "TR_STD",
                "holiday_date": holiday_tuesday.isoformat(),
                "name": "Midweek Holiday",
                "day_fraction": "1.00",
            },
        ).status_code
        == 201
    )

    r_lt = client.post(
        "/api/v1/hr/leave-types",
        headers=_auth(hr_tok),
        json={
            "code": "ANNUAL",
            "name_tr": "Yıllık İzin",
            "name_en": "Annual Leave",
            "deducts_from_balance": True,
            "requires_second_approval": True,
            "second_approval_role": "hr_officer",
            "allow_half_day": True,
        },
    )
    assert r_lt.status_code == 201, r_lt.text
    lt_id = r_lt.json()["id"]

    r_p1 = client.post(
        "/api/v1/hr/leave-policies",
        headers=_auth(hr_tok),
        json={
            "policy_code": "ANNUAL_STD",
            "leave_type_id": lt_id,
            "min_tenure_months": 0,
            "annual_entitlement_days": "14.00",
            "carryover_cap_days": "5.00",
            "accrual_mode": "ANNUAL_GRANT",
            "effective_from": f"{next_year - 1}-01-01",
            "reason": "Initial policy v1",
        },
    )
    assert r_p1.status_code == 201
    r_p2 = client.post(
        "/api/v1/hr/leave-policies/ANNUAL_STD/versions",
        headers=_auth(hr_tok),
        json={
            "min_tenure_months": 0,
            "annual_entitlement_days": "16.00",
            "carryover_cap_days": "5.00",
            "accrual_mode": "ANNUAL_GRANT",
            "effective_from": f"{next_year}-01-01",
            "reason": "Upgrade annual leave to 16 days",
        },
    )
    assert r_p2.status_code == 201
    assert r_p2.json()["version"] == 2

    assert (
        client.post(
            "/api/v1/hr/employees",
            headers=_auth(hr_tok),
            json={
                "user_id": str(seeded_world.employee_eng.id),
                "employee_number": "EMP-WF1",
                "manager_user_id": str(seeded_world.manager_eng.id),
                "calendar_code": "TR_STD",
                "job_title": "Engineer",
                "hire_date": f"{next_year - 2}-01-10",
            },
        ).status_code
        == 201
    )

    # Preview working days & entitlement via HTTP
    r_prev_wd = client.post(
        "/api/v1/hr/previews/working-days",
        headers=_auth(emp_tok),
        json={
            "calendar_code": "TR_STD",
            "start_date": start_monday.isoformat(),
            "end_date": end_wednesday.isoformat(),
            "leave_type_id": lt_id,
        },
    )
    assert r_prev_wd.status_code == 200
    assert r_prev_wd.json()["requested_days"] == "2.00"
    _assert_hr_security_headers(r_prev_wd.headers)

    r_prev_ent = client.post(
        "/api/v1/hr/previews/entitlement",
        headers=_auth(emp_tok),
        json={
            "employee_user_id": str(seeded_world.employee_eng.id),
            "leave_type_id": lt_id,
            "as_of_date": f"{next_year}-03-01",
        },
    )
    assert r_prev_ent.status_code == 200
    assert r_prev_ent.json()["entitled_days"] == "16.00"
    assert r_prev_ent.json()["matched_policy_version"] == 2

    # Run accrual & manual balance adjustment
    r_acc = client.post(
        "/api/v1/hr/balances/accrue",
        headers=_auth(hr_tok, **{"Idempotency-Key": "http-accrual-0001"}),
        json={
            "employee_user_id": str(seeded_world.employee_eng.id),
            "leave_type_id": lt_id,
            "accrual_year": next_year,
            "as_of_date": f"{next_year}-03-01",
            "reason": "Annual entitlement grant",
        },
    )
    assert r_acc.status_code == 201, r_acc.text
    bal_id = r_acc.json()["id"]
    assert r_acc.json()["available_days"] == "16.00"

    r_adj = client.post(
        f"/api/v1/hr/balances/{bal_id}/adjust",
        headers=_auth(hr_tok, **{"Idempotency-Key": "http-adjust-0001"}),
        json={"expected_version": 1, "delta_days": "1.00", "reason": "Verified bonus day"},
    )
    assert r_adj.status_code == 200
    assert r_adj.json()["available_days"] == "17.00"

    # Ledger RBAC: owner & hr_officer allowed; manager & other employee denied (403)
    assert (
        client.get(f"/api/v1/hr/balances/{bal_id}/ledger", headers=_auth(emp_tok)).status_code
        == 200
    )
    assert (
        client.get(f"/api/v1/hr/balances/{bal_id}/ledger", headers=_auth(hr_tok)).status_code
        == 200
    )
    assert (
        client.get(f"/api/v1/hr/balances/{bal_id}/ledger", headers=_auth(mgr_tok)).status_code
        == 403
    )
    assert (
        client.get(
            f"/api/v1/hr/balances/{bal_id}/ledger", headers=_auth(emp_fin_tok)
        ).status_code
        == 403
    )

    # 2. Employee creates DRAFT, edits, submits via HTTP with Idempotency-Key
    secret_reason = "Private family medical visit not for audit logs"
    r_create = client.post(
        "/api/v1/hr/leave-requests",
        headers=_auth(emp_tok, **{"Idempotency-Key": "http-lr-create-01"}),
        json={
            "leave_type_id": lt_id,
            "start_date": start_monday.isoformat(),
            "end_date": end_wednesday.isoformat(),
            "reason": secret_reason,
        },
    )
    assert r_create.status_code == 201, r_create.text
    lr_id = r_create.json()["id"]
    assert r_create.json()["status"] == "DRAFT"
    assert r_create.json()["requested_days"] == "2.00"

    r_sub = client.post(
        f"/api/v1/hr/leave-requests/{lr_id}/submit",
        headers=_auth(emp_tok, **{"Idempotency-Key": "http-lr-submit-01"}),
        json={"expected_version": 1},
    )
    assert r_sub.status_code == 200, r_sub.text
    assert r_sub.json()["status"] == "PENDING_MANAGER"

    # Manager sees pending approval + LEAVE_APPROVAL task on /api/v1/tasks (locked to 409 manual)
    r_mgr_q = client.get(
        "/api/v1/hr/leave-requests/pending-approvals", headers=_auth(mgr_tok)
    )
    assert r_mgr_q.status_code == 200
    assert [x["id"] for x in r_mgr_q.json()] == [lr_id]

    r_mgr_tasks = client.get(
        "/api/v1/tasks",
        headers=_auth(mgr_tok),
        params={"task_type": TaskType.LEAVE_APPROVAL.value},
    )
    assert r_mgr_tasks.status_code == 200
    assert len(r_mgr_tasks.json()) == 1
    leave_task_id = r_mgr_tasks.json()[0]["id"]
    assert secret_reason not in r_mgr_tasks.json()[0]["description"]

    r_mut_task = client.patch(
        f"/api/v1/tasks/{leave_task_id}/status",
        headers=_auth(mgr_tok),
        json={"status": "COMPLETED", "expected_version": 1},
    )
    assert r_mut_task.status_code == 409
    assert r_mut_task.json()["error"]["code"] == "APPROVAL_TASK_SYSTEM_MANAGED"

    # Out-of-scope actors cannot read leave request or its approval events
    for other_tok in (emp_fin_tok, mgr_fin_tok):
        assert (
            client.get(
                f"/api/v1/hr/leave-requests/{lr_id}", headers=_auth(other_tok)
            ).status_code
            == 403
        )
        assert (
            client.get(
                f"/api/v1/hr/leave-requests/{lr_id}/events", headers=_auth(other_tok)
            ).status_code
            == 403
        )

    # Step 1 Manager Approve -> PENDING_HR; Step 2 HR Approve -> APPROVED
    r_dec1 = client.post(
        f"/api/v1/hr/leave-requests/{lr_id}/decide",
        headers=_auth(mgr_tok, **{"Idempotency-Key": "http-lr-dec1-0001"}),
        json={"decision": "APPROVE", "expected_version": 2},
    )
    assert r_dec1.status_code == 200
    assert r_dec1.json()["status"] == "PENDING_HR"

    r_hr_q = client.get(
        "/api/v1/hr/leave-requests/pending-approvals", headers=_auth(hr_tok)
    )
    assert [x["id"] for x in r_hr_q.json()] == [lr_id]

    r_dec2 = client.post(
        f"/api/v1/hr/leave-requests/{lr_id}/decide",
        headers=_auth(hr_tok, **{"Idempotency-Key": "http-lr-dec2-0001"}),
        json={"decision": "APPROVE", "expected_version": 3},
    )
    assert r_dec2.status_code == 200
    assert r_dec2.json()["status"] == "APPROVED"

    # Check approval history & balance committed (17.00 -> 15.00 available, 2.00 used)
    r_evts = client.get(
        f"/api/v1/hr/leave-requests/{lr_id}/events", headers=_auth(emp_tok)
    )
    assert r_evts.status_code == 200
    assert [e["event_type"] for e in r_evts.json()] == [
        "CREATED",
        "SUBMITTED",
        "MANAGER_APPROVED",
        "HR_APPROVED",
    ]

    r_bal_me = client.get("/api/v1/hr/balances/me", headers=_auth(emp_tok))
    assert r_bal_me.status_code == 200
    assert r_bal_me.json()[0]["used_days"] == "2.00"
    assert r_bal_me.json()[0]["available_days"] == "15.00"

    # Employee cancels future APPROVED leave -> automatic REFUND_USED back to 17.00
    r_cancel = client.post(
        f"/api/v1/hr/leave-requests/{lr_id}/cancel",
        headers=_auth(emp_tok, **{"Idempotency-Key": "http-lr-canc-0001"}),
        json={"expected_version": 4, "reason": "Plans changed well in advance"},
    )
    assert r_cancel.status_code == 200
    assert r_cancel.json()["balance_refunded"] is True
    assert r_cancel.json()["balance_refunded_days"] == "2.00"
    assert r_cancel.json()["leave_request"]["status"] == "CANCELLED"

    # Verify ZERO private reason text leaked into audit logs and chain is valid
    with test_app.state.container.session_factory() as db:
        assert AuditService.verify_chain(db).valid is True
        for entry in db.execute(select(AuditLog)).scalars().all():
            assert secret_reason not in entry.payload_json


def test_hr_api_rate_limit_crash_atomicity_and_openapi_additional_properties(
    test_app: FastAPI,
    client: TestClient,
    seeded_world: SeededTestWorld,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hr_user = _create_hr_officer(test_app, seeded_world)
    hr_tok, _ = login_as(client, hr_user.email)
    emp_tok, _ = login_as(client, seeded_world.employee_eng.email)

    # Setup minimal calendar, leave type, and employee profile for crash rollback check
    assert (
        client.post(
            "/api/v1/hr/work-calendars",
            headers=_auth(hr_tok),
            json={"code": "TR_STD", "name": "Standard", "weekend_days": [5, 6], "is_default": True},
        ).status_code
        == 201
    )
    r_lt = client.post(
        "/api/v1/hr/leave-types",
        headers=_auth(hr_tok),
        json={"code": "ANNUAL", "name_tr": "Yıllık", "name_en": "Annual"},
    )
    lt_id = r_lt.json()["id"]
    assert (
        client.post(
            "/api/v1/hr/employees",
            headers=_auth(hr_tok),
            json={
                "user_id": str(seeded_world.employee_eng.id),
                "employee_number": "EMP-RB1",
                "calendar_code": "TR_STD",
                "job_title": "Engineer",
                "hire_date": "2023-01-01",
            },
        ).status_code
        == 201
    )

    # 1. Crash mid-tx inside AuditService -> 500 safe error, zero traceback, zero partial row
    with test_app.state.container.session_factory() as db:
        lr_before = db.execute(select(func.count(LeaveRequest.id))).scalar_one()

    def _boom_audit(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("sql_internal_secret=do_not_expose_999")

    monkeypatch.setattr(AuditService, "record_in_tx", staticmethod(_boom_audit))
    safe_client = TestClient(test_app, raise_server_exceptions=False)
    r_crash = safe_client.post(
        "/api/v1/hr/leave-requests",
        headers=_auth(emp_tok),
        json={
            "leave_type_id": lt_id,
            "start_date": "2027-07-05",
            "end_date": "2027-07-06",
            "reason": "Should rollback cleanly",
        },
    )
    monkeypatch.undo()
    assert r_crash.status_code == 500
    assert r_crash.json()["error"]["code"] == "INTERNAL_ERROR"
    assert "do_not_expose_999" not in r_crash.text
    assert "Traceback" not in r_crash.text
    _assert_hr_security_headers(r_crash.headers)

    with test_app.state.container.session_factory() as db:
        assert db.execute(select(func.count(LeaveRequest.id))).scalar_one() == lr_before
        assert AuditService.verify_chain(db).valid is True

    # 2. Rate limiting on /api/v1/hr returns 429 + Retry-After + Cache-Control: private, no-store
    rl_db_file = tmp_path / "hr_ratelimit.db"
    rl_db_url = f"sqlite:///{rl_db_file.as_posix()}"
    run_alembic_upgrade(rl_db_url)
    rl_app = create_app(
        make_test_settings(
            rl_db_url,
            rate_limit_api=3,
            upload_storage_dir=str(tmp_path / "rl_uploads"),
        )
    )
    try:
        rl_world = seed_world(rl_app)
        with TestClient(rl_app) as rl_client:
            tok, _ = login_as(rl_client, rl_world.employee_eng.email)
            # Login counted as 1; next 2 calls allowed; 4th triggers 429
            _ = rl_client.get("/api/v1/hr/work-calendars", headers=_auth(tok))
            _ = rl_client.get("/api/v1/hr/work-calendars", headers=_auth(tok))
            r_429 = rl_client.get("/api/v1/hr/work-calendars", headers=_auth(tok))
            assert r_429.status_code == 429
            assert r_429.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
            assert "retry-after" in r_429.headers
            _assert_hr_security_headers(r_429.headers)
    finally:
        rl_app.state.container.engine.dispose()

    # 3. OpenAPI validation: all /api/v1/hr routes + additionalProperties: false on closed DTOs
    schema = test_app.openapi()
    paths = schema["paths"]
    expected_hr_paths = (
        "/api/v1/hr/employees",
        "/api/v1/hr/employees/me",
        "/api/v1/hr/employees/{user_id}",
        "/api/v1/hr/work-calendars",
        "/api/v1/hr/work-calendars/{code}",
        "/api/v1/hr/holidays",
        "/api/v1/hr/holidays/{holiday_id}",
        "/api/v1/hr/leave-types",
        "/api/v1/hr/leave-types/{leave_type_id}",
        "/api/v1/hr/leave-policies",
        "/api/v1/hr/leave-policies/{policy_code}/versions",
        "/api/v1/hr/leave-policies/{policy_id}/deactivate",
        "/api/v1/hr/previews/working-days",
        "/api/v1/hr/previews/entitlement",
        "/api/v1/hr/balances",
        "/api/v1/hr/balances/me",
        "/api/v1/hr/balances/accrue",
        "/api/v1/hr/balances/{balance_id}",
        "/api/v1/hr/balances/{balance_id}/ledger",
        "/api/v1/hr/balances/{balance_id}/adjust",
        "/api/v1/hr/leave-requests",
        "/api/v1/hr/leave-requests/pending-approvals",
        "/api/v1/hr/leave-requests/{leave_request_id}",
        "/api/v1/hr/leave-requests/{leave_request_id}/submit",
        "/api/v1/hr/leave-requests/{leave_request_id}/decide",
        "/api/v1/hr/leave-requests/{leave_request_id}/cancel",
        "/api/v1/hr/leave-requests/{leave_request_id}/events",
    )
    for path in expected_hr_paths:
        assert path in paths, f"Missing HR route in OpenAPI: {path}"

    # Existing core contracts remain intact
    for core_path in (
        "/api/v1/requests",
        "/api/v1/approvals/pending",
        "/api/v1/tasks",
        "/api/v1/notifications",
        "/api/v1/budgets",
    ):
        assert core_path in paths

    components = schema["components"]["schemas"]
    closed_input_dtos = (
        "WorkCalendarCreateRequest",
        "WorkCalendarUpdateRequest",
        "PublicHolidayCreateRequest",
        "PublicHolidayUpdateRequest",
        "WorkingDayPreviewRequest",
        "EmployeeProfileCreateRequest",
        "EmployeeProfileUpdateRequest",
        "LeaveTypeCreateRequest",
        "LeaveTypeUpdateRequest",
        "LeavePolicyCreateRequest",
        "LeavePolicyNewVersionRequest",
        "LeavePolicyDeactivateRequest",
        "LeaveEntitlementPreviewRequest",
        "LeaveAccrualRunRequest",
        "LeaveBalanceAdjustRequest",
        "LeaveRequestCreateRequest",
        "LeaveRequestUpdateRequest",
        "LeaveRequestSubmitRequest",
        "LeaveRequestDecisionRequest",
        "LeaveRequestCancelRequest",
    )
    for dto_name in closed_input_dtos:
        assert dto_name in components, f"Missing HR schema in OpenAPI: {dto_name}"
        assert components[dto_name].get("additionalProperties") is False, (
            f"Expected additionalProperties: false on {dto_name}"
        )
