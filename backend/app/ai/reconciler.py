"""Deterministic evidence grounding, ADIM 3 normalization, and discrepancy reconciler."""

from __future__ import annotations

import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from app.ai.document_processor import DocumentExtractionResult
from app.ai.normalization import (
    LineItemInput,
    NormalizationStatus,
    normalize_currency,
    normalize_currency_and_amount,
    normalize_date,
    normalize_document_dates,
    normalize_document_totals,
    normalize_line_item,
    normalize_tax_id,
    normalize_vat_amount,
    normalize_vat_rate,
)
from app.core.types import quantize_money, quantize_qty, quantize_tax_rate
from app.models.ai import DiscrepancyDataSource, DiscrepancySeverity
from app.models.policy import normalize_turkish_search_text
from app.schemas.ai import (
    DocumentDiscrepancyDraft,
    EvidenceVerificationStatus,
    RawAIDocumentExtraction,
    RawExtractedField,
    RawExtractedLineItem,
    ReconciledDocumentExtraction,
    ReconciledField,
    ReconciledLineItem,
    UserDeclaredDocumentSnapshot,
)

_MATH_TOLERANCE = Decimal("0.01")
_RATE_TOLERANCE = Decimal("0.0001")

_SCALAR_FIELD_KINDS: tuple[tuple[str, str], ...] = (
    ("supplier_name", "text"),
    ("supplier_tax_id", "tax_id"),
    ("document_number", "doc_number"),
    ("document_date", "date"),
    ("due_date", "date"),
    ("currency", "currency"),
    ("vat_rate", "vat_rate"),
    ("vat_amount", "money"),
    ("subtotal", "money"),
    ("grand_total", "money"),
    ("payment_terms", "text"),
)


def _collapse_ws(raw: str) -> str:
    return " ".join(raw.split())


def _canonical_doc_number(raw: str) -> str:
    return "".join(ch for ch in raw.strip().upper() if ch.isalnum())


def _substring_present(needle: str, haystack: str) -> bool:
    collapsed_needle = _collapse_ws(needle)
    collapsed_haystack = _collapse_ws(haystack)
    if not collapsed_needle or not collapsed_haystack:
        return False
    if collapsed_needle in collapsed_haystack:
        return True
    folded_needle = normalize_turkish_search_text(collapsed_needle)
    folded_haystack = normalize_turkish_search_text(collapsed_haystack)
    return bool(folded_needle and folded_needle in folded_haystack)


def _quote_is_grounded_in_page(quote: str, page_text: str, *, allow_single_char: bool) -> bool:
    collapsed = _collapse_ws(quote)
    min_len = 1 if allow_single_char else 2
    if len(collapsed) < min_len:
        return False
    return _substring_present(collapsed, page_text)


def _value_matches_quote(
    *,
    field_name: str,
    raw_value: str,
    evidence_quote: str,
) -> bool:
    """Verify the extracted raw_value is anchored inside its own evidence_quote."""
    if _substring_present(raw_value, evidence_quote):
        return True
    if field_name == "currency":
        val_cur = normalize_currency(raw_value)
        quote_cur = normalize_currency_and_amount(evidence_quote)
        if val_cur.currency is not None and quote_cur.currency == val_cur.currency:
            return True
        for symbol, code in (("$", "USD"), ("€", "EUR"), ("₺", "TRY"), ("TL", "TRY")):
            if val_cur.currency == code and symbol.lower() in evidence_quote.lower():
                return True
    if field_name == "tax_id" or field_name == "supplier_tax_id":
        clean_raw = re.sub(r"[^A-Za-z0-9]", "", raw_value).upper()
        clean_quote = re.sub(r"[^A-Za-z0-9]", "", evidence_quote).upper()
        if clean_raw and clean_raw in clean_quote:
            return True
    return False


