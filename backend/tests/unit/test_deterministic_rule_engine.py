"""Unit tests for the pure deterministic rule engine (R001..R008, thresholds, routing)."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from app.models.evaluation import FindingDataSource, FindingSeverity
from app.models.procurement import RiskLevel
from app.rules.checks import (
    check_r001_item_math,
    check_r002_fx_rate,
    check_r003_budget,
    check_r004_vendor,
    check_r005_quote_count,
    check_r006_document_amount,
    check_r007_duplicates,
    check_r008_split_purchase,
)
from app.rules.engine import DeterministicRuleEngine
from app.rules.types import (
    RuleBudgetSnapshot,
    RuleContext,
    RuleDocumentSnapshot,
    RuleFXSnapshot,
    RuleItemSnapshot,
    RulePeerRequestSnapshot,
    RuleRequestSnapshot,
    RuleVendorSnapshot,
)


def _base_context(
    *,
    amount: Decimal = Decimal("20000.00"),
    currency: str = "TRY",
    base_amount: Decimal | None = Decimal("20000.00"),
    fx_rate: RuleFXSnapshot | None = None,
    budget: RuleBudgetSnapshot | None = None,
    vendor: RuleVendorSnapshot | None = None,
    active_documents: tuple[RuleDocumentSnapshot, ...] = (),
    peer_requests: tuple[RulePeerRequestSnapshot, ...] = (),
) -> RuleContext:
    req_id = uuid.uuid4()
    dept_id = uuid.uuid4()
    user_id = uuid.uuid4()
    vendor_id = vendor.id if vendor is not None else uuid.uuid4()
    today = date(2026, 6, 15)

    default_budget = budget or RuleBudgetSnapshot(
        id=uuid.uuid4(),
        allocated_amount=Decimal("200000.00"),
        committed_amount=Decimal("20000.00"),
        spent_amount=Decimal("10000.00"),
        version=1,
    )
    default_vendor = vendor or RuleVendorSnapshot(
        id=vendor_id,
        name="Acme Supplies",
        tax_id="1234567890",
        status="APPROVED",
    )

    return RuleContext(
        request=RuleRequestSnapshot(
            id=req_id,
            request_number="PR-2026-000001",
            requester_id=user_id,
            department_id=dept_id,
            vendor_id=default_vendor.id,
            category="IT_EQUIPMENT",
            currency=currency,
            declared_amount=amount,
            computed_total=amount,
            base_currency="TRY",
            fx_rate_used=(
                fx_rate.rate
                if fx_rate
                else (Decimal("1.000000") if currency == "TRY" else None)
            ),
            fx_rate_date=(
                fx_rate.effective_date
                if fx_rate
                else (today if currency == "TRY" else None)
            ),
            base_currency_amount=base_amount,
            fiscal_year=2026,
            fiscal_quarter=2,
            created_date=today,
            version=1,
        ),
        items=(
            RuleItemSnapshot(
                id=uuid.uuid4(),
                description="Server Node",
                quantity=Decimal("1.0000"),
                unit_price=amount,
                tax_rate=Decimal("0.0000"),
                line_total=amount,
            ),
        ),
        active_documents=active_documents,
        fx_rate=fx_rate,
        budget=default_budget,
        vendor=default_vendor,
        peer_requests=peer_requests,
        policy_config={
            "quote_tier_1_max": "25000.00",
            "quote_tier_2_max": "100000.00",
            "quote_tolerance_pct": "0.02",
            "fx_staleness_days": 30,
            "budget_warning_remaining_pct": "0.10",
            "split_purchase_window_days": 7,
        },
        evaluation_date=today,
        doc_fx_rates={},
    )


def _doc(
    *,
    doc_type: str = "QUOTE",
    amount: Decimal | None = Decimal("20000.00"),
    currency: str = "TRY",
    sha: str = "a" * 64,
    doc_num: str | None = "Q-100",
    valid_until: date | None = date(2026, 7, 15),
    tax_id: str | None = "1234567890",
) -> RuleDocumentSnapshot:
    return RuleDocumentSnapshot(
        id=uuid.uuid4(),
        doc_type=doc_type,
        metadata_source="USER_DECLARED",
        sha256_hash=sha,
        document_number_normalized=doc_num,
        vendor_tax_id_declared=tax_id,
        document_amount=amount,
        document_currency=currency,
        document_date=date(2026, 6, 1),
        valid_until=valid_until,
    )


def test_r001_item_math_missing_mismatch_and_pass() -> None:
    empty_ctx = RuleContext(
        **{**_base_context().__dict__, "items": ()}
    )
    f_empty = check_r001_item_math(empty_ctx)
    assert not f_empty.passed
    assert f_empty.severity == FindingSeverity.BLOCKING

    base = _base_context(amount=Decimal("1000.00"), base_amount=Decimal("1000.00"))
    mismatch_req = RuleRequestSnapshot(
        **{**base.request.__dict__, "declared_amount": Decimal("1000.02")}
    )
    f_mismatch = check_r001_item_math(RuleContext(**{**base.__dict__, "request": mismatch_req}))
    assert not f_mismatch.passed
    assert f_mismatch.severity == FindingSeverity.BLOCKING

    ok_req = RuleRequestSnapshot(
        **{**base.request.__dict__, "declared_amount": Decimal("1000.01")}
    )
    f_ok = check_r001_item_math(RuleContext(**{**base.__dict__, "request": ok_req}))
    assert f_ok.passed


def test_r002_fx_rate_missing_stale_and_valid() -> None:
    ctx_missing = _base_context(currency="USD", base_amount=None, fx_rate=None)
    f_missing = check_r002_fx_rate(ctx_missing)
    assert not f_missing.passed
    assert f_missing.severity == FindingSeverity.BLOCKING

    stale_fx = RuleFXSnapshot(
        from_currency="USD",
        to_currency="TRY",
        rate=Decimal("32.500000"),
        effective_date=date(2026, 5, 1),  # 45 days before 2026-06-15 (> 30)
        source="CBRT_MANUAL",
    )
    ctx_stale = _base_context(
        currency="USD",
        amount=Decimal("1000.00"),
        base_amount=Decimal("32500.00"),
        fx_rate=stale_fx,
    )
    f_stale = check_r002_fx_rate(ctx_stale)
    assert not f_stale.passed
    assert f_stale.severity == FindingSeverity.WARNING

    fresh_fx = RuleFXSnapshot(
        from_currency="USD",
        to_currency="TRY",
        rate=Decimal("32.500000"),
        effective_date=date(2026, 6, 10),
        source="CBRT_MANUAL",
    )
    ctx_ok = _base_context(
        currency="USD",
        amount=Decimal("1000.00"),
        base_amount=Decimal("32500.00"),
        fx_rate=fresh_fx,
    )
    assert check_r002_fx_rate(ctx_ok).passed


def test_r003_budget_insufficient_low_warning_and_healthy() -> None:
    low_budget = RuleBudgetSnapshot(
        id=uuid.uuid4(),
        allocated_amount=Decimal("50000.00"),
        committed_amount=Decimal("30000.00"),
        spent_amount=Decimal("10000.00"),  # available = 10000.00
        version=2,
    )
    f_over = check_r003_budget(
        _base_context(
            amount=Decimal("15000.00"),
            base_amount=Decimal("15000.00"),
            budget=low_budget,
        )
    )
    assert not f_over.passed
    assert f_over.severity == FindingSeverity.BLOCKING

    # Available = 10000, request = 6000 -> remaining = 4000 / 50000 = 8% <= 10% -> WARNING
    f_warn = check_r003_budget(
        _base_context(
            amount=Decimal("6000.00"),
            base_amount=Decimal("6000.00"),
            budget=low_budget,
        )
    )
    assert not f_warn.passed
    assert f_warn.severity == FindingSeverity.WARNING

    f_ok = check_r003_budget(
        _base_context(
            amount=Decimal("2000.00"),
            base_amount=Decimal("2000.00"),
            budget=low_budget,
        )
    )
    assert f_ok.passed


def test_r004_vendor_blocked_unverified_and_approved() -> None:
    blocked = RuleVendorSnapshot(
        id=uuid.uuid4(), name="Bad Co", tax_id="999", status="BLOCKED"
    )
    f_blk = check_r004_vendor(_base_context(vendor=blocked))
    assert not f_blk.passed
    assert f_blk.severity == FindingSeverity.BLOCKING

    unverified = RuleVendorSnapshot(
        id=uuid.uuid4(), name="New Co", tax_id="888", status="UNVERIFIED"
    )
    f_unv = check_r004_vendor(_base_context(vendor=unverified))
    assert not f_unv.passed
    assert f_unv.severity == FindingSeverity.WARNING

    ok = RuleVendorSnapshot(id=uuid.uuid4(), name="Good Co", tax_id="777", status="APPROVED")
    assert check_r004_vendor(_base_context(vendor=ok)).passed


@pytest.mark.parametrize(
    ("amount_str", "quote_count", "expected_passed"),
    [
        ("25000.00", 1, True),
        ("25000.01", 1, False),
        ("25000.01", 2, True),
        ("100000.00", 2, True),
        ("100000.01", 2, False),
        ("100000.01", 3, True),
    ],
)
def test_r005_quote_thresholds_exact_boundaries(
    amount_str: str, quote_count: int, expected_passed: bool
) -> None:
    amt = Decimal(amount_str)
    quotes = tuple(
        _doc(doc_type="QUOTE", amount=amt, sha=f"{i}" * 64, doc_num=f"Q-{i}")
        for i in range(quote_count)
    )
    ctx = _base_context(amount=amt, base_amount=amt, active_documents=quotes)
    f_quote = check_r005_quote_count(ctx)
    assert f_quote.passed is expected_passed


def test_r005_expired_quote_marks_user_declared_provenance() -> None:
    expired_quote = _doc(
        doc_type="QUOTE",
        amount=Decimal("10000.00"),
        valid_until=date(2026, 6, 1),  # expired relative to 2026-06-15
    )
    ctx = _base_context(
        amount=Decimal("10000.00"),
        base_amount=Decimal("10000.00"),
        active_documents=(expired_quote,),
    )
    f_exp = check_r005_quote_count(ctx)
    assert not f_exp.passed
    assert f_exp.severity == FindingSeverity.HIGH
    assert f_exp.data_source == FindingDataSource.USER_DECLARED
    assert "expired" in f_exp.title.lower()


def test_r006_document_amount_checks_user_declared_and_tolerance() -> None:
    invoice = _doc(doc_type="INVOICE", amount=Decimal("22000.00"))
    ctx = _base_context(
        amount=Decimal("20000.00"),
        base_amount=Decimal("20000.00"),
        active_documents=(invoice,),
    )
    f_mismatch = check_r006_document_amount(ctx)
    assert not f_mismatch.passed
    assert f_mismatch.severity == FindingSeverity.BLOCKING
    assert f_mismatch.data_source == FindingDataSource.USER_DECLARED
    assert f_mismatch.evidence["metadata_source"] == "USER_DECLARED"

    # Quote within 0.01 rounding tolerance passes
    quote_close = _doc(doc_type="QUOTE", amount=Decimal("20000.01"))
    ctx_ok = _base_context(
        amount=Decimal("20000.00"),
        base_amount=Decimal("20000.00"),
        active_documents=(quote_close,),
    )
    f_ok = check_r006_document_amount(ctx_ok)
    assert f_ok.passed
    assert f_ok.data_source == FindingDataSource.USER_DECLARED


def test_r007_duplicate_hash_and_invoice_number() -> None:
    inv = _doc(
        doc_type="INVOICE",
        amount=Decimal("20000.00"),
        doc_num="INV-999",
        sha="b" * 64,
        tax_id="555",
    )
    ctx_base = _base_context(active_documents=(inv,))
    peer = RulePeerRequestSnapshot(
        id=uuid.uuid4(),
        request_number="PR-2026-000009",
        requester_id=uuid.uuid4(),
        department_id=uuid.uuid4(),
        vendor_id=ctx_base.request.vendor_id,
        currency="TRY",
        declared_amount=Decimal("18000.00"),
        base_currency_amount=Decimal("18000.00"),
        created_date=date(2026, 6, 12),
        active_document_hashes=("c" * 64,),
        active_invoice_keys=(("555", "INV-999"),),
    )
    ctx_dup = RuleContext(**{**ctx_base.__dict__, "peer_requests": (peer,)})
    f_dup = check_r007_duplicates(ctx_dup)
    assert not f_dup.passed
    assert f_dup.severity == FindingSeverity.BLOCKING
    assert f_dup.data_source == FindingDataSource.USER_DECLARED
    assert "INVOICE_NUMBER" in f_dup.evidence["match_types"]


def test_r008_split_purchase_prevents_double_counting_current_request() -> None:
    ctx_base = _base_context(amount=Decimal("20000.00"), base_amount=Decimal("20000.00"))
    # Include a duplicate snapshot of ctx_base.request itself in peer_requests!
    # If double-counted, 20000 + 20000 = 40000 > 25000 would falsely flag.
    self_as_peer = RulePeerRequestSnapshot(
        id=ctx_base.request.id,
        request_number=ctx_base.request.request_number,
        requester_id=ctx_base.request.requester_id,
        department_id=ctx_base.request.department_id,
        vendor_id=ctx_base.request.vendor_id,
        currency="TRY",
        declared_amount=Decimal("20000.00"),
        base_currency_amount=Decimal("20000.00"),
        created_date=ctx_base.request.created_date,
        active_document_hashes=(),
        active_invoice_keys=(),
    )
    ctx_self_only = RuleContext(**{**ctx_base.__dict__, "peer_requests": (self_as_peer,)})
    f_no_split = check_r008_split_purchase(ctx_self_only)
    assert f_no_split.passed
    assert f_no_split.evidence["request_count"] == 1
    assert f_no_split.evidence["cumulative_base_amount"] == "20000.00"

    # Real peer request 3 days ago of 15000 -> 20000 + 15000 = 35000 > 25000 -> triggers R008
    real_peer = RulePeerRequestSnapshot(
        id=uuid.uuid4(),
        request_number="PR-2026-000002",
        requester_id=ctx_base.request.requester_id,
        department_id=ctx_base.request.department_id,
        vendor_id=ctx_base.request.vendor_id,
        currency="TRY",
        declared_amount=Decimal("15000.00"),
        base_currency_amount=Decimal("15000.00"),
        created_date=ctx_base.evaluation_date - timedelta(days=3),
        active_document_hashes=(),
        active_invoice_keys=(),
    )
    ctx_split = RuleContext(
        **{**ctx_base.__dict__, "peer_requests": (self_as_peer, real_peer)}
    )
    f_split = check_r008_split_purchase(ctx_split)
    assert not f_split.passed
    assert f_split.severity == FindingSeverity.HIGH
    assert f_split.evidence["request_count"] == 2
    assert f_split.evidence["cumulative_base_amount"] == "35000.00"
    assert f_split.evidence["crossed_threshold"] == "25000.00"


def test_full_engine_scoring_and_approval_routing() -> None:
    # Clean tier 1 request (<= 25K, 1 quote) -> LOW risk, department_manager only
    quote = _doc(doc_type="QUOTE", amount=Decimal("18000.00"))
    ctx_low = _base_context(
        amount=Decimal("18000.00"),
        base_amount=Decimal("18000.00"),
        active_documents=(quote,),
    )
    out_low = DeterministicRuleEngine.evaluate(ctx_low)
    assert out_low.has_blocking_findings is False
    assert out_low.risk_score == 0
    assert out_low.risk_level == RiskLevel.LOW
    assert out_low.recommended_approval_chain == ("department_manager",)

    # Tier 3 request (> 100K) with 3 quotes -> full 3-step chain without system_admin
    q3 = tuple(
        _doc(doc_type="QUOTE", amount=Decimal("120000.00"), sha=f"{i}" * 64, doc_num=f"Q-{i}")
        for i in range(3)
    )
    ctx_tier3 = _base_context(
        amount=Decimal("120000.00"),
        base_amount=Decimal("120000.00"),
        active_documents=q3,
    )
    out_tier3 = DeterministicRuleEngine.evaluate(ctx_tier3)
    assert out_tier3.has_blocking_findings is False
    assert out_tier3.recommended_approval_chain == (
        "department_manager",
        "procurement_officer",
        "finance_officer",
    )
    assert "system_admin" not in out_tier3.recommended_approval_chain
