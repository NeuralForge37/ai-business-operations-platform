"""Unit tests for structured JSON logging and secret/PII redaction."""

from __future__ import annotations

import json
import logging

from app.core.logging import (
    REDACTED_API_KEY_MARKER,
    REDACTED_JWT_MARKER,
    REDACTED_MARKER,
    REDACTED_PHONE_MARKER,
    REDACTED_TCKN_MARKER,
    JsonLogFormatter,
    RedactionFilter,
    correlation_id_ctx,
    redact_text,
    sanitize_data,
    sanitize_log_data,
)


def test_sanitize_data_redacts_sensitive_keys_and_keeps_metadata() -> None:
    payload = {
        "email": "user@example.com",
        "password": "my super secret phrase",
        "refresh_token": "opaque_secret_value",
        "nested": {
            "Authorization": "Bearer abc.def.ghi",
            "x-csrf-token": "csrf123",
            "token_version": 2,
            "token_family_id": "fam-123",
        },
        "iban": "TR330006100519786457841326",
    }

    cleaned = sanitize_data(payload)

    assert cleaned["email"] == "user@example.com"
    assert cleaned["password"] == REDACTED_MARKER
    assert cleaned["refresh_token"] == REDACTED_MARKER
    assert cleaned["nested"]["Authorization"] == REDACTED_MARKER
    assert cleaned["nested"]["x-csrf-token"] == REDACTED_MARKER
    assert cleaned["nested"]["token_version"] == 2
    assert cleaned["nested"]["token_family_id"] == "fam-123"
    assert cleaned["iban"].endswith("26")
    assert "00061005197864578413" not in cleaned["iban"]


def test_json_formatter_and_filter_redact_tokens_and_inject_correlation_id() -> None:
    token_sample = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjMifQ.sig123"
    record = logging.LogRecord(
        name="app.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=42,
        msg="Auth failed with Bearer %s and password=topsecret",
        args=(token_sample,),
        exc_info=None,
    )
    record.extra_data = {"refresh_token": "raw_refresh", "role": "employee"}

    ctx_token = correlation_id_ctx.set("corr-999")
    try:
        log_filter = RedactionFilter()
        formatter = JsonLogFormatter()
        assert log_filter.filter(record) is True
        output = formatter.format(record)
    finally:
        correlation_id_ctx.reset(ctx_token)

    parsed = json.loads(output)
    assert parsed["correlation_id"] == "corr-999"
    assert token_sample not in parsed["message"]
    assert "topsecret" not in parsed["message"]
    assert parsed["context"]["refresh_token"] == REDACTED_MARKER
    assert parsed["context"]["role"] == "employee"


