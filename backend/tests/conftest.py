"""Shared pytest fixtures providing migrated file-backed SQLite apps and 5-role test users."""

from __future__ import annotations

import os
import secrets
import uuid
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from app.core.config import Settings
from app.core.database import run_locked_write_transaction
from app.models.audit import AuditActorType, AuditEventCategory
from app.models.department import Department
from app.models.user import Role, User
from app.services.audit_service import AuditService
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.orm import Session

TEST_VALID_PASSWORD = "kurumsal-test-passphrase-alpha"


@dataclass(frozen=True)
class SeededTestWorld:
    """Entities created for integration testing across all 5 roles and 3 departments."""

    dept_eng: Department
    dept_fin: Department
    dept_proc: Department
    employee_eng: User
    employee_fin: User
    manager_eng: User
    manager_fin: User
    procurement: User
    finance: User
    admin: User
    password: str


def run_alembic_upgrade(db_url: str) -> None:
    backend_dir = Path(__file__).resolve().parents[1]
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    old_env = os.environ.pop("DATABASE_URL", None)
    try:
        command.upgrade(cfg, "head")
    finally:
        if old_env is not None:
            os.environ["DATABASE_URL"] = old_env


def make_test_settings(
    db_url: str,
    *,
    rate_limit_login: int = 100,
    rate_limit_refresh: int = 100,
    rate_limit_api: int = 1000,
    trusted_proxies: list[str] | None = None,
    upload_storage_dir: str | None = None,
) -> Settings:
    return Settings(
        APP_ENV="test",
        DATABASE_URL=db_url,
        UPLOAD_STORAGE_DIR=upload_storage_dir or "var/test_uploads",
        JWT_SECRET_KEY=SecretStr(secrets.token_urlsafe(48)),
        COOKIE_SECURE=False,
        COOKIE_SAMESITE="lax",
        ALLOWED_ORIGINS=["http://localhost:5173", "http://testserver"],
        TRUSTED_PROXIES=trusted_proxies or [],
        ARGON2_MEMORY_COST=1024,
        ARGON2_TIME_COST=1,
        ARGON2_PARALLELISM=1,
        ARGON2_MAX_CONCURRENT=2,
        ARGON2_ACQUIRE_TIMEOUT_SEC=3.0,
        LOGIN_LOCKOUT_THRESHOLD=5,
        LOGIN_LOCKOUT_MINUTES=15,
        RATE_LIMIT_LOGIN_PER_MINUTE=rate_limit_login,
        RATE_LIMIT_REFRESH_PER_MINUTE=rate_limit_refresh,
        RATE_LIMIT_API_PER_MINUTE=rate_limit_api,
        LOG_LEVEL="WARNING",
    )


def seed_world(app: FastAPI) -> SeededTestWorld:
    container = app.state.container
    pw_hash = container.password_service.hash_password(TEST_VALID_PASSWORD)

    def _seed(tx_db: Session) -> SeededTestWorld:
        eng = Department(code="ENG", name="Engineering", cost_center="CC-100")
        fin = Department(code="FIN", name="Finance", cost_center="CC-200")
        proc = Department(code="PROC", name="Procurement", cost_center="CC-300")
        tx_db.add_all([eng, fin, proc])
        tx_db.flush()

        def _mk_user(email: str, name: str, role: Role, dept: Department) -> User:
            u = User(
                id=uuid.uuid4(),
                email=email,
                full_name=name,
                password_hash=pw_hash,
                role=role.value,
                department_id=dept.id,
                is_active=True,
                token_version=1,
            )
            tx_db.add(u)
            return u

        emp_eng = _mk_user("emp.eng@corp-test.example", "Emp Eng", Role.EMPLOYEE, eng)
        emp_fin = _mk_user("emp.fin@corp-test.example", "Emp Fin", Role.EMPLOYEE, fin)
        mgr_eng = _mk_user(
            "mgr.eng@corp-test.example", "Mgr Eng", Role.DEPARTMENT_MANAGER, eng
        )
        mgr_fin = _mk_user(
            "mgr.fin@corp-test.example", "Mgr Fin", Role.DEPARTMENT_MANAGER, fin
        )
        proc_u = _mk_user(
            "proc@corp-test.example", "Proc Officer", Role.PROCUREMENT_OFFICER, proc
        )
        fin_u = _mk_user("fin@corp-test.example", "Fin Officer", Role.FINANCE_OFFICER, fin)
        admin_u = _mk_user("admin@corp-test.example", "Sys Admin", Role.SYSTEM_ADMIN, eng)
        tx_db.flush()

        AuditService.record_in_tx(
            tx_db,
            event_category=AuditEventCategory.IDENTITY_ADMIN,
            event_type="TEST_WORLD_SEEDED",
            actor_type=AuditActorType.SYSTEM,
            actor_id=None,
            actor_role=None,
            entity_type="system",
            entity_id="test-seed",
            payload={"users": 7, "departments": 3},
            correlation_id="test-seed",
        )
        return SeededTestWorld(
            dept_eng=eng,
            dept_fin=fin,
            dept_proc=proc,
            employee_eng=emp_eng,
            employee_fin=emp_fin,
            manager_eng=mgr_eng,
            manager_fin=mgr_fin,
            procurement=proc_u,
            finance=fin_u,
            admin=admin_u,
            password=TEST_VALID_PASSWORD,
        )

    return run_locked_write_transaction(container.engine, _seed)


@pytest.fixture
def test_app(tmp_path: Path) -> Generator[FastAPI, None, None]:
    from app.main import create_app

    db_file = tmp_path / "integration.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    run_alembic_upgrade(db_url)
    app = create_app(
        make_test_settings(
            db_url,
            upload_storage_dir=str(tmp_path / "uploads"),
        )
    )
    try:
        yield app
    finally:
        app.state.container.engine.dispose()


@pytest.fixture
def seeded_world(test_app: FastAPI) -> SeededTestWorld:
    return seed_world(test_app)


@pytest.fixture
def client(test_app: FastAPI) -> Generator[TestClient, None, None]:
    with TestClient(test_app) as test_client:
        yield test_client


def login_as(
    client: TestClient, email: str, password: str = TEST_VALID_PASSWORD
) -> tuple[str, str]:
    """Authenticate and return (access_token, csrf_token); client keeps auth cookies."""
    resp = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
    )
    assert resp.status_code == 200, resp.text
    token = str(resp.json()["access_token"])
    csrf = resp.cookies.get("csrf_token", "")
    assert csrf
    return token, csrf
