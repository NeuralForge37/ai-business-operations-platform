"""SSRF-hardened, DNS-pinning Python stdlib HTTP/HTTPS client for external AI providers."""

from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import ssl
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from app.ai.exceptions import AIProviderError
from app.core.config import Settings, _is_disallowed_external_host, _is_disallowed_external_ip

MAX_AI_HTTP_RESPONSE_BYTES: int = 64 * 1024  # 64 KiB cap on LLM JSON responses

_LOCAL_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1"})
_READ_CHUNK_BYTES = 8192


@dataclass(frozen=True)
class ValidatedEndpoint:
    """Validated external or permitted local AI endpoint pinned to a checked numeric IP."""

    scheme: str
    hostname: str
    port: int
    path_prefix: str
    pinned_ip: str
    is_localhost: bool


def _is_loopback_literal(host: str) -> bool:
    return host in _LOCAL_HOSTNAMES


def resolve_and_validate_ai_endpoint(
    base_url: str,
    *,
    settings: Settings,
    resolver: Callable[..., list[Any]] | None = None,
) -> ValidatedEndpoint:
    """Validate URL, host allowlist, scheme, and DNS resolution (single lookup) against SSRF."""
    if not base_url or not base_url.strip():
        raise AIProviderError(
            "AI_BASE_URL is required for external AI provider calls.",
            error_code="AI_INVALID_ENDPOINT",
            status_code=400,
        )

    parsed = urlsplit(base_url.strip())
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise AIProviderError(
            "AI_BASE_URL must be an absolute http(s) URL without credentials or query.",
            error_code="AI_INVALID_ENDPOINT",
            status_code=400,
        )

    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower().rstrip(".")
    port = parsed.port or (443 if scheme == "https" else 80)
    is_local = _is_loopback_literal(host)

    if settings.APP_ENV == "production":
        if scheme != "https":
            raise AIProviderError(
                "External AI endpoint must use https:// in production.",
                error_code="AI_SSRF_BLOCKED",
                status_code=403,
            )
        if settings.AI_ALLOW_LOCALHOST_PROVIDER or _is_disallowed_external_host(host):
            raise AIProviderError(
                "Disallowed external AI host under production SSRF policy.",
                error_code="AI_SSRF_BLOCKED",
                status_code=403,
            )
        if not settings.AI_ALLOWED_HOSTS or host not in settings.AI_ALLOWED_HOSTS:
            raise AIProviderError(
                "AI host is not permitted by AI_ALLOWED_HOSTS.",
                error_code="AI_HOST_NOT_ALLOWED",
                status_code=403,
            )
    else:
        if scheme == "http" and not (settings.AI_ALLOW_LOCALHOST_PROVIDER and is_local):
            raise AIProviderError(
                "Plain HTTP AI endpoint is only allowed for explicitly enabled localhost.",
                error_code="AI_SSRF_BLOCKED",
                status_code=403,
            )
        if (
            settings.AI_ALLOWED_HOSTS
            and host not in settings.AI_ALLOWED_HOSTS
            and not (settings.AI_ALLOW_LOCALHOST_PROVIDER and is_local)
        ):
            raise AIProviderError(
                "AI host is not listed in AI_ALLOWED_HOSTS.",
                error_code="AI_HOST_NOT_ALLOWED",
                status_code=403,
            )
        if not is_local and _is_disallowed_external_host(host):
            raise AIProviderError(
                "Target AI host resolves to disallowed internal/private address.",
                error_code="AI_SSRF_BLOCKED",
                status_code=403,
            )

    lookup_fn = resolver or socket.getaddrinfo
    try:
        addr_info = lookup_fn(host, port, 0, socket.SOCK_STREAM)
    except OSError as exc:
        raise AIProviderError(
            "Failed to resolve AI provider hostname.",
            error_code="AI_DNS_RESOLUTION_FAILED",
            status_code=502,
            retryable=True,
        ) from exc

    if not addr_info:
        raise AIProviderError(
            "AI provider hostname returned no network addresses.",
            error_code="AI_DNS_RESOLUTION_FAILED",
            status_code=502,
            retryable=True,
        )

    allow_dev_loopback = (
        settings.APP_ENV != "production" and settings.AI_ALLOW_LOCALHOST_PROVIDER and is_local
    )
    validated_ips: list[str] = []
    for entry in addr_info:
        sockaddr = entry[4]
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise AIProviderError(
                "AI provider hostname resolved to invalid IP literal.",
                error_code="AI_SSRF_BLOCKED",
                status_code=403,
            ) from exc

        if allow_dev_loopback:
            if not ip_obj.is_loopback:
                raise AIProviderError(
                    "Localhost provider hostname must resolve solely to loopback IP.",
                    error_code="AI_SSRF_BLOCKED",
                    status_code=403,
                )
        elif _is_disallowed_external_ip(ip_obj):
            raise AIProviderError(
                "Resolved AI provider IP address is blocked by SSRF policy.",
                error_code="AI_SSRF_BLOCKED",
                status_code=403,
            )
        validated_ips.append(str(ip_obj))

    path_prefix = parsed.path.rstrip("/")
    return ValidatedEndpoint(
        scheme=scheme,
        hostname=host,
        port=port,
        path_prefix=path_prefix,
        pinned_ip=validated_ips[0],
        is_localhost=is_local,
    )


class PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection connecting directly to a pre-validated IP (ignores proxy env)."""

    def __init__(
        self,
        endpoint: ValidatedEndpoint,
        *,
        timeout: float,
    ) -> None:
        super().__init__(host=endpoint.hostname, port=endpoint.port, timeout=timeout)
        self._pinned_ip = endpoint.pinned_ip

    def connect(self) -> None:
        self.sock = socket.create_connection(
            (self._pinned_ip, self.port),
            timeout=self.timeout,
        )


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection pinning TCP IP while verifying TLS 1.2+ SNI and certificate hostname."""

    def __init__(
        self,
        endpoint: ValidatedEndpoint,
        *,
        timeout: float,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        ctx = ssl_context or _build_strict_ssl_context()
        super().__init__(
            host=endpoint.hostname,
            port=endpoint.port,
            timeout=timeout,
            context=ctx,
        )
        self._pinned_ip = endpoint.pinned_ip
        self._tls_hostname = endpoint.hostname
        self._ssl_context = ctx

    def connect(self) -> None:
        raw_sock = socket.create_connection(
            (self._pinned_ip, self.port),
            timeout=self.timeout,
        )
        try:
            self.sock = self._ssl_context.wrap_socket(
                raw_sock,
                server_hostname=self._tls_hostname,
            )
        except Exception:
            raw_sock.close()
            raise


def _build_strict_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _default_connection_factory(endpoint: ValidatedEndpoint, timeout_sec: float) -> Any:
    if endpoint.scheme == "https":
        return PinnedHTTPSConnection(endpoint, timeout=timeout_sec)
    return PinnedHTTPConnection(endpoint, timeout=timeout_sec)


def _format_host_header(endpoint: ValidatedEndpoint) -> str:
    is_default_port = (endpoint.scheme == "https" and endpoint.port == 443) or (
        endpoint.scheme == "http" and endpoint.port == 80
    )
    host_part = f"[{endpoint.hostname}]" if ":" in endpoint.hostname else endpoint.hostname
    if is_default_port:
        return host_part
    return f"{host_part}:{endpoint.port}"


def post_json_pinned(
    endpoint: ValidatedEndpoint,
    *,
    sub_path: str,
    payload: dict[str, Any],
    headers: Mapping[str, str],
    timeout_sec: float,
    max_response_bytes: int = MAX_AI_HTTP_RESPONSE_BYTES,
    connection_factory: Callable[[ValidatedEndpoint, float], Any] | None = None,
) -> tuple[int, bytes]:
    """POST JSON payload via DNS-pinned connection, blocking redirects and oversized bodies."""
    if timeout_sec <= 0:
        raise ValueError("timeout_sec must be positive.")

    clean_sub = "/" + sub_path.lstrip("/") if sub_path else ""
    request_path = f"{endpoint.path_prefix}{clean_sub}" or "/"
    body_bytes = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")

    req_headers: dict[str, str] = {
        "Host": _format_host_header(endpoint),
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Connection": "close",
    }
    for k, v in headers.items():
        if k.lower() == "host":
            continue
        req_headers[k] = v

    factory = connection_factory or _default_connection_factory
    conn = factory(endpoint, timeout_sec)
    try:
        conn.request("POST", request_path, body=body_bytes, headers=req_headers)
        resp = conn.getresponse()

        if 300 <= resp.status < 400:
            raise AIProviderError(
                "HTTP redirects are forbidden for AI provider requests.",
                error_code="AI_REDIRECT_BLOCKED",
                status_code=502,
            )

        collected = bytearray()
        while True:
            chunk = resp.read(_READ_CHUNK_BYTES)
            if not chunk:
                break
            collected.extend(chunk)
            if len(collected) > max_response_bytes:
                raise AIProviderError(
                    f"AI provider response exceeded {max_response_bytes} byte limit.",
                    error_code="AI_RESPONSE_TOO_LARGE",
                    status_code=502,
                )

        return int(resp.status), bytes(collected)
    except AIProviderError:
        raise
    except TimeoutError as exc:
        raise AIProviderError(
            "AI provider HTTP request timed out.",
            error_code="AI_PROVIDER_TIMEOUT",
            status_code=504,
            retryable=True,
        ) from exc
    except ssl.SSLError as exc:
        raise AIProviderError(
            f"AI provider TLS handshake failed: {type(exc).__name__}",
            error_code="AI_TLS_ERROR",
            status_code=502,
        ) from exc
    except (OSError, http.client.HTTPException) as exc:
        raise AIProviderError(
            f"AI provider connection failed: {type(exc).__name__}",
            error_code="AI_PROVIDER_CONNECTION_ERROR",
            status_code=502,
            retryable=True,
        ) from exc
    finally:
        conn.close()
