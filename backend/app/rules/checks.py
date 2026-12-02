"""Individual deterministic checks R001..R008 operating exclusively on Python Decimal."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from app.core.types import quantize_money, to_strict_decimal
from app.models.evaluation import FindingDataSource, FindingSeverity
from app.rules.types import RuleContext, RuleFindingResult

_MATH_TOLERANCE = Decimal("0.01")


def check_r001_item_math(ctx: RuleContext) -> RuleFindingResult:
    """R001: Verify item presence and declared_amount == computed_total within 0.01."""
    if not ctx.items:
        return RuleFindingResult(
            rule_code="R001_ITEM_MATH",
            passed=False,
            severity=FindingSeverity.BLOCKING,
            data_source=FindingDataSource.COMPUTED,
            title="Purchase request has no line items",
            detail="At least one line item is required.",
            policy_ref="POL-MATH-01",
            field_path="items",
            evidence={"item_count": 0},
        )

    diff = abs(ctx.request.declared_amount - ctx.request.computed_total)
    if diff > _MATH_TOLERANCE:
        return RuleFindingResult(
            rule_code="R001_ITEM_MATH",
            passed=False,
            severity=FindingSeverity.BLOCKING,
            data_source=FindingDataSource.COMPUTED,
            title="Declared amount does not match computed item total",
            detail=(
                f"Declared amount {ctx.request.declared_amount} differs from "
                f"computed total {ctx.request.computed_total} by {diff}."
            ),
            policy_ref="POL-MATH-01",
            field_path="declared_amount",
            evidence={
                "declared_amount": str(ctx.request.declared_amount),
                "computed_total": str(ctx.request.computed_total),
                "difference": str(diff),
            },
        )

    return RuleFindingResult(
        rule_code="R001_ITEM_MATH",
        passed=True,
        severity=FindingSeverity.INFO,
        data_source=FindingDataSource.COMPUTED,
        title="Line-item math verified",
        detail="Declared amount matches computed line-item total.",
        policy_ref="POL-MATH-01",
        field_path="declared_amount",
        evidence={
            "declared_amount": str(ctx.request.declared_amount),
            "computed_total": str(ctx.request.computed_total),
            "difference": str(diff),
        },
    )


def check_r002_fx_rate(ctx: RuleContext) -> RuleFindingResult:
    """R002: Verify deterministic FX rate availability and staleness for foreign currencies."""
    req = ctx.request
    if req.currency == req.base_currency:
        return RuleFindingResult(
            rule_code="R002_FX_RATE",
            passed=True,
            severity=FindingSeverity.INFO,
            data_source=FindingDataSource.SYSTEM_RECORD,
            title="Base currency request",
            detail=f"Request uses base currency {req.base_currency}; no FX conversion needed.",
            policy_ref="POL-FX-01",
            field_path="currency",
            evidence={"currency": req.currency, "base_currency": req.base_currency},
        )

    if ctx.fx_rate is None or req.base_currency_amount is None:
        return RuleFindingResult(
            rule_code="R002_FX_RATE",
            passed=False,
            severity=FindingSeverity.BLOCKING,
            data_source=FindingDataSource.SYSTEM_RECORD,
            title="Missing deterministic FX rate",
            detail=(
                f"No effective FX rate found for {req.currency}/{req.base_currency} "
                "on request creation date."
            ),
            policy_ref="POL-FX-01",
            field_path="currency",
            evidence={"currency": req.currency, "base_currency": req.base_currency},
        )

    staleness_days = int(ctx.policy_config.get("fx_staleness_days", 30))
    age_days = (ctx.evaluation_date - ctx.fx_rate.effective_date).days
    if age_days > staleness_days:
        return RuleFindingResult(
            rule_code="R002_FX_RATE",
            passed=False,
            severity=FindingSeverity.WARNING,
            data_source=FindingDataSource.SYSTEM_RECORD,
            title="Stale FX rate used",
            detail=(
                f"FX rate effective {ctx.fx_rate.effective_date.isoformat()} is "
                f"{age_days} days old (limit {staleness_days} days)."
            ),
            policy_ref="POL-FX-01",
            field_path="fx_rate_date",
            evidence={
                "currency": req.currency,
                "fx_rate_used": str(ctx.fx_rate.rate),
                "effective_date": ctx.fx_rate.effective_date.isoformat(),
                "age_days": age_days,
            },
        )

    return RuleFindingResult(
        rule_code="R002_FX_RATE",
        passed=True,
        severity=FindingSeverity.INFO,
        data_source=FindingDataSource.SYSTEM_RECORD,
        title="FX rate verified",
        detail=f"Converted using {ctx.fx_rate.rate} ({ctx.fx_rate.source}).",
        policy_ref="POL-FX-01",
        field_path="fx_rate_used",
        evidence={
            "currency": req.currency,
            "base_currency": req.base_currency,
            "fx_rate_used": str(ctx.fx_rate.rate),
            "base_currency_amount": str(req.base_currency_amount),
        },
    )


def check_r003_budget(ctx: RuleContext) -> RuleFindingResult:
    """R003: Read-only departmental budget availability check (never reserves DRAFT budget)."""
    req = ctx.request
    if req.base_currency_amount is None:
        return RuleFindingResult(
            rule_code="R003_BUDGET",
            passed=False,
            severity=FindingSeverity.BLOCKING,
            data_source=FindingDataSource.SYSTEM_RECORD,
            title="Budget check blocked by missing base amount",
            detail="Cannot evaluate budget without valid base currency conversion.",
            policy_ref="POL-BUDGET-01",
            field_path="base_currency_amount",
            evidence={"category": req.category},
        )

    if ctx.budget is None:
        return RuleFindingResult(
            rule_code="R003_BUDGET",
            passed=False,
            severity=FindingSeverity.BLOCKING,
            data_source=FindingDataSource.SYSTEM_RECORD,
            title="No departmental budget configured",
            detail=(
                f"No budget record exists for {req.category} in "
                f"{req.fiscal_year}-Q{req.fiscal_quarter}."
            ),
            policy_ref="POL-BUDGET-01",
            field_path="category",
            evidence={
                "fiscal_year": req.fiscal_year,
                "fiscal_quarter": req.fiscal_quarter,
                "category": req.category,
            },
        )

    available = quantize_money(
        ctx.budget.allocated_amount
        - ctx.budget.committed_amount
        - ctx.budget.spent_amount
    )
    requested = req.base_currency_amount
    base_ev = {
        "allocated": str(ctx.budget.allocated_amount),
        "committed": str(ctx.budget.committed_amount),
        "spent": str(ctx.budget.spent_amount),
        "available": str(available),
        "requested": str(requested),
    }

    if requested > available:
        deficit = quantize_money(requested - available)
        return RuleFindingResult(
            rule_code="R003_BUDGET",
            passed=False,
            severity=FindingSeverity.BLOCKING,
            data_source=FindingDataSource.SYSTEM_RECORD,
            title="Insufficient departmental budget",
            detail=(
                f"Requested base amount {requested} exceeds available budget "
                f"{available} by {deficit}."
            ),
            policy_ref="POL-BUDGET-01",
            field_path="base_currency_amount",
            evidence={**base_ev, "deficit": str(deficit)},
        )

    warning_pct = to_strict_decimal(
        str(ctx.policy_config.get("budget_warning_remaining_pct", "0.10"))
    )
    remaining_after = quantize_money(available - requested)
    threshold_amt = quantize_money(ctx.budget.allocated_amount * warning_pct)
    if ctx.budget.allocated_amount > Decimal("0.00") and remaining_after < threshold_amt:
        return RuleFindingResult(
            rule_code="R003_BUDGET",
            passed=False,
            severity=FindingSeverity.WARNING,
            data_source=FindingDataSource.SYSTEM_RECORD,
            title="Departmental budget near depletion",
            detail=(
                f"Remaining budget after request ({remaining_after}) falls below "
                f"configured warning threshold ({threshold_amt})."
            ),
            policy_ref="POL-BUDGET-02",
            field_path="base_currency_amount",
            evidence={**base_ev, "remaining_after": str(remaining_after)},
        )

    return RuleFindingResult(
        rule_code="R003_BUDGET",
        passed=True,
        severity=FindingSeverity.INFO,
        data_source=FindingDataSource.SYSTEM_RECORD,
        title="Departmental budget sufficient",
        detail=f"Available budget {available} covers requested {requested} (read-only check).",
        policy_ref="POL-BUDGET-01",
        field_path="base_currency_amount",
        evidence={**base_ev, "remaining_after": str(remaining_after)},
    )


def check_r004_vendor(ctx: RuleContext) -> RuleFindingResult:
    """R004: Verify vendor status against blocklist and approval registry."""
    if ctx.vendor is None:
        return RuleFindingResult(
            rule_code="R004_VENDOR",
            passed=False,
            severity=FindingSeverity.WARNING,
            data_source=FindingDataSource.SYSTEM_RECORD,
            title="Unregistered vendor on request",
            detail="No registered vendor_id is linked; procurement verification required.",
            policy_ref="POL-VENDOR-01",
            field_path="vendor_id",
            evidence={"vendor_status": "NONE"},
        )

    ev = {
        "vendor_id": str(ctx.vendor.id),
        "vendor_name": ctx.vendor.name,
        "vendor_status": ctx.vendor.status,
        "tax_id": ctx.vendor.tax_id,
    }
    if ctx.vendor.status == "BLOCKED":
        return RuleFindingResult(
            rule_code="R004_VENDOR",
            passed=False,
            severity=FindingSeverity.BLOCKING,
            data_source=FindingDataSource.SYSTEM_RECORD,
            title="Blocked (blacklisted) vendor",
            detail=f"Vendor '{ctx.vendor.name}' is BLOCKED and cannot be used.",
            policy_ref="POL-VENDOR-01",
            field_path="vendor_id",
            evidence=ev,
        )
    if ctx.vendor.status == "UNVERIFIED":
        return RuleFindingResult(
            rule_code="R004_VENDOR",
            passed=False,
            severity=FindingSeverity.WARNING,
            data_source=FindingDataSource.SYSTEM_RECORD,
            title="Unverified vendor",
            detail=f"Vendor '{ctx.vendor.name}' has UNVERIFIED status.",
            policy_ref="POL-VENDOR-02",
            field_path="vendor_id",
            evidence=ev,
        )
    return RuleFindingResult(
        rule_code="R004_VENDOR",
        passed=True,
        severity=FindingSeverity.INFO,
        data_source=FindingDataSource.SYSTEM_RECORD,
        title="Approved vendor verified",
        detail=f"Vendor '{ctx.vendor.name}' is APPROVED.",
        policy_ref="POL-VENDOR-01",
        field_path="vendor_id",
        evidence=ev,
    )


def required_quote_count_for_amount(
    base_amount: Decimal,
    *,
    tier1_max: Decimal,
    tier2_max: Decimal,
) -> int:
    """Exact threshold mapping: <=25K -> 1, >25K and <=100K -> 2, >100K -> 3."""
    if base_amount <= tier1_max:
        return 1
    if base_amount <= tier2_max:
        return 2
    return 3


def check_r005_quote_count(ctx: RuleContext) -> RuleFindingResult:
    """R005: Check required active QUOTE count and user-declared quote expiration."""
    tier1_max = quantize_money(str(ctx.policy_config.get("quote_tier_1_max", "25000.00")))
    tier2_max = quantize_money(str(ctx.policy_config.get("quote_tier_2_max", "100000.00")))
    base_amount = ctx.request.base_currency_amount

    if base_amount is None:
        return RuleFindingResult(
            rule_code="R005_QUOTE_COUNT",
            passed=False,
            severity=FindingSeverity.BLOCKING,
            data_source=FindingDataSource.COMPUTED,
            title="Cannot determine quote requirement without base amount",
            detail="Base currency conversion is required to evaluate quote thresholds.",
            policy_ref="POL-QUOTE-01",
            field_path="documents",
            evidence={"actual_quotes": 0},
        )

    required = required_quote_count_for_amount(
        base_amount, tier1_max=tier1_max, tier2_max=tier2_max
    )
    active_quotes = [d for d in ctx.active_documents if d.doc_type == "QUOTE"]
    expired_ids = [
        str(d.id)
        for d in active_quotes
        if d.valid_until is not None and d.valid_until < ctx.evaluation_date
    ]

    if len(active_quotes) < required:
        return RuleFindingResult(
            rule_code="R005_QUOTE_COUNT",
            passed=False,
            severity=FindingSeverity.BLOCKING,
            data_source=FindingDataSource.COMPUTED,
            title="Insufficient supplier quotes attached",
            detail=(
                f"Amount {base_amount} {ctx.request.base_currency} requires at least "
                f"{required} QUOTE document(s); found {len(active_quotes)}."
            ),
            policy_ref="POL-QUOTE-01",
            field_path="documents",
            evidence={
                "base_amount": str(base_amount),
                "required_quotes": required,
                "actual_quotes": len(active_quotes),
                "expired_doc_ids": expired_ids,
            },
        )

    if expired_ids:
        return RuleFindingResult(
            rule_code="R005_QUOTE_COUNT",
            passed=False,
            severity=FindingSeverity.HIGH,
            data_source=FindingDataSource.USER_DECLARED,
            title="Expired supplier quote detected (user-declared metadata)",
            detail=(
                "One or more QUOTE documents have a user-declared valid_until date "
                "earlier than the evaluation date (not OCR-verified)."
            ),
            policy_ref="POL-QUOTE-02",
            field_path="documents.valid_until",
            evidence={
                "base_amount": str(base_amount),
                "required_quotes": required,
                "actual_quotes": len(active_quotes),
                "expired_doc_ids": expired_ids,
                "metadata_source": "USER_DECLARED",
            },
        )

    return RuleFindingResult(
        rule_code="R005_QUOTE_COUNT",
        passed=True,
        severity=FindingSeverity.INFO,
        data_source=FindingDataSource.COMPUTED,
        title="Quote count policy satisfied",
        detail=f"Found {len(active_quotes)} QUOTE document(s) (required {required}).",
        policy_ref="POL-QUOTE-01",
        field_path="documents",
        evidence={
            "base_amount": str(base_amount),
            "required_quotes": required,
            "actual_quotes": len(active_quotes),
        },
    )


def check_r006_document_amount(ctx: RuleContext) -> RuleFindingResult:
    """R006: Compare user-declared invoice/quote amounts against request amount."""
    req = ctx.request
    if req.base_currency_amount is None:
        return RuleFindingResult(
            rule_code="R006_DOC_AMOUNT",
            passed=False,
            severity=FindingSeverity.BLOCKING,
            data_source=FindingDataSource.USER_DECLARED,
            title="Cannot compare document amounts without base currency amount",
            detail="Base currency conversion is missing for request amount.",
            policy_ref="POL-DOC-01",
            field_path="documents.document_amount",
            evidence={"metadata_source": "USER_DECLARED"},
        )

    invoices_with_amt = [
        d
        for d in ctx.active_documents
        if d.doc_type == "INVOICE" and d.document_amount is not None
    ]
    candidates = invoices_with_amt
    if not candidates:
        quotes_with_amt = [
            d
            for d in ctx.active_documents
            if d.doc_type == "QUOTE" and d.document_amount is not None
        ]
        if len(quotes_with_amt) == 1:
            candidates = quotes_with_amt

    if not candidates:
        return RuleFindingResult(
            rule_code="R006_DOC_AMOUNT",
            passed=True,
            severity=FindingSeverity.INFO,
            data_source=FindingDataSource.USER_DECLARED,
            title="No user-declared document amount provided to compare",
            detail=(
                "No INVOICE (or single QUOTE) user-declared document_amount was supplied; "
                "document binary content is not OCR-parsed in Phase 3."
            ),
            policy_ref="POL-DOC-01",
            field_path="documents.document_amount",
            evidence={"metadata_source": "USER_DECLARED", "compared_count": 0},
        )

    for doc in candidates:
        if doc.document_amount is None:
            continue
        doc_cur = doc.document_currency or req.currency
        if doc_cur == req.base_currency:
            doc_base = quantize_money(doc.document_amount)
        elif doc_cur == req.currency and req.fx_rate_used is not None:
            doc_base = quantize_money(doc.document_amount * req.fx_rate_used)
        elif doc_cur in ctx.doc_fx_rates:
            doc_base = quantize_money(
                doc.document_amount * ctx.doc_fx_rates[doc_cur].rate
            )
        else:
            return RuleFindingResult(
                rule_code="R006_DOC_AMOUNT",
                passed=False,
                severity=FindingSeverity.BLOCKING,
                data_source=FindingDataSource.USER_DECLARED,
                title="Missing FX rate for user-declared document currency",
                detail=(
                    f"Cannot convert user-declared {doc.doc_type} amount in {doc_cur} "
                    f"to {req.base_currency} (USER_DECLARED metadata; not OCR-verified)."
                ),
                policy_ref="POL-DOC-01",
                field_path="documents.document_currency",
                evidence={
                    "document_id": str(doc.id),
                    "doc_type": doc.doc_type,
                    "document_currency": doc_cur,
                    "metadata_source": doc.metadata_source,
                },
            )

        diff = abs(doc_base - req.base_currency_amount)
        if diff > _MATH_TOLERANCE:
            return RuleFindingResult(
                rule_code="R006_DOC_AMOUNT",
                passed=False,
                severity=FindingSeverity.BLOCKING,
                data_source=FindingDataSource.USER_DECLARED,
                title="Document amount mismatch (user-declared metadata)",
                detail=(
                    f"User-declared {doc.doc_type} amount ({doc_base} {req.base_currency}) "
                    f"does not match request amount ({req.base_currency_amount} "
                    f"{req.base_currency}); metadata is USER_DECLARED (not OCR-verified)."
                ),
                policy_ref="POL-DOC-01",
                field_path="documents.document_amount",
                evidence={
                    "document_id": str(doc.id),
                    "doc_type": doc.doc_type,
                    "metadata_source": doc.metadata_source,
                    "document_amount_base": str(doc_base),
                    "request_amount_base": str(req.base_currency_amount),
                    "difference": str(diff),
                },
            )

    return RuleFindingResult(
        rule_code="R006_DOC_AMOUNT",
        passed=True,
        severity=FindingSeverity.INFO,
        data_source=FindingDataSource.USER_DECLARED,
        title="User-declared document amount matches request",
        detail=(
            "User-declared document amounts match the request amount "
            "(USER_DECLARED metadata; not OCR-verified)."
        ),
        policy_ref="POL-DOC-01",
        field_path="documents.document_amount",
        evidence={"metadata_source": "USER_DECLARED", "compared_count": len(candidates)},
    )


def check_r007_duplicates(ctx: RuleContext) -> RuleFindingResult:
    """R007: Detect duplicate document hashes, invoice numbers, and similar recent requests."""
    req = ctx.request
    current_hashes = {d.sha256_hash for d in ctx.active_documents}
    current_invoice_keys: set[tuple[str, str]] = set()
    for d in ctx.active_documents:
        if d.doc_type == "INVOICE" and d.document_number_normalized:
            vendor_key = d.vendor_tax_id_declared or (
                str(req.vendor_id) if req.vendor_id is not None else ""
            )
            if vendor_key:
                current_invoice_keys.add((vendor_key, d.document_number_normalized))

    matched_by_id: dict[uuid.UUID, dict[str, Any]] = {}
    match_types: set[str] = set()
    has_blocking = False

    for peer in ctx.peer_requests:
        if peer.id == req.id:
            continue

        peer_matched_types: list[str] = []
        if current_hashes.intersection(peer.active_document_hashes):
            peer_matched_types.append("DOCUMENT_SHA256")
            match_types.add("DOCUMENT_SHA256")
            has_blocking = True

        if current_invoice_keys.intersection(peer.active_invoice_keys):
            peer_matched_types.append("INVOICE_NUMBER")
            match_types.add("INVOICE_NUMBER")
            has_blocking = True

        if (
            req.vendor_id is not None
            and peer.vendor_id == req.vendor_id
            and peer.currency == req.currency
            and peer.declared_amount == req.declared_amount
            and abs((peer.created_date - req.created_date).days) <= 14
        ):
            peer_matched_types.append("SIMILAR_VENDOR_AMOUNT_WINDOW")
            match_types.add("SIMILAR_VENDOR_AMOUNT_WINDOW")

        if peer_matched_types:
            matched_by_id[peer.id] = {
                "request_id": str(peer.id),
                "request_number": peer.request_number,
                "requester_id": str(peer.requester_id),
                "department_id": str(peer.department_id),
                "match_types": peer_matched_types,
            }

    if not matched_by_id:
        return RuleFindingResult(
            rule_code="R007_DUPLICATE",
            passed=True,
            severity=FindingSeverity.INFO,
            data_source=FindingDataSource.SYSTEM_RECORD,
            title="No duplicate documents or invoices detected",
            detail="No matching document hashes or invoice identifiers found.",
            policy_ref="POL-DUP-01",
            field_path="documents",
            evidence={"match_found": False},
        )

    severity = FindingSeverity.BLOCKING if has_blocking else FindingSeverity.HIGH
    data_source = (
        FindingDataSource.USER_DECLARED
        if "INVOICE_NUMBER" in match_types and "DOCUMENT_SHA256" not in match_types
        else FindingDataSource.SYSTEM_RECORD
    )
    return RuleFindingResult(
        rule_code="R007_DUPLICATE",
        passed=False,
        severity=severity,
        data_source=data_source,
        title="Potential duplicate document or purchase request detected",
        detail=(
            f"Duplicate indicator(s) detected: {', '.join(sorted(match_types))}."
        ),
        policy_ref="POL-DUP-01",
        field_path="documents",
        evidence={
            "match_found": True,
            "match_types": sorted(match_types),
            "matched_requests": list(matched_by_id.values()),
        },
    )


def check_r008_split_purchase(ctx: RuleContext) -> RuleFindingResult:
    """R008: Detect split-purchase patterns without ever double-counting current request."""
    req = ctx.request
    if req.vendor_id is None or req.base_currency_amount is None:
        return RuleFindingResult(
            rule_code="R008_SPLIT_PURCHASE",
            passed=True,
            severity=FindingSeverity.INFO,
            data_source=FindingDataSource.COMPUTED,
            title="Split-purchase check not applicable",
            detail="Vendor linkage and base currency amount are required for split detection.",
            policy_ref="POL-SPLIT-01",
            field_path="vendor_id",
            evidence={"applicable": False},
        )

    window_days = int(ctx.policy_config.get("split_purchase_window_days", 7))
    tier1_max = quantize_money(str(ctx.policy_config.get("quote_tier_1_max", "25000.00")))
    tier2_max = quantize_money(str(ctx.policy_config.get("quote_tier_2_max", "100000.00")))

    seen_ids: set[uuid.UUID] = {req.id}
    peer_sum = Decimal("0.00")
    peer_count = 0

    for peer in ctx.peer_requests:
        # Strict guard against double-counting the current request
        if peer.id in seen_ids:
            continue
        seen_ids.add(peer.id)
        if peer.department_id != req.department_id or peer.vendor_id != req.vendor_id:
            continue
        if peer.base_currency_amount is None:
            continue
        day_delta = (ctx.evaluation_date - peer.created_date).days
        if 0 <= day_delta <= window_days:
            peer_sum += peer.base_currency_amount
            peer_count += 1

    cumulative = quantize_money(peer_sum + req.base_currency_amount)
    crossed_threshold: Decimal | None = None
    if peer_count >= 1:
        if req.base_currency_amount <= tier2_max and cumulative > tier2_max:
            crossed_threshold = tier2_max
        elif req.base_currency_amount <= tier1_max and cumulative > tier1_max:
            crossed_threshold = tier1_max

    if crossed_threshold is not None:
        return RuleFindingResult(
            rule_code="R008_SPLIT_PURCHASE",
            passed=False,
            severity=FindingSeverity.HIGH,
            data_source=FindingDataSource.COMPUTED,
            title="Potential split-purchase threshold evasion detected",
            detail=(
                f"{peer_count + 1} requests to the same vendor in {window_days} days "
                f"total {cumulative} {req.base_currency}, crossing threshold "
                f"{crossed_threshold}."
            ),
            policy_ref="POL-SPLIT-01",
            field_path="base_currency_amount",
            evidence={
                "window_days": window_days,
                "request_count": peer_count + 1,
                "cumulative_base_amount": str(cumulative),
                "crossed_threshold": str(crossed_threshold),
            },
        )

    return RuleFindingResult(
        rule_code="R008_SPLIT_PURCHASE",
        passed=True,
        severity=FindingSeverity.INFO,
        data_source=FindingDataSource.COMPUTED,
        title="No split-purchase pattern detected",
        detail=f"Cumulative {window_days}-day vendor spend is {cumulative} {req.base_currency}.",
        policy_ref="POL-SPLIT-01",
        field_path="base_currency_amount",
        evidence={
            "window_days": window_days,
            "request_count": peer_count + 1,
            "cumulative_base_amount": str(cumulative),
        },
    )
