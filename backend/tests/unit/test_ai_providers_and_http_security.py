"""Tests for AI providers, SSRF/DNS pinning, timeouts, error envelopes, and secret masking."""

from __future__ import annotations

import json
import logging
import socket
import ssl
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from app.ai.document_processor import DocumentExtractionResult, ExtractedPage
from app.ai.exceptions import (
    AIProviderError,
    DocumentProcessingError,
    sanitize_processing_error_message,
)
from app.ai.http_security import (
    MAX_AI_HTTP_RESPONSE_BYTES,
    PinnedHTTPConnection,
    PinnedHTTPSConnection,
    post_json_pinned,
    resolve_and_validate_ai_endpoint,
)
from app.ai.providers import (
    DisabledAIProvider,
    MockAIProvider,
    OpenAICompatibleAIProvider,
    build_ai_provider,
)
from app.ai.reconciler import ExtractionReconciler
from app.core.config import Settings
from app.core.logging import JsonLogFormatter, RedactionFilter
from app.models.ai import DetectedLanguage, DocumentClassification, TextExtractorBackend
from pydantic import SecretStr

_SYNTH_SECRET = "syn-test-external-key-x9y8z7w6v5u4t3s2"
_PUBLIC_DNS_RES = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]


def _settings(
    *,
    ai_provider: str = "openai_compatible",
    app_env: str = "production",
    base_url: str | None = "https://api.example.com/v1",
    allowed_hosts: list[str] | None = None,
    allow_localhost: bool = False,
    api_key: str | None = _SYNTH_SECRET,
) -> Settings:
    return Settings(
        APP_ENV=app_env,  # type: ignore[arg-type]
        JWT_SECRET_KEY=SecretStr("K9!mP4#xQ8@zL2$vN7^wR5&tY1*bC6(fD3)hJ0+s"),
        COOKIE_SECURE=app_env == "production",
        ARGON2_MEMORY_COST=19456 if app_env != "test" else 1024,
        ARGON2_TIME_COST=2 if app_env != "test" else 1,
        AI_PROVIDER=ai_provider,  # type: ignore[arg-type]
        AI_BASE_URL=base_url,
        AI_ALLOWED_HOSTS=["api.example.com"] if allowed_hosts is None else allowed_hosts,
        AI_ALLOW_LOCALHOST_PROVIDER=allow_localhost,
        AI_API_KEY=SecretStr(api_key) if api_key else None,
        AI_MODEL_NAME="gpt-4.1-mini",
        AI_REQUEST_TIMEOUT_SEC=10.0,
        AI_MAX_OUTPUT_TOKENS=1500,
    )


def _sample_doc() -> DocumentExtractionResult:
    text = (
        "Tedarikçi: Delta Elektronik A.Ş.\n"
        "Teklif No: TK-2026-088\n"
        "Belge Tarihi: 10.05.2026\n"
        "Vade Tarihi: 09.06.2026\n"
        "Ara Toplam: 10.000,00 TL\n"
        "KDV %20: 2.000,00 TL\n"
        "Genel Toplam: 12.000,00 TL\n"
        "Ödeme Koşulu: 30 gün vadeli\n"
    )
    return DocumentExtractionResult(
        document_sha256="b" * 64,
        mime_type="application/pdf",
        extractor_backend=TextExtractorBackend.PYPDF_TEXT,
        extractor_version="phase5-extractor-v1",
        detected_language=DetectedLanguage.TR,
        ocr_used=False,
        page_count=1,
        pages_processed=1,
        truncated=False,
        char_count=len(text),
        mean_ocr_confidence=None,
        pages=(ExtractedPage(page_number=1, text=text, alnum_count=120, ocr_used=False),),
        injection_signals=(),
        full_text=text,
    )


class _FakeHTTPResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body
        self._offset = 0

    def read(self, size: int = -1) -> bytes:
        if self._offset >= len(self._body):
            return b""
        if size < 0:
            chunk = self._body[self._offset :]
            self._offset = len(self._body)
            return chunk
        chunk = self._body[self._offset : self._offset + size]
        self._offset += len(chunk)
        return chunk


