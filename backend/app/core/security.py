"""Cryptographic primitives: bounded Argon2id, PyJWT access tokens, opaque refresh & CSRF."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import timedelta

import jwt
from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.core.exceptions import ServiceUnavailableError, UnauthorizedError
from app.core.types import utc_now


class Argon2PasswordService:
    """Argon2id hashing/verification bounded by a concurrency semaphore to cap RAM usage."""

    def __init__(
        self,
        *,
        memory_cost: int = 19456,
        time_cost: int = 3,
        parallelism: int = 1,
        max_concurrent: int = 2,
        acquire_timeout_sec: float = 3.0,
    ) -> None:
        self._hasher = PasswordHasher(
            time_cost=time_cost,
            memory_cost=memory_cost,
            parallelism=parallelism,
            type=Type.ID,
        )
        self._semaphore = threading.BoundedSemaphore(value=max(1, max_concurrent))
        self._acquire_timeout_sec = acquire_timeout_sec
        self._dummy_hash = self._hasher.hash("timing-equalization-dummy-passphrase-v1")

    @contextmanager
    def _slot(self) -> Iterator[None]:
        acquired = self._semaphore.acquire(timeout=self._acquire_timeout_sec)
        if not acquired:
            raise ServiceUnavailableError(
                "Authentication service is temporarily busy. Please retry shortly.",
                error_code="AUTH_CAPACITY_EXCEEDED",
                retry_after=2,
            )
        try:
            yield
        finally:
            self._semaphore.release()

    def hash_password(self, password: str) -> str:
        """Hash a raw password with Argon2id inside the bounded concurrency slot."""
        with self._slot():
            return self._hasher.hash(password)

    def verify_password(self, password: str, stored_hash: str) -> bool:
        """Verify a raw password against a stored Argon2id hash."""
        with self._slot():
            try:
                return bool(self._hasher.verify(stored_hash, password))
            except (VerifyMismatchError, VerificationError, InvalidHashError):
                return False

    def verify_dummy(self, password: str) -> None:
        """Execute constant-work Argon2id verification when an account does not exist."""
        with self._slot(), suppress(
            VerifyMismatchError, VerificationError, InvalidHashError
        ):
            self._hasher.verify(self._dummy_hash, password)


@dataclass(frozen=True)
class AccessTokenClaims:
    """Validated claims extracted from an access JWT."""

    user_id: uuid.UUID
    role: str
    department_id: uuid.UUID
    token_version: int
    jti: str


class JWTService:
    """Issues and validates short-lived signed access JWTs."""

    def __init__(
        self,
        *,
        secret_key: str,
        algorithm: str = "HS256",
        access_expire_minutes: int = 15,
    ) -> None:
        self._secret_key = secret_key
        self._algorithm = algorithm
        self._access_expire_minutes = access_expire_minutes

    def create_access_token(
        self,
        *,
        user_id: uuid.UUID,
        role: str,
        department_id: uuid.UUID,
        token_version: int,
    ) -> tuple[str, int]:
        """Return signed JWT and TTL in seconds."""
        now = utc_now()
        ttl_seconds = self._access_expire_minutes * 60
        exp = now + timedelta(seconds=ttl_seconds)
        payload = {
            "sub": str(user_id),
            "role": role,
            "dept_id": str(department_id),
            "tv": token_version,
            "jti": str(uuid.uuid4()),
            "typ": "access",
            "iat": int(now.timestamp()),
            "exp": int(exp.timestamp()),
        }
        token = jwt.encode(payload, self._secret_key, algorithm=self._algorithm)
        return token, ttl_seconds

    def decode_access_token(self, token: str) -> AccessTokenClaims:
        """Decode and strictly verify signature, expiration, and required claims."""
        try:
            payload = jwt.decode(
                token,
                self._secret_key,
                algorithms=[self._algorithm],
                options={
                    "require": ["sub", "role", "dept_id", "tv", "jti", "typ", "iat", "exp"],
                },
            )
        except jwt.PyJWTError as exc:
            raise UnauthorizedError(
                "Invalid or expired access token.",
                error_code="INVALID_TOKEN",
            ) from exc

        if payload.get("typ") != "access":
            raise UnauthorizedError(
                "Invalid token type.",
                error_code="INVALID_TOKEN",
            )

        try:
            user_id = uuid.UUID(str(payload["sub"]))
            dept_id = uuid.UUID(str(payload["dept_id"]))
            token_version = int(payload["tv"])
            role = str(payload["role"])
            jti = str(payload["jti"])
        except (KeyError, TypeError, ValueError) as exc:
            raise UnauthorizedError(
                "Malformed token claims.",
                error_code="INVALID_TOKEN",
            ) from exc

        return AccessTokenClaims(
            user_id=user_id,
            role=role,
            department_id=dept_id,
            token_version=token_version,
            jti=jti,
        )


def generate_opaque_token() -> str:
    """Generate a high-entropy URL-safe opaque token (256-bit)."""
    return secrets.token_urlsafe(32)


def hash_opaque_token(raw_token: str) -> str:
    """Compute SHA-256 hex digest of an opaque token for DB storage."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_csrf_token() -> str:
    """Generate a random CSRF double-submit token."""
    return secrets.token_urlsafe(32)


def verify_csrf_token(cookie_token: str | None, header_token: str | None) -> bool:
    """Constant-time double-submit CSRF verification."""
    if not cookie_token or not header_token:
        return False
    return hmac.compare_digest(cookie_token, header_token)
