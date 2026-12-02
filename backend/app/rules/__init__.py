"""Pure deterministic procurement rule engine (zero AI/LLM dependencies)."""

from app.rules.approval_chain import ApprovalChainPlan, build_approval_chain
from app.rules.engine import DeterministicRuleEngine
from app.rules.types import (
    RuleBudgetSnapshot,
    RuleContext,
    RuleDocumentSnapshot,
    RuleEvaluationOutput,
    RuleFindingResult,
    RuleFXSnapshot,
    RuleItemSnapshot,
    RulePeerRequestSnapshot,
    RuleRequestSnapshot,
    RuleVendorSnapshot,
)

__all__ = [
    "ApprovalChainPlan",
    "DeterministicRuleEngine",
    "build_approval_chain",
    "RuleBudgetSnapshot",
    "RuleContext",
    "RuleDocumentSnapshot",
    "RuleEvaluationOutput",
    "RuleFXSnapshot",
    "RuleFindingResult",
    "RuleItemSnapshot",
    "RulePeerRequestSnapshot",
    "RuleRequestSnapshot",
    "RuleVendorSnapshot",
]
