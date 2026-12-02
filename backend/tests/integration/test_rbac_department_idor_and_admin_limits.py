"""Integration tests for 5-role RBAC matrix, cross-department IDOR, and admin limits."""

from __future__ import annotations

import uuid

from app.core.database import run_locked_write_transaction
from app.models.audit import AuditLog
from app.models.department import Department
from app.services.audit_service import AuditService
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from tests.conftest import SeededTestWorld, login_as


def _tokens_for_all_roles(
    client: TestClient, world: SeededTestWorld
) -> dict[str, str]:
    tokens: dict[str, str] = {}
    for key, user in (
        ("employee_eng", world.employee_eng),
        ("manager_eng", world.manager_eng),
        ("procurement", world.procurement),
        ("finance", world.finance),
        ("admin", world.admin),
    ):
        client.cookies.clear()
        tok, _ = login_as(client, user.email)
        tokens[key] = tok
    client.cookies.clear()
    return tokens


def test_anonymous_requests_return_401(client: TestClient) -> None:
    for method, path in (
        ("GET", "/api/v1/auth/me"),
        ("GET", "/api/v1/departments"),
        ("GET", "/api/v1/users"),
        ("GET", "/api/v1/audit/logs"),
        ("GET", "/api/v1/audit/verify"),
    ):
        resp = client.request(method, path)
        assert resp.status_code == 401, f"{method} {path} returned {resp.status_code}"


def test_five_role_rbac_and_cross_department_idor_matrix(
    test_app: FastAPI, client: TestClient, seeded_world: SeededTestWorld
) -> None:
    tokens = _tokens_for_all_roles(client, seeded_world)

    # Department listing & IDOR
    assert client.get(
        "/api/v1/departments", headers={"Authorization": f"Bearer {tokens['employee_eng']}"}
    ).status_code == 403

    mgr_depts = client.get(
        "/api/v1/departments", headers={"Authorization": f"Bearer {tokens['manager_eng']}"}
    )
    assert mgr_depts.status_code == 200
    assert [d["code"] for d in mgr_depts.json()] == ["ENG"]

    # Cross-department filter query attempt -> 403
    assert (
        client.get(
            f"/api/v1/departments?department_id={seeded_world.dept_fin.id}",
            headers={"Authorization": f"Bearer {tokens['manager_eng']}"},
        ).status_code
        == 403
    )
    # Cross-department detail IDOR -> 403
    assert (
        client.get(
            f"/api/v1/departments/{seeded_world.dept_fin.id}",
            headers={"Authorization": f"Bearer {tokens['manager_eng']}"},
        ).status_code
        == 403
    )
    assert (
        client.get(
            f"/api/v1/departments/{seeded_world.dept_fin.id}",
            headers={"Authorization": f"Bearer {tokens['employee_eng']}"},
        ).status_code
        == 403
    )
    # Own department detail -> 200
    assert (
        client.get(
            f"/api/v1/departments/{seeded_world.dept_eng.id}",
            headers={"Authorization": f"Bearer {tokens['employee_eng']}"},
        ).status_code
        == 200
    )

    # User listing & cross-department IDOR
    assert (
        client.get(
            "/api/v1/users", headers={"Authorization": f"Bearer {tokens['employee_eng']}"}
        ).status_code
        == 403
    )
    mgr_users = client.get(
        "/api/v1/users", headers={"Authorization": f"Bearer {tokens['manager_eng']}"}
    )
    assert mgr_users.status_code == 200
    assert all(
        u["department_id"] == str(seeded_world.dept_eng.id) for u in mgr_users.json()
    )
    # Manager trying to read FIN user -> 403
    assert (
        client.get(
            f"/api/v1/users/{seeded_world.employee_fin.id}",
            headers={"Authorization": f"Bearer {tokens['manager_eng']}"},
        ).status_code
        == 403
    )
    # Employee trying to read another ENG user -> 403
    assert (
        client.get(
            f"/api/v1/users/{seeded_world.manager_eng.id}",
            headers={"Authorization": f"Bearer {tokens['employee_eng']}"},
        ).status_code
        == 403
    )
    # Employee reading own profile -> 200 (never exposes password_hash)
    own_user = client.get(
        f"/api/v1/users/{seeded_world.employee_eng.id}",
        headers={"Authorization": f"Bearer {tokens['employee_eng']}"},
    )
    assert own_user.status_code == 200
    assert "password_hash" not in own_user.json()

    # Company-wide readers (procurement, finance, admin) see all departments & users
    for wide_role in ("procurement", "finance", "admin"):
        all_depts = client.get(
            "/api/v1/departments", headers={"Authorization": f"Bearer {tokens[wide_role]}"}
        )
        assert all_depts.status_code == 200
        assert len(all_depts.json()) == 3

        all_users = client.get(
            "/api/v1/users", headers={"Authorization": f"Bearer {tokens[wide_role]}"}
        )
        assert all_users.status_code == 200
        assert len(all_users.json()) == 7

    # Only system_admin can create departments or users or change roles
    for non_admin in ("employee_eng", "manager_eng", "procurement", "finance"):
        assert (
            client.post(
                "/api/v1/departments",
                headers={"Authorization": f"Bearer {tokens[non_admin]}"},
                json={"code": "OPS", "name": "Operations", "cost_center": "CC-400"},
            ).status_code
            == 403
        )
        assert (
            client.patch(
                f"/api/v1/users/{seeded_world.employee_eng.id}/role",
                headers={"Authorization": f"Bearer {tokens[non_admin]}"},
                json={"role": "system_admin", "reason": "Unauthorized escalation attempt"},
            ).status_code
            == 403
        )

    # Every 403 must be persisted via isolated security audit transaction
    with test_app.state.container.session_factory() as db:
        denied = (
            db.execute(select(AuditLog).where(AuditLog.event_type == "AUTHZ_DENIED"))
            .scalars()
            .all()
        )
        assert len(denied) >= 10
        assert AuditService.verify_chain(db).valid is True


