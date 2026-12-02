"""Deterministic rule engine aggregating R001..R008 into risk score, level, and routing."""

from __future__ import annotations

from app.core.types import quantize_money
from app.models.evaluation import FindingSeverity
from app.models.procurement import RiskLevel
from app.models.user import Role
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
from app.rules.types import RuleContext, RuleEvaluationOutput, RuleFindingResult

_SEVERITY_WEIGHTS: dict[FindingSeverity, int] = {
    FindingSeverity.INFO: 0,
    FindingSeverity.WARNING: 10,
    FindingSeverity.HIGH: 25,
    FindingSeverity.BLOCKING: 40,
}

_CANONICAL_APPROVAL_ORDER = (
    Role.DEPARTMENT_MANAGER.value,
    Role.PROCUREMENT_OFFICER.value,
    Role.FINANCE_OFFICER.value,
)


def compute_risk_score_and_level(
    findings: tuple[RuleFindingResult, ...],
) -> tuple[int, RiskLevel]:
    """Compute bounded risk_score (0..100) and risk_level from failed findings."""
    raw_score = sum(
        _SEVERITY_WEIGHTS[f.severity] for f in findings if not f.passed
    )
    score = min(100, raw_score)
    if score <= 19:
        return score, RiskLevel.LOW
    if score <= 39:
        return score, RiskLevel.MEDIUM
    if score <= 69:
        return score, RiskLevel.HIGH
    return score, RiskLevel.CRITICAL


def compute_recommended_approval_chain(
    ctx: RuleContext,
    findings: tuple[RuleFindingResult, ...],
    risk_level: RiskLevel,
) -> tuple[str, ...]:
    """Deterministically map amount thresholds and failed rules to approval roles."""
    tier1_max = quantize_money(str(ctx.policy_config.get("quote_tier_1_max", "25000.00")))
    tier2_max = quantize_money(str(ctx.policy_config.get("quote_tier_2_max", "100000.00")))
    base_amount = ctx.request.base_currency_amount

    required_roles: set[str] = {Role.DEPARTMENT_MANAGER.value}
    if base_amount is None or base_amount > tier2_max:
        required_roles.update(
            {Role.PROCUREMENT_OFFICER.value, Role.FINANCE_OFFICER.value}
        )
    elif base_amount > tier1_max:
        required_roles.add(Role.PROCUREMENT_OFFICER.value)

    failed_codes = {f.rule_code for f in findings if not f.passed}
    if "R004_VENDOR" in failed_codes or "R008_SPLIT_PURCHASE" in failed_codes:
        required_roles.add(Role.PROCUREMENT_OFFICER.value)

    if "R003_BUDGET" in failed_codes or risk_level == RiskLevel.CRITICAL:
        required_roles.update(
            {Role.PROCUREMENT_OFFICER.value, Role.FINANCE_OFFICER.value}
        )

    # Preserve strict business approval order; system_admin is never included
    return tuple(role for role in _CANONICAL_APPROVAL_ORDER if role in required_roles)


class DeterministicRuleEngine:
    """Stateless, pure deterministic evaluation engine."""

    @staticmethod
    def evaluate(ctx: RuleContext) -> RuleEvaluationOutput:
        findings = (
            check_r001_item_math(ctx),
            check_r002_fx_rate(ctx),
            check_r003_budget(ctx),
            check_r004_vendor(ctx),
            check_r005_quote_count(ctx),
            check_r006_document_amount(ctx),
            check_r007_duplicates(ctx),
            check_r008_split_purchase(ctx),
        )
        has_blocking = any(
            (not f.passed) and f.severity == FindingSeverity.BLOCKING for f in findings
        )
        risk_score, risk_level = compute_risk_score_and_level(findings)
        approval_chain = compute_recommended_approval_chain(ctx, findings, risk_level)
        return RuleEvaluationOutput(
            findings=findings,
            has_blocking_findings=has_blocking,
            risk_score=risk_score,
            risk_level=risk_level,
            recommended_approval_chain=approval_chain,
        )
