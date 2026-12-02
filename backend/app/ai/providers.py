"""AI provider protocol, offline mock/test provider, disabled stub, and SSRF-safe LLM client."""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

from pydantic import ValidationError

from app.ai.document_processor import DocumentExtractionResult
from app.ai.exceptions import AIProviderError, sanitize_processing_error_message
from app.ai.http_security import (
    MAX_AI_HTTP_RESPONSE_BYTES,
    ValidatedEndpoint,
    post_json_pinned,
    resolve_and_validate_ai_endpoint,
)
from app.ai.prompt_security import (
    BuiltExtractionPrompt,
    build_document_extraction_prompt,
    sanitize_prompt_for_logging,
)
from app.core.config import Settings
from app.models.ai import DocumentClassification
from app.schemas.ai import (
    EXTRACTION_SCHEMA_VERSION,
    RawAIDocumentExtraction,
    TokenUsage,
    parse_strict_json_object,
)

logger = logging.getLogger(__name__)

_MOCK_SUPPLIER_RE = re.compile(
    r"(?im)^(?:tedarik[çc]i|sat[ıi]c[ıi]|vendor|supplier|company|firma)\s*[:=]\s*([^\r\n]{2,160})$"
)
_MOCK_TAX_ID_RE = re.compile(
    r"(?i)\b(?:v\.?k\.?n\.?|vergi\s*(?:kimlik\s*)?no|tax\s*id|vat\s*(?:id|no))\b"
    r"\s*[:=#]?\s*([A-Za-z]{0,2}[0-9][A-Za-z0-9-]{4,20})"
)
_MOCK_DOC_NUM_RE = re.compile(
    r"(?im)\b(?:fatura\s*no|teklif\s*no|belge\s*no|invoice\s*(?:no|number|#)|"
    r"quote\s*(?:no|number|#))\b\s*[:=#]?\s*([A-Za-z0-9/_-]{2,40})"
)
_MOCK_DOC_DATE_RE = re.compile(
    r"(?im)\b(?:fatura\s*tarihi|belge\s*tarihi|d[üu]zenleme\s*tarihi|"
    r"invoice\s*date|document\s*date)\b\s*[:=]\s*([^\r\n;|]{4,32})"
)
_MOCK_DUE_DATE_RE = re.compile(
    r"(?im)\b(?:vade\s*tarihi|son\s*[öo]deme\s*tarihi|due\s*date)\b\s*[:=]\s*([^\r\n;|]{4,32})"
)
_MOCK_PAYMENT_RE = re.compile(
    r"(?im)^(?:[öo]deme\s*(?:ko[şs]ulu|[şs]art[ıi]|vadesi)|payment\s*terms?)\s*[:=]\s*([^\r\n]{2,160})$"
)
_MOCK_SUBTOTAL_RE = re.compile(
    r"(?im)\b(?:ara\s*toplam|subtotal|net\s*toplam)\b\s*[:=]?\s*"
    r"((?:TRY|TL|USD|EUR|\$|€|₺)?\s*[0-9][0-9.,]*(?:\s*(?:TRY|TL|USD|EUR|\$|€|₺))?)"
)
_MOCK_VAT_RATE_RE = re.compile(
    r"(?im)\b(?:kdv\s*oran[ıi]|kdv|vat\s*rate|vat)\b\s*[:=]?\s*(%\s*[0-9.,]+|[0-9.,]+\s*%)"
)
_MOCK_VAT_AMT_RE = re.compile(
    r"(?im)\b(?:kdv\s*tutar[ıi]|kdv\s*toplam[ıi]|vat\s*amount|tax\s*amount)\b\s*[:=]?\s*"
    r"((?:TRY|TL|USD|EUR|\$|€|₺)?\s*[0-9][0-9.,]*(?:\s*(?:TRY|TL|USD|EUR|\$|€|₺))?)"
)
_MOCK_GRAND_TOTAL_RE = re.compile(
    r"(?im)\b(?:genel\s*toplam|grand\s*total|invoice\s*total|total\s*amount)\b\s*[:=]?\s*"
    r"((?:TRY|TL|USD|EUR|\$|€|₺)?\s*[0-9][0-9.,]*(?:\s*(?:TRY|TL|USD|EUR|\$|€|₺))?)"
)
_MOCK_CURRENCY_RE = re.compile(r"(?i)\b(?:para\s*birimi|currency)\b\s*[:=]\s*([A-Za-z$€₺]{1,8})")