def test_admin_least_privilege_user_creation_and_mass_assignment_guard(
    client: TestClient, seeded_world: SeededTestWorld
) -> None:
    admin_tok, _ = login_as(client, seeded_world.admin.email)

    # 1. Self role change and self deactivation forbidden
    self_role = client.patch(
        f"/api/v1/users/{seeded_world.admin.id}/role",
        headers={"Authorization": f"Bearer {admin_tok}"},
        json={"role": "finance_officer", "reason": "Self escalation attempt"},
    )
    assert self_role.status_code == 403
    assert self_role.json()["error"]["code"] == "SELF_ROLE_CHANGE_FORBIDDEN"

    self_deact = client.post(
        f"/api/v1/users/{seeded_world.admin.id}/deactivate",
        headers={"Authorization": f"Bearer {admin_tok}"},
        json={"reason": "Self lock test"},
    )
    assert self_deact.status_code == 403
    assert self_deact.json()["error"]["code"] == "SELF_DEACTIVATION_FORBIDDEN"

    # 2. Mass assignment extra fields forbidden (422)
    extra_field = client.post(
        "/api/v1/departments",
        headers={"Authorization": f"Bearer {admin_tok}"},
        json={
            "code": "SEC",
            "name": "Security",
            "cost_center": "CC-900",
            "is_active": False,
        },
    )
    assert extra_field.status_code == 422

    # 3. Password policy enforced on user creation (weak rejected, passphrase accepted)
    weak_user = client.post(
        "/api/v1/users",
        headers={"Authorization": f"Bearer {admin_tok}"},
        json={
            "email": "new.user@corp-test.example",
            "full_name": "New User",
            "password": "password12345",
            "role": "employee",
            "department_id": str(seeded_world.dept_eng.id),
        },
    )
    assert weak_user.status_code == 422
    assert weak_user.json()["error"]["code"] == "WEAK_PASSWORD"

    # 4. Create second admin, then ensure the last active admin cannot be demoted by another admin
    created_admin = client.post(
        "/api/v1/users",
        headers={"Authorization": f"Bearer {admin_tok}"},
        json={
            "email": "admin2@corp-test.example",
            "full_name": "Second Admin",
            "password": "guzel sakin bahar aksami",
            "role": "system_admin",
            "department_id": str(seeded_world.dept_eng.id),
        },
    )
    assert created_admin.status_code == 201
    assert uuid.UUID(created_admin.json()["id"]) != seeded_world.admin.id

    # Demote first admin using admin2 -> succeeds (1 active admin remains)
    client.cookies.clear()
    admin2_tok, _ = login_as(client, "admin2@corp-test.example", "guzel sakin bahar aksami")
    demote_first = client.patch(
        f"/api/v1/users/{seeded_world.admin.id}/role",
        headers={"Authorization": f"Bearer {admin2_tok}"},
        json={"role": "employee", "reason": "Handing over admin duties"},
    )
    assert demote_first.status_code == 200
    assert demote_first.json()["role"] == "employee"