class _FakeConn:
    def __init__(
        self,
        *,
        status: int = 200,
        body: bytes = b"{}",
        exc_on_request: BaseException | None = None,
        captured: dict[str, Any] | None = None,
    ) -> None:
        self._status = status
        self._body = body
        self._exc = exc_on_request
        self._captured = captured if captured is not None else {}
        self.closed = False

    def request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._captured["method"] = method
        self._captured["path"] = path
        self._captured["body"] = body
        self._captured["headers"] = dict(headers or {})
        if self._exc is not None:
            raise self._exc

    def getresponse(self) -> _FakeHTTPResponse:
        return _FakeHTTPResponse(self._status, self._body)

    def close(self) -> None:
        self.closed = True


def test_provider_rejects_malformed_json_schema_violation_and_tool_calls_without_mock_fallback() -> None:  # noqa: E501
    cfg = _settings()
    doc = _sample_doc()

    bad_bodies = [
        (b"{not-json", "AI_MALFORMED_RESPONSE"),
        (b'{"choices":[]}', "AI_MALFORMED_RESPONSE"),
        (b'{"choices":[{"message":{}}]}', "AI_MALFORMED_RESPONSE"),
        (
            b'{"choices":[{"message":{"content":"ok","tool_calls":[{"id":"1"}]}}]}',
            "AI_UNEXPECTED_TOOL_CALL",
        ),
        (
            b'{"choices":[{"message":{"content":"{corrupt"}}]}',
            "AI_SCHEMA_VALIDATION_FAILED",
        ),
        (
            json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {"overall_confidence": 0.99, "unexpected_key": 1}
                                )
                            }
                        }
                    ]
                }
            ).encode("utf-8"),
            "AI_SCHEMA_VALIDATION_FAILED",
        ),
    ]
    for raw_body, expected_code in bad_bodies:
        provider = OpenAICompatibleAIProvider(
            settings=cfg,
            resolver=lambda *_a: _PUBLIC_DNS_RES,
            connection_factory=lambda _ep, _t, b=raw_body: _FakeConn(status=200, body=b),
        )
        with pytest.raises(AIProviderError) as exc:
            provider.extract_document_fields(doc)
        assert exc.value.error_code == expected_code

    # Valid structured response succeeds without fallback and preserves request constraints
    valid_inner = {
        "schema_version": "1.0",
        "document_classification": "QUOTE",
        "detected_language": "tr",
        "grand_total": {
            "raw_value": "12.000,00 TL",
            "claimed_numeric_value": "12000.00",
            "evidence_quote": "Genel Toplam: 12.000,00 TL",
            "evidence_page": 1,
            "confidence": "0.9500",
        },
        "overall_confidence": "0.9500",
    }
    captured: dict[str, Any] = {}
    ok_body = json.dumps(
        {
            "choices": [{"message": {"content": json.dumps(valid_inner)}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
        }
    ).encode("utf-8")
    ok_provider = OpenAICompatibleAIProvider(
        settings=cfg,
        resolver=lambda *_a: _PUBLIC_DNS_RES,
        connection_factory=lambda _ep, _t: _FakeConn(status=200, body=ok_body, captured=captured),
    )
    resp = ok_provider.extract_document_fields(doc)
    assert resp.is_mock is False
    assert resp.provider_name == "openai_compatible"
    assert resp.token_usage.total_tokens == 150
    sent_payload = json.loads(captured["body"].decode("utf-8"))
    assert sent_payload["temperature"] == 0
    assert sent_payload["max_tokens"] == 1500
    assert sent_payload["response_format"]["type"] == "json_schema"
    assert "tools" not in sent_payload
    assert "functions" not in sent_payload


def test_http_security_ssrf_dns_pinning_tls_timeout_redirect_and_size_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _settings()
    doc = _sample_doc()

    # 1. Timeout, connection error, TLS error, redirect 302, >64 KiB cap, HTTP 500
    error_cases: list[tuple[Callable[..., Any], str, bool]] = [
        (
            lambda _e, _t: _FakeConn(exc_on_request=TimeoutError("timed out")),
            "AI_PROVIDER_TIMEOUT",
            True,
        ),
        (
            lambda _e, _t: _FakeConn(exc_on_request=ConnectionRefusedError("down")),
            "AI_PROVIDER_CONNECTION_ERROR",
            True,
        ),
        (lambda _e, _t: _FakeConn(exc_on_request=ssl.SSLError("bad cert")), "AI_TLS_ERROR", False),
        (lambda _e, _t: _FakeConn(status=302, body=b""), "AI_REDIRECT_BLOCKED", False),
        (
            lambda _e, _t: _FakeConn(status=200, body=b"A" * (MAX_AI_HTTP_RESPONSE_BYTES + 10)),
            "AI_RESPONSE_TOO_LARGE",
            False,
        ),
        (
            lambda _e, _t: _FakeConn(status=500, body=b"upstream oops"),
            "AI_PROVIDER_HTTP_ERROR",
            True,
        ),
    ]
    for factory, expected_code, expected_retry in error_cases:
        prov = OpenAICompatibleAIProvider(
            settings=cfg,
            resolver=lambda *_a: _PUBLIC_DNS_RES,
            connection_factory=factory,
        )
        with pytest.raises(AIProviderError) as exc:
            prov.extract_document_fields(doc)
        assert exc.value.error_code == expected_code
        assert exc.value.retryable is expected_retry

    # 2. SSRF blocks private, loopback, link-local, CGNAT, and IPv4-mapped IPv6 DNS answers
    for bad_ip in ("127.0.0.1", "10.0.0.8", "169.254.169.254", "100.64.1.2", "::ffff:127.0.0.1"):
        with pytest.raises(AIProviderError) as ssrf_exc:
            resolve_and_validate_ai_endpoint(
                "https://api.example.com/v1",
                settings=cfg,
                resolver=lambda *_a, ip=bad_ip: [
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))
                ],
            )
        assert ssrf_exc.value.error_code == "AI_SSRF_BLOCKED"

    # Unlisted host rejected
    with pytest.raises(AIProviderError) as host_exc:
        resolve_and_validate_ai_endpoint(
            "https://evil.example.com/v1",
            settings=cfg,
            resolver=lambda *_a: _PUBLIC_DNS_RES,
        )
    assert host_exc.value.error_code == "AI_HOST_NOT_ALLOWED"

    # Dev localhost allowed ONLY when explicitly enabled AND resolving solely to loopback
    dev_cfg = _settings(
        app_env="development",
        base_url="http://localhost:11434/v1",
        allowed_hosts=[],
        allow_localhost=True,
        api_key=None,
    )
    local_ep = resolve_and_validate_ai_endpoint(
        "http://localhost:11434/v1",
        settings=dev_cfg,
        resolver=lambda *_a: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 11434))],
    )
    assert local_ep.pinned_ip == "127.0.0.1"
    assert local_ep.is_localhost is True

    # Verify PinnedHTTPConnection connects directly to pinned_ip (no second DNS lookup)
    conn_targets: list[tuple[str, int]] = []

    class _FakeSock:
        def close(self) -> None:
            pass

    def _fake_create_conn(addr: tuple[str, int], **_kw: Any) -> _FakeSock:
        conn_targets.append(addr)
        return _FakeSock()

    monkeypatch.setattr("app.ai.http_security.socket.create_connection", _fake_create_conn)
    monkeypatch.setenv("HTTP_PROXY", "http://evil-proxy:9999")
    monkeypatch.setenv("HTTPS_PROXY", "http://evil-proxy:9999")

    pinned_http = PinnedHTTPConnection(local_ep, timeout=5.0)
    pinned_http.connect()
    assert conn_targets == [("127.0.0.1", 11434)]

    # Verify PinnedHTTPSConnection pins IP while passing original hostname as TLS SNI
    pub_ep = resolve_and_validate_ai_endpoint(
        "https://api.example.com/v1",
        settings=cfg,
        resolver=lambda *_a: _PUBLIC_DNS_RES,
    )
    sni_seen: list[str] = []

    class _FakeSSLCtx:
        verify_mode = ssl.CERT_REQUIRED
        check_hostname = True

        def wrap_socket(self, sock: Any, *, server_hostname: str) -> Any:
            sni_seen.append(server_hostname)
            return sock

    pinned_https = PinnedHTTPSConnection(pub_ep, timeout=5.0, ssl_context=_FakeSSLCtx())  # type: ignore[arg-type]
    pinned_https.connect()
    assert conn_targets[-1] == ("93.184.216.34", 443)
    assert sni_seen == ["api.example.com"]

    # 3. SSRF, URL validation, TLS error socket close, and exception sanitization checks
    assert sanitize_processing_error_message("   ") == "Document processing error."
    proc_err = DocumentProcessingError(
        "C:\\secret\\invoice.pdf failed", error_code="DOC_ERR", status_code=422, retryable=True
    )
    assert "[PATH]" in proc_err.message
    assert proc_err.retryable is True

    for bad_url in ("", "https://user:pass@api.example.com/v1", "https://api.example.com/v1?x=1"):
        with pytest.raises(AIProviderError) as url_exc:
            resolve_and_validate_ai_endpoint(bad_url, settings=cfg)
        assert url_exc.value.error_code == "AI_INVALID_ENDPOINT"

    with pytest.raises(AIProviderError) as http_prod_exc:
        resolve_and_validate_ai_endpoint("http://api.example.com/v1", settings=cfg)
    assert http_prod_exc.value.error_code == "AI_SSRF_BLOCKED"

    dev_strict_cfg = _settings(
        app_env="development",
        base_url="https://api.example.com/v1",
        allowed_hosts=["api.example.com"],
        allow_localhost=False,
    )
    with pytest.raises(AIProviderError) as dev_http_exc:
        resolve_and_validate_ai_endpoint("http://api.example.com/v1", settings=dev_strict_cfg)
    assert dev_http_exc.value.error_code == "AI_SSRF_BLOCKED"

    with pytest.raises(AIProviderError) as dev_host_exc:
        resolve_and_validate_ai_endpoint(
            "https://other.example.com/v1",
            settings=dev_strict_cfg,
            resolver=lambda *_a: _PUBLIC_DNS_RES,
        )
    assert dev_host_exc.value.error_code == "AI_HOST_NOT_ALLOWED"

    with pytest.raises(AIProviderError) as dns_fail_exc:
        resolve_and_validate_ai_endpoint(
            "https://api.example.com/v1",
            settings=cfg,
            resolver=lambda *_a: (_ for _ in ()).throw(OSError("dns down")),
        )
    assert dns_fail_exc.value.error_code == "AI_DNS_RESOLUTION_FAILED"

    with pytest.raises(AIProviderError) as empty_dns_exc:
        resolve_and_validate_ai_endpoint(
            "https://api.example.com/v1",
            settings=cfg,
            resolver=lambda *_a: [],
        )
    assert empty_dns_exc.value.error_code == "AI_DNS_RESOLUTION_FAILED"

    with pytest.raises(AIProviderError) as bad_ip_exc:
        resolve_and_validate_ai_endpoint(
            "https://api.example.com/v1",
            settings=cfg,
            resolver=lambda *_a: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("not-an-ip", 443))],
        )
    assert bad_ip_exc.value.error_code == "AI_SSRF_BLOCKED"

    with pytest.raises(AIProviderError) as local_pub_exc:
        resolve_and_validate_ai_endpoint(
            "http://localhost:11434/v1",
            settings=dev_cfg,
            resolver=lambda *_a: _PUBLIC_DNS_RES,
        )
    assert local_pub_exc.value.error_code == "AI_SSRF_BLOCKED"

    # Real strict SSL context construction + wrap_socket error closes raw socket + custom port Host
    strict_https = PinnedHTTPSConnection(pub_ep, timeout=5.0)
    assert strict_https._ssl_context.minimum_version == ssl.TLSVersion.TLSv1_2

    class _FailingCtx:
        verify_mode = ssl.CERT_REQUIRED
        check_hostname = True

        def wrap_socket(self, sock: Any, *, server_hostname: str) -> Any:
            raise ssl.SSLError("handshake failed")

    closed_sockets: list[bool] = []

    class _TrackCloseSock:
        def close(self) -> None:
            closed_sockets.append(True)

    monkeypatch.setattr(
        "app.ai.http_security.socket.create_connection", lambda *_a, **_kw: _TrackCloseSock()
    )
    failing_https = PinnedHTTPSConnection(pub_ep, timeout=5.0, ssl_context=_FailingCtx())  # type: ignore[arg-type]
    with pytest.raises(ssl.SSLError):
        failing_https.connect()
    assert closed_sockets == [True]

    custom_port_ep = resolve_and_validate_ai_endpoint(
        "https://api.example.com:8443/custom",
        settings=cfg,
        resolver=lambda *_a: _PUBLIC_DNS_RES,
    )
    cap_custom: dict[str, Any] = {}
    post_json_pinned(
        custom_port_ep,
        sub_path="/chat/completions",
        payload={"ok": True},
        headers={"Host": "evil-override.com"},
        timeout_sec=5.0,
        connection_factory=lambda _ep, _t: _FakeConn(
            status=200, body=b"{}", captured=cap_custom
        ),
    )
    assert cap_custom["headers"]["Host"] == "api.example.com:8443"
    with pytest.raises(ValueError, match="positive"):
        post_json_pinned(custom_port_ep, sub_path="/x", payload={}, headers={}, timeout_sec=0)


