"""Unit tests for deterministic TR/EN financial normalization and strict Decimal math."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from app.ai.normalization import (
    LineItemInput,
    NormalizationConfidence,
    NormalizationStatus,
    compute_vat_amount,
    normalize_currency,
    normalize_currency_and_amount,
    normalize_date,
    normalize_decimal_number,
    normalize_document_dates,
    normalize_document_totals,
    normalize_line_item,
    normalize_tax_id,
    normalize_vat_amount,
    normalize_vat_rate,
    verify_turkish_vkn_checksum,
)


def _make_valid_tr_vkn(prefix_9: str) -> str:
    """Compute official GİB 10th check digit from 9 leading digits for test fixtures."""
    nums = [int(ch) for ch in prefix_9]
    total = 0
    for idx in range(9):
        step1 = (nums[idx] + (9 - idx)) % 10
        step2 = (step1 * (2 ** (9 - idx))) % 9
        if step1 != 0 and step2 == 0:
            step2 = 9
        total += step2
    check = (10 - (total % 10)) % 10
    return f"{prefix_9}{check}"


def test_tr_and_en_currency_amounts_and_round_half_up() -> None:
    # Turkish formatting
    tr1 = normalize_currency_and_amount("12.500,75 TL")
    assert tr1.status == NormalizationStatus.OK
    assert tr1.confidence == NormalizationConfidence.HIGH
    assert tr1.currency == "TRY"
    assert tr1.amount == Decimal("12500.75")
    assert tr1.raw_evidence == "12.500,75 TL"

    tr2 = normalize_currency_and_amount("₺1.250.000,50")
    assert tr2.currency == "TRY"
    assert tr2.amount == Decimal("1250000.50")

    # English formatting
    en1 = normalize_currency_and_amount("$12,500.75")
    assert en1.status == NormalizationStatus.OK
    assert en1.currency == "USD"
    assert en1.amount == Decimal("12500.75")

    eur1 = normalize_currency_and_amount("€ 1,234,567.89 EUR")
    assert eur1.currency == "EUR"
    assert eur1.amount == Decimal("1234567.89")

    # ROUND_HALF_UP exact midpoint verification (unambiguous fractional precision)
    mid_tr = normalize_currency_and_amount("12.500,755 TL")
    assert mid_tr.amount == Decimal("12500.76")
    mid_en = normalize_currency_and_amount("$12,500.745")
    assert mid_en.amount == Decimal("12500.75")
    mid_plain = normalize_decimal_number("10.0050", scale=2)
    assert mid_plain.value == Decimal("10.01")
    mid_dec = normalize_decimal_number(Decimal("10.005"), scale=2)
    assert mid_dec.value == Decimal("10.01")

    # Negative sign gating
    assert normalize_currency_and_amount("- 250.00 USD").status == NormalizationStatus.INVALID
    neg_ok = normalize_currency_and_amount("- $250.00", allow_negative=True)
    assert neg_ok.status == NormalizationStatus.OK
    assert neg_ok.amount == Decimal("-250.00")
    assert neg_ok.currency == "USD"


def test_rejects_ambiguous_malformed_and_float_number_inputs() -> None:
    # Single separator with exactly 3 trailing digits is ambiguous across TR/EN
    for ambiguous in ("12.500", "12,500", "10.005", "333,335 TL", "12.500 TL", "$12,500"):
        res = normalize_currency_and_amount(ambiguous)
        assert res.status == NormalizationStatus.AMBIGUOUS
        assert res.confidence == NormalizationConfidence.LOW
        assert res.amount is None
        assert res.reason_code == "AMBIGUOUS_NUMBER_FORMAT"

    # Zero-leading 3 decimal places like 0.125 is unambiguously fractional
    zero_dec = normalize_decimal_number("0.125", scale=3)
    assert zero_dec.status == NormalizationStatus.OK
    assert zero_dec.value == Decimal("0.125")

    # Conflicting currency markers & unsupported currencies
    conflict = normalize_currency_and_amount("$100 TL")
    assert conflict.status == NormalizationStatus.AMBIGUOUS
    assert conflict.reason_code == "CONFLICTING_CURRENCY_MARKERS"

    gbp = normalize_currency("GBP")
    assert gbp.status == NormalizationStatus.INVALID
    assert gbp.reason_code == "UNSUPPORTED_CURRENCY"

    # Malformed grouping, scientific notation, whitespace-separated numbers, non-numeric text
    for malformed in ("1.23,45", "12,34.56", "1e5", "NaN", "100 200", "approx 500"):
        bad_res = normalize_decimal_number(malformed)
        assert bad_res.status == NormalizationStatus.INVALID
        assert bad_res.value is None

    # Float & bool forbidden strictly
    with pytest.raises(TypeError, match="float is forbidden"):
        normalize_decimal_number(12.5)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="float is forbidden"):
        normalize_currency_and_amount(99.9)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="float is forbidden"):
        compute_vat_amount(Decimal("100.00"), 0.2)  # type: ignore[arg-type]


def test_vat_rate_and_amount_normalization() -> None:
    assert normalize_vat_rate("KDV %20").rate == Decimal("0.2000")
    assert normalize_vat_rate("KDV %20").percentage == Decimal("20.00")
    assert normalize_vat_rate("VAT 18,5%").rate == Decimal("0.1850")
    assert normalize_vat_rate("0.18").rate == Decimal("0.1800")
    assert normalize_vat_rate("%0").rate == Decimal("0.0000")
    assert normalize_vat_rate(Decimal("0.10")).rate == Decimal("0.1000")

    # Bare numbers 1..100 without '%' must be rejected as ambiguous
    for bare in ("20", "18", "1", 20):
        amb = normalize_vat_rate(bare)
        assert amb.status == NormalizationStatus.AMBIGUOUS
        assert amb.rate is None
        assert amb.reason_code == "AMBIGUOUS_VAT_RATE"

    out_of_range = normalize_vat_rate("150%")
    assert out_of_range.status == NormalizationStatus.INVALID
    assert out_of_range.reason_code == "VAT_RATE_OUT_OF_RANGE"

    vat_amt = normalize_vat_amount("2.500,15 TL")
    assert vat_amt.amount == Decimal("2500.15")
    assert vat_amt.currency == "TRY"
    assert compute_vat_amount(Decimal("12500.75"), Decimal("0.2000")) == Decimal("2500.15")


def test_tr_and_en_dates_and_due_date_consistency() -> None:
    assert normalize_date("Fatura Tarihi: 15.03.2026").value == date(2026, 3, 15)
    assert normalize_date("2026-03-15").value == date(2026, 3, 15)
    assert normalize_date("15 Ağustos 2026").value == date(2026, 8, 15)
    assert normalize_date("March 15, 2026").value == date(2026, 3, 15)
    assert normalize_date("15/03/2026").value == date(2026, 3, 15)
    assert normalize_date("03/15/2026").value == date(2026, 3, 15)

    # Slash date with both components <= 12 requires locale_hint; otherwise AMBIGUOUS
    amb_date = normalize_date("03/04/2026")
    assert amb_date.status == NormalizationStatus.AMBIGUOUS
    assert amb_date.value is None
    assert amb_date.reason_code == "AMBIGUOUS_DATE_FORMAT"

    assert normalize_date("03/04/2026", locale_hint="tr").value == date(2026, 4, 3)
    assert normalize_date("03/04/2026", locale_hint="en").value == date(2026, 3, 4)

    # Invalid calendar dates rejected
    assert normalize_date("30.02.2026").status == NormalizationStatus.INVALID
    assert normalize_date("2026-13-01").status == NormalizationStatus.INVALID

    # Document & due date ordering
    ok_dates = normalize_document_dates("15.03.2026", "Vade Tarihi: 14.04.2026")
    assert ok_dates.status == NormalizationStatus.OK
    assert ok_dates.due_date_before_document_date is False

    bad_order = normalize_document_dates("15.03.2026", "01.03.2026")
    assert bad_order.status == NormalizationStatus.INVALID
    assert bad_order.due_date_before_document_date is True
    assert bad_order.reason_code == "DUE_DATE_BEFORE_DOCUMENT_DATE"


def test_turkish_vkn_checksum_and_international_tax_id_normalization() -> None:
    valid_vkn = _make_valid_tr_vkn("123456789")
    assert verify_turkish_vkn_checksum(valid_vkn) is True

    res_ok = normalize_tax_id(f"VKN: {valid_vkn}")
    assert res_ok.status == NormalizationStatus.OK
    assert res_ok.confidence == NormalizationConfidence.HIGH
    assert res_ok.normalized_tax_id == valid_vkn
    assert res_ok.country_hint == "TR"
    assert res_ok.checksum_valid is True
    assert res_ok.raw_evidence == f"VKN: {valid_vkn}"

    # Wrong last digit must fail checksum loudly instead of silently passing
    wrong_digit = str((int(valid_vkn[-1]) + 1) % 10)
    bad_vkn = valid_vkn[:-1] + wrong_digit
    res_bad = normalize_tax_id(bad_vkn)
    assert res_bad.status == NormalizationStatus.INVALID
    assert res_bad.confidence == NormalizationConfidence.LOW
    assert res_bad.checksum_valid is False
    assert res_bad.normalized_tax_id is None
    assert res_bad.reason_code == "TR_VKN_CHECKSUM_INVALID"

    # Trivial repeating digits rejected
    assert verify_turkish_vkn_checksum("0000000000") is False
    assert verify_turkish_vkn_checksum("1111111111") is False

    # International VAT IDs and US EIN
    de_res = normalize_tax_id("VAT ID: DE-123456789")
    assert de_res.status == NormalizationStatus.OK
    assert de_res.normalized_tax_id == "DE123456789"
    assert de_res.country_hint == "DE"
    assert de_res.kind == "INTL_VAT_ID"

    us_res = normalize_tax_id("Tax ID: 12-3456789")
    assert us_res.status == NormalizationStatus.OK
    assert us_res.normalized_tax_id == "123456789"
    assert us_res.country_hint == "US"


def test_line_items_and_document_totals_decimal_accuracy_and_mismatch_detection() -> None:
    line1 = LineItemInput(
        description="A100 Server Node",
        quantity_raw="2,500",  # Wait: test unambiguous fraction "2,50"
        unit_price_raw="1.000,00 TL",
        vat_rate_raw="%20",
        declared_line_subtotal_raw="2.500,00 TL",
        declared_line_tax_raw="500,00 TL",
        declared_line_total_raw="3.000,00 TL",
    )
    # Using unambiguous comma-2-decimal first
    line1_clean = LineItemInput(
        description=line1.description,
        quantity_raw="2,50",
        unit_price_raw=line1.unit_price_raw,
        vat_rate_raw=line1.vat_rate_raw,
        declared_line_subtotal_raw=line1.declared_line_subtotal_raw,
        declared_line_tax_raw=line1.declared_line_tax_raw,
        declared_line_total_raw=line1.declared_line_total_raw,
    )
    nl1 = normalize_line_item(line1_clean)
    assert nl1.computed_line_subtotal == Decimal("2500.00")
    assert nl1.computed_line_tax == Decimal("500.00")
    assert nl1.computed_line_total == Decimal("3000.00")
    assert nl1.math_mismatch is False

    line2 = LineItemInput(
        description="NVMe Storage",
        quantity_raw="3",
        unit_price_raw="333,3350 TL",  # rounds HALF_UP to 333.34 -> 3 * 333.34 = 1000.02
        vat_rate_raw="%20",
    )
    nl2 = normalize_line_item(line2)
    assert nl2.unit_price == Decimal("333.34")
    assert nl2.computed_line_subtotal == Decimal("1000.02")
    assert nl2.computed_line_tax == Decimal("200.00")
    assert nl2.computed_line_total == Decimal("1200.02")

    totals_ok = normalize_document_totals(
        line_items=[line1_clean, line2],
        declared_subtotal_raw="3.500,02 TL",
        declared_vat_total_raw="700,00 TL",
        declared_grand_total_raw="4.200,02 TL",
    )
    assert totals_ok.currency == "TRY"
    assert totals_ok.computed_subtotal == Decimal("3500.02")
    assert totals_ok.computed_vat_total == Decimal("700.00")
    assert totals_ok.computed_grand_total == Decimal("4200.02")
    assert totals_ok.has_discrepancy is False
    assert totals_ok.grand_total_discrepancy == Decimal("0.00")
    assert totals_ok.raw_evidence["declared_grand_total"] == "4.200,02 TL"

    # Grand total mismatch beyond 0.01 tolerance flagged deterministically
    totals_bad = normalize_document_totals(
        line_items=[line1_clean, line2],
        declared_subtotal_raw="3.500,02 TL",
        declared_vat_total_raw="700,00 TL",
        declared_grand_total_raw="4.500,02 TL",
    )
    assert totals_bad.has_discrepancy is True
    assert totals_bad.grand_total_discrepancy == Decimal("300.00")

    # Summary-only totals (no line items) + currency conflict detection + additional TR/EN edges
    summary_only = normalize_document_totals(
        line_items=[],
        declared_subtotal_raw="1.000,00 TL",
        vat_rate_raw="%20",
        declared_grand_total_raw="1.200,00 TL",
        currency_raw="TRY",
    )
    assert summary_only.computed_vat_total == Decimal("200.00")
    assert summary_only.computed_grand_total == Decimal("1200.00")
    assert summary_only.has_discrepancy is False

    conflict_totals = normalize_document_totals(
        line_items=[line1_clean],
        declared_grand_total_raw="$100.00",
        currency_raw="EUR",
    )
    assert "currency:CONFLICTING_CURRENCY_MARKERS" in conflict_totals.errors
    assert normalize_date(date(2026, 3, 15)).value == date(2026, 3, 15)
    assert normalize_date("Mar 15, 2026").value == date(2026, 3, 15)
    tr_prefixed_vkn = _make_valid_tr_vkn("987654321")
    assert normalize_tax_id(f"TR{tr_prefixed_vkn}").normalized_tax_id == tr_prefixed_vkn
    assert normalize_tax_id("12345").reason_code == "INVALID_TAX_ID_LENGTH"
    assert normalize_vat_rate(Decimal("2.5")).status == NormalizationStatus.INVALID

    # Additional negative/edge branch coverage across normalization helpers
    assert normalize_currency(None).reason_code == "EMPTY_CURRENCY"
    assert normalize_currency("TRY USD").reason_code == "CONFLICTING_CURRENCY_MARKERS"
    assert normalize_decimal_number("").reason_code == "EMPTY_NUMBER"
    assert normalize_decimal_number(-5).reason_code == "NEGATIVE_AMOUNT_NOT_ALLOWED"
    assert normalize_decimal_number(Decimal("Infinity")).reason_code == "NON_FINITE_NUMBER"
    assert normalize_currency_and_amount("").reason_code == "EMPTY_AMOUNT"
    assert normalize_currency_and_amount(Decimal("12.34")).amount == Decimal("12.34")
    assert normalize_vat_rate("   ").reason_code == "EMPTY_VAT_RATE"
    assert normalize_vat_rate(0).rate == Decimal("0.0000")
    assert normalize_vat_rate("0").rate == Decimal("0.0000")
    assert normalize_vat_rate("-5%").status == NormalizationStatus.INVALID
    assert normalize_date("   ").reason_code == "EMPTY_DATE"
    assert normalize_date("not-a-date").reason_code == "INVALID_DATE"
    assert normalize_document_dates("bad-date", "2026-01-01").status == NormalizationStatus.INVALID
    assert normalize_document_dates("2026-01-01", "bad-date").status == NormalizationStatus.INVALID
    assert normalize_tax_id(None).reason_code == "EMPTY_TAX_ID"
    assert normalize_tax_id("###").reason_code == "INVALID_TAX_ID"
    assert normalize_tax_id("TR0000000000").reason_code == "TR_VKN_CHECKSUM_INVALID"
    assert normalize_tax_id("NOTAXDIGITS").reason_code == "INVALID_TAX_ID"

    bad_line = LineItemInput(
        description="Bad Line",
        quantity_raw="2",
        unit_price_raw="100,00 TL",
        vat_rate_raw="%20",
        declared_line_subtotal_raw="190,00 TL",
        declared_line_tax_raw="35,00 TL",
        declared_line_total_raw="250,00 TL",
    )
    bad_nl = normalize_line_item(bad_line)
    assert bad_nl.math_mismatch is True

    bad_fields_line = LineItemInput(
        description="Broken Inputs",
        quantity_raw="-1",
        unit_price_raw="12.500",
        vat_rate_raw="20",
        declared_line_subtotal_raw="bad",
        declared_line_tax_raw="bad",
        declared_line_total_raw="bad",
        currency_raw="GBP",
    )
    broken_nl = normalize_line_item(bad_fields_line)
    assert len(broken_nl.errors) >= 6