@dataclass(frozen=True)
class AIProviderResponse:
    """Structured extraction output returned by any configured AI provider."""

    provider_name: str
    model_name: str
    prompt_version: str
    schema_version: str
    raw_json_text: str
    parsed_extraction: RawAIDocumentExtraction
    token_usage: TokenUsage
    latency_ms: int
    is_mock: bool


class AIProvider(Protocol):
    """Protocol implemented by mock, disabled, and OpenAI-compatible AI providers."""

    @property
    def provider_name(self) -> str: ...

    @property
    def model_name(self) -> str: ...

    def extract_document_fields(
        self,
        extraction_source: DocumentExtractionResult,
        *,
        prompt: BuiltExtractionPrompt | None = None,
    ) -> AIProviderResponse: ...


class DisabledAIProvider:
    """Fail-closed provider used when AI_PROVIDER='disabled'."""

    def __init__(self, *, model_name: str = "disabled") -> None:
        self._model_name = model_name

    @property
    def provider_name(self) -> str:
        return "disabled"

    @property
    def model_name(self) -> str:
        return self._model_name

    def extract_document_fields(
        self,
        extraction_source: DocumentExtractionResult,
        *,
        prompt: BuiltExtractionPrompt | None = None,
    ) -> AIProviderResponse:
        raise AIProviderError(
            "AI extraction provider is disabled by configuration.",
            error_code="AI_PROVIDER_DISABLED",
            status_code=503,
        )


def _find_first_match(
    pages: tuple[Any, ...],
    pattern: re.Pattern[str],
) -> tuple[str, str, int] | None:
    for page in pages:
        m = pattern.search(page.text)
        if m is not None:
            raw_val = m.group(1).strip()
            snippet = " ".join(m.group(0).split())[:240]
            if raw_val and snippet:
                return raw_val, snippet, int(page.page_number)
    return None


def _build_field_dict(
    hit: tuple[str, str, int] | None,
    *,
    confidence: str = "0.7500",
) -> dict[str, Any]:
    if hit is None:
        return {
            "raw_value": None,
            "claimed_numeric_value": None,
            "evidence_quote": None,
            "evidence_page": None,
            "confidence": "0.0000",
        }
    raw_val, quote, page_num = hit
    return {
        "raw_value": raw_val,
        "claimed_numeric_value": None,
        "evidence_quote": quote[:240],
        "evidence_page": page_num,
        "confidence": confidence,
    }


def _detect_mock_classification(text: str) -> str:
    lowered = text.lower()
    if "proforma" in lowered:
        return DocumentClassification.PROFORMA.value
    if "fatura" in lowered or "invoice" in lowered:
        return DocumentClassification.INVOICE.value
    if "teklif" in lowered or "quote" in lowered or "quotation" in lowered:
        return DocumentClassification.QUOTE.value
    return DocumentClassification.UNKNOWN.value