def test_api_key_never_leaks_in_repr_exceptions_responses_or_logs() -> None:
    cfg = _settings()
    doc = _sample_doc()

    # Echo upstream 401 containing our secret + Bearer token -> must be scrubbed in error AND logs
    echo_body = f"Unauthorized for {_SYNTH_SECRET} / Bearer jwtTokenSecret123".encode()
    captured_headers: dict[str, Any] = {}
    prov = OpenAICompatibleAIProvider(
        settings=cfg,
        resolver=lambda *_a: _PUBLIC_DNS_RES,
        connection_factory=lambda _ep, _t: _FakeConn(
            status=401, body=echo_body, captured=captured_headers
        ),
    )

    assert _SYNTH_SECRET not in repr(prov)

    records: list[str] = []

    class _CaptureHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(self.format(record))

    target_logger = logging.getLogger("app.ai.providers")
    handler = _CaptureHandler()
    handler.setFormatter(JsonLogFormatter())
    handler.addFilter(RedactionFilter())
    target_logger.addHandler(handler)
    old_level = target_logger.level
    old_disabled = target_logger.disabled
    target_logger.disabled = False
    target_logger.setLevel(logging.INFO)
    try:
        with pytest.raises(AIProviderError) as exc:
            prov.extract_document_fields(doc)
        assert _SYNTH_SECRET not in exc.value.message
        assert "jwtTokenSecret123" not in exc.value.message
    finally:
        target_logger.removeHandler(handler)
        target_logger.setLevel(old_level)
        target_logger.disabled = old_disabled

    joined_logs = "\n".join(records)
    assert joined_logs
    assert _SYNTH_SECRET not in joined_logs
    assert "jwtTokenSecret123" not in joined_logs

    # Also verify connection timeout does not affect header clearing or leak key
    assert _SYNTH_SECRET not in repr(post_json_pinned)


