"""Deterministic approval chain builder with SoD sole-approver escalation and canonical order."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from app.core.exceptions import ConflictError
from app.core.types import quantize_money
from app.models.procurement import RiskLevel
from app.models.user import Role

_CANONICAL_APPROVAL_ORDER: tuple[Role, ...] = (
    Role.DEPARTMENT_MANAGER,
    Role.PROCUREMENT_OFFICER,
    Role.FINANCE_OFFICER,
)


@dataclass(frozen=True)
class ApprovalChainPlan:
    """Ordered, deduplicated approval role chain and recorded SoD escalations."""

    roles: tuple[Role, ...]
    adjustments: tuple[str, ...]


def build_approval_chain(
    *,
    base_currency_amount: Decimal,
    risk_level: RiskLevel,
    failed_rule_codes: Collection[str],
    requester_role: Role,
    eligible_other_counts: Mapping[Role, int],
    policy_config: Mapping[str, Any],
) -> ApprovalChainPlan:
    """Deterministically build the approval role chain strictly in Python Decimal.

    Rules:
    1. Threshold tiers (<=25K -> manager; <=100K -> manager+procurement; >100K -> all 3).
    2. Escalations from R003_BUDGET, R004_VENDOR, R008_SPLIT_PURCHASE, HIGH/CRITICAL risk.
    3. Sole-approver SoD escalation so a manager/procurement requester without peers
       cannot block the queue OR self-approve; finance requester without another active
       finance_officer cannot bypass financial sign-off (409 NO_ELIGIBLE_SOD_APPROVER).
    4. system_admin is never permitted in any approval chain.
    """
    tier1_max = quantize_money(
        str(
            policy_config.get(
                "approval_tier_1_max", policy_config.get("quote_tier_1_max", "25000.00")
            )
        )
    )
    tier2_max = quantize_money(
        str(
            policy_config.get(
                "approval_tier_2_max", policy_config.get("quote_tier_2_max", "100000.00")
            )
        )
    )
    amount = quantize_money(base_currency_amount)

    roles: set[Role] = {Role.DEPARTMENT_MANAGER}
    if amount > tier2_max:
        roles.update({Role.PROCUREMENT_OFFICER, Role.FINANCE_OFFICER})
    elif amount > tier1_max:
        roles.add(Role.PROCUREMENT_OFFICER)

    failed_set = set(failed_rule_codes)
    if "R004_VENDOR" in failed_set or "R008_SPLIT_PURCHASE" in failed_set:
        roles.add(Role.PROCUREMENT_OFFICER)
    if "R003_BUDGET" in failed_set or risk_level in {RiskLevel.HIGH, RiskLevel.CRITICAL}:
        roles.update({Role.PROCUREMENT_OFFICER, Role.FINANCE_OFFICER})

    adjustments: list[str] = []

    if (
        Role.DEPARTMENT_MANAGER in roles
        and requester_role == Role.DEPARTMENT_MANAGER
        and eligible_other_counts.get(Role.DEPARTMENT_MANAGER, 0) <= 0
    ):
        roles.discard(Role.DEPARTMENT_MANAGER)
        roles.update({Role.PROCUREMENT_OFFICER, Role.FINANCE_OFFICER})
        adjustments.append("REQUESTER_IS_SOLE_DEPT_MANAGER_ESCALATED")

    if (
        Role.PROCUREMENT_OFFICER in roles
        and requester_role == Role.PROCUREMENT_OFFICER
        and eligible_other_counts.get(Role.PROCUREMENT_OFFICER, 0) <= 0
    ):
        roles.discard(Role.PROCUREMENT_OFFICER)
        roles.add(Role.FINANCE_OFFICER)
        adjustments.append("REQUESTER_IS_SOLE_PROCUREMENT_ESCALATED")

    ordered_roles = tuple(r for r in _CANONICAL_APPROVAL_ORDER if r in roles)
    if not ordered_roles:
        raise ConflictError(
            "Unable to resolve an eligible approval chain without violating SoD.",
            error_code="NO_ELIGIBLE_SOD_APPROVER",
        )

    for role in ordered_roles:
        if eligible_other_counts.get(role, 0) <= 0:
            raise ConflictError(
                f"No eligible non-requester approver exists for required role '{role.value}'.",
                error_code="NO_ELIGIBLE_SOD_APPROVER",
            )

    return ApprovalChainPlan(roles=ordered_roles, adjustments=tuple(adjustments))