class MockAIProvider:
    """Offline deterministic test/demo provider producing unverified responses only."""

    def __init__(
        self,
        *,
        model_name: str = "mock-deterministic-v1",
        max_input_chars: int = 16000,
        fixture_responses: Mapping[str, dict[str, Any] | str] | None = None,
    ) -> None:
        self._model_name = model_name
        self._max_input_chars = max_input_chars
        self._fixture_responses = dict(fixture_responses or {})

    @property
    def provider_name(self) -> str:
        return "mock"

    @property
    def model_name(self) -> str:
        return self._model_name

    def extract_document_fields(
        self,
        extraction_source: DocumentExtractionResult,
        *,
        prompt: BuiltExtractionPrompt | None = None,
    ) -> AIProviderResponse:
        start_mono = time.monotonic()
        built = prompt or build_document_extraction_prompt(
            extraction_source,
            redact_pii=False,
            max_input_chars=self._max_input_chars,
        )

        # Controlled fixture mode for tests
        fixture_key = (
            extraction_source.document_sha256
            if extraction_source.document_sha256 in self._fixture_responses
            else ("*" if "*" in self._fixture_responses else None)
        )
        if fixture_key is not None:
            raw_fixture = self._fixture_responses[fixture_key]
            try:
                if isinstance(raw_fixture, str):
                    raw_text = raw_fixture
                    parsed = RawAIDocumentExtraction.parse_strict_json(raw_fixture)
                else:
                    raw_text = json.dumps(raw_fixture, ensure_ascii=False)
                    parsed = RawAIDocumentExtraction.model_validate(raw_fixture)
            except (ValueError, ValidationError) as exc:
                raise AIProviderError(
                    f"Mock fixture failed AI extraction schema validation: {exc}",
                    error_code="AI_SCHEMA_VALIDATION_FAILED",
                    status_code=422,
                ) from exc
            latency_ms = max(0, int((time.monotonic() - start_mono) * 1000))
            return AIProviderResponse(
                provider_name=self.provider_name,
                model_name=self.model_name,
                prompt_version=built.prompt_version,
                schema_version=EXTRACTION_SCHEMA_VERSION,
                raw_json_text=raw_text,
                parsed_extraction=parsed,
                token_usage=TokenUsage(input_tokens=0, output_tokens=0, total_tokens=0),
                latency_ms=latency_ms,
                is_mock=True,
            )

        # Deterministic offline extraction directly over verified source pages (never fabricates)
        pages = extraction_source.pages
        supplier_hit = _find_first_match(pages, _MOCK_SUPPLIER_RE)
        tax_hit = _find_first_match(pages, _MOCK_TAX_ID_RE)
        doc_num_hit = _find_first_match(pages, _MOCK_DOC_NUM_RE)
        doc_date_hit = _find_first_match(pages, _MOCK_DOC_DATE_RE)
        due_date_hit = _find_first_match(pages, _MOCK_DUE_DATE_RE)
        pay_hit = _find_first_match(pages, _MOCK_PAYMENT_RE)
        sub_hit = _find_first_match(pages, _MOCK_SUBTOTAL_RE)
        vat_rate_hit = _find_first_match(pages, _MOCK_VAT_RATE_RE)
        vat_amt_hit = _find_first_match(pages, _MOCK_VAT_AMT_RE)
        grand_hit = _find_first_match(pages, _MOCK_GRAND_TOTAL_RE)
        cur_hit = _find_first_match(pages, _MOCK_CURRENCY_RE)

        if cur_hit is None:
            for money_hit in (grand_hit, sub_hit, vat_amt_hit):
                if money_hit is None:
                    continue
                val_u = money_hit[0].upper()
                if "TRY" in val_u or "TL" in val_u or "₺" in val_u:
                    cur_hit = ("TRY", money_hit[1], money_hit[2])
                    break
                if "USD" in val_u or "$" in val_u:
                    cur_hit = ("USD", money_hit[1], money_hit[2])
                    break
                if "EUR" in val_u or "€" in val_u:
                    cur_hit = ("EUR", money_hit[1], money_hit[2])
                    break

        scalar_hits = {
            "supplier_name": supplier_hit,
            "supplier_tax_id": tax_hit,
            "document_number": doc_num_hit,
            "document_date": doc_date_hit,
            "due_date": due_date_hit,
            "currency": cur_hit,
            "vat_rate": vat_rate_hit,
            "vat_amount": vat_amt_hit,
            "subtotal": sub_hit,
            "grand_total": grand_hit,
            "payment_terms": pay_hit,
        }
        missing = [name for name, h in scalar_hits.items() if h is None]
        found_count = len(scalar_hits) - len(missing)
        conf = (
            Decimal("0.7500")
            if found_count >= 3
            else Decimal("0.4000")
            if found_count > 0
            else Decimal("0.0000")
        )

        payload_dict: dict[str, Any] = {
            "schema_version": EXTRACTION_SCHEMA_VERSION,
            "document_classification": _detect_mock_classification(extraction_source.full_text),
            "detected_language": extraction_source.detected_language.value,
            **{k: _build_field_dict(v) for k, v in scalar_hits.items()},
            "line_items": [],
            "missing_information": missing,
            "model_notes": ["Offline deterministic mock extraction; human review required."],
            "overall_confidence": str(conf),
        }
        raw_text = json.dumps(payload_dict, ensure_ascii=False)
        parsed = RawAIDocumentExtraction.parse_strict_json(raw_text)
        latency_ms = max(0, int((time.monotonic() - start_mono) * 1000))
        return AIProviderResponse(
            provider_name=self.provider_name,
            model_name=self.model_name,
            prompt_version=built.prompt_version,
            schema_version=EXTRACTION_SCHEMA_VERSION,
            raw_json_text=raw_text,
            parsed_extraction=parsed,
            token_usage=TokenUsage(input_tokens=0, output_tokens=0, total_tokens=0),
            latency_ms=latency_ms,
            is_mock=True,
        )