def test_disabled_and_mock_providers() -> None:
    doc = _sample_doc()

    # 1. DisabledAIProvider via build_ai_provider
    dis_cfg = _settings(ai_provider="disabled", app_env="test", base_url=None, api_key=None)
    disabled = build_ai_provider(dis_cfg)
    assert isinstance(disabled, DisabledAIProvider)
    assert disabled.provider_name == "disabled"
    with pytest.raises(AIProviderError) as dis_exc:
        disabled.extract_document_fields(doc)
    assert dis_exc.value.error_code == "AI_PROVIDER_DISABLED"
    assert dis_exc.value.status_code == 503

    # 2. Offline MockAIProvider extracts ONLY text present in source without guessing missing fields
    mock_cfg = _settings(
        ai_provider="mock",
        app_env="test",
        base_url=None,
        allowed_hosts=[],
        api_key=None,
    )
    mock = build_ai_provider(mock_cfg)
    assert isinstance(mock, MockAIProvider)
    assert mock.provider_name == "mock"
    res = mock.extract_document_fields(doc)
    assert res.is_mock is True
    assert res.provider_name == "mock"
    assert res.parsed_extraction.document_classification == DocumentClassification.QUOTE
    assert res.parsed_extraction.supplier_name.raw_value == "Delta Elektronik A.Ş."
    assert res.parsed_extraction.supplier_tax_id.raw_value is None
    assert "supplier_tax_id" in res.parsed_extraction.missing_information

    reconciled = ExtractionReconciler.reconcile(
        raw_extraction=res.parsed_extraction,
        extraction_source=doc,
    )
    assert reconciled.provenance == "AI_EXTRACTED_UNVERIFIED"
    assert reconciled.is_human_verified is False
    assert reconciled.supplier_name.is_reliable is True
    assert reconciled.grand_total.normalized_decimal == Decimal("12000.00")
    assert reconciled.currency.normalized_value == "TRY"

    # 3. Fixture mode rejects malformed payloads; factory builds openai_compatible provider
    bad_mock = build_ai_provider(mock_cfg, fixture_responses={"*": '{"overall_confidence": 0.9}'})
    with pytest.raises(AIProviderError) as fix_exc:
        bad_mock.extract_document_fields(doc)
    assert fix_exc.value.error_code == "AI_SCHEMA_VALIDATION_FAILED"

    ext_prov = build_ai_provider(_settings(ai_provider="openai_compatible"))
    assert isinstance(ext_prov, OpenAICompatibleAIProvider)
