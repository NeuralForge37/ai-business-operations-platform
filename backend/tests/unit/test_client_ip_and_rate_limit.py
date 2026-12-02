"""Unit tests for trusted-proxy client IP extraction and sliding-window rate limiting."""

from __future__ import annotations

from app.core.client_ip import extract_client_ip, parse_trusted_proxies
from app.core.rate_limit import InMemorySlidingWindowStore
from starlette.requests import Request


def _make_request(
    peer_ip: str | None, headers: dict[str, str] | None = None
) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/auth/login",
        "headers": raw_headers,
        "client": (peer_ip, 54321) if peer_ip is not None else None,
    }
    return Request(scope)


def test_ignores_spoofed_xff_when_no_trusted_proxies() -> None:
    req = _make_request("198.51.100.10", {"X-Forwarded-For": "203.0.113.99"})
    assert extract_client_ip(req, ()) == "198.51.100.10"


def test_ignores_xff_when_direct_peer_is_untrusted() -> None:
    trusted = parse_trusted_proxies(["10.0.0.0/8"])
    req = _make_request("198.51.100.10", {"X-Forwarded-For": "203.0.113.99"})
    assert extract_client_ip(req, trusted) == "198.51.100.10"


def test_extracts_rightmost_untrusted_ip_when_peer_is_trusted_proxy() -> None:
    trusted = parse_trusted_proxies(["10.0.0.0/8", "127.0.0.1/32"])
    # Leftmost could be client-spoofed; rightmost untrusted before trusted hops is true client
    req = _make_request(
        "10.0.1.5",
        {"X-Forwarded-For": "1.2.3.4, 203.0.113.45, 10.0.1.2"},
    )
    assert extract_client_ip(req, trusted) == "203.0.113.45"


def test_sliding_window_rate_limiter_enforces_limit_and_retry_after() -> None:
    store = InMemorySlidingWindowStore()
    assert store.check_and_increment("login:1.2.3.4", limit=2, window_seconds=60).allowed is True
    assert store.check_and_increment("login:1.2.3.4", limit=2, window_seconds=60).allowed is True
    blocked = store.check_and_increment("login:1.2.3.4", limit=2, window_seconds=60)
    assert blocked.allowed is False
    assert 1 <= blocked.retry_after_seconds <= 60
    assert blocked.remaining == 0


def test_returns_unknown_when_request_client_missing() -> None:
    req = _make_request(None, {"X-Forwarded-For": "203.0.113.5"})
    assert extract_client_ip(req, ()) == "unknown"


def test_malformed_xff_from_trusted_proxy_falls_back_to_peer_ip() -> None:
    trusted = parse_trusted_proxies(["10.0.0.0/8"])
    req = _make_request(
        "10.0.1.5",
        {"X-Forwarded-For": "203.0.113.5, not-an-ip"},
    )
    assert extract_client_ip(req, trusted) == "10.0.1.5"


def test_trusted_proxy_uses_x_real_ip_and_falls_back_when_all_hops_trusted() -> None:
    trusted = parse_trusted_proxies(["10.0.0.0/8"])
    req_real = _make_request("10.0.1.5", {"X-Real-IP": "198.51.100.77"})
    assert extract_client_ip(req_real, trusted) == "198.51.100.77"

    req_all_trusted = _make_request(
        "10.0.1.5",
        {"X-Forwarded-For": "10.0.2.1, 10.0.2.2", "X-Real-IP": "10.0.3.3"},
    )
    assert extract_client_ip(req_all_trusted, trusted) == "10.0.1.5"
