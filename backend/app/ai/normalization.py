"""Deterministic Turkish & English financial normalization using strict Decimal arithmetic."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Literal

from app.core.types import quantize_decimal, quantize_money, quantize_tax_rate

_MATH_TOLERANCE = Decimal("0.01")

_CURRENCY_TOKEN_RE = re.compile(
    r"(?i)(?:US\$|\$|€|₺|\bTÜRK\s+LİRASI\b|\bTURK\s+LIRASI\b|\bUS\s+DOLLAR\b|"
    r"\bTRY\b|\bTL\b|\bUSD\b|\bEUR\b|\bEURO\b|\bAVRO\b|\bDOLAR\b|"
    r"£|\bGBP\b|\bCHF\b|\bJPY\b|\bRUB\b)"
)

_TAX_LABEL_PREFIX_RE = re.compile(
    r"(?i)^(?:vergi\s*(?:kimlik\s*)?(?:no|numarası|numarasi)|v\.?\s*k\.?\s*n\.?|"
    r"tax\s*(?:id|number|no)|vat\s*(?:id|no|number)|tin)\s*[:=#-]?\s*"
)
_DATE_LABEL_PREFIX_RE = re.compile(
    r"(?i)^(?:fatura\s+tarihi|belge\s+tarihi|düzenleme\s+tarihi|vade\s+tarihi|"
    r"son\s+[öo]deme\s+tarihi|tarih|invoice\s+date|document\s+date|due\s+date|date)\s*[:=#]?\s*"
)
_VAT_LABEL_PREFIX_RE = re.compile(
    r"(?i)^(?:k\.?d\.?v\.?|v\.?a\.?t\.?|tax\s*rate|vergi\s*oran[ıi]|oran)\s*[:=#-]?\s*"
)

_TR_MONTHS: dict[str, int] = {
    "ocak": 1,
    "oca": 1,
    "subat": 2,
    "sub": 2,
    "mart": 3,
    "mar": 3,
    "nisan": 4,
    "nis": 4,
    "mayis": 5,
    "may": 5,
    "haziran": 6,
    "haz": 6,
    "temmuz": 7,
    "tem": 7,
    "agustos": 8,
    "agu": 8,
    "eylul": 9,
    "eyl": 9,
    "ekim": 10,
    "eki": 10,
    "kasim": 11,
    "kas": 11,
    "aralik": 12,
    "ara": 12,
}
_EN_MONTHS: dict[str, int] = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}

_TR_FOLD_MAP = str.maketrans(
    {
        "İ": "i",
        "I": "i",
        "ı": "i",
        "Ğ": "g",
        "ğ": "g",
        "Ü": "u",
        "ü": "u",
        "Ş": "s",
        "ş": "s",
        "Ö": "o",
        "ö": "o",
        "Ç": "c",
        "ç": "c",
    }
)


class NormalizationStatus(StrEnum):
    OK = "OK"
    AMBIGUOUS = "AMBIGUOUS"
    INVALID = "INVALID"


class NormalizationConfidence(StrEnum):
    HIGH = "HIGH"
    LOW = "LOW"
    NONE = "NONE"


@dataclass(frozen=True)
class NormalizedCurrencyResult:
    status: NormalizationStatus
    confidence: NormalizationConfidence
    currency: str | None
    raw_evidence: str
    reason_code: str | None = None


@dataclass(frozen=True)
class NormalizedDecimalResult:
    status: NormalizationStatus
    confidence: NormalizationConfidence
    value: Decimal | None
    raw_evidence: str
    reason_code: str | None = None


@dataclass(frozen=True)
class NormalizedMoneyResult:
    status: NormalizationStatus
    confidence: NormalizationConfidence
    amount: Decimal | None
    currency: str | None
    raw_evidence: str
    reason_code: str | None = None


@dataclass(frozen=True)
class NormalizedVatRateResult:
    status: NormalizationStatus
    confidence: NormalizationConfidence
    rate: Decimal | None
    percentage: Decimal | None
    raw_evidence: str
    reason_code: str | None = None


@dataclass(frozen=True)
class NormalizedDateResult:
    status: NormalizationStatus
    confidence: NormalizationConfidence
    value: date | None
    raw_evidence: str
    reason_code: str | None = None


@dataclass(frozen=True)
class NormalizedDocumentDatesResult:
    status: NormalizationStatus
    document_date: NormalizedDateResult | None
    due_date: NormalizedDateResult | None
    due_date_before_document_date: bool
    reason_code: str | None = None


@dataclass(frozen=True)
class NormalizedTaxIdResult:
    status: NormalizationStatus
    confidence: NormalizationConfidence
    normalized_tax_id: str | None
    country_hint: str | None
    kind: str | None
    checksum_valid: bool | None
    raw_evidence: str
    reason_code: str | None = None


@dataclass(frozen=True)
class LineItemInput:
    description: str
    quantity_raw: str | Decimal | int
    unit_price_raw: str | Decimal | int
    vat_rate_raw: str | Decimal | int | None = None
    declared_line_subtotal_raw: str | Decimal | int | None = None
    declared_line_tax_raw: str | Decimal | int | None = None
    declared_line_total_raw: str | Decimal | int | None = None
    currency_raw: str | None = None


@dataclass(frozen=True)
class NormalizedLineItem:
    description: str
    quantity: Decimal | None
    unit_price: Decimal | None
    vat_rate: Decimal | None
    currency: str | None
    computed_line_subtotal: Decimal | None
    computed_line_tax: Decimal | None
    computed_line_total: Decimal | None
    declared_line_subtotal: Decimal | None
    declared_line_tax: Decimal | None
    declared_line_total: Decimal | None
    math_mismatch: bool
    errors: tuple[str, ...]
    raw_evidence: dict[str, str | None]


@dataclass(frozen=True)
class NormalizedDocumentTotals:
    currency: str | None
    line_items: tuple[NormalizedLineItem, ...]
    computed_subtotal: Decimal | None
    computed_vat_total: Decimal | None
    computed_grand_total: Decimal | None
    declared_subtotal: Decimal | None
    declared_vat_total: Decimal | None
    declared_grand_total: Decimal | None
    grand_total_discrepancy: Decimal | None
    has_discrepancy: bool
    errors: tuple[str, ...]
    raw_evidence: dict[str, str | None]


def _reject_float_or_bool(value: object, *, field_name: str = "value") -> None:
    if isinstance(value, float):
        raise TypeError(f"float is forbidden for financial {field_name}; pass Decimal or str.")
    if isinstance(value, bool):
        raise TypeError(f"bool is forbidden for financial {field_name}.")


def _fold_turkish_ascii(raw: str) -> str:
    translated = raw.translate(_TR_FOLD_MAP)
    decomposed = unicodedata.normalize("NFKD", translated)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return " ".join(stripped.lower().split())


def _canonical_currency_token(token: str) -> tuple[str | None, bool]:
    folded = _fold_turkish_ascii(token).upper()
    if folded in {"TRY", "TL", "₺", "TURK LIRASI"}:
        return "TRY", True
    if folded in {"USD", "$", "US$", "DOLAR", "US DOLLAR"}:
        return "USD", True
    if folded in {"EUR", "€", "EURO", "AVRO"}:
        return "EUR", True
    return None, False


def _extract_currencies(raw: str) -> tuple[str | None, str | None]:
    matches = _CURRENCY_TOKEN_RE.findall(raw)
    if not matches:
        return None, None
    supported_codes: set[str] = set()
    unsupported = False
    for m in matches:
        code, is_supported = _canonical_currency_token(m)
        if not is_supported:
            unsupported = True
        elif code is not None:
            supported_codes.add(code)
    if unsupported or (supported_codes and len(supported_codes) > 1):
        if unsupported and not supported_codes:
            return None, "UNSUPPORTED_CURRENCY"
        return None, "CONFLICTING_CURRENCY_MARKERS"
    if len(supported_codes) == 1:
        return next(iter(supported_codes)), None
    return None, None


def normalize_currency(raw: str | None) -> NormalizedCurrencyResult:
    """Normalize a standalone currency token/string to TRY, USD, or EUR."""
    if raw is None or not raw.strip():
        return NormalizedCurrencyResult(
            status=NormalizationStatus.INVALID,
            confidence=NormalizationConfidence.NONE,
            currency=None,
            raw_evidence="" if raw is None else raw,
            reason_code="EMPTY_CURRENCY",
        )
    evidence = raw.strip()
    currency, err = _extract_currencies(evidence)
    if err is not None:
        status = (
            NormalizationStatus.AMBIGUOUS
            if err == "CONFLICTING_CURRENCY_MARKERS"
            else NormalizationStatus.INVALID
        )
        conf = (
            NormalizationConfidence.LOW
            if status == NormalizationStatus.AMBIGUOUS
            else NormalizationConfidence.NONE
        )
        return NormalizedCurrencyResult(
            status=status,
            confidence=conf,
            currency=None,
            raw_evidence=evidence,
            reason_code=err,
        )
    stripped = _CURRENCY_TOKEN_RE.sub("", evidence).strip()
    if currency is None or stripped:
        return NormalizedCurrencyResult(
            status=NormalizationStatus.INVALID,
            confidence=NormalizationConfidence.NONE,
            currency=None,
            raw_evidence=evidence,
            reason_code="UNSUPPORTED_CURRENCY",
        )
    return NormalizedCurrencyResult(
        status=NormalizationStatus.OK,
        confidence=NormalizationConfidence.HIGH,
        currency=currency,
        raw_evidence=evidence,
    )


def normalize_decimal_number(
    raw: str | Decimal | int,
    *,
    scale: int = 2,
    allow_negative: bool = False,
) -> NormalizedDecimalResult:
    """Parse TR/EN numeric strings into quantized Decimal without guessing ambiguous dots/commas."""
    _reject_float_or_bool(raw, field_name="number")
    evidence = str(raw)

    if isinstance(raw, (Decimal, int)):
        try:
            dec = raw if isinstance(raw, Decimal) else Decimal(raw)
        except InvalidOperation:
            return NormalizedDecimalResult(
                status=NormalizationStatus.INVALID,
                confidence=NormalizationConfidence.NONE,
                value=None,
                raw_evidence=evidence,
                reason_code="INVALID_NUMBER_FORMAT",
            )
        if not dec.is_finite():
            return NormalizedDecimalResult(
                status=NormalizationStatus.INVALID,
                confidence=NormalizationConfidence.NONE,
                value=None,
                raw_evidence=evidence,
                reason_code="NON_FINITE_NUMBER",
            )
        if not allow_negative and dec < Decimal("0"):
            return NormalizedDecimalResult(
                status=NormalizationStatus.INVALID,
                confidence=NormalizationConfidence.NONE,
                value=None,
                raw_evidence=evidence,
                reason_code="NEGATIVE_AMOUNT_NOT_ALLOWED",
            )
        return NormalizedDecimalResult(
            status=NormalizationStatus.OK,
            confidence=NormalizationConfidence.HIGH,
            value=quantize_decimal(dec, scale),
            raw_evidence=evidence,
        )

    cleaned = evidence.replace("\u2212", "-").replace("\xa0", " ").replace("\u202f", " ").strip()
    if not cleaned:
        return NormalizedDecimalResult(
            status=NormalizationStatus.INVALID,
            confidence=NormalizationConfidence.NONE,
            value=None,
            raw_evidence=evidence,
            reason_code="EMPTY_NUMBER",
        )

    # Disallow whitespace inside numeric token to avoid silently concatenating separate values
    if " " in cleaned or "\t" in cleaned:
        return NormalizedDecimalResult(
            status=NormalizationStatus.INVALID,
            confidence=NormalizationConfidence.NONE,
            value=None,
            raw_evidence=evidence,
            reason_code="INVALID_NUMBER_FORMAT",
        )

    sign = ""
    if cleaned[0] in {"-", "+"}:
        sign = cleaned[0]
        cleaned = cleaned[1:]
    if not cleaned or not all(ch.isdigit() or ch in {".", ","} for ch in cleaned):
        return NormalizedDecimalResult(
            status=NormalizationStatus.INVALID,
            confidence=NormalizationConfidence.NONE,
            value=None,
            raw_evidence=evidence,
            reason_code="INVALID_NUMBER_FORMAT",
        )

    dot_count = cleaned.count(".")
    comma_count = cleaned.count(",")
    canonical_str: str | None = None

    if dot_count == 0 and comma_count == 0:
        if not cleaned.isdigit():
            return NormalizedDecimalResult(
                status=NormalizationStatus.INVALID,
                confidence=NormalizationConfidence.NONE,
                value=None,
                raw_evidence=evidence,
                reason_code="INVALID_NUMBER_FORMAT",
            )
        canonical_str = f"{sign}{cleaned}"
    elif dot_count >= 1 and comma_count >= 1:
        last_dot = cleaned.rfind(".")
        last_comma = cleaned.rfind(",")
        if last_comma > last_dot:
            # Turkish style: 12.500,75
            if comma_count != 1:
                return NormalizedDecimalResult(
                    status=NormalizationStatus.INVALID,
                    confidence=NormalizationConfidence.NONE,
                    value=None,
                    raw_evidence=evidence,
                    reason_code="INVALID_NUMBER_FORMAT",
                )
            int_part, frac_part = cleaned.split(",")
            if not re.fullmatch(r"\d{1,3}(?:\.\d{3})+", int_part) or not re.fullmatch(
                r"\d+", frac_part
            ):
                return NormalizedDecimalResult(
                    status=NormalizationStatus.INVALID,
                    confidence=NormalizationConfidence.NONE,
                    value=None,
                    raw_evidence=evidence,
                    reason_code="INVALID_NUMBER_FORMAT",
                )
            canonical_str = f"{sign}{int_part.replace('.', '')}.{frac_part}"
        else:
            # English style: 12,500.75
            if dot_count != 1:
                return NormalizedDecimalResult(
                    status=NormalizationStatus.INVALID,
                    confidence=NormalizationConfidence.NONE,
                    value=None,
                    raw_evidence=evidence,
                    reason_code="INVALID_NUMBER_FORMAT",
                )
            int_part, frac_part = cleaned.split(".")
            if not re.fullmatch(r"\d{1,3}(?:,\d{3})+", int_part) or not re.fullmatch(
                r"\d+", frac_part
            ):
                return NormalizedDecimalResult(
                    status=NormalizationStatus.INVALID,
                    confidence=NormalizationConfidence.NONE,
                    value=None,
                    raw_evidence=evidence,
                    reason_code="INVALID_NUMBER_FORMAT",
                )
            canonical_str = f"{sign}{int_part.replace(',', '')}.{frac_part}"
    elif dot_count >= 1 and comma_count == 0:
        if dot_count >= 2:
            if not re.fullmatch(r"\d{1,3}(?:\.\d{3})+", cleaned):
                return NormalizedDecimalResult(
                    status=NormalizationStatus.INVALID,
                    confidence=NormalizationConfidence.NONE,
                    value=None,
                    raw_evidence=evidence,
                    reason_code="INVALID_NUMBER_FORMAT",
                )
            canonical_str = f"{sign}{cleaned.replace('.', '')}"
        else:
            int_part, frac_part = cleaned.split(".")
            if not int_part.isdigit() or not frac_part.isdigit():
                return NormalizedDecimalResult(
                    status=NormalizationStatus.INVALID,
                    confidence=NormalizationConfidence.NONE,
                    value=None,
                    raw_evidence=evidence,
                    reason_code="INVALID_NUMBER_FORMAT",
                )
            if len(frac_part) == 3 and int_part != "0":
                return NormalizedDecimalResult(
                    status=NormalizationStatus.AMBIGUOUS,
                    confidence=NormalizationConfidence.LOW,
                    value=None,
                    raw_evidence=evidence,
                    reason_code="AMBIGUOUS_NUMBER_FORMAT",
                )
            canonical_str = f"{sign}{int_part}.{frac_part}"
    else:
        # Only comma present
        if comma_count >= 2:
            if not re.fullmatch(r"\d{1,3}(?:,\d{3})+", cleaned):
                return NormalizedDecimalResult(
                    status=NormalizationStatus.INVALID,
                    confidence=NormalizationConfidence.NONE,
                    value=None,
                    raw_evidence=evidence,
                    reason_code="INVALID_NUMBER_FORMAT",
                )
            canonical_str = f"{sign}{cleaned.replace(',', '')}"
        else:
            int_part, frac_part = cleaned.split(",")
            if not int_part.isdigit() or not frac_part.isdigit():
                return NormalizedDecimalResult(
                    status=NormalizationStatus.INVALID,
                    confidence=NormalizationConfidence.NONE,
                    value=None,
                    raw_evidence=evidence,
                    reason_code="INVALID_NUMBER_FORMAT",
                )
            if len(frac_part) == 3 and int_part != "0":
                return NormalizedDecimalResult(
                    status=NormalizationStatus.AMBIGUOUS,
                    confidence=NormalizationConfidence.LOW,
                    value=None,
                    raw_evidence=evidence,
                    reason_code="AMBIGUOUS_NUMBER_FORMAT",
                )
            canonical_str = f"{sign}{int_part}.{frac_part}"

    try:
        dec = Decimal(canonical_str)
    except InvalidOperation:
        return NormalizedDecimalResult(
            status=NormalizationStatus.INVALID,
            confidence=NormalizationConfidence.NONE,
            value=None,
            raw_evidence=evidence,
            reason_code="INVALID_NUMBER_FORMAT",
        )
    if not dec.is_finite():
        return NormalizedDecimalResult(
            status=NormalizationStatus.INVALID,
            confidence=NormalizationConfidence.NONE,
            value=None,
            raw_evidence=evidence,
            reason_code="NON_FINITE_NUMBER",
        )
    if not allow_negative and dec < Decimal("0"):
        return NormalizedDecimalResult(
            status=NormalizationStatus.INVALID,
            confidence=NormalizationConfidence.NONE,
            value=None,
            raw_evidence=evidence,
            reason_code="NEGATIVE_AMOUNT_NOT_ALLOWED",
        )
    return NormalizedDecimalResult(
        status=NormalizationStatus.OK,
        confidence=NormalizationConfidence.HIGH,
        value=quantize_decimal(dec, scale),
        raw_evidence=evidence,
    )


def normalize_currency_and_amount(
    raw: str | Decimal | int,
    *,
    scale: int = 2,
    allow_negative: bool = False,
) -> NormalizedMoneyResult:
    """Normalize combined TR/EN money expression while preserving raw evidence."""
    _reject_float_or_bool(raw, field_name="amount")
    evidence = str(raw)

    if isinstance(raw, (Decimal, int)):
        num_res = normalize_decimal_number(raw, scale=scale, allow_negative=allow_negative)
        return NormalizedMoneyResult(
            status=num_res.status,
            confidence=num_res.confidence,
            amount=num_res.value,
            currency=None,
            raw_evidence=evidence,
            reason_code=num_res.reason_code,
        )

    cleaned = evidence.replace("\xa0", " ").replace("\u202f", " ").strip()
    if not cleaned:
        return NormalizedMoneyResult(
            status=NormalizationStatus.INVALID,
            confidence=NormalizationConfidence.NONE,
            amount=None,
            currency=None,
            raw_evidence=evidence,
            reason_code="EMPTY_AMOUNT",
        )

    currency, cur_err = _extract_currencies(cleaned)
    if cur_err is not None:
        status = (
            NormalizationStatus.AMBIGUOUS
            if cur_err == "CONFLICTING_CURRENCY_MARKERS"
            else NormalizationStatus.INVALID
        )
        conf = (
            NormalizationConfidence.LOW
            if status == NormalizationStatus.AMBIGUOUS
            else NormalizationConfidence.NONE
        )
        return NormalizedMoneyResult(
            status=status,
            confidence=conf,
            amount=None,
            currency=None,
            raw_evidence=evidence,
            reason_code=cur_err,
        )

    # Handle minus before currency symbol like "-$1,250.00" -> "-1,250.00"
    numeric_only = _CURRENCY_TOKEN_RE.sub("", cleaned).strip()
    numeric_only = re.sub(r"^\s*([+-])\s+", r"\1", numeric_only)
    num_res = normalize_decimal_number(
        numeric_only,
        scale=scale,
        allow_negative=allow_negative,
    )
    return NormalizedMoneyResult(
        status=num_res.status,
        confidence=num_res.confidence,
        amount=num_res.value,
        currency=currency if num_res.status == NormalizationStatus.OK else None,
        raw_evidence=evidence,
        reason_code=num_res.reason_code,
    )


def normalize_vat_rate(raw: str | Decimal | int) -> NormalizedVatRateResult:
    """Normalize KDV/VAT rate into a 4-decimal Decimal fraction (e.g. %20 -> 0.2000)."""
    _reject_float_or_bool(raw, field_name="vat_rate")
    evidence = str(raw)

    if isinstance(raw, Decimal):
        if not raw.is_finite() or raw < Decimal("0") or raw > Decimal("1"):
            return NormalizedVatRateResult(
                status=NormalizationStatus.INVALID,
                confidence=NormalizationConfidence.NONE,
                rate=None,
                percentage=None,
                raw_evidence=evidence,
                reason_code="INVALID_VAT_RATE",
            )
        rate = quantize_tax_rate(raw)
        pct = quantize_money(rate * Decimal("100"))
        return NormalizedVatRateResult(
            status=NormalizationStatus.OK,
            confidence=NormalizationConfidence.HIGH,
            rate=rate,
            percentage=pct,
            raw_evidence=evidence,
        )

    if isinstance(raw, int):
        if raw == 0:
            return NormalizedVatRateResult(
                status=NormalizationStatus.OK,
                confidence=NormalizationConfidence.HIGH,
                rate=Decimal("0.0000"),
                percentage=Decimal("0.00"),
                raw_evidence=evidence,
            )
        return NormalizedVatRateResult(
            status=NormalizationStatus.AMBIGUOUS,
            confidence=NormalizationConfidence.LOW,
            rate=None,
            percentage=None,
            raw_evidence=evidence,
            reason_code="AMBIGUOUS_VAT_RATE",
        )

    cleaned = _VAT_LABEL_PREFIX_RE.sub("", evidence.strip()).strip()
    if not cleaned:
        return NormalizedVatRateResult(
            status=NormalizationStatus.INVALID,
            confidence=NormalizationConfidence.NONE,
            rate=None,
            percentage=None,
            raw_evidence=evidence,
            reason_code="EMPTY_VAT_RATE",
        )

    has_percent = "%" in cleaned or bool(re.search(r"(?i)\b(?:yuzde|percent|pct)\b", cleaned))
    num_text = re.sub(r"(?i)\b(?:yuzde|percent|pct)\b", "", cleaned).replace("%", "").strip()
    num_res = normalize_decimal_number(num_text, scale=4, allow_negative=False)
    if num_res.status != NormalizationStatus.OK or num_res.value is None:
        return NormalizedVatRateResult(
            status=num_res.status,
            confidence=num_res.confidence,
            rate=None,
            percentage=None,
            raw_evidence=evidence,
            reason_code=num_res.reason_code or "INVALID_VAT_RATE",
        )

    val = num_res.value
    if has_percent:
        if val < Decimal("0") or val > Decimal("100"):
            return NormalizedVatRateResult(
                status=NormalizationStatus.INVALID,
                confidence=NormalizationConfidence.NONE,
                rate=None,
                percentage=None,
                raw_evidence=evidence,
                reason_code="VAT_RATE_OUT_OF_RANGE",
            )
        rate = quantize_tax_rate(val / Decimal("100"))
        pct = quantize_money(val)
        return NormalizedVatRateResult(
            status=NormalizationStatus.OK,
            confidence=NormalizationConfidence.HIGH,
            rate=rate,
            percentage=pct,
            raw_evidence=evidence,
        )

    # Without %, only 0 or fractional rates strictly < 1 (e.g. 0.20, 0.18) are unambiguous
    if val == Decimal("0"):
        return NormalizedVatRateResult(
            status=NormalizationStatus.OK,
            confidence=NormalizationConfidence.HIGH,
            rate=Decimal("0.0000"),
            percentage=Decimal("0.00"),
            raw_evidence=evidence,
        )
    if Decimal("0") < val < Decimal("1"):
        rate = quantize_tax_rate(val)
        pct = quantize_money(val * Decimal("100"))
        return NormalizedVatRateResult(
            status=NormalizationStatus.OK,
            confidence=NormalizationConfidence.HIGH,
            rate=rate,
            percentage=pct,
            raw_evidence=evidence,
        )
    if Decimal("1") <= val <= Decimal("100"):
        return NormalizedVatRateResult(
            status=NormalizationStatus.AMBIGUOUS,
            confidence=NormalizationConfidence.LOW,
            rate=None,
            percentage=None,
            raw_evidence=evidence,
            reason_code="AMBIGUOUS_VAT_RATE",
        )
    return NormalizedVatRateResult(
        status=NormalizationStatus.INVALID,
        confidence=NormalizationConfidence.NONE,
        rate=None,
        percentage=None,
        raw_evidence=evidence,
        reason_code="VAT_RATE_OUT_OF_RANGE",
    )


def normalize_vat_amount(
    raw: str | Decimal | int,
    *,
    scale: int = 2,
) -> NormalizedMoneyResult:
    """Normalize extracted KDV / VAT monetary amount with currency support."""
    return normalize_currency_and_amount(raw, scale=scale, allow_negative=False)


def compute_vat_amount(subtotal: Decimal, vat_rate: Decimal) -> Decimal:
    """Compute rounded VAT amount from strict Decimal subtotal and fractional rate."""
    _reject_float_or_bool(subtotal, field_name="subtotal")
    _reject_float_or_bool(vat_rate, field_name="vat_rate")
    if not isinstance(subtotal, Decimal) or not isinstance(vat_rate, Decimal):
        raise TypeError("subtotal and vat_rate must be Decimal.")
    return quantize_money(subtotal * vat_rate)


def _build_date_safely(year: int, month: int, day: int, evidence: str) -> NormalizedDateResult:
    if year < 1900 or year > 2100:
        return NormalizedDateResult(
            status=NormalizationStatus.INVALID,
            confidence=NormalizationConfidence.NONE,
            value=None,
            raw_evidence=evidence,
            reason_code="INVALID_DATE",
        )
    try:
        parsed = date(year, month, day)
    except ValueError:
        return NormalizedDateResult(
            status=NormalizationStatus.INVALID,
            confidence=NormalizationConfidence.NONE,
            value=None,
            raw_evidence=evidence,
            reason_code="INVALID_DATE",
        )
    return NormalizedDateResult(
        status=NormalizationStatus.OK,
        confidence=NormalizationConfidence.HIGH,
        value=parsed,
        raw_evidence=evidence,
    )


def normalize_date(
    raw: str | date,
    *,
    locale_hint: Literal["tr", "en"] | None = None,
) -> NormalizedDateResult:
    """Normalize TR/EN/ISO date string without guessing ambiguous slash/dash DD/MM vs MM/DD."""
    if isinstance(raw, date):
        return NormalizedDateResult(
            status=NormalizationStatus.OK,
            confidence=NormalizationConfidence.HIGH,
            value=raw,
            raw_evidence=raw.isoformat(),
        )

    evidence = raw.strip()
    if not evidence:
        return NormalizedDateResult(
            status=NormalizationStatus.INVALID,
            confidence=NormalizationConfidence.NONE,
            value=None,
            raw_evidence=raw,
            reason_code="EMPTY_DATE",
        )

    cleaned = _DATE_LABEL_PREFIX_RE.sub("", evidence).strip()
    # Strip trailing time portion if ISO datetime like 2026-03-15T14:30:00Z
    iso_dt_match = re.fullmatch(
        r"(\d{4}-\d{2}-\d{2})[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?Z?", cleaned
    )
    if iso_dt_match:
        cleaned = iso_dt_match.group(1)

    # 1. Year-first ISO / YYYY.MM.DD / YYYY/MM/DD
    iso_match = re.fullmatch(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", cleaned)
    if iso_match:
        return _build_date_safely(
            int(iso_match.group(1)),
            int(iso_match.group(2)),
            int(iso_match.group(3)),
            evidence,
        )

    # 2. Turkish dotted DD.MM.YYYY
    dot_match = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", cleaned)
    if dot_match:
        d, m, y = int(dot_match.group(1)), int(dot_match.group(2)), int(dot_match.group(3))
        return _build_date_safely(y, m, d, evidence)

    # 3. Slash or dash DD/MM/YYYY vs MM/DD/YYYY
    sep_match = re.fullmatch(r"(\d{1,2})([/-])(\d{1,2})\2(\d{4})", cleaned)
    if sep_match:
        a = int(sep_match.group(1))
        b = int(sep_match.group(3))
        y = int(sep_match.group(4))
        if a > 12 and b <= 12:
            return _build_date_safely(y, b, a, evidence)
        if b > 12 and a <= 12:
            return _build_date_safely(y, a, b, evidence)
        if a == b and 1 <= a <= 12:
            return _build_date_safely(y, a, b, evidence)
        if locale_hint == "tr":
            return _build_date_safely(y, b, a, evidence)
        if locale_hint == "en":
            return _build_date_safely(y, a, b, evidence)
        if 1 <= a <= 12 and 1 <= b <= 12:
            return NormalizedDateResult(
                status=NormalizationStatus.AMBIGUOUS,
                confidence=NormalizationConfidence.LOW,
                value=None,
                raw_evidence=evidence,
                reason_code="AMBIGUOUS_DATE_FORMAT",
            )
        return NormalizedDateResult(
            status=NormalizationStatus.INVALID,
            confidence=NormalizationConfidence.NONE,
            value=None,
            raw_evidence=evidence,
            reason_code="INVALID_DATE",
        )

    # 4. Named months (TR/EN): "15 Mart 2026" or "March 15, 2026"
    folded = _fold_turkish_ascii(cleaned.replace(",", " "))
    dmy_word = re.fullmatch(r"(\d{1,2})\s+([a-z]+)\s+(\d{4})", folded)
    if dmy_word:
        day_num = int(dmy_word.group(1))
        mon_word = dmy_word.group(2)
        year_num = int(dmy_word.group(3))
        mon = _TR_MONTHS.get(mon_word) or _EN_MONTHS.get(mon_word)
        if mon is not None:
            return _build_date_safely(year_num, mon, day_num, evidence)

    mdy_word = re.fullmatch(r"([a-z]+)\s+(\d{1,2})\s+(\d{4})", folded)
    if mdy_word:
        mon_word = mdy_word.group(1)
        day_num = int(mdy_word.group(2))
        year_num = int(mdy_word.group(3))
        mon = _EN_MONTHS.get(mon_word) or _TR_MONTHS.get(mon_word)
        if mon is not None:
            return _build_date_safely(year_num, mon, day_num, evidence)

    return NormalizedDateResult(
        status=NormalizationStatus.INVALID,
        confidence=NormalizationConfidence.NONE,
        value=None,
        raw_evidence=evidence,
        reason_code="INVALID_DATE",
    )


def normalize_document_dates(
    document_date_raw: str | date | None,
    due_date_raw: str | date | None,
    *,
    locale_hint: Literal["tr", "en"] | None = None,
) -> NormalizedDocumentDatesResult:
    """Normalize document and due dates together, checking due_date >= document_date."""
    doc_res = (
        normalize_date(document_date_raw, locale_hint=locale_hint)
        if document_date_raw is not None
        else None
    )
    due_res = (
        normalize_date(due_date_raw, locale_hint=locale_hint)
        if due_date_raw is not None
        else None
    )

    if doc_res and doc_res.status != NormalizationStatus.OK:
        return NormalizedDocumentDatesResult(
            status=doc_res.status,
            document_date=doc_res,
            due_date=due_res,
            due_date_before_document_date=False,
            reason_code=doc_res.reason_code,
        )
    if due_res and due_res.status != NormalizationStatus.OK:
        return NormalizedDocumentDatesResult(
            status=due_res.status,
            document_date=doc_res,
            due_date=due_res,
            due_date_before_document_date=False,
            reason_code=due_res.reason_code,
        )
    if (
        doc_res is not None
        and due_res is not None
        and doc_res.value is not None
        and due_res.value is not None
        and due_res.value < doc_res.value
    ):
        return NormalizedDocumentDatesResult(
            status=NormalizationStatus.INVALID,
            document_date=doc_res,
            due_date=due_res,
            due_date_before_document_date=True,
            reason_code="DUE_DATE_BEFORE_DOCUMENT_DATE",
        )
    return NormalizedDocumentDatesResult(
        status=NormalizationStatus.OK,
        document_date=doc_res,
        due_date=due_res,
        due_date_before_document_date=False,
    )


def verify_turkish_vkn_checksum(digits: str) -> bool:
    """Verify official Turkish 10-digit Vergi Kimlik Numarası (VKN) modulo-10 checksum."""
    if len(digits) != 10 or not digits.isdigit() or len(set(digits)) == 1:
        return False
    nums = [int(ch) for ch in digits]
    total = 0
    for idx in range(9):
        step1 = (nums[idx] + (9 - idx)) % 10
        step2 = (step1 * (2 ** (9 - idx))) % 9
        if step1 != 0 and step2 == 0:
            step2 = 9
        total += step2
    expected_check = (10 - (total % 10)) % 10
    return nums[9] == expected_check


def normalize_tax_id(raw: str | None) -> NormalizedTaxIdResult:
    """Normalize and validate Turkish 10-digit VKN (with checksum) or international Tax/VAT ID."""
    if raw is None or not raw.strip():
        return NormalizedTaxIdResult(
            status=NormalizationStatus.INVALID,
            confidence=NormalizationConfidence.NONE,
            normalized_tax_id=None,
            country_hint=None,
            kind=None,
            checksum_valid=None,
            raw_evidence="" if raw is None else raw,
            reason_code="EMPTY_TAX_ID",
        )

    evidence = raw.strip()
    stripped = _TAX_LABEL_PREFIX_RE.sub("", evidence).strip()
    compact = re.sub(r"[\s.-]+", "", stripped).upper()

    if not compact or not compact.isalnum():
        return NormalizedTaxIdResult(
            status=NormalizationStatus.INVALID,
            confidence=NormalizationConfidence.NONE,
            normalized_tax_id=None,
            country_hint=None,
            kind=None,
            checksum_valid=None,
            raw_evidence=evidence,
            reason_code="INVALID_TAX_ID",
        )

    # Optional TR prefix followed by 10 digits
    tr_digits = compact[2:] if compact.startswith("TR") and compact[2:].isdigit() else None
    if compact.isdigit():
        if len(compact) == 10:
            valid = verify_turkish_vkn_checksum(compact)
            if not valid:
                return NormalizedTaxIdResult(
                    status=NormalizationStatus.INVALID,
                    confidence=NormalizationConfidence.LOW,
                    normalized_tax_id=None,
                    country_hint="TR",
                    kind="TR_VKN",
                    checksum_valid=False,
                    raw_evidence=evidence,
                    reason_code="TR_VKN_CHECKSUM_INVALID",
                )
            return NormalizedTaxIdResult(
                status=NormalizationStatus.OK,
                confidence=NormalizationConfidence.HIGH,
                normalized_tax_id=compact,
                country_hint="TR",
                kind="TR_VKN",
                checksum_valid=True,
                raw_evidence=evidence,
            )
        # US EIN format when formatted XX-XXXXXXX explicitly (e.g. 12-3456789)
        if len(compact) == 9 and re.fullmatch(r"\d{2}-\d{7}", stripped):
            return NormalizedTaxIdResult(
                status=NormalizationStatus.OK,
                confidence=NormalizationConfidence.HIGH,
                normalized_tax_id=compact,
                country_hint="US",
                kind="US_EIN",
                checksum_valid=None,
                raw_evidence=evidence,
            )
        return NormalizedTaxIdResult(
            status=NormalizationStatus.INVALID,
            confidence=NormalizationConfidence.NONE,
            normalized_tax_id=None,
            country_hint=None,
            kind=None,
            checksum_valid=None,
            raw_evidence=evidence,
            reason_code="INVALID_TAX_ID_LENGTH",
        )

    if tr_digits is not None and len(tr_digits) == 10:
        valid = verify_turkish_vkn_checksum(tr_digits)
        if not valid:
            return NormalizedTaxIdResult(
                status=NormalizationStatus.INVALID,
                confidence=NormalizationConfidence.LOW,
                normalized_tax_id=None,
                country_hint="TR",
                kind="TR_VKN",
                checksum_valid=False,
                raw_evidence=evidence,
                reason_code="TR_VKN_CHECKSUM_INVALID",
            )
        return NormalizedTaxIdResult(
            status=NormalizationStatus.OK,
            confidence=NormalizationConfidence.HIGH,
            normalized_tax_id=tr_digits,
            country_hint="TR",
            kind="TR_VKN",
            checksum_valid=True,
            raw_evidence=evidence,
        )

    intl_match = re.fullmatch(r"([A-Z]{2})([A-Z0-9]{5,14})", compact)
    if intl_match and any(ch.isdigit() for ch in intl_match.group(2)):
        return NormalizedTaxIdResult(
            status=NormalizationStatus.OK,
            confidence=NormalizationConfidence.HIGH,
            normalized_tax_id=compact,
            country_hint=intl_match.group(1),
            kind="INTL_VAT_ID",
            checksum_valid=None,
            raw_evidence=evidence,
        )

    return NormalizedTaxIdResult(
        status=NormalizationStatus.INVALID,
        confidence=NormalizationConfidence.NONE,
        normalized_tax_id=None,
        country_hint=None,
        kind=None,
        checksum_valid=None,
        raw_evidence=evidence,
        reason_code="INVALID_TAX_ID",
    )


def _as_raw_evidence(val: str | Decimal | int | None) -> str | None:
    if val is None:
        return None
    _reject_float_or_bool(val, field_name="evidence")
    return str(val)


def normalize_line_item(item: LineItemInput) -> NormalizedLineItem:
    """Normalize line item fields and recompute subtotal, VAT, and total in exact Decimal."""
    errors: list[str] = []

    qty_res = normalize_decimal_number(item.quantity_raw, scale=3, allow_negative=False)
    if qty_res.status != NormalizationStatus.OK and qty_res.reason_code:
        errors.append(f"quantity:{qty_res.reason_code}")

    price_res = normalize_currency_and_amount(
        item.unit_price_raw, scale=2, allow_negative=False
    )
    if price_res.status != NormalizationStatus.OK and price_res.reason_code:
        errors.append(f"unit_price:{price_res.reason_code}")

    vat_rate_res = (
        normalize_vat_rate(item.vat_rate_raw) if item.vat_rate_raw is not None else None
    )
    if (
        vat_rate_res is not None
        and vat_rate_res.status != NormalizationStatus.OK
        and vat_rate_res.reason_code
    ):
        errors.append(f"vat_rate:{vat_rate_res.reason_code}")

    decl_sub_res = (
        normalize_currency_and_amount(item.declared_line_subtotal_raw, scale=2)
        if item.declared_line_subtotal_raw is not None
        else None
    )
    if (
        decl_sub_res is not None
        and decl_sub_res.status != NormalizationStatus.OK
        and decl_sub_res.reason_code
    ):
        errors.append(f"declared_line_subtotal:{decl_sub_res.reason_code}")

    decl_tax_res = (
        normalize_currency_and_amount(item.declared_line_tax_raw, scale=2)
        if item.declared_line_tax_raw is not None
        else None
    )
    if (
        decl_tax_res is not None
        and decl_tax_res.status != NormalizationStatus.OK
        and decl_tax_res.reason_code
    ):
        errors.append(f"declared_line_tax:{decl_tax_res.reason_code}")

    decl_tot_res = (
        normalize_currency_and_amount(item.declared_line_total_raw, scale=2)
        if item.declared_line_total_raw is not None
        else None
    )
    if (
        decl_tot_res is not None
        and decl_tot_res.status != NormalizationStatus.OK
        and decl_tot_res.reason_code
    ):
        errors.append(f"declared_line_total:{decl_tot_res.reason_code}")

    currencies = set()
    if item.currency_raw:
        cur_res = normalize_currency(item.currency_raw)
        if cur_res.status != NormalizationStatus.OK and cur_res.reason_code:
            errors.append(f"currency:{cur_res.reason_code}")
        elif cur_res.currency:
            currencies.add(cur_res.currency)
    for mres in (price_res, decl_sub_res, decl_tax_res, decl_tot_res):
        if mres is not None and mres.currency is not None:
            currencies.add(mres.currency)

    resolved_currency: str | None = None
    if len(currencies) > 1:
        errors.append("currency:CONFLICTING_CURRENCY_MARKERS")
    elif len(currencies) == 1:
        resolved_currency = next(iter(currencies))

    computed_subtotal: Decimal | None = None
    computed_tax: Decimal | None = None
    computed_total: Decimal | None = None
    if qty_res.value is not None and price_res.amount is not None:
        computed_subtotal = quantize_money(qty_res.value * price_res.amount)
        if vat_rate_res is not None and vat_rate_res.rate is not None:
            computed_tax = compute_vat_amount(computed_subtotal, vat_rate_res.rate)
            computed_total = quantize_money(computed_subtotal + computed_tax)
        elif decl_tax_res is not None and decl_tax_res.amount is not None:
            computed_total = quantize_money(computed_subtotal + decl_tax_res.amount)
        else:
            computed_total = computed_subtotal

    math_mismatch = False
    if (
        computed_subtotal is not None
        and decl_sub_res is not None
        and decl_sub_res.amount is not None
        and abs(computed_subtotal - decl_sub_res.amount) > _MATH_TOLERANCE
    ):
        math_mismatch = True
    if (
        computed_tax is not None
        and decl_tax_res is not None
        and decl_tax_res.amount is not None
        and abs(computed_tax - decl_tax_res.amount) > _MATH_TOLERANCE
    ):
        math_mismatch = True
    if (
        computed_total is not None
        and decl_tot_res is not None
        and decl_tot_res.amount is not None
        and abs(computed_total - decl_tot_res.amount) > _MATH_TOLERANCE
    ):
        math_mismatch = True

    return NormalizedLineItem(
        description=item.description.strip(),
        quantity=qty_res.value,
        unit_price=price_res.amount,
        vat_rate=vat_rate_res.rate if vat_rate_res else None,
        currency=resolved_currency,
        computed_line_subtotal=computed_subtotal,
        computed_line_tax=computed_tax,
        computed_line_total=computed_total,
        declared_line_subtotal=decl_sub_res.amount if decl_sub_res else None,
        declared_line_tax=decl_tax_res.amount if decl_tax_res else None,
        declared_line_total=decl_tot_res.amount if decl_tot_res else None,
        math_mismatch=math_mismatch,
        errors=tuple(errors),
        raw_evidence={
            "quantity": _as_raw_evidence(item.quantity_raw),
            "unit_price": _as_raw_evidence(item.unit_price_raw),
            "vat_rate": _as_raw_evidence(item.vat_rate_raw),
            "declared_line_subtotal": _as_raw_evidence(item.declared_line_subtotal_raw),
            "declared_line_tax": _as_raw_evidence(item.declared_line_tax_raw),
            "declared_line_total": _as_raw_evidence(item.declared_line_total_raw),
        },
    )


def normalize_document_totals(
    *,
    line_items: Sequence[LineItemInput],
    declared_subtotal_raw: str | Decimal | int | None = None,
    declared_vat_total_raw: str | Decimal | int | None = None,
    declared_grand_total_raw: str | Decimal | int | None = None,
    vat_rate_raw: str | Decimal | int | None = None,
    currency_raw: str | None = None,
) -> NormalizedDocumentTotals:
    """Normalize line items and document totals, detecting internal arithmetic discrepancies."""
    normalized_lines = tuple(normalize_line_item(item) for item in line_items)
    errors: list[str] = []
    for idx, nl in enumerate(normalized_lines):
        for err in nl.errors:
            errors.append(f"line_{idx}:{err}")

    decl_sub_res = (
        normalize_currency_and_amount(declared_subtotal_raw, scale=2)
        if declared_subtotal_raw is not None
        else None
    )
    if (
        decl_sub_res is not None
        and decl_sub_res.status != NormalizationStatus.OK
        and decl_sub_res.reason_code
    ):
        errors.append(f"declared_subtotal:{decl_sub_res.reason_code}")

    decl_vat_res = (
        normalize_vat_amount(declared_vat_total_raw, scale=2)
        if declared_vat_total_raw is not None
        else None
    )
    if (
        decl_vat_res is not None
        and decl_vat_res.status != NormalizationStatus.OK
        and decl_vat_res.reason_code
    ):
        errors.append(f"declared_vat_total:{decl_vat_res.reason_code}")

    decl_grand_res = (
        normalize_currency_and_amount(declared_grand_total_raw, scale=2)
        if declared_grand_total_raw is not None
        else None
    )
    if (
        decl_grand_res is not None
        and decl_grand_res.status != NormalizationStatus.OK
        and decl_grand_res.reason_code
    ):
        errors.append(f"declared_grand_total:{decl_grand_res.reason_code}")

    doc_vat_rate_res = normalize_vat_rate(vat_rate_raw) if vat_rate_raw is not None else None
    if (
        doc_vat_rate_res is not None
        and doc_vat_rate_res.status != NormalizationStatus.OK
        and doc_vat_rate_res.reason_code
    ):
        errors.append(f"vat_rate:{doc_vat_rate_res.reason_code}")

    currencies = set()
    if currency_raw:
        cur_res = normalize_currency(currency_raw)
        if cur_res.status != NormalizationStatus.OK and cur_res.reason_code:
            errors.append(f"currency:{cur_res.reason_code}")
        elif cur_res.currency:
            currencies.add(cur_res.currency)
    for nl in normalized_lines:
        if nl.currency:
            currencies.add(nl.currency)
    for mres in (decl_sub_res, decl_vat_res, decl_grand_res):
        if mres is not None and mres.currency:
            currencies.add(mres.currency)

    resolved_currency: str | None = None
    if len(currencies) > 1:
        errors.append("currency:CONFLICTING_CURRENCY_MARKERS")
    elif len(currencies) == 1:
        resolved_currency = next(iter(currencies))

    computed_subtotal: Decimal | None = None
    computed_vat_total: Decimal | None = None
    computed_grand_total: Decimal | None = None

    if normalized_lines and all(nl.computed_line_subtotal is not None for nl in normalized_lines):
        computed_subtotal = quantize_money(
            sum(
                (
                    nl.computed_line_subtotal
                    for nl in normalized_lines
                    if nl.computed_line_subtotal is not None
                ),
                Decimal("0.00"),
            )
        )
        if all(nl.computed_line_tax is not None for nl in normalized_lines):
            computed_vat_total = quantize_money(
                sum(
                    (
                        nl.computed_line_tax
                        for nl in normalized_lines
                        if nl.computed_line_tax is not None
                    ),
                    Decimal("0.00"),
                )
            )
        elif doc_vat_rate_res is not None and doc_vat_rate_res.rate is not None:
            computed_vat_total = compute_vat_amount(computed_subtotal, doc_vat_rate_res.rate)
        elif decl_vat_res is not None and decl_vat_res.amount is not None:
            computed_vat_total = decl_vat_res.amount
        else:
            computed_vat_total = Decimal("0.00")

        computed_grand_total = quantize_money(computed_subtotal + computed_vat_total)
    elif (
        not normalized_lines
        and decl_sub_res is not None
        and decl_sub_res.amount is not None
    ):
        computed_subtotal = decl_sub_res.amount
        if doc_vat_rate_res is not None and doc_vat_rate_res.rate is not None:
            computed_vat_total = compute_vat_amount(computed_subtotal, doc_vat_rate_res.rate)
        elif decl_vat_res is not None and decl_vat_res.amount is not None:
            computed_vat_total = decl_vat_res.amount
        else:
            computed_vat_total = Decimal("0.00")
        computed_grand_total = quantize_money(computed_subtotal + computed_vat_total)

    decl_sub = decl_sub_res.amount if decl_sub_res else None
    decl_vat = decl_vat_res.amount if decl_vat_res else None
    decl_grand = decl_grand_res.amount if decl_grand_res else None

    discrepancy: Decimal | None = None
    has_discrepancy = any(nl.math_mismatch for nl in normalized_lines)
    if (
        computed_subtotal is not None
        and decl_sub is not None
        and abs(computed_subtotal - decl_sub) > _MATH_TOLERANCE
    ):
        has_discrepancy = True
    if (
        computed_vat_total is not None
        and decl_vat is not None
        and abs(computed_vat_total - decl_vat) > _MATH_TOLERANCE
    ):
        has_discrepancy = True
    if computed_grand_total is not None and decl_grand is not None:
        discrepancy = quantize_money(decl_grand - computed_grand_total)
        if abs(discrepancy) > _MATH_TOLERANCE:
            has_discrepancy = True

    return NormalizedDocumentTotals(
        currency=resolved_currency,
        line_items=normalized_lines,
        computed_subtotal=computed_subtotal,
        computed_vat_total=computed_vat_total,
        computed_grand_total=computed_grand_total,
        declared_subtotal=decl_sub,
        declared_vat_total=decl_vat,
        declared_grand_total=decl_grand,
        grand_total_discrepancy=discrepancy,
        has_discrepancy=has_discrepancy,
        errors=tuple(errors),
        raw_evidence={
            "declared_subtotal": _as_raw_evidence(declared_subtotal_raw),
            "declared_vat_total": _as_raw_evidence(declared_vat_total_raw),
            "declared_grand_total": _as_raw_evidence(declared_grand_total_raw),
            "vat_rate": _as_raw_evidence(vat_rate_raw),
            "currency": currency_raw,
        },
    )