class ExtractionReconciler:
    """Deterministically verifies AI evidence quotes, normalizes values, and finds mismatches."""

    @classmethod
    def reconcile(
        cls,
        *,
        raw_extraction: RawAIDocumentExtraction,
        extraction_source: DocumentExtractionResult,
        user_declared_metadata: UserDeclaredDocumentSnapshot | None = None,
        date_locale_hint: Literal["tr", "en"] | None = None,
    ) -> ReconciledDocumentExtraction:
        pages_by_num = {p.page_number: p.text for p in extraction_source.pages}
        discrepancies: list[DocumentDiscrepancyDraft] = []
        missing_info: list[str] = list(dict.fromkeys(raw_extraction.missing_information))

        reconciled_scalars: dict[str, ReconciledField] = {}
        for field_name, field_kind in _SCALAR_FIELD_KINDS:
            raw_field: RawExtractedField = getattr(raw_extraction, field_name)
            reconciled_scalars[field_name] = cls._reconcile_scalar_field(
                field_name=field_name,
                field_kind=field_kind,
                raw_field=raw_field,
                pages_by_num=pages_by_num,
                date_locale_hint=date_locale_hint,
                discrepancies=discrepancies,
                missing_info=missing_info,
            )

        # Cross-check document_date <= due_date
        doc_date_rf = reconciled_scalars["document_date"]
        due_date_rf = reconciled_scalars["due_date"]
        if (
            doc_date_rf.is_reliable
            and due_date_rf.is_reliable
            and doc_date_rf.normalized_date is not None
            and due_date_rf.normalized_date is not None
        ):
            dates_check = normalize_document_dates(
                doc_date_rf.normalized_date,
                due_date_rf.normalized_date,
                locale_hint=date_locale_hint,
            )
            if dates_check.due_date_before_document_date:
                discrepancies.append(
                    DocumentDiscrepancyDraft(
                        discrepancy_code="DUE_DATE_BEFORE_DOCUMENT_DATE",
                        severity=DiscrepancySeverity.WARNING,
                        field_path="due_date",
                        user_declared_value=None,
                        ai_extracted_value=due_date_rf.normalized_value,
                        evidence_quote=due_date_rf.evidence_quote,
                        evidence_page=due_date_rf.evidence_page,
                        ai_confidence=due_date_rf.model_confidence,
                        data_source=DiscrepancyDataSource.AI_INTERNAL_MATH,
                        detail=(
                            f"Due date {due_date_rf.normalized_value} precedes document date "
                            f"{doc_date_rf.normalized_value}."
                        ),
                    )
                )

        # Reconcile line items
        reconciled_lines: list[ReconciledLineItem] = []
        reliable_line_inputs: list[LineItemInput] = []
        for raw_line in raw_extraction.line_items:
            rline = cls._reconcile_line_item(
                raw_line=raw_line,
                pages_by_num=pages_by_num,
                discrepancies=discrepancies,
            )
            reconciled_lines.append(rline)
            if (
                rline.is_reliable
                and rline.quantity_normalized is not None
                and rline.unit_price_normalized is not None
            ):
                reliable_line_inputs.append(
                    LineItemInput(
                        description=rline.description or "",
                        quantity_raw=rline.quantity_normalized,
                        unit_price_raw=rline.unit_price_normalized,
                        vat_rate_raw=rline.vat_rate_normalized,
                        declared_line_subtotal_raw=rline.declared_line_subtotal,
                        declared_line_tax_raw=rline.declared_line_tax,
                        declared_line_total_raw=rline.declared_line_total,
                    )
                )

        # Document-level arithmetic reconciliation (strict Decimal)
        sub_rf = reconciled_scalars["subtotal"]
        vat_amt_rf = reconciled_scalars["vat_amount"]
        vat_rate_rf = reconciled_scalars["vat_rate"]
        grand_rf = reconciled_scalars["grand_total"]
        cur_rf = reconciled_scalars["currency"]

        totals_check = normalize_document_totals(
            line_items=reliable_line_inputs,
            declared_subtotal_raw=sub_rf.normalized_decimal if sub_rf.is_reliable else None,
            declared_vat_total_raw=(
                vat_amt_rf.normalized_decimal if vat_amt_rf.is_reliable else None
            ),
            declared_grand_total_raw=grand_rf.normalized_decimal if grand_rf.is_reliable else None,
            vat_rate_raw=vat_rate_rf.normalized_decimal if vat_rate_rf.is_reliable else None,
            currency_raw=cur_rf.normalized_value if cur_rf.is_reliable else None,
        )

        if (
            totals_check.computed_subtotal is not None
            and sub_rf.is_reliable
            and sub_rf.normalized_decimal is not None
            and abs(totals_check.computed_subtotal - sub_rf.normalized_decimal)
            > _MATH_TOLERANCE
        ):
            discrepancies.append(
                DocumentDiscrepancyDraft(
                    discrepancy_code="SUBTOTAL_MISMATCH",
                    severity=DiscrepancySeverity.HIGH,
                    field_path="subtotal",
                    user_declared_value=None,
                    ai_extracted_value=str(sub_rf.normalized_decimal),
                    evidence_quote=sub_rf.evidence_quote,
                    evidence_page=sub_rf.evidence_page,
                    ai_confidence=sub_rf.model_confidence,
                    data_source=DiscrepancyDataSource.AI_INTERNAL_MATH,
                    detail=(
                        f"Recomputed line subtotal {totals_check.computed_subtotal} differs from "
                        f"extracted subtotal {sub_rf.normalized_decimal}."
                    ),
                )
            )

        if (
            totals_check.computed_vat_total is not None
            and vat_amt_rf.is_reliable
            and vat_amt_rf.normalized_decimal is not None
            and abs(totals_check.computed_vat_total - vat_amt_rf.normalized_decimal)
            > _MATH_TOLERANCE
        ):
            discrepancies.append(
                DocumentDiscrepancyDraft(
                    discrepancy_code="VAT_AMOUNT_MISMATCH",
                    severity=DiscrepancySeverity.HIGH,
                    field_path="vat_amount",
                    user_declared_value=None,
                    ai_extracted_value=str(vat_amt_rf.normalized_decimal),
                    evidence_quote=vat_amt_rf.evidence_quote,
                    evidence_page=vat_amt_rf.evidence_page,
                    ai_confidence=vat_amt_rf.model_confidence,
                    data_source=DiscrepancyDataSource.AI_INTERNAL_MATH,
                    detail=(
                        f"Recomputed VAT {totals_check.computed_vat_total} differs from "
                        f"extracted VAT {vat_amt_rf.normalized_decimal}."
                    ),
                )
            )

        if (
            totals_check.computed_grand_total is not None
            and grand_rf.is_reliable
            and grand_rf.normalized_decimal is not None
            and abs(totals_check.computed_grand_total - grand_rf.normalized_decimal)
            > _MATH_TOLERANCE
        ):
            discrepancies.append(
                DocumentDiscrepancyDraft(
                    discrepancy_code="GRAND_TOTAL_MISMATCH",
                    severity=DiscrepancySeverity.HIGH,
                    field_path="grand_total",
                    user_declared_value=None,
                    ai_extracted_value=str(grand_rf.normalized_decimal),
                    evidence_quote=grand_rf.evidence_quote,
                    evidence_page=grand_rf.evidence_page,
                    ai_confidence=grand_rf.model_confidence,
                    data_source=DiscrepancyDataSource.AI_INTERNAL_MATH,
                    detail=(
                        f"Recomputed grand total {totals_check.computed_grand_total} differs "
                        f"from extracted grand total {grand_rf.normalized_decimal}."
                    ),
                )
            )

        # User-declared metadata discrepancies (read-only)
        if user_declared_metadata is not None:
            cls._check_user_declared_discrepancies(
                reconciled_scalars=reconciled_scalars,
                user_declared=user_declared_metadata,
                discrepancies=discrepancies,
            )

        # Prompt injection / invisible Unicode security signals from extraction source
        injection_details: list[dict[str, Any]] = []
        for sig in extraction_source.injection_signals:
            injection_details.append(
                {
                    "page_number": sig.page_number,
                    "signal_code": sig.signal_code,
                    "excerpt": sig.excerpt,
                }
            )
            discrepancies.append(
                DocumentDiscrepancyDraft(
                    discrepancy_code=f"INJECTION_{sig.signal_code}",
                    severity=DiscrepancySeverity.HIGH,
                    field_path=f"page_{sig.page_number}",
                    user_declared_value=None,
                    ai_extracted_value=None,
                    evidence_quote=sig.excerpt[:240],
                    evidence_page=sig.page_number,
                    ai_confidence=Decimal("1.0000"),
                    data_source=DiscrepancyDataSource.AI_SECURITY_SIGNAL,
                    detail=(
                        f"Untrusted document page {sig.page_number} triggered security signal "
                        f"{sig.signal_code}; AI extraction remains advisory only."
                    ),
                )
            )

        adjusted_conf = cls._compute_adjusted_confidence(
            model_overall=raw_extraction.overall_confidence,
            reconciled_scalars=reconciled_scalars,
            reconciled_lines=reconciled_lines,
            discrepancies=discrepancies,
            injection_flagged=bool(injection_details),
        )

        return ReconciledDocumentExtraction(
            document_classification=raw_extraction.document_classification,
            detected_language=raw_extraction.detected_language,
            supplier_name=reconciled_scalars["supplier_name"],
            supplier_tax_id=reconciled_scalars["supplier_tax_id"],
            document_number=reconciled_scalars["document_number"],
            document_date=reconciled_scalars["document_date"],
            due_date=reconciled_scalars["due_date"],
            currency=reconciled_scalars["currency"],
            vat_rate=reconciled_scalars["vat_rate"],
            vat_amount=reconciled_scalars["vat_amount"],
            subtotal=reconciled_scalars["subtotal"],
            grand_total=reconciled_scalars["grand_total"],
            payment_terms=reconciled_scalars["payment_terms"],
            line_items=reconciled_lines,
            recomputed_subtotal=totals_check.computed_subtotal,
            recomputed_vat_total=totals_check.computed_vat_total,
            recomputed_grand_total=totals_check.computed_grand_total,
            missing_information=missing_info,
            discrepancies=discrepancies,
            model_notes=list(raw_extraction.model_notes),
            model_overall_confidence=raw_extraction.overall_confidence,
            adjusted_overall_confidence=adjusted_conf,
            prompt_injection_flagged=bool(injection_details),
            prompt_injection_details=injection_details,
        )

    @staticmethod
    def _verify_quote_and_page(
        *,
        field_name: str,
        raw_value: str | None,
        evidence_quote: str | None,
        evidence_page: int | None,
        pages_by_num: dict[int, str],
        allow_single_char: bool,
    ) -> tuple[bool, EvidenceVerificationStatus]:
        if not evidence_quote or not evidence_quote.strip() or evidence_page is None:
            return False, EvidenceVerificationStatus.UNVERIFIED_MISSING_EVIDENCE
        if evidence_page not in pages_by_num:
            return False, EvidenceVerificationStatus.EVIDENCE_PAGE_MISMATCH
        page_text = pages_by_num[evidence_page]
        if not _quote_is_grounded_in_page(
            evidence_quote, page_text, allow_single_char=allow_single_char
        ):
            # Check whether the exact quote exists on a different page
            for other_page, other_text in pages_by_num.items():
                if other_page != evidence_page and _quote_is_grounded_in_page(
                    evidence_quote, other_text, allow_single_char=allow_single_char
                ):
                    return False, EvidenceVerificationStatus.EVIDENCE_PAGE_MISMATCH
            return False, EvidenceVerificationStatus.EVIDENCE_NOT_FOUND_IN_SOURCE
        if raw_value is not None and not _value_matches_quote(
            field_name=field_name, raw_value=raw_value, evidence_quote=evidence_quote
        ):
            return False, EvidenceVerificationStatus.EVIDENCE_NOT_FOUND_IN_SOURCE
        return True, EvidenceVerificationStatus.EVIDENCE_GROUNDED

    @classmethod
    def _reconcile_scalar_field(
        cls,
        *,
        field_name: str,
        field_kind: str,
        raw_field: RawExtractedField,
        pages_by_num: dict[int, str],
        date_locale_hint: Literal["tr", "en"] | None,
        discrepancies: list[DocumentDiscrepancyDraft],
        missing_info: list[str],
    ) -> ReconciledField:
        raw_val = raw_field.raw_value.strip() if raw_field.raw_value else None
        if not raw_val:
            if raw_field.claimed_numeric_value is not None:
                discrepancies.append(
                    DocumentDiscrepancyDraft(
                        discrepancy_code="MISSING_RAW_VALUE_WITH_NUMERIC_CLAIM",
                        severity=DiscrepancySeverity.HIGH,
                        field_path=field_name,
                        user_declared_value=None,
                        ai_extracted_value=str(raw_field.claimed_numeric_value),
                        evidence_quote=raw_field.evidence_quote,
                        evidence_page=raw_field.evidence_page,
                        ai_confidence=raw_field.confidence,
                        data_source=DiscrepancyDataSource.AI_INTERNAL_MATH,
                        detail=f"Model returned numeric claim for {field_name} without raw_value.",
                    )
                )
                return ReconciledField(
                    raw_value=None,
                    model_claimed_numeric=raw_field.claimed_numeric_value,
                    evidence_quote=raw_field.evidence_quote,
                    evidence_page=raw_field.evidence_page,
                    evidence_verified_in_source=False,
                    verification_status=EvidenceVerificationStatus.UNVERIFIED_MISSING_EVIDENCE,
                    model_confidence=raw_field.confidence,
                    is_reliable=False,
                )
            if field_name not in missing_info:
                missing_info.append(field_name)
            return ReconciledField(
                raw_value=None,
                evidence_quote=None,
                evidence_page=None,
                evidence_verified_in_source=False,
                verification_status=EvidenceVerificationStatus.MISSING,
                model_confidence=raw_field.confidence,
                is_reliable=False,
            )

        grounded, eq_status = cls._verify_quote_and_page(
            field_name=field_name,
            raw_value=raw_val,
            evidence_quote=raw_field.evidence_quote,
            evidence_page=raw_field.evidence_page,
            pages_by_num=pages_by_num,
            allow_single_char=(field_kind == "currency"),
        )
        if not grounded:
            sev = (
                DiscrepancySeverity.WARNING
                if eq_status == EvidenceVerificationStatus.UNVERIFIED_MISSING_EVIDENCE
                else DiscrepancySeverity.HIGH
            )
            code = (
                "MISSING_EVIDENCE"
                if eq_status == EvidenceVerificationStatus.UNVERIFIED_MISSING_EVIDENCE
                else eq_status.value
            )
            discrepancies.append(
                DocumentDiscrepancyDraft(
                    discrepancy_code=code,
                    severity=sev,
                    field_path=field_name,
                    user_declared_value=None,
                    ai_extracted_value=raw_val,
                    evidence_quote=raw_field.evidence_quote,
                    evidence_page=raw_field.evidence_page,
                    ai_confidence=raw_field.confidence,
                    data_source=DiscrepancyDataSource.AI_INTERNAL_MATH,
                    detail=f"Evidence check failed for {field_name}: {eq_status.value}.",
                )
            )
            return ReconciledField(
                raw_value=raw_val,
                model_claimed_numeric=raw_field.claimed_numeric_value,
                evidence_quote=raw_field.evidence_quote,
                evidence_page=raw_field.evidence_page,
                evidence_verified_in_source=False,
                verification_status=eq_status,
                model_confidence=raw_field.confidence,
                is_reliable=False,
            )

        # Evidence verified -> now run deterministic ADIM 3 normalizer
        norm_val: str | None = None
        norm_dec: Decimal | None = None
        norm_date: date | None = None
        norm_status = NormalizationStatus.OK
        reason_code: str | None = None

        if field_kind == "text":
            norm_val = _collapse_ws(raw_val)
        elif field_kind == "doc_number":
            norm_val = raw_val.strip()
        elif field_kind == "tax_id":
            tax_res = normalize_tax_id(raw_val)
            norm_status = tax_res.status
            reason_code = tax_res.reason_code
            norm_val = tax_res.normalized_tax_id
        elif field_kind == "date":
            date_res = normalize_date(raw_val, locale_hint=date_locale_hint)
            norm_status = date_res.status
            reason_code = date_res.reason_code
            if date_res.value is not None:
                norm_date = date_res.value
                norm_val = date_res.value.isoformat()
        elif field_kind == "currency":
            cur_res = normalize_currency(raw_val)
            if cur_res.status != NormalizationStatus.OK:
                # Try extracting currency token from a combined expression like "$12,500.00"
                money_cur_res = normalize_currency_and_amount(raw_val)
                if money_cur_res.currency is not None:
                    norm_status = NormalizationStatus.OK
                    norm_val = money_cur_res.currency
                    reason_code = None
                else:
                    norm_status = cur_res.status
                    reason_code = cur_res.reason_code
            else:
                norm_val = cur_res.currency
        elif field_kind == "vat_rate":
            vat_res = normalize_vat_rate(raw_val)
            norm_status = vat_res.status
            reason_code = vat_res.reason_code
            if vat_res.rate is not None:
                norm_dec = vat_res.rate
                norm_val = str(vat_res.rate)
        elif field_kind == "money":
            money_res = (
                normalize_vat_amount(raw_val)
                if field_name == "vat_amount"
                else normalize_currency_and_amount(raw_val)
            )
            norm_status = money_res.status
            reason_code = money_res.reason_code
            if money_res.amount is not None:
                norm_dec = money_res.amount
                norm_val = str(money_res.amount)

        if norm_status != NormalizationStatus.OK:
            v_status = (
                EvidenceVerificationStatus.NORMALIZATION_AMBIGUOUS
                if norm_status == NormalizationStatus.AMBIGUOUS
                else EvidenceVerificationStatus.NORMALIZATION_INVALID
            )
            discrepancies.append(
                DocumentDiscrepancyDraft(
                    discrepancy_code=reason_code or v_status.value,
                    severity=DiscrepancySeverity.WARNING,
                    field_path=field_name,
                    user_declared_value=None,
                    ai_extracted_value=raw_val,
                    evidence_quote=raw_field.evidence_quote,
                    evidence_page=raw_field.evidence_page,
                    ai_confidence=raw_field.confidence,
                    data_source=DiscrepancyDataSource.AI_INTERNAL_MATH,
                    detail=(
                        f"Deterministic normalizer could not resolve {field_name} "
                        f"({reason_code or v_status.value}); model claim ignored."
                    ),
                )
            )
            return ReconciledField(
                raw_value=raw_val,
                normalized_value=None,
                normalized_decimal=None,
                normalized_date=None,
                model_claimed_numeric=raw_field.claimed_numeric_value,
                evidence_quote=raw_field.evidence_quote,
                evidence_page=raw_field.evidence_page,
                evidence_verified_in_source=True,
                verification_status=v_status,
                model_confidence=raw_field.confidence,
                is_reliable=False,
                normalization_reason_code=reason_code,
            )

        # Verify model's numeric claim matches deterministic Decimal normalizer when provided
        if norm_dec is not None and raw_field.claimed_numeric_value is not None:
            tol = _RATE_TOLERANCE if field_kind == "vat_rate" else _MATH_TOLERANCE
            claimed_q = (
                quantize_tax_rate(raw_field.claimed_numeric_value)
                if field_kind == "vat_rate"
                else quantize_money(raw_field.claimed_numeric_value)
            )
            if abs(claimed_q - norm_dec) > tol:
                discrepancies.append(
                    DocumentDiscrepancyDraft(
                        discrepancy_code="MODEL_VS_NORMALIZER_MISMATCH",
                        severity=DiscrepancySeverity.HIGH,
                        field_path=field_name,
                        user_declared_value=None,
                        ai_extracted_value=str(raw_field.claimed_numeric_value),
                        evidence_quote=raw_field.evidence_quote,
                        evidence_page=raw_field.evidence_page,
                        ai_confidence=raw_field.confidence,
                        data_source=DiscrepancyDataSource.AI_INTERNAL_MATH,
                        detail=(
                            f"Model claimed {claimed_q} for {field_name}, which disagrees with "
                            f"deterministic normalizer value {norm_dec} from {raw_val!r}."
                        ),
                    )
                )
                return ReconciledField(
                    raw_value=raw_val,
                    normalized_value=norm_val,
                    normalized_decimal=norm_dec,
                    normalized_date=norm_date,
                    model_claimed_numeric=raw_field.claimed_numeric_value,
                    evidence_quote=raw_field.evidence_quote,
                    evidence_page=raw_field.evidence_page,
                    evidence_verified_in_source=True,
                    verification_status=EvidenceVerificationStatus.MODEL_VS_NORMALIZER_MISMATCH,
                    model_confidence=raw_field.confidence,
                    is_reliable=False,
                    normalization_reason_code="MODEL_VS_NORMALIZER_MISMATCH",
                )

        return ReconciledField(
            raw_value=raw_val,
            normalized_value=norm_val,
            normalized_decimal=norm_dec,
            normalized_date=norm_date,
            model_claimed_numeric=raw_field.claimed_numeric_value,
            evidence_quote=raw_field.evidence_quote,
            evidence_page=raw_field.evidence_page,
            evidence_verified_in_source=True,
            verification_status=EvidenceVerificationStatus.EVIDENCE_GROUNDED,
            model_confidence=raw_field.confidence,
            is_reliable=True,
            normalization_reason_code=None,
        )

    @classmethod
    def _reconcile_line_item(
        cls,
        *,
        raw_line: RawExtractedLineItem,
        pages_by_num: dict[int, str],
        discrepancies: list[DocumentDiscrepancyDraft],
    ) -> ReconciledLineItem:
        field_path = f"line_items[{raw_line.line_index}]"
        anchor_text = (
            raw_line.description
            or raw_line.line_total_raw
            or raw_line.unit_price_raw
            or raw_line.quantity_raw
        )
        grounded, eq_status = cls._verify_quote_and_page(
            field_name=field_path,
            raw_value=anchor_text,
            evidence_quote=raw_line.evidence_quote,
            evidence_page=raw_line.evidence_page,
            pages_by_num=pages_by_num,
            allow_single_char=False,
        )

        errors: list[str] = []
        if not grounded:
            sev = (
                DiscrepancySeverity.WARNING
                if eq_status == EvidenceVerificationStatus.UNVERIFIED_MISSING_EVIDENCE
                else DiscrepancySeverity.HIGH
            )
            discrepancies.append(
                DocumentDiscrepancyDraft(
                    discrepancy_code=(
                        "MISSING_EVIDENCE"
                        if eq_status == EvidenceVerificationStatus.UNVERIFIED_MISSING_EVIDENCE
                        else eq_status.value
                    ),
                    severity=sev,
                    field_path=field_path,
                    user_declared_value=None,
                    ai_extracted_value=anchor_text,
                    evidence_quote=raw_line.evidence_quote,
                    evidence_page=raw_line.evidence_page,
                    ai_confidence=raw_line.confidence,
                    data_source=DiscrepancyDataSource.AI_INTERNAL_MATH,
                    detail=f"Evidence check failed for {field_path}: {eq_status.value}.",
                )
            )
            return ReconciledLineItem(
                line_index=raw_line.line_index,
                description=raw_line.description,
                quantity_raw=raw_line.quantity_raw,
                unit=raw_line.unit,
                unit_price_raw=raw_line.unit_price_raw,
                vat_rate_raw=raw_line.vat_rate_raw,
                evidence_quote=raw_line.evidence_quote,
                evidence_page=raw_line.evidence_page,
                evidence_verified_in_source=False,
                verification_status=eq_status,
                model_confidence=raw_line.confidence,
                is_reliable=False,
                errors=[eq_status.value],
            )

        if raw_line.evidence_page is not None:
            page_src = pages_by_num[raw_line.evidence_page]
            for num_raw in (
                raw_line.quantity_raw,
                raw_line.unit_price_raw,
                raw_line.line_total_raw,
            ):
                if not num_raw:
                    continue
                core_match = re.search(r"[0-9][0-9.,]*", num_raw)
                if core_match is not None:
                    core = core_match.group(0)
                    if not re.search(rf"(?<!\d){re.escape(core)}(?!\d)", page_src):
                        discrepancies.append(
                            DocumentDiscrepancyDraft(
                                discrepancy_code=(
                                    EvidenceVerificationStatus.EVIDENCE_NOT_FOUND_IN_SOURCE.value
                                ),
                                severity=DiscrepancySeverity.HIGH,
                                field_path=field_path,
                                user_declared_value=None,
                                ai_extracted_value=num_raw,
                                evidence_quote=raw_line.evidence_quote,
                                evidence_page=raw_line.evidence_page,
                                ai_confidence=raw_line.confidence,
                                data_source=DiscrepancyDataSource.AI_INTERNAL_MATH,
                                detail=(
                                    f"Line numeric token {num_raw!r} not found on "
                                    f"page {raw_line.evidence_page}."
                                ),
                            )
                        )
                        return ReconciledLineItem(
                            line_index=raw_line.line_index,
                            description=raw_line.description,
                            quantity_raw=raw_line.quantity_raw,
                            unit=raw_line.unit,
                            unit_price_raw=raw_line.unit_price_raw,
                            vat_rate_raw=raw_line.vat_rate_raw,
                            evidence_quote=raw_line.evidence_quote,
                            evidence_page=raw_line.evidence_page,
                            evidence_verified_in_source=False,
                            verification_status=(
                                EvidenceVerificationStatus.EVIDENCE_NOT_FOUND_IN_SOURCE
                            ),
                            model_confidence=raw_line.confidence,
                            is_reliable=False,
                            errors=[
                                EvidenceVerificationStatus.EVIDENCE_NOT_FOUND_IN_SOURCE.value
                            ],
                        )

        qty_input = raw_line.quantity_raw
        price_input = raw_line.unit_price_raw
        if not qty_input or not price_input:
            errors.append("MISSING_LINE_QTY_OR_PRICE")
            discrepancies.append(
                DocumentDiscrepancyDraft(
                    discrepancy_code="MISSING_LINE_QTY_OR_PRICE",
                    severity=DiscrepancySeverity.WARNING,
                    field_path=field_path,
                    user_declared_value=None,
                    ai_extracted_value=raw_line.description,
                    evidence_quote=raw_line.evidence_quote,
                    evidence_page=raw_line.evidence_page,
                    ai_confidence=raw_line.confidence,
                    data_source=DiscrepancyDataSource.AI_INTERNAL_MATH,
                    detail=(
                        f"Line item {raw_line.line_index} missing quantity_raw or "
                        "unit_price_raw."
                    ),
                )
            )
            return ReconciledLineItem(
                line_index=raw_line.line_index,
                description=raw_line.description,
                quantity_raw=raw_line.quantity_raw,
                unit=raw_line.unit,
                unit_price_raw=raw_line.unit_price_raw,
                vat_rate_raw=raw_line.vat_rate_raw,
                evidence_quote=raw_line.evidence_quote,
                evidence_page=raw_line.evidence_page,
                evidence_verified_in_source=True,
                verification_status=EvidenceVerificationStatus.MISSING,
                model_confidence=raw_line.confidence,
                is_reliable=False,
                errors=errors,
            )

        nl = normalize_line_item(
            LineItemInput(
                description=raw_line.description or "",
                quantity_raw=qty_input,
                unit_price_raw=price_input,
                vat_rate_raw=raw_line.vat_rate_raw,
                declared_line_subtotal_raw=raw_line.line_subtotal_raw,
                declared_line_tax_raw=raw_line.line_tax_raw,
                declared_line_total_raw=raw_line.line_total_raw,
            )
        )
        errors.extend(nl.errors)

        # Verify model claimed numeric fields match ADIM 3 normalizer
        claim_mismatch = False
        claim_pairs: tuple[tuple[str, Decimal | None, Decimal | None, Decimal], ...] = (
            ("quantity", raw_line.quantity_claimed, nl.quantity, _RATE_TOLERANCE),
            ("unit_price", raw_line.unit_price_claimed, nl.unit_price, _MATH_TOLERANCE),
            ("vat_rate", raw_line.vat_rate_claimed, nl.vat_rate, _RATE_TOLERANCE),
            (
                "line_subtotal",
                raw_line.line_subtotal_claimed,
                nl.computed_line_subtotal,
                _MATH_TOLERANCE,
            ),
            ("line_tax", raw_line.line_tax_claimed, nl.computed_line_tax, _MATH_TOLERANCE),
            ("line_total", raw_line.line_total_claimed, nl.computed_line_total, _MATH_TOLERANCE),
        )
        for sub_name, claimed, computed, tol in claim_pairs:
            if claimed is not None and computed is not None:
                norm_claimed = (
                    quantize_qty(claimed)
                    if sub_name == "quantity"
                    else quantize_tax_rate(claimed)
                    if sub_name == "vat_rate"
                    else quantize_money(claimed)
                )
                if abs(norm_claimed - computed) > tol:
                    claim_mismatch = True
                    errors.append(f"{sub_name}:MODEL_VS_NORMALIZER_MISMATCH")
                    discrepancies.append(
                        DocumentDiscrepancyDraft(
                            discrepancy_code="MODEL_VS_NORMALIZER_MISMATCH",
                            severity=DiscrepancySeverity.HIGH,
                            field_path=f"{field_path}.{sub_name}",
                            user_declared_value=None,
                            ai_extracted_value=str(norm_claimed),
                            evidence_quote=raw_line.evidence_quote,
                            evidence_page=raw_line.evidence_page,
                            ai_confidence=raw_line.confidence,
                            data_source=DiscrepancyDataSource.AI_INTERNAL_MATH,
                            detail=(
                                f"Line {raw_line.line_index} {sub_name}: model claimed "
                                f"{norm_claimed}, deterministic computation is {computed}."
                            ),
                        )
                    )

        if nl.math_mismatch:
            discrepancies.append(
                DocumentDiscrepancyDraft(
                    discrepancy_code="LINE_ITEM_MATH_MISMATCH",
                    severity=DiscrepancySeverity.HIGH,
                    field_path=field_path,
                    user_declared_value=None,
                    ai_extracted_value=str(nl.declared_line_total or nl.declared_line_subtotal),
                    evidence_quote=raw_line.evidence_quote,
                    evidence_page=raw_line.evidence_page,
                    ai_confidence=raw_line.confidence,
                    data_source=DiscrepancyDataSource.AI_INTERNAL_MATH,
                    detail=(
                        f"Line {raw_line.line_index} arithmetic mismatch: computed total "
                        f"{nl.computed_line_total} vs declared {nl.declared_line_total}."
                    ),
                )
            )

        if nl.errors:
            discrepancies.append(
                DocumentDiscrepancyDraft(
                    discrepancy_code="LINE_ITEM_NORMALIZATION_FAILED",
                    severity=DiscrepancySeverity.WARNING,
                    field_path=field_path,
                    user_declared_value=None,
                    ai_extracted_value=raw_line.unit_price_raw,
                    evidence_quote=raw_line.evidence_quote,
                    evidence_page=raw_line.evidence_page,
                    ai_confidence=raw_line.confidence,
                    data_source=DiscrepancyDataSource.AI_INTERNAL_MATH,
                    detail=(
                        f"Line {raw_line.line_index} normalization errors: "
                        f"{', '.join(nl.errors)}"
                    ),
                )
            )

        if claim_mismatch:
            v_status = EvidenceVerificationStatus.MODEL_VS_NORMALIZER_MISMATCH
            reliable = False
        elif nl.errors:
            has_amb = any("AMBIGUOUS" in err for err in nl.errors)
            v_status = (
                EvidenceVerificationStatus.NORMALIZATION_AMBIGUOUS
                if has_amb
                else EvidenceVerificationStatus.NORMALIZATION_INVALID
            )
            reliable = False
        else:
            v_status = EvidenceVerificationStatus.EVIDENCE_GROUNDED
            reliable = True

        return ReconciledLineItem(
            line_index=raw_line.line_index,
            description=nl.description or raw_line.description,
            quantity_raw=raw_line.quantity_raw,
            quantity_normalized=nl.quantity,
            unit=raw_line.unit,
            unit_price_raw=raw_line.unit_price_raw,
            unit_price_normalized=nl.unit_price,
            vat_rate_raw=raw_line.vat_rate_raw,
            vat_rate_normalized=nl.vat_rate,
            computed_line_subtotal=nl.computed_line_subtotal,
            computed_line_tax=nl.computed_line_tax,
            computed_line_total=nl.computed_line_total,
            declared_line_subtotal=nl.declared_line_subtotal,
            declared_line_tax=nl.declared_line_tax,
            declared_line_total=nl.declared_line_total,
            math_mismatch=nl.math_mismatch,
            evidence_quote=raw_line.evidence_quote,
            evidence_page=raw_line.evidence_page,
            evidence_verified_in_source=True,
            verification_status=v_status,
            model_confidence=raw_line.confidence,
            is_reliable=reliable,
            errors=errors,
        )

    @staticmethod
    def _check_user_declared_discrepancies(
        *,
        reconciled_scalars: dict[str, ReconciledField],
        user_declared: UserDeclaredDocumentSnapshot,
        discrepancies: list[DocumentDiscrepancyDraft],
    ) -> None:
        tax_rf = reconciled_scalars["supplier_tax_id"]
        if (
            tax_rf.is_reliable
            and tax_rf.normalized_value is not None
            and user_declared.vendor_tax_id_declared
        ):
            user_tax_norm = re.sub(
                r"[^A-Za-z0-9]", "", user_declared.vendor_tax_id_declared
            ).upper()
            if user_tax_norm and user_tax_norm != tax_rf.normalized_value:
                discrepancies.append(
                    DocumentDiscrepancyDraft(
                        discrepancy_code="VENDOR_TAX_ID_MISMATCH",
                        severity=DiscrepancySeverity.HIGH,
                        field_path="supplier_tax_id",
                        user_declared_value=user_declared.vendor_tax_id_declared,
                        ai_extracted_value=tax_rf.normalized_value,
                        evidence_quote=tax_rf.evidence_quote,
                        evidence_page=tax_rf.evidence_page,
                        ai_confidence=tax_rf.model_confidence,
                        data_source=DiscrepancyDataSource.AI_EXTRACTED_VS_DOC_META,
                        detail=(
                            f"Declared vendor tax ID {user_declared.vendor_tax_id_declared} does "
                            f"not match extracted {tax_rf.normalized_value}."
                        ),
                    )
                )

        doc_num_rf = reconciled_scalars["document_number"]
        if (
            doc_num_rf.is_reliable
            and doc_num_rf.normalized_value is not None
            and user_declared.document_number
            and _canonical_doc_number(user_declared.document_number)
            != _canonical_doc_number(doc_num_rf.normalized_value)
        ):
            discrepancies.append(
                DocumentDiscrepancyDraft(
                    discrepancy_code="DOCUMENT_NUMBER_MISMATCH",
                    severity=DiscrepancySeverity.WARNING,
                    field_path="document_number",
                    user_declared_value=user_declared.document_number,
                    ai_extracted_value=doc_num_rf.normalized_value,
                    evidence_quote=doc_num_rf.evidence_quote,
                    evidence_page=doc_num_rf.evidence_page,
                    ai_confidence=doc_num_rf.model_confidence,
                    data_source=DiscrepancyDataSource.AI_EXTRACTED_VS_DOC_META,
                    detail=(
                        f"Declared document number {user_declared.document_number} differs "
                        f"from extracted {doc_num_rf.normalized_value}."
                    ),
                )
            )

        cur_rf = reconciled_scalars["currency"]
        if (
            cur_rf.is_reliable
            and cur_rf.normalized_value is not None
            and user_declared.document_currency
            and user_declared.document_currency.strip().upper() != cur_rf.normalized_value
        ):
            discrepancies.append(
                DocumentDiscrepancyDraft(
                    discrepancy_code="CURRENCY_MISMATCH",
                    severity=DiscrepancySeverity.HIGH,
                    field_path="currency",
                    user_declared_value=user_declared.document_currency,
                    ai_extracted_value=cur_rf.normalized_value,
                    evidence_quote=cur_rf.evidence_quote,
                    evidence_page=cur_rf.evidence_page,
                    ai_confidence=cur_rf.model_confidence,
                    data_source=DiscrepancyDataSource.AI_EXTRACTED_VS_DOC_META,
                    detail=(
                        f"Declared currency {user_declared.document_currency} differs from "
                        f"extracted currency {cur_rf.normalized_value}."
                    ),
                )
            )

        grand_rf = reconciled_scalars["grand_total"]
        if (
            grand_rf.is_reliable
            and grand_rf.normalized_decimal is not None
            and user_declared.document_amount is not None
        ):
            decl_amt = quantize_money(user_declared.document_amount)
            if abs(decl_amt - grand_rf.normalized_decimal) > _MATH_TOLERANCE:
                discrepancies.append(
                    DocumentDiscrepancyDraft(
                        discrepancy_code="DOCUMENT_AMOUNT_MISMATCH",
                        severity=DiscrepancySeverity.HIGH,
                        field_path="grand_total",
                        user_declared_value=str(decl_amt),
                        ai_extracted_value=str(grand_rf.normalized_decimal),
                        evidence_quote=grand_rf.evidence_quote,
                        evidence_page=grand_rf.evidence_page,
                        ai_confidence=grand_rf.model_confidence,
                        data_source=DiscrepancyDataSource.AI_EXTRACTED_VS_DOC_META,
                        detail=(
                            f"Declared document amount {decl_amt} differs from extracted grand "
                            f"total {grand_rf.normalized_decimal}."
                        ),
                    )
                )

        doc_date_rf = reconciled_scalars["document_date"]
        if (
            doc_date_rf.is_reliable
            and doc_date_rf.normalized_date is not None
            and user_declared.document_date is not None
            and doc_date_rf.normalized_date != user_declared.document_date
        ):
            discrepancies.append(
                DocumentDiscrepancyDraft(
                    discrepancy_code="DOCUMENT_DATE_MISMATCH",
                    severity=DiscrepancySeverity.WARNING,
                    field_path="document_date",
                    user_declared_value=user_declared.document_date.isoformat(),
                    ai_extracted_value=doc_date_rf.normalized_value,
                    evidence_quote=doc_date_rf.evidence_quote,
                    evidence_page=doc_date_rf.evidence_page,
                    ai_confidence=doc_date_rf.model_confidence,
                    data_source=DiscrepancyDataSource.AI_EXTRACTED_VS_DOC_META,
                    detail=(
                        f"Declared date {user_declared.document_date.isoformat()} differs from "
                        f"extracted {doc_date_rf.normalized_value}."
                    ),
                )
            )

    @staticmethod
    def _compute_adjusted_confidence(
        *,
        model_overall: Decimal,
        reconciled_scalars: dict[str, ReconciledField],
        reconciled_lines: list[ReconciledLineItem],
        discrepancies: list[DocumentDiscrepancyDraft],
        injection_flagged: bool,
    ) -> Decimal:
        populated = [
            rf
            for rf in reconciled_scalars.values()
            if rf.verification_status != EvidenceVerificationStatus.MISSING
        ]
        total_items = len(populated) + len(reconciled_lines)
        if total_items == 0:
            return Decimal("0.0000")

        reliable_items = sum(1 for rf in populated if rf.is_reliable) + sum(
            1 for rl in reconciled_lines if rl.is_reliable
        )
        reliability_ratio = Decimal(reliable_items) / Decimal(total_items)
        adjusted = min(model_overall, reliability_ratio)

        high_count = sum(1 for d in discrepancies if d.severity == DiscrepancySeverity.HIGH)
        penalty = Decimal("0.05") * Decimal(min(high_count, 5))
        if injection_flagged:
            penalty += Decimal("0.15")
        adjusted = max(Decimal("0.0000"), adjusted - penalty)
        return adjusted.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
