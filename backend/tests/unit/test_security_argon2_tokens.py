"""Unit tests for Argon2id bounded concurrency, PyJWT claims, and CSRF verification."""

from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from app.core.exceptions import ServiceUnavailableError, UnauthorizedError
from app.core.security import (
    Argon2PasswordService,
    JWTService,
    generate_csrf_token,
    generate_opaque_token,
    hash_opaque_token,
    verify_csrf_token,
)


def test_argon2id_hash_verify_and_dummy_timing() -> None:
    svc = Argon2PasswordService(
        memory_cost=19456,
        time_cost=2,
        parallelism=1,
        max_concurrent=2,
        acquire_timeout_sec=2.0,
    )
    hashed = svc.hash_password("guvenli-parola-denemesi")
    assert hashed.startswith("$argon2id$")
    assert svc.verify_password("guvenli-parola-denemesi", hashed) is True
    assert svc.verify_password("yanlis-parola-denemesi", hashed) is False
    svc.verify_dummy("any-input")


def test_argon2_bounded_semaphore_caps_concurrency_and_times_out_cleanly() -> None:
    svc = Argon2PasswordService(
        memory_cost=19456,
        time_cost=3,
        parallelism=1,
        max_concurrent=2,
        acquire_timeout_sec=0.05,
    )
    hashed = svc.hash_password("ornek-guvenli-parola")

    # Hold both semaphore slots explicitly to test bounded memory protection
    held = threading.Event()
    release = threading.Event()

    def _occupy_slot() -> None:
        with svc._slot():
            held.set()
            release.wait(timeout=5)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_occupy_slot)
        f2 = pool.submit(_occupy_slot)
        while not held.is_set():
            time.sleep(0.01)
        time.sleep(0.02)
        try:
            with pytest.raises(ServiceUnavailableError) as exc_info:
                svc.verify_password("ornek-guvenli-parola", hashed)
            assert exc_info.value.error_code == "AUTH_CAPACITY_EXCEEDED"
        finally:
            release.set()
            f1.result(timeout=5)
            f2.result(timeout=5)


def test_jwt_create_and_decode_validation() -> None:
    jwt_svc = JWTService(
        secret_key="Z9#pK4$vN8@qL2!wX6^mR1&tY5*cB3(fD7)hJ0",
        access_expire_minutes=15,
    )
    uid = uuid.uuid4()
    did = uuid.uuid4()
    token, ttl = jwt_svc.create_access_token(
        user_id=uid,
        role="finance_officer",
        department_id=did,
        token_version=3,
    )
    assert ttl == 900
    claims = jwt_svc.decode_access_token(token)
    assert claims.user_id == uid
    assert claims.role == "finance_officer"
    assert claims.department_id == did
    assert claims.token_version == 3

    with pytest.raises(UnauthorizedError):
        jwt_svc.decode_access_token(token + "tamper")


def test_opaque_token_hash_and_csrf_compare() -> None:
    raw = generate_opaque_token()
    digest = hash_opaque_token(raw)
    assert len(digest) == 64
    assert raw not in digest

    csrf = generate_csrf_token()
    assert verify_csrf_token(csrf, csrf) is True
    assert verify_csrf_token(csrf, "wrong") is False
    assert verify_csrf_token(None, csrf) is False