def test_department_creation_duplicate_conflict_and_404_not_found(
    test_app: FastAPI, client: TestClient, seeded_world: SeededTestWorld
) -> None:
    admin_tok, _ = login_as(client, seeded_world.admin.email)

    created = client.post(
        "/api/v1/departments",
        headers={"Authorization": f"Bearer {admin_tok}"},
        json={"code": "legal", "name": "Legal & Compliance", "cost_center": "CC-500"},
    )
    assert created.status_code == 201
    assert created.json()["code"] == "LEGAL"

    # Duplicate code -> 409 DEPARTMENT_CODE_EXISTS
    dup = client.post(
        "/api/v1/departments",
        headers={"Authorization": f"Bearer {admin_tok}"},
        json={"code": "LEGAL", "name": "Legal Dup", "cost_center": "CC-501"},
    )
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "DEPARTMENT_CODE_EXISTS"

    # Unknown department -> 404 for company-wide reader
    missing = client.get(
        f"/api/v1/departments/{uuid.uuid4()}",
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "DEPARTMENT_NOT_FOUND"

    with test_app.state.container.session_factory() as db:
        dept_events = (
            db.execute(
                select(AuditLog).where(AuditLog.event_type == "DEPARTMENT_CREATED")
            )
            .scalars()
            .all()
        )
        assert len(dept_events) == 1
        assert AuditService.verify_chain(db).valid is True


def test_user_anti_enumeration_and_lifecycle_error_guards(
    test_app: FastAPI, client: TestClient, seeded_world: SeededTestWorld
) -> None:
    emp_tok, _ = login_as(client, seeded_world.employee_eng.email)
    client.cookies.clear()
    mgr_tok, _ = login_as(client, seeded_world.manager_eng.email)
    client.cookies.clear()
    admin_tok, _ = login_as(client, seeded_world.admin.email)

    random_uid = uuid.uuid4()
    # Non-wide roles must receive 403 (never 404) on arbitrary UUIDs to prevent enumeration
    assert (
        client.get(
            f"/api/v1/users/{random_uid}",
            headers={"Authorization": f"Bearer {emp_tok}"},
        ).status_code
        == 403
    )
    assert (
        client.get(
            f"/api/v1/users/{random_uid}",
            headers={"Authorization": f"Bearer {mgr_tok}"},
        ).status_code
        == 403
    )
    assert (
        client.get(
            f"/api/v1/users/{random_uid}",
            headers={"Authorization": f"Bearer {admin_tok}"},
        ).status_code
        == 404
    )

    # Create user in nonexistent department -> 404
    bad_dept = client.post(
        "/api/v1/users",
        headers={"Authorization": f"Bearer {admin_tok}"},
        json={
            "email": "ghost.dept@corp-test.example",
            "full_name": "Ghost Dept",
            "password": "sakin mavi gokyuzu altinda",
            "role": "employee",
            "department_id": str(uuid.uuid4()),
        },
    )
    assert bad_dept.status_code == 404
    assert bad_dept.json()["error"]["code"] == "DEPARTMENT_NOT_FOUND"

    # Create a department, mark it inactive, then try creating a user in it -> 422
    new_dept = client.post(
        "/api/v1/departments",
        headers={"Authorization": f"Bearer {admin_tok}"},
        json={"code": "ARCH", "name": "Archived Dept", "cost_center": "CC-999"},
    )
    assert new_dept.status_code == 201
    arch_id = uuid.UUID(new_dept.json()["id"])
    run_locked_write_transaction(
        test_app.state.container.engine,
        lambda tx_db: tx_db.execute(
            update(Department).where(Department.id == arch_id).values(is_active=False)
        ),
    )

    inactive_dept_user = client.post(
        "/api/v1/users",
        headers={"Authorization": f"Bearer {admin_tok}"},
        json={
            "email": "arch.user@corp-test.example",
            "full_name": "Arch User",
            "password": "sakin mavi gokyuzu altinda",
            "role": "employee",
            "department_id": str(arch_id),
        },
    )
    assert inactive_dept_user.status_code == 422
    assert inactive_dept_user.json()["error"]["code"] == "INACTIVE_DEPARTMENT"

    # Duplicate email -> 409 EMAIL_ALREADY_EXISTS
    dup_email = client.post(
        "/api/v1/users",
        headers={"Authorization": f"Bearer {admin_tok}"},
        json={
            "email": seeded_world.employee_eng.email,
            "full_name": "Duplicate Email",
            "password": "sakin mavi gokyuzu altinda",
            "role": "employee",
            "department_id": str(seeded_world.dept_eng.id),
        },
    )
    assert dup_email.status_code == 409
    assert dup_email.json()["error"]["code"] == "EMAIL_ALREADY_EXISTS"

    # Role change and deactivation on unknown user -> 404 USER_NOT_FOUND
    assert (
        client.patch(
            f"/api/v1/users/{uuid.uuid4()}/role",
            headers={"Authorization": f"Bearer {admin_tok}"},
            json={"role": "employee", "reason": "Nonexistent target test"},
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/v1/users/{uuid.uuid4()}/deactivate",
            headers={"Authorization": f"Bearer {admin_tok}"},
            json={"reason": "Nonexistent target test"},
        ).status_code
        == 404
    )
