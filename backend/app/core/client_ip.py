"""Secure client IP extraction that resists spoofed X-Forwarded-For headers."""

from __future__ import annotations

import ipaddress
from collections.abc import Sequence
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network

from fastapi import Request

IPNetwork = IPv4Network | IPv6Network
IPAddress = IPv4Address | IPv6Address


def parse_trusted_proxies(proxies: Sequence[str]) -> tuple[IPNetwork, ...]:
    """Convert CIDR/IP strings into validated network objects."""
    return tuple(ipaddress.ip_network(entry.strip(), strict=False) for entry in proxies if entry)


def _parse_ip(candidate: str) -> IPAddress | None:
    try:
        return ipaddress.ip_address(candidate.strip())
    except ValueError:
        return None


def _is_trusted(ip: IPAddress, trusted_proxies: Sequence[IPNetwork]) -> bool:
    return any(ip in net for net in trusted_proxies)


def extract_client_ip(request: Request, trusted_proxies: Sequence[IPNetwork]) -> str:
    """Return the verified client IP address.

    When TRUSTED_PROXIES is empty, X-Forwarded-For and X-Real-IP headers are ignored
    completely so callers cannot spoof their IP to bypass rate limits or taint audit logs.
    """
    peer_host = request.client.host if request.client and request.client.host else ""
    if not peer_host:
        return "unknown"

    if not trusted_proxies:
        return peer_host

    peer_ip = _parse_ip(peer_host)
    if peer_ip is None or not _is_trusted(peer_ip, trusted_proxies):
        return peer_host

    xff_header = request.headers.get("x-forwarded-for", "")
    if xff_header:
        parts = [part.strip() for part in xff_header.split(",") if part.strip()]
        for raw_hop in reversed(parts):
            hop_ip = _parse_ip(raw_hop)
            if hop_ip is None:
                # Stop at malformed header segment and fall back safely
                return peer_host
            if not _is_trusted(hop_ip, trusted_proxies):
                return str(hop_ip)

    x_real_ip = request.headers.get("x-real-ip", "").strip()
    if x_real_ip:
        real_ip = _parse_ip(x_real_ip)
        if real_ip is not None and not _is_trusted(real_ip, trusted_proxies):
            return str(real_ip)

    return peer_host