def _scrub_secret_from_text(text: str, secret_value: str | None) -> str:
    cleaned = text
    if secret_value:
        cleaned = cleaned.replace(secret_value, "[REDACTED_API_KEY]")
    return sanitize_processing_error_message(cleaned)


class OpenAICompatibleAIProvider:
    """HTTP JSON-schema AI provider with DNS pinning, SSRF lockout, and zero mock fallback."""

    def __init__(
        self,
        *,
        settings: Settings,
        connection_factory: Callable[[ValidatedEndpoint, float], Any] | None = None,
        resolver: Callable[..., list[Any]] | None = None,
    ) -> None:
        self._settings = settings
        self._connection_factory = connection_factory
        self._resolver = resolver

    def __repr__(self) -> str:
        return (
            f"OpenAICompatibleAIProvider(model={self._settings.AI_MODEL_NAME!r}, "
            f"env={self._settings.APP_ENV!r})"
        )

    @property
    def provider_name(self) -> str:
        return "openai_compatible"

    @property
    def model_name(self) -> str:
        return self._settings.AI_MODEL_NAME

    def extract_document_fields(
        self,
        extraction_source: DocumentExtractionResult,
        *,
        prompt: BuiltExtractionPrompt | None = None,
    ) -> AIProviderResponse:
        if not self._settings.AI_BASE_URL:
            raise AIProviderError(
                "AI_BASE_URL is not configured for openai_compatible provider.",
                error_code="AI_INVALID_ENDPOINT",
                status_code=400,
            )

        endpoint = resolve_and_validate_ai_endpoint(
            self._settings.AI_BASE_URL,
            settings=self._settings,
            resolver=self._resolver,
        )
        built = prompt or build_document_extraction_prompt(
            extraction_source,
            redact_pii=self._settings.AI_REDACT_PII_BEFORE_EXTERNAL_LLM,
            max_input_chars=self._settings.AI_MAX_INPUT_CHARS,
        )

        # Explicitly omit tool/function declarations and pin temperature=0 for determinism
        request_payload: dict[str, Any] = {
            "model": self._settings.AI_MODEL_NAME,
            "temperature": 0,
            "max_tokens": self._settings.AI_MAX_OUTPUT_TOKENS,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "document_extraction_v1",
                    "strict": True,
                    "schema": RawAIDocumentExtraction.export_json_schema(),
                },
            },
            "messages": [
                {"role": "system", "content": built.system_prompt},
                {"role": "user", "content": built.user_prompt},
            ],
        }

        secret_raw: str | None = (
            self._settings.AI_API_KEY.get_secret_value()
            if self._settings.AI_API_KEY is not None
            else None
        )
        headers: dict[str, str] = {}
        if secret_raw:
            headers["Authorization"] = f"Bearer {secret_raw}"

        start_mono = time.monotonic()
        try:
            status_code, raw_body = post_json_pinned(
                endpoint,
                sub_path="/chat/completions",
                payload=request_payload,
                headers=headers,
                timeout_sec=self._settings.AI_REQUEST_TIMEOUT_SEC,
                max_response_bytes=MAX_AI_HTTP_RESPONSE_BYTES,
                connection_factory=self._connection_factory,
            )
        finally:
            headers.clear()

        latency_ms = max(0, int((time.monotonic() - start_mono) * 1000))
        body_text = raw_body.decode("utf-8", errors="replace")

        if status_code < 200 or status_code >= 300:
            safe_detail = _scrub_secret_from_text(body_text[:200], secret_raw)
            logger.warning(
                "AI provider returned HTTP error",
                extra={
                    "extra_data": {
                        "provider": self.provider_name,
                        "model": self.model_name,
                        "status_code": status_code,
                        "latency_ms": latency_ms,
                        "detail": safe_detail,
                    }
                },
            )
            raise AIProviderError(
                f"AI provider returned HTTP {status_code}: {safe_detail}",
                error_code="AI_PROVIDER_HTTP_ERROR",
                status_code=502,
                retryable=status_code == 429 or status_code >= 500,
            )

        try:
            outer_obj = parse_strict_json_object(body_text)
        except ValueError as exc:
            safe_err = _scrub_secret_from_text(str(exc), secret_raw)
            raise AIProviderError(
                f"AI provider returned malformed JSON envelope: {safe_err}",
                error_code="AI_MALFORMED_RESPONSE",
                status_code=502,
            ) from exc

        choices = outer_obj.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise AIProviderError(
                "AI provider envelope missing valid choices[0] entry.",
                error_code="AI_MALFORMED_RESPONSE",
                status_code=502,
            )
        message_obj = choices[0].get("message")
        if not isinstance(message_obj, dict):
            raise AIProviderError(
                "AI provider response missing message object.",
                error_code="AI_MALFORMED_RESPONSE",
                status_code=502,
            )
        if message_obj.get("tool_calls") or message_obj.get("function_call"):
            raise AIProviderError(
                "AI provider attempted forbidden tool/function call in extraction mode.",
                error_code="AI_UNEXPECTED_TOOL_CALL",
                status_code=422,
            )

        content_raw = message_obj.get("content")
        if not isinstance(content_raw, str) or not content_raw.strip():
            raise AIProviderError(
                "AI provider returned empty or non-string message content.",
                error_code="AI_MALFORMED_RESPONSE",
                status_code=502,
            )

        try:
            parsed = RawAIDocumentExtraction.parse_strict_json(content_raw)
        except (ValueError, ValidationError) as exc:
            safe_err = _scrub_secret_from_text(str(exc), secret_raw)
            raise AIProviderError(
                f"AI extraction content violated strict schema: {safe_err}",
                error_code="AI_SCHEMA_VALIDATION_FAILED",
                status_code=422,
            ) from exc

        usage_raw = outer_obj.get("usage")
        token_usage = TokenUsage()
        if isinstance(usage_raw, dict):
            try:
                token_usage = TokenUsage(
                    input_tokens=int(usage_raw.get("prompt_tokens", 0) or 0),
                    output_tokens=int(usage_raw.get("completion_tokens", 0) or 0),
                    total_tokens=int(usage_raw.get("total_tokens", 0) or 0),
                )
            except (TypeError, ValueError, ValidationError):
                token_usage = TokenUsage()

        logger.info(
            "AI extraction completed",
            extra={
                "extra_data": {
                    "provider": self.provider_name,
                    "model": self.model_name,
                    "prompt_version": built.prompt_version,
                    "latency_ms": latency_ms,
                    "preview": sanitize_prompt_for_logging(content_raw, max_len=120),
                }
            },
        )
        return AIProviderResponse(
            provider_name=self.provider_name,
            model_name=self.model_name,
            prompt_version=built.prompt_version,
            schema_version=EXTRACTION_SCHEMA_VERSION,
            raw_json_text=content_raw,
            parsed_extraction=parsed,
            token_usage=token_usage,
            latency_ms=latency_ms,
            is_mock=False,
        )


def build_ai_provider(
    settings: Settings,
    *,
    fixture_responses: Mapping[str, dict[str, Any] | str] | None = None,
    connection_factory: Callable[[ValidatedEndpoint, float], Any] | None = None,
    resolver: Callable[..., list[Any]] | None = None,
) -> AIProvider:
    """Instantiate configured AI provider strictly matching Settings.AI_PROVIDER."""
    if settings.AI_PROVIDER == "disabled":
        return DisabledAIProvider(model_name=settings.AI_MODEL_NAME)
    if settings.AI_PROVIDER == "mock":
        return MockAIProvider(
            model_name=settings.AI_MODEL_NAME,
            max_input_chars=settings.AI_MAX_INPUT_CHARS,
            fixture_responses=fixture_responses,
        )
    if settings.AI_PROVIDER == "openai_compatible":
        return OpenAICompatibleAIProvider(
            settings=settings,
            connection_factory=connection_factory,
            resolver=resolver,
        )
    raise AIProviderError(
        f"Unsupported AI_PROVIDER setting: {settings.AI_PROVIDER}",
        error_code="AI_PROVIDER_INVALID",
        status_code=500,
    )