def test_nested_json_and_embedded_json_string_redacts_secrets_and_pii() -> None:
    req_uuid = "11111111-2222-3333-4444-555555555555"
    ts = "2026-11-30T04:40:00.123456Z"
    embedded_json = json.dumps(
        {
            "ai_api_key": "sk-proj-syntheticTestKey1234567890abcd",
            "x-api-key": "AIzaSyntheticTestKey123456789012345",
            "Authorization": "Bearer syn-bearer-xyz",
            "contact_email": "mehmet.test@corp-example.invalid",
            "phone_number": "+90 555 010 20 30",
            "tckn": "10000000146",
            "vendor_vkn": "1234567890",
            "storage_key": "2026/11/doc-ref.pdf",
        }
    )
    payload = {
        "correlation_id": "corr-nested-1",
        "path": "/api/v1/documents/123/analyze",
        "request_id": req_uuid,
        "timestamp": ts,
        "amount": "125000.00",
        "idempotency_key": "idem-key-12345678",
        "corporate_vkn": "1234567890",
        "headers": [
            {"Authorization": "Basic c3luOnBhc3M="},
            {"Cookie": "refresh_token=syn-cookie-secret; session=abc"},
            {"Set-Cookie": "csrf_token=syn-csrf-999"},
        ],
        "deep_user": {
            "email": "ayse.test@corp-example.invalid",
            "phone": "0555 010 20 30",
            "national_id": "10000000146",
            "iban_spaced": "TR33 0006 1005 1978 6457 8413 26",
            "notes": "Call +1 (202) 555-0199 or email ali.veli@corp-example.invalid",
        },
        "raw_json_body": embedded_json,
    }

    cleaned = sanitize_log_data(payload)
    serialized = json.dumps(cleaned)

    # All secrets and PII must be masked
    for leaked in (
        "sk-proj-syntheticTestKey1234567890abcd",
        "AIzaSyntheticTestKey123456789012345",
        "syn-bearer-xyz",
        "c3luOnBhc3M=",
        "syn-cookie-secret",
        "syn-csrf-999",
        "ayse.test@corp-example.invalid",
        "mehmet.test@corp-example.invalid",
        "ali.veli@corp-example.invalid",
        "0555 010 20 30",
        "555-0199",
        "10000000146",
        "0006 1005 1978 6457",
    ):
        assert leaked not in serialized

    assert cleaned["deep_user"]["email"] == "a***@corp-example.invalid"
    assert cleaned["deep_user"]["phone"] == REDACTED_PHONE_MARKER
    assert cleaned["deep_user"]["national_id"] == REDACTED_TCKN_MARKER
    assert cleaned["deep_user"]["iban_spaced"].endswith("26")
    assert REDACTED_PHONE_MARKER in cleaned["deep_user"]["notes"]

    embedded_parsed = json.loads(cleaned["raw_json_body"])
    assert embedded_parsed["ai_api_key"] == REDACTED_MARKER
    assert embedded_parsed["x-api-key"] == REDACTED_MARKER
    assert embedded_parsed["Authorization"] == REDACTED_MARKER
    assert embedded_parsed["contact_email"] == "m***@corp-example.invalid"
    assert embedded_parsed["phone_number"] == REDACTED_PHONE_MARKER
    assert embedded_parsed["tckn"] == REDACTED_TCKN_MARKER

    # Operational / debugging metadata must remain intact
    assert cleaned["correlation_id"] == "corr-nested-1"
    assert cleaned["path"] == "/api/v1/documents/123/analyze"
    assert cleaned["request_id"] == req_uuid
    assert cleaned["timestamp"] == ts
    assert cleaned["amount"] == "125000.00"
    assert cleaned["idempotency_key"] == "idem-key-12345678"
    assert cleaned["corporate_vkn"] == "1234567890"
    assert embedded_parsed["vendor_vkn"] == "1234567890"
    assert embedded_parsed["storage_key"] == "2026/11/doc-ref.pdf"


def test_exception_and_http_error_logs_mask_secrets_and_preserve_debug_fields() -> None:
    syn_jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxIn0.syn_sig_abc"
    syn_key = "sk-live-syntheticKey9876543210abcdef"
    try:
        raise RuntimeError(
            f"Upstream POST https://llm.example.com/v1?api_key={syn_key}&token=syn-qtok&page=2 "
            f"failed for user.demo@corp-example.invalid tckn=10000000146 jwt={syn_jwt}"
        )
    except RuntimeError as exc:
        exc_info = (type(exc), exc, exc.__traceback__)

    record = logging.LogRecord(
        name="app.http",
        level=logging.ERROR,
        pathname=__file__,
        lineno=99,
        msg=(
            "HTTP 502 error on POST /api/v1/documents/1/analyze: "
            "Authorization: Bearer syn-hdr-tok Cookie: sid=syn-sid; password=syn-pwd "
            "phone=+90 555 010 20 30"
        ),
        args=(),
        exc_info=exc_info,
    )
    record.extra_data = {
        "method": "POST",
        "path": "/api/v1/documents/1/analyze",
        "status_code": 502,
        "upstream_error": ValueError(f"Auth Basic c3luOnNlY3JldA== key={syn_key}"),
    }

    ctx_token = correlation_id_ctx.set("corr-http-502")
    try:
        log_filter = RedactionFilter()
        formatter = JsonLogFormatter()
        assert log_filter.filter(record) is True
        output = formatter.format(record)
    finally:
        correlation_id_ctx.reset(ctx_token)

    parsed = json.loads(output)
    for secret_or_pii in (
        syn_key,
        syn_jwt,
        "syn-qtok",
        "syn-hdr-tok",
        "syn-sid",
        "syn-pwd",
        "c3luOnNlY3JldA==",
        "user.demo@corp-example.invalid",
        "10000000146",
        "555 010 20 30",
    ):
        assert secret_or_pii not in output

    assert parsed["correlation_id"] == "corr-http-502"
    assert parsed["exception_type"] == "RuntimeError"
    assert "api_key=[REDACTED]" in parsed["exception_message"]
    assert "token=[REDACTED]" in parsed["exception_message"]
    assert REDACTED_JWT_MARKER in parsed["exception_message"]
    assert REDACTED_TCKN_MARKER in parsed["exception_message"]
    assert "u***@corp-example.invalid" in parsed["exception_message"]
    assert "&page=2" in parsed["exception_message"]
    assert REDACTED_API_KEY_MARKER in parsed["context"]["upstream_error"]
    assert parsed["context"]["method"] == "POST"
    assert parsed["context"]["path"] == "/api/v1/documents/1/analyze"
    assert parsed["context"]["status_code"] == 502
    assert "ValueError:" in parsed["context"]["upstream_error"]


