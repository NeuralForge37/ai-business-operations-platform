"""Integration tests for spoofed X-Forwarded-For resistance, rate limiting, and safe errors."""

from __future__ import annotations

from pathlib import Path

from app.main import create_app
from app.models.audit import AuditLog
from app.services.audit_service import AuditService
from fastapi.testclient import TestClient
from sqlalchemy import select

from tests.conftest import login_as, make_test_settings, run_alembic_upgrade, seed_world


def test_spoofed_xff_cannot_bypass_login_rate_limit_or_taint_audit_ip(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "rl_xff.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    run_alembic_upgrade(db_url)
    # TRUSTED_PROXIES=[] by default; strict login limit=3/min
    app = create_app(
        make_test_settings(
            db_url,
            rate_limit_login=3,
            rate_limit_api=500,
            trusted_proxies=[],
        )
    )
    try:
        world = seed_world(app)
        with TestClient(app) as client:
            for attempt in range(3):
                resp = client.post(
                    "/api/v1/auth/login",
                    headers={"X-Forwarded-For": f"203.0.113.{10 + attempt}"},
                    json={
                        "email": world.employee_eng.email,
                        "password": "wrong-attempt-value",
                    },
                )
                assert resp.status_code == 401

            # 4th request with yet another spoofed X-Forwarded-For MUST still hit 429!
            blocked = client.post(
                "/api/v1/auth/login",
                headers={"X-Forwarded-For": "198.51.100.250"},
                json={
                    "email": world.employee_eng.email,
                    "password": world.password,
                },
            )
            assert blocked.status_code == 429
            assert blocked.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
            assert int(blocked.headers["retry-after"]) >= 1

        with app.state.container.session_factory() as db:
            rl_logs = (
                db.execute(
                    select(AuditLog).where(AuditLog.event_type == "RATE_LIMIT_EXCEEDED")
                )
                .scalars()
                .all()
            )
            assert len(rl_logs) == 1
            # Real peer client ("testclient" in Starlette TestClient), NOT spoofed XFF IP
            assert rl_logs[0].ip_address != "198.51.100.250"
            assert AuditService.verify_chain(db).valid is True
    finally:
        app.state.container.engine.dispose()


def test_security_headers_safe_500_envelope_and_validation_no_secret_echo(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "safe_errors.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    run_alembic_upgrade(db_url)
    app = create_app(make_test_settings(db_url))

    @app.get("/api/v1/_test_internal_boom")
    def _boom() -> dict[str, str]:
        raise RuntimeError("SELECT * FROM users WHERE password_hash='leak_secret'")

    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            health = client.get("/api/v1/health/ready")
            assert health.status_code == 200
            assert health.headers["x-content-type-options"] == "nosniff"
            assert health.headers["x-frame-options"] == "DENY"
            assert health.headers["referrer-policy"] == "no-referrer"
            assert "x-correlation-id" in health.headers

            # 500 error must never expose traceback or SQL string
            boom = client.get(
                "/api/v1/_test_internal_boom",
                headers={"X-Correlation-ID": "corr-safe-500"},
            )
            assert boom.status_code == 500
            body = boom.json()
            assert body["error"]["code"] == "INTERNAL_ERROR"
            assert body["error"]["correlation_id"] == "corr-safe-500"
            assert "SELECT" not in boom.text
            assert "Traceback" not in boom.text
            assert "leak_secret" not in boom.text

            # 422 validation error must not echo raw invalid password back to client
            bad_payload = client.post(
                "/api/v1/auth/login",
                json={"email": "not-an-email", "password": "MySecretPassword123!"},
            )
            assert bad_payload.status_code == 422
            assert "MySecretPassword123!" not in bad_payload.text
            assert bad_payload.json()["error"]["code"] == "VALIDATION_ERROR"
    finally:
        app.state.container.engine.dispose()


def test_refresh_endpoint_rate_limit_enforced_with_audit(tmp_path: Path) -> None:
    db_file = tmp_path / "rl_refresh.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    run_alembic_upgrade(db_url)
    app = create_app(
        make_test_settings(
            db_url,
            rate_limit_login=20,
            rate_limit_refresh=2,
            rate_limit_api=200,
        )
    )
    try:
        world = seed_world(app)
        with TestClient(app) as client:
            _tok, csrf = login_as(client, world.employee_eng.email, world.password)
            for _ in range(2):
                ok = client.post(
                    "/api/v1/auth/refresh",
                    headers={"X-CSRF-Token": csrf},
                )
                assert ok.status_code == 200
                csrf = ok.cookies["csrf_token"]

            blocked = client.post(
                "/api/v1/auth/refresh",
                headers={"X-CSRF-Token": csrf},
            )
            assert blocked.status_code == 429
            assert blocked.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
            assert int(blocked.headers["retry-after"]) >= 1

        with app.state.container.session_factory() as db:
            rl_logs = (
                db.execute(
                    select(AuditLog).where(
                        AuditLog.event_type == "RATE_LIMIT_EXCEEDED",
                        AuditLog.entity_id == "POST:/api/v1/auth/refresh",
                    )
                )
                .scalars()
                .all()
            )
            assert len(rl_logs) == 1
            assert AuditService.verify_chain(db).valid is True
    finally:
        app.state.container.engine.dispose()
