"""Integration tests for auth flows, reuse detection, CSRF, lockout, and concurrent logins."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
from app.core.database import run_locked_write_transaction
from app.core.security import generate_csrf_token, hash_opaque_token
from app.models.audit import AuditLog
from app.models.session import RefreshSession
from app.models.user import User
from app.services.audit_service import AuditService
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from tests.conftest import TEST_VALID_PASSWORD, SeededTestWorld, login_as


def test_five_role_login_cookie_flags_refresh_rotation_and_reuse_detection(
    test_app: FastAPI, client: TestClient, seeded_world: SeededTestWorld
) -> None:
    # 1. Verify all 5 roles can authenticate and hit /auth/me
    for user in (
        seeded_world.employee_eng,
        seeded_world.manager_eng,
        seeded_world.procurement,
        seeded_world.finance,
        seeded_world.admin,
    ):
        client.cookies.clear()
        token, _csrf = login_as(client, user.email)
        me = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert me.status_code == 200
        assert me.json()["role"] == user.role

    # 2. Verify secure cookie flags, Cache-Control: no-store, and refresh family rotation
    client.cookies.clear()
    login_resp = client.post(
        "/api/v1/auth/login",
        json={"email": seeded_world.employee_eng.email, "password": TEST_VALID_PASSWORD},
    )
    assert login_resp.status_code == 200
    assert login_resp.headers.get("cache-control") == "no-store"
    set_cookie_headers = login_resp.headers.get_list("set-cookie")
    refresh_cookie_header = next(h for h in set_cookie_headers if h.startswith("refresh_token="))
    assert "HttpOnly" in refresh_cookie_header
    assert "Path=/api/v1/auth" in refresh_cookie_header
    assert "samesite=lax" in refresh_cookie_header.lower()

    old_refresh = login_resp.cookies["refresh_token"]
    old_csrf = login_resp.cookies["csrf_token"]

    # Valid refresh rotates session
    ref_resp = client.post(
        "/api/v1/auth/refresh",
        headers={"X-CSRF-Token": old_csrf, "Origin": "http://localhost:5173"},
    )
    assert ref_resp.status_code == 200
    new_refresh = ref_resp.cookies["refresh_token"]
    new_csrf = ref_resp.cookies["csrf_token"]
    assert new_refresh != old_refresh

    # 3. Replay OLD (already rotated) refresh token -> REUSE DETECTION revokes entire family!
    client.cookies.clear()
    client.cookies.set("refresh_token", old_refresh)
    client.cookies.set("csrf_token", new_csrf)
    replay_resp = client.post(
        "/api/v1/auth/refresh",
        headers={"X-CSRF-Token": new_csrf},
    )
    assert replay_resp.status_code == 401
    assert replay_resp.json()["error"]["code"] == "REFRESH_TOKEN_REUSED"

    # The legitimately rotated newer token in the same family MUST now also fail!
    client.cookies.clear()
    client.cookies.set("refresh_token", new_refresh)
    client.cookies.set("csrf_token", new_csrf)
    after_reuse_resp = client.post(
        "/api/v1/auth/refresh",
        headers={"X-CSRF-Token": new_csrf},
    )
    assert after_reuse_resp.status_code == 401

    with test_app.state.container.session_factory() as db:
        reuse_events = (
            db.execute(
                select(AuditLog)
                .where(AuditLog.event_type == "AUTH_REFRESH_REUSE_DETECTED")
                .order_by(AuditLog.sequence_no.asc())
            )
            .scalars()
            .all()
        )
        # Both replaying old_refresh and subsequently trying revoked new_refresh record reuse events
        assert len(reuse_events) == 2
        assert '"original_revoked_reason":"ROTATED"' in reuse_events[0].payload_json
        assert '"original_revoked_reason":"REUSE_DETECTED"' in reuse_events[1].payload_json
        compromised_session = db.execute(
            select(RefreshSession).where(
                RefreshSession.token_hash == hash_opaque_token(old_refresh)
            )
        ).scalar_one()
        compromised_family_active = (
            db.execute(
                select(RefreshSession).where(
                    RefreshSession.token_family_id == compromised_session.token_family_id,
                    RefreshSession.revoked_at.is_(None),
                )
            )
            .scalars()
            .all()
        )
        assert compromised_family_active == []

        unrelated_active = (
            db.execute(
                select(RefreshSession).where(
                    RefreshSession.user_id == seeded_world.employee_eng.id,
                    RefreshSession.token_family_id != compromised_session.token_family_id,
                    RefreshSession.revoked_at.is_(None),
                )
            )
            .scalars()
            .all()
        )
        assert len(unrelated_active) == 1
        assert AuditService.verify_chain(db).valid is True


def test_csrf_and_origin_protection_and_logout_all_token_version(
    test_app: FastAPI, client: TestClient, seeded_world: SeededTestWorld
) -> None:
    token, csrf = login_as(client, seeded_world.manager_eng.email)

    # Missing CSRF header -> 403 + CSRF_FAILED audit
    bad_csrf = client.post("/api/v1/auth/refresh")
    assert bad_csrf.status_code == 403
    assert bad_csrf.json()["error"]["code"] == "CSRF_FAILED"

    # Disallowed Origin -> 403
    bad_origin = client.post(
        "/api/v1/auth/refresh",
        headers={"X-CSRF-Token": csrf, "Origin": "https://evil.example"},
    )
    assert bad_origin.status_code == 403
    assert bad_origin.json()["error"]["code"] == "CSRF_ORIGIN_FORBIDDEN"

    # logout-all increments token_version -> previously valid access JWT fails immediately
    out_all = client.post(
        "/api/v1/auth/logout-all",
        headers={"Authorization": f"Bearer {token}", "X-CSRF-Token": csrf},
    )
    assert out_all.status_code == 200
    assert out_all.json()["revoked_sessions"] >= 1

    me_after = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me_after.status_code == 401
    assert me_after.json()["error"]["code"] == "TOKEN_REVOKED"

    # Single-session /auth/logout revokes current refresh cookie
    client.cookies.clear()
    _tok2, csrf2 = login_as(client, seeded_world.manager_eng.email)
    saved_refresh = client.cookies["refresh_token"]
    logout_resp = client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": csrf2})
    assert logout_resp.status_code == 200
    assert logout_resp.json()["revoked_sessions"] == 1

    # Re-sending the logged-out refresh cookie must fail
    client.cookies.set("refresh_token", saved_refresh)
    client.cookies.set("csrf_token", csrf2)
    assert (
        client.post(
            "/api/v1/auth/refresh", headers={"X-CSRF-Token": csrf2}
        ).status_code
        == 401
    )


def test_role_change_and_deactivation_immediately_invalidate_access_jwt(
    client: TestClient, seeded_world: SeededTestWorld
) -> None:
    emp_token, _ = login_as(client, seeded_world.employee_eng.email)
    client.cookies.clear()
    admin_token, _ = login_as(client, seeded_world.admin.email)

    # Role change invalidates emp_token immediately
    role_resp = client.patch(
        f"/api/v1/users/{seeded_world.employee_eng.id}/role",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"role": "procurement_officer", "reason": "Promoted to procurement team"},
    )
    assert role_resp.status_code == 200

    emp_me = client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {emp_token}"}
    )
    assert emp_me.status_code == 401
    assert emp_me.json()["error"]["code"] == "TOKEN_REVOKED"

    # Deactivation invalidates manager's active access JWT immediately
    client.cookies.clear()
    mgr_token, _ = login_as(client, seeded_world.manager_fin.email)
    deact = client.post(
        f"/api/v1/users/{seeded_world.manager_fin.id}/deactivate",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"reason": "Employee offboarded"},
    )
    assert deact.status_code == 200

    mgr_me = client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {mgr_token}"}
    )
    assert mgr_me.status_code == 401


def test_account_lockout_and_rollback_safe_failed_login_audit(
    test_app: FastAPI, client: TestClient, seeded_world: SeededTestWorld
) -> None:
    email = seeded_world.employee_eng.email
    for _ in range(5):
        resp = client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": "wrong-password-attempt-1"},
        )
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == "INVALID_CREDENTIALS"

    # 6th attempt even with CORRECT password must fail while locked
    locked_resp = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": TEST_VALID_PASSWORD},
    )
    assert locked_resp.status_code == 401

    # Also test unknown user timing-safe failure + oversized UTF-8 guard
    unknown_resp = client.post(
        "/api/v1/auth/login",
        json={"email": "missing@corp-test.example", "password": TEST_VALID_PASSWORD},
    )
    assert unknown_resp.status_code == 401

    oversized_resp = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "🔐" * 70},
    )
    assert oversized_resp.status_code == 401

    with test_app.state.container.session_factory() as db:
        user_row = db.execute(select(User).where(User.email == email)).scalar_one()
        assert user_row.failed_login_attempts == 5
        assert user_row.locked_until is not None
        assert user_row.locked_until > datetime.now(UTC)

        failed_logs = (
            db.execute(
                select(AuditLog).where(AuditLog.event_type == "AUTH_LOGIN_FAILED")
            )
            .scalars()
            .all()
        )
        lock_logs = (
            db.execute(
                select(AuditLog).where(AuditLog.event_type == "AUTH_ACCOUNT_LOCKED")
            )
            .scalars()
            .all()
        )
        assert len(failed_logs) >= 6
        assert len(lock_logs) == 1
        assert AuditService.verify_chain(db).valid is True


def test_concurrent_valid_and_failed_logins_under_argon2_semaphore_and_sqlite_lock(
    test_app: FastAPI, seeded_world: SeededTestWorld
) -> None:
    async def _run_concurrent() -> tuple[list[int], list[int]]:
        transport = httpx.ASGITransport(app=test_app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as async_client:
            valid_tasks = [
                async_client.post(
                    "/api/v1/auth/login",
                    json={"email": u.email, "password": TEST_VALID_PASSWORD},
                )
                for u in (
                    seeded_world.employee_eng,
                    seeded_world.employee_fin,
                    seeded_world.manager_eng,
                    seeded_world.procurement,
                    seeded_world.finance,
                    seeded_world.admin,
                )
            ]
            valid_resps = await asyncio.gather(*valid_tasks)

            failed_tasks = [
                async_client.post(
                    "/api/v1/auth/login",
                    json={
                        "email": seeded_world.manager_fin.email,
                        "password": "concurrent-wrong-password",
                    },
                )
                for _ in range(5)
            ]
            failed_resps = await asyncio.gather(*failed_tasks)
        return [r.status_code for r in valid_resps], [r.status_code for r in failed_resps]

    valid_statuses, failed_statuses = asyncio.run(_run_concurrent())
    assert all(code == 200 for code in valid_statuses), valid_statuses
    assert all(code == 401 for code in failed_statuses), failed_statuses

    with test_app.state.container.session_factory() as db:
        mgr_fin = db.execute(
            select(User).where(User.id == seeded_world.manager_fin.id)
        ).scalar_one()
        assert mgr_fin.failed_login_attempts == 5
        assert mgr_fin.locked_until is not None
        verify = AuditService.verify_chain(db)
        assert verify.valid is True
        assert verify.checked_count >= 12


def test_inactive_user_login_expired_lockout_reset_and_idempotent_logout(
    test_app: FastAPI, client: TestClient, seeded_world: SeededTestWorld
) -> None:
    engine = test_app.state.container.engine

    # 1. Inactive user login returns uniform 401 and logs ACCOUNT_INACTIVE
    run_locked_write_transaction(
        engine,
        lambda tx_db: tx_db.execute(
            update(User)
            .where(User.id == seeded_world.employee_fin.id)
            .values(is_active=False)
        ),
    )
    inactive_resp = client.post(
        "/api/v1/auth/login",
        json={"email": seeded_world.employee_fin.email, "password": TEST_VALID_PASSWORD},
    )
    assert inactive_resp.status_code == 401
    assert inactive_resp.json()["error"]["code"] == "INVALID_CREDENTIALS"

    # 2. Expired lockout must reset previous failed_login_attempts before counting next failure
    expired_time = datetime.now(UTC) - timedelta(minutes=2)
    run_locked_write_transaction(
        engine,
        lambda tx_db: tx_db.execute(
            update(User)
            .where(User.id == seeded_world.manager_fin.id)
            .values(failed_login_attempts=5, locked_until=expired_time)
        ),
    )
    bad_after_expire = client.post(
        "/api/v1/auth/login",
        json={"email": seeded_world.manager_fin.email, "password": "wrong-after-expire"},
    )
    assert bad_after_expire.status_code == 401

    with test_app.state.container.session_factory() as db:
        mgr_fin = db.execute(
            select(User).where(User.id == seeded_world.manager_fin.id)
        ).scalar_one()
        assert mgr_fin.failed_login_attempts == 1
        assert mgr_fin.locked_until is None

        inactive_logs = (
            db.execute(
                select(AuditLog).where(
                    AuditLog.entity_id == str(seeded_world.employee_fin.id),
                    AuditLog.event_type == "AUTH_LOGIN_FAILED",
                )
            )
            .scalars()
            .all()
        )
        assert any("ACCOUNT_INACTIVE" in row.payload_json for row in inactive_logs)

    # 3. Idempotent /auth/logout when refresh cookie is absent or unknown
    csrf = generate_csrf_token()
    client.cookies.clear()
    client.cookies.set("csrf_token", csrf)
    no_cookie_logout = client.post(
        "/api/v1/auth/logout", headers={"X-CSRF-Token": csrf}
    )
    assert no_cookie_logout.status_code == 200
    assert no_cookie_logout.json()["revoked_sessions"] == 0

    client.cookies.set("refresh_token", "nonexistent-opaque-token-value")
    client.cookies.set("csrf_token", csrf)
    unknown_cookie_logout = client.post(
        "/api/v1/auth/logout", headers={"X-CSRF-Token": csrf}
    )
    assert unknown_cookie_logout.status_code == 200
    assert unknown_cookie_logout.json()["revoked_sessions"] == 0


def test_refresh_missing_unknown_expired_and_inactive_owner_sessions(
    test_app: FastAPI, client: TestClient, seeded_world: SeededTestWorld
) -> None:
    engine = test_app.state.container.engine

    # 1. Valid CSRF without refresh_token cookie -> 401 INVALID_REFRESH_TOKEN
    csrf = generate_csrf_token()
    client.cookies.clear()
    client.cookies.set("csrf_token", csrf)
    missing_cookie = client.post(
        "/api/v1/auth/refresh", headers={"X-CSRF-Token": csrf}
    )
    assert missing_cookie.status_code == 401
    assert missing_cookie.json()["error"]["code"] == "INVALID_REFRESH_TOKEN"

    # 2. Unknown refresh_token -> 401 + TOKEN_NOT_FOUND audit
    client.cookies.set("refresh_token", "completely-unknown-refresh-token")
    unknown_refresh = client.post(
        "/api/v1/auth/refresh", headers={"X-CSRF-Token": csrf}
    )
    assert unknown_refresh.status_code == 401
    assert unknown_refresh.json()["error"]["code"] == "INVALID_REFRESH_TOKEN"

    # 3. Expired refresh session -> 401 + session marked EXPIRED + audit
    client.cookies.clear()
    _tok_eng, csrf_eng = login_as(client, seeded_world.employee_eng.email)
    eng_refresh = client.cookies["refresh_token"]
    eng_hash = hash_opaque_token(eng_refresh)
    run_locked_write_transaction(
        engine,
        lambda tx_db: tx_db.execute(
            update(RefreshSession)
            .where(RefreshSession.token_hash == eng_hash)
            .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        ),
    )
    expired_resp = client.post(
        "/api/v1/auth/refresh", headers={"X-CSRF-Token": csrf_eng}
    )
    assert expired_resp.status_code == 401
    assert expired_resp.json()["error"]["code"] == "INVALID_REFRESH_TOKEN"

    # 4. Deactivated owner presenting active refresh session -> 401 + USER_INACTIVE audit
    client.cookies.clear()
    _tok_proc, csrf_proc = login_as(client, seeded_world.procurement.email)
    proc_refresh = client.cookies["refresh_token"]
    proc_hash = hash_opaque_token(proc_refresh)
    run_locked_write_transaction(
        engine,
        lambda tx_db: tx_db.execute(
            update(User)
            .where(User.id == seeded_world.procurement.id)
            .values(is_active=False)
        ),
    )
    inactive_owner_resp = client.post(
        "/api/v1/auth/refresh", headers={"X-CSRF-Token": csrf_proc}
    )
    assert inactive_owner_resp.status_code == 401
    assert inactive_owner_resp.json()["error"]["code"] == "INVALID_REFRESH_TOKEN"

    with test_app.state.container.session_factory() as db:
        eng_sess = db.execute(
            select(RefreshSession).where(RefreshSession.token_hash == eng_hash)
        ).scalar_one()
        assert eng_sess.revoked_reason == "EXPIRED"

        proc_sess = db.execute(
            select(RefreshSession).where(RefreshSession.token_hash == proc_hash)
        ).scalar_one()
        assert proc_sess.revoked_reason == "USER_INACTIVE"

        fail_logs = (
            db.execute(
                select(AuditLog).where(AuditLog.event_type == "AUTH_REFRESH_FAILED")
            )
            .scalars()
            .all()
        )
        reasons = [row.payload_json for row in fail_logs]
        assert any("TOKEN_NOT_FOUND" in r for r in reasons)
        assert any("EXPIRED" in r for r in reasons)
        assert any("USER_INACTIVE" in r for r in reasons)
        assert AuditService.verify_chain(db).valid is True