def test_audit_default_sanitize_preserves_email_while_masking_tokens_and_tckn() -> None:
    audit_payload = {
        "email": "requester@corp-example.invalid",
        "tckn": "10000000146",
        "raw": "Authorization: Bearer syn-tok-1 key=AIzaSyntheticTestKey123456789012345",
        "cookie": "refresh_token=abc",
    }
    cleaned = sanitize_data(audit_payload)
    # FAZ 2/3/4 audit compatibility: explicit email field retained unless redact_pii=True
    assert cleaned["email"] == "requester@corp-example.invalid"
    assert cleaned["cookie"] == REDACTED_MARKER
    # Standalone TCKN checksum, API keys, and Bearer tokens are always redacted
    assert cleaned["tckn"] == REDACTED_TCKN_MARKER
    assert "syn-tok-1" not in cleaned["raw"]
    assert "AIzaSyntheticTestKey123456789012345" not in cleaned["raw"]
    assert REDACTED_API_KEY_MARKER in redact_text("AIzaSyntheticTestKey123456789012345")


def test_redaction_edge_cases_depth_cap_dict_args_and_configure_logging() -> None:
    # Non-JSON brace text falls through safely; invalid TCKN and short "+12 34" preserved
    raw_msg = "{not valid json Bearer syn-secret-val} num=12345678901 ref=+12 34"
    cleaned_msg = redact_text(raw_msg, redact_pii=True)
    assert "syn-secret-val" not in cleaned_msg
    assert "12345678901" in cleaned_msg
    assert "+12 34" in cleaned_msg

    # Recursion depth cap stops deeply nested objects safely
    deep: dict[str, object] = {"email": "a@b.example"}
    for _ in range(20):
        deep = {"child": deep}
    capped = sanitize_log_data(deep)
    assert capped is not None

    # Dict-style logging args work seamlessly through RedactionFilter
    dict_rec = logging.LogRecord(
        name="app.dict",
        level=logging.INFO,
        pathname=__file__,
        lineno=10,
        msg="Request by %(email)s on %(path)s",
        args={"email": "ayse@corp-example.invalid", "path": "/api/v1/policies"},
        exc_info=None,
    )
    assert RedactionFilter().filter(dict_rec) is True
    formatted = json.loads(JsonLogFormatter().format(dict_rec))
    assert "a***@corp-example.invalid" in formatted["message"]
    assert "/api/v1/policies" in formatted["message"]

    # configure_logging wires handler & filter cleanly
    from app.core.logging import configure_logging

    root = logging.getLogger()
    orig_handlers = list(root.handlers)
    orig_level = root.level
    try:
        configure_logging("INFO")
        assert len(root.handlers) == 1
        assert isinstance(root.handlers[0].formatter, JsonLogFormatter)
    finally:
        root.handlers.clear()
        for h in orig_handlers:
            root.addHandler(h)
        root.setLevel(orig_level)
