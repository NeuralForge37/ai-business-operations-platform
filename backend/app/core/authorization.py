"""Central Policy Decision Point: RBAC, department/ownership scoping, SoD, and audit projection."""

from __future__ import annotations

import json
import uuid
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from app.core.exceptions import ConflictError, ForbiddenError, UnauthorizedError
from app.models.audit import AuditEventCategory, AuditLog
from app.models.user import Role

if TYPE_CHECKING:
    from app.models.approval import ApprovalDecision, ApprovalWorkflow


@dataclass(frozen=True)
class CurrentUser:
    """Immutable authenticated actor passed from dependencies to service/policy layers."""

    id: uuid.UUID
    email: str
    full_name: str
    role: Role
    department_id: uuid.UUID
    token_version: int
    is_active: bool


_COMPANY_WIDE_READ_ROLES = frozenset(
    {Role.PROCUREMENT_OFFICER, Role.FINANCE_OFFICER, Role.SYSTEM_ADMIN}
)

_FINANCE_AUDIT_CATEGORIES = (
    AuditEventCategory.BUSINESS_OPERATIONS,
    AuditEventCategory.IDENTITY_ADMIN,
)

_ADMIN_AUDIT_CATEGORIES = (
    AuditEventCategory.AUTH_SECURITY,
    AuditEventCategory.IDENTITY_ADMIN,
    AuditEventCategory.BUSINESS_OPERATIONS,
)


def assert_roles(actor: CurrentUser, allowed_roles: Iterable[Role]) -> None:
    """Enforce role membership."""
    allowed = set(allowed_roles)
    if actor.role not in allowed:
        raise ForbiddenError(
            "You do not have the required role for this operation.",
            error_code="INSUFFICIENT_ROLE",
        )


def assert_can_read_department(
    actor: CurrentUser, target_department_id: uuid.UUID
) -> None:
    """Enforce department read scope to prevent cross-department IDOR."""
    if actor.role in _COMPANY_WIDE_READ_ROLES:
        return
    if actor.department_id != target_department_id:
        raise ForbiddenError(
            "You do not have access to this department.",
            error_code="SCOPE_FORBIDDEN",
        )


def resolve_department_list_scope(
    actor: CurrentUser, requested_department_id: uuid.UUID | None
) -> uuid.UUID | None:
    """Determine effective department filter for department listing."""
    if actor.role in _COMPANY_WIDE_READ_ROLES:
        return requested_department_id
    if actor.role == Role.DEPARTMENT_MANAGER:
        if (
            requested_department_id is not None
            and requested_department_id != actor.department_id
        ):
            raise ForbiddenError(
                "Department managers can only view their own department.",
                error_code="SCOPE_FORBIDDEN",
            )
        return actor.department_id
    raise ForbiddenError(
        "Your role is not authorized to list all departments.",
        error_code="INSUFFICIENT_ROLE",
    )


def assert_can_read_user(
    actor: CurrentUser,
    *,
    target_user_id: uuid.UUID,
    target_department_id: uuid.UUID,
) -> None:
    """Enforce user profile read scope to prevent user enumeration and IDOR."""
    if actor.role in _COMPANY_WIDE_READ_ROLES:
        return
    if actor.role == Role.DEPARTMENT_MANAGER:
        if actor.department_id != target_department_id:
            raise ForbiddenError(
                "Department managers can only view users in their own department.",
                error_code="SCOPE_FORBIDDEN",
            )
        return
    if actor.id != target_user_id:
        raise ForbiddenError(
            "Employees can only view their own profile.",
            error_code="SCOPE_FORBIDDEN",
        )


def resolve_user_list_scope(
    actor: CurrentUser, requested_department_id: uuid.UUID | None
) -> uuid.UUID | None:
    """Enforce server-side department filter when listing users."""
    if actor.role in _COMPANY_WIDE_READ_ROLES:
        return requested_department_id
    if actor.role == Role.DEPARTMENT_MANAGER:
        if (
            requested_department_id is not None
            and requested_department_id != actor.department_id
        ):
            raise ForbiddenError(
                "Department managers cannot list users in another department.",
                error_code="SCOPE_FORBIDDEN",
            )
        return actor.department_id
    raise ForbiddenError(
        "Your role is not authorized to list users.",
        error_code="INSUFFICIENT_ROLE",
    )


def assert_can_change_user_role(
    actor: CurrentUser,
    *,
    target_user_id: uuid.UUID,
    target_current_role: Role,
    new_role: Role,
    active_admin_count: int,
) -> None:
    """Enforce least privilege: system_admin cannot change own role or remove last admin."""
    assert_roles(actor, (Role.SYSTEM_ADMIN,))
    if actor.id == target_user_id:
        raise ForbiddenError(
            "System administrators cannot change their own role.",
            error_code="SELF_ROLE_CHANGE_FORBIDDEN",
        )
    if (
        target_current_role == Role.SYSTEM_ADMIN
        and new_role != Role.SYSTEM_ADMIN
        and active_admin_count <= 1
    ):
        raise ConflictError(
            "Cannot demote the last active system administrator.",
            error_code="LAST_ADMIN_PROTECTED",
        )


def assert_can_deactivate_user(
    actor: CurrentUser,
    *,
    target_user_id: uuid.UUID,
    target_role: Role,
    target_is_active: bool,
    active_admin_count: int,
) -> None:
    """Prevent self-deactivation and deactivation of the last active system_admin."""
    assert_roles(actor, (Role.SYSTEM_ADMIN,))
    if actor.id == target_user_id:
        raise ForbiddenError(
            "System administrators cannot deactivate their own account.",
            error_code="SELF_DEACTIVATION_FORBIDDEN",
        )
    if target_is_active and target_role == Role.SYSTEM_ADMIN and active_admin_count <= 1:
        raise ConflictError(
            "Cannot deactivate the last active system administrator.",
            error_code="LAST_ADMIN_PROTECTED",
        )


def authorize_approval_decision(
    actor: CurrentUser,
    *,
    requester_id: uuid.UUID,
    target_department_id: uuid.UUID,
    required_role: Role,
) -> None:
    """Core Segregation of Duties (SoD) & financial approval prohibition policy.

    Order of checks is deliberate:
    1. Active account check
    2. system_admin is strictly barred from financial/operational approvals
    3. No user may approve their own request (SoD)
    4. Exact step role match
    5. Department scope check for department_manager
    """
    if not actor.is_active:
        raise UnauthorizedError("Inactive account.", error_code="INACTIVE_ACCOUNT")

    if actor.role == Role.SYSTEM_ADMIN:
        raise ForbiddenError(
            "System administrators cannot perform financial or operational approvals.",
            error_code="ADMIN_APPROVAL_PROHIBITED",
        )

    if actor.id == requester_id:
        raise ForbiddenError(
            "Requester cannot approve their own purchase request (Segregation of Duties).",
            error_code="SOD_VIOLATION",
        )

    if actor.role != required_role:
        raise ForbiddenError(
            "Your role is not authorized for this approval step.",
            error_code="INSUFFICIENT_ROLE",
        )

    if (
        required_role == Role.DEPARTMENT_MANAGER
        and actor.department_id != target_department_id
    ):
        raise ForbiddenError(
            "Department managers can only approve requests for their own department.",
            error_code="SCOPE_FORBIDDEN",
        )


def resolve_audit_categories_for_actor(
    actor: CurrentUser,
    requested_category: AuditEventCategory | None = None,
) -> tuple[AuditEventCategory, ...]:
    """Return allowed audit event categories for the caller under least privilege."""
    allowed: tuple[AuditEventCategory, ...]
    if actor.role == Role.FINANCE_OFFICER:
        allowed = _FINANCE_AUDIT_CATEGORIES
    elif actor.role == Role.SYSTEM_ADMIN:
        allowed = _ADMIN_AUDIT_CATEGORIES
    else:
        raise ForbiddenError(
            "You are not authorized to access global audit logs.",
            error_code="INSUFFICIENT_ROLE",
        )

    if requested_category is not None:
        if requested_category not in allowed:
            raise ForbiddenError(
                "Requested audit category is outside your role scope.",
                error_code="SCOPE_FORBIDDEN",
            )
        return (requested_category,)
    return allowed


def assert_can_verify_audit_chain(actor: CurrentUser) -> None:
    """Only finance_officer and system_admin can trigger hash-chain verification."""
    assert_roles(actor, (Role.FINANCE_OFFICER, Role.SYSTEM_ADMIN))


def project_audit_log_for_actor(
    actor: CurrentUser, entry: AuditLog
) -> dict[str, Any]:
    """Project audit log fields strictly according to the caller's role."""
    parsed_payload: dict[str, Any] = json.loads(entry.payload_json)
    category = AuditEventCategory(entry.event_category)

    base: dict[str, Any] = {
        "id": entry.id,
        "sequence_no": entry.sequence_no,
        "event_category": category,
        "event_type": entry.event_type,
        "actor_type": entry.actor_type,
        "actor_id": entry.actor_id,
        "actor_role": entry.actor_role,
        "entity_type": entry.entity_type,
        "entity_id": entry.entity_id,
        "correlation_id": entry.correlation_id,
        "prev_hash": entry.prev_hash,
        "entry_hash": entry.entry_hash,
        "created_at": entry.created_at,
    }

    if actor.role == Role.FINANCE_OFFICER:
        # Finance receives business/identity operational details without client IP metadata
        base["ip_address"] = None
        base["payload"] = parsed_payload
        return base

    if actor.role == Role.SYSTEM_ADMIN:
        # Admin gets full technical details for security/admin events, summary-only for business
        base["ip_address"] = entry.ip_address
        if category == AuditEventCategory.BUSINESS_OPERATIONS:
            base["payload"] = {"summary_only": True, "field_count": len(parsed_payload)}
        else:
            base["payload"] = parsed_payload
        return base

    raise ForbiddenError(  # pragma: no cover
        "You are not authorized to view audit logs.",
        error_code="INSUFFICIENT_ROLE",
    )


# ---------------------------------------------------------------------------
# Phase 3 Procurement, Document, Reference Data & Finding Projection Policies
# ---------------------------------------------------------------------------

_PROCUREMENT_CREATOR_ROLES = frozenset(
    {
        Role.EMPLOYEE,
        Role.DEPARTMENT_MANAGER,
        Role.PROCUREMENT_OFFICER,
        Role.FINANCE_OFFICER,
    }
)


def assert_can_create_purchase_request(actor: CurrentUser) -> None:
    """system_admin cannot create operational purchase requests (least privilege)."""
    assert_roles(actor, _PROCUREMENT_CREATOR_ROLES)


def can_read_purchase_request(
    actor: CurrentUser,
    *,
    requester_id: uuid.UUID,
    department_id: uuid.UUID,
) -> bool:
    """Return True if actor has read scope over the target purchase request."""
    if actor.role in _COMPANY_WIDE_READ_ROLES:
        return True
    if actor.role == Role.DEPARTMENT_MANAGER:
        return actor.department_id == department_id
    return actor.id == requester_id


def assert_can_read_purchase_request(
    actor: CurrentUser,
    *,
    requester_id: uuid.UUID,
    department_id: uuid.UUID,
) -> None:
    """Enforce read scope on a purchase request and its child documents/evaluations."""
    if not can_read_purchase_request(
        actor, requester_id=requester_id, department_id=department_id
    ):
        raise ForbiddenError(
            "You do not have access to this purchase request.",
            error_code="SCOPE_FORBIDDEN",
        )


def resolve_purchase_request_list_scope(
    actor: CurrentUser,
    requested_department_id: uuid.UUID | None,
) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    """Return server-enforced (requester_id_filter, department_id_filter)."""
    if actor.role in _COMPANY_WIDE_READ_ROLES:
        return None, requested_department_id
    if actor.role == Role.DEPARTMENT_MANAGER:
        if (
            requested_department_id is not None
            and requested_department_id != actor.department_id
        ):
            raise ForbiddenError(
                "Department managers can only list requests in their own department.",
                error_code="SCOPE_FORBIDDEN",
            )
        return None, actor.department_id
    if (
        requested_department_id is not None
        and requested_department_id != actor.department_id
    ):
        raise ForbiddenError(
            "You cannot query requests for another department.",
            error_code="SCOPE_FORBIDDEN",
        )
    return actor.id, actor.department_id


def assert_can_edit_purchase_request(
    actor: CurrentUser,
    *,
    requester_id: uuid.UUID,
) -> None:
    """Only the non-admin owner may edit/cancel or modify documents on a DRAFT request."""
    assert_roles(actor, _PROCUREMENT_CREATOR_ROLES)
    if actor.id != requester_id:
        raise ForbiddenError(
            "Only the request owner can modify this purchase request.",
            error_code="SCOPE_FORBIDDEN",
        )


def assert_can_download_document(
    actor: CurrentUser,
    *,
    requester_id: uuid.UUID,
    department_id: uuid.UUID,
) -> None:
    """Least privilege: system_admin cannot download commercial quotes/invoices."""
    if actor.role == Role.SYSTEM_ADMIN:
        raise ForbiddenError(
            "System administrators cannot download commercial procurement documents.",
            error_code="INSUFFICIENT_ROLE",
        )
    assert_can_read_purchase_request(
        actor, requester_id=requester_id, department_id=department_id
    )


def assert_can_evaluate_request(
    actor: CurrentUser,
    *,
    requester_id: uuid.UUID,
    department_id: uuid.UUID,
) -> None:
    """Non-admin users with read access to the request can trigger rule evaluation."""
    if actor.role == Role.SYSTEM_ADMIN:
        raise ForbiddenError(
            "System administrators cannot trigger operational rule evaluations.",
            error_code="INSUFFICIENT_ROLE",
        )
    assert_can_read_purchase_request(
        actor, requester_id=requester_id, department_id=department_id
    )


def assert_can_manage_vendors(actor: CurrentUser) -> None:
    assert_roles(actor, (Role.PROCUREMENT_OFFICER,))


def assert_can_manage_budgets_and_fx(actor: CurrentUser) -> None:
    assert_roles(actor, (Role.FINANCE_OFFICER,))


def assert_can_read_budgets(
    actor: CurrentUser,
    requested_department_id: uuid.UUID | None,
) -> uuid.UUID | None:
    """Only finance/procurement/admin and own-department managers may view budgets."""
    if actor.role in _COMPANY_WIDE_READ_ROLES:
        return requested_department_id
    if actor.role == Role.DEPARTMENT_MANAGER:
        if (
            requested_department_id is not None
            and requested_department_id != actor.department_id
        ):
            raise ForbiddenError(
                "Department managers can only view their own department budget.",
                error_code="SCOPE_FORBIDDEN",
            )
        return actor.department_id
    raise ForbiddenError(
        "Your role cannot access departmental budgets.",
        error_code="INSUFFICIENT_ROLE",
    )


def assert_can_manage_policy_rules(actor: CurrentUser) -> None:
    assert_roles(actor, (Role.SYSTEM_ADMIN,))


def project_finding_evidence_and_detail_for_actor(
    actor: CurrentUser,
    *,
    rule_code: str,
    detail: str,
    evidence_json: str,
) -> tuple[str, dict[str, Any]]:
    """Redact cross-scope duplicate details AND exact match counts for R007 findings."""
    evidence: dict[str, Any] = json.loads(evidence_json)
    if rule_code != "R007_DUPLICATE":
        return detail, evidence

    raw_matches = evidence.get("matched_requests")
    if not isinstance(raw_matches, list) or not raw_matches:
        return detail, evidence

    visible_numbers: list[str] = []
    has_restricted = False
    for item in raw_matches:
        if not isinstance(item, dict):
            has_restricted = True
            continue
        try:
            req_uid = uuid.UUID(str(item["requester_id"]))
            dept_uid = uuid.UUID(str(item["department_id"]))
            req_num = str(item["request_number"])
        except (KeyError, ValueError, TypeError):
            has_restricted = True
            continue
        if can_read_purchase_request(
            actor, requester_id=req_uid, department_id=dept_uid
        ):
            visible_numbers.append(req_num)
        else:
            has_restricted = True

    match_types = evidence.get("match_types", [])
    if has_restricted:
        # Security invariant: NEVER expose total/hidden match_count or out-of-scope details
        projected_evidence: dict[str, Any] = {
            "match_found": True,
            "match_types": match_types,
            "details_restricted": True,
        }
        if visible_numbers:
            projected_evidence["visible_matched_request_numbers"] = visible_numbers
        safe_detail = (
            "Potential duplicate document or invoice detected; "
            "cross-scope match details are restricted for your role."
        )
        return safe_detail, projected_evidence

    return detail, {
        "match_found": True,
        "match_types": match_types,
        "matched_request_numbers": visible_numbers,
        "details_restricted": False,
    }


# ---------------------------------------------------------------------------
# Phase 4 Approval Workflows, Cross-Step SoD & Decision History Projection
# ---------------------------------------------------------------------------

_APPROVAL_TASK_ROLES = frozenset(
    {
        Role.DEPARTMENT_MANAGER,
        Role.PROCUREMENT_OFFICER,
        Role.FINANCE_OFFICER,
    }
)


def assert_can_list_pending_approvals(actor: CurrentUser) -> None:
    """Only business approval roles have pending approval queues (system_admin/employee banned)."""
    assert_roles(actor, _APPROVAL_TASK_ROLES)


def assert_can_cancel_approved_request(actor: CurrentUser) -> None:
    """Only finance_officer may release committed budget and cancel an APPROVED request."""
    assert_roles(actor, (Role.FINANCE_OFFICER,))


def authorize_approval_step_decision(
    actor: CurrentUser,
    *,
    requester_id: uuid.UUID,
    target_department_id: uuid.UUID,
    required_role: Role,
    prior_actor_ids_in_workflow: Collection[uuid.UUID],
) -> None:
    """Enforce Phase 2/4 SoD across both requester and multi-step role changes."""
    authorize_approval_decision(
        actor,
        requester_id=requester_id,
        target_department_id=target_department_id,
        required_role=required_role,
    )
    if actor.id in prior_actor_ids_in_workflow:
        raise ForbiddenError(
            "You have already acted on an earlier step of this approval workflow "
            "(Segregation of Duties).",
            error_code="SOD_DUPLICATE_APPROVER",
        )


def project_approval_workflow_budget_for_actor(
    actor: CurrentUser,
    wf: ApprovalWorkflow,
) -> tuple[uuid.UUID | None, Decimal | None, str | None]:
    """Hide departmental budget linkage & release details from non-budget roles."""
    if actor.role not in {
        Role.DEPARTMENT_MANAGER,
        Role.PROCUREMENT_OFFICER,
        Role.FINANCE_OFFICER,
    }:
        return None, None, None
    return wf.reserved_budget_id, wf.reserved_amount, wf.release_reason


def project_approval_decision_for_actor(
    actor: CurrentUser,
    decision: ApprovalDecision,
) -> dict[str, Any]:
    """Project decision rationale & budget fields strictly per caller role."""
    is_admin = actor.role == Role.SYSTEM_ADMIN
    hide_budget = actor.role not in {
        Role.DEPARTMENT_MANAGER,
        Role.PROCUREMENT_OFFICER,
        Role.FINANCE_OFFICER,
    }
    return {
        "id": decision.id,
        "step_id": decision.step_id,
        "evaluation_id": decision.evaluation_id,
        "decided_by": decision.decided_by,
        "actor_role_at_decision": decision.actor_role_at_decision,
        "decision": decision.decision,
        "reason": None if is_admin else decision.reason,
        "summary_only": is_admin,
        "request_version": decision.request_version,
        "budget_reserved_amount": (
            None if hide_budget else decision.budget_reserved_amount
        ),
        "decided_at": decision.decided_at,
    }


# ---------------------------------------------------------------------------
# Phase 5 Policy Document Versioning & FTS5 Search Access Policies
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PolicyReadScope:
    """Resolved server-side department filter for policy listing & FTS5 search."""

    allow_all_departments: bool
    allowed_department_id: uuid.UUID | None
    include_company_wide: bool


def assert_can_manage_policy_documents(actor: CurrentUser) -> None:
    """Only active system_admin actors can create or publish policy document versions."""
    if not actor.is_active:
        raise UnauthorizedError("Inactive account.", error_code="INACTIVE_ACCOUNT")
    assert_roles(actor, (Role.SYSTEM_ADMIN,))


def can_read_policy_document(
    actor: CurrentUser,
    *,
    target_department_id: uuid.UUID | None,
) -> bool:
    """Return True when actor may read a company-wide or department-scoped policy."""
    if not actor.is_active:
        return False
    if target_department_id is None or actor.role in _COMPANY_WIDE_READ_ROLES:
        return True
    return actor.department_id == target_department_id


def assert_can_read_policy_document(
    actor: CurrentUser,
    *,
    target_department_id: uuid.UUID | None,
) -> None:
    """Enforce read & department scope on one policy document version."""
    if not actor.is_active:
        raise UnauthorizedError("Inactive account.", error_code="INACTIVE_ACCOUNT")
    if not can_read_policy_document(actor, target_department_id=target_department_id):
        raise ForbiddenError(
            "You do not have access to this department's policy document.",
            error_code="SCOPE_FORBIDDEN",
        )


def resolve_policy_search_scope(
    actor: CurrentUser,
    requested_department_id: uuid.UUID | None,
) -> PolicyReadScope:
    """Determine strict department scope for policy search and listing."""
    if not actor.is_active:
        raise UnauthorizedError("Inactive account.", error_code="INACTIVE_ACCOUNT")
    if actor.role in _COMPANY_WIDE_READ_ROLES:
        if requested_department_id is None:
            return PolicyReadScope(
                allow_all_departments=True,
                allowed_department_id=None,
                include_company_wide=True,
            )
        return PolicyReadScope(
            allow_all_departments=False,
            allowed_department_id=requested_department_id,
            include_company_wide=False,
        )

    if (
        requested_department_id is not None
        and requested_department_id != actor.department_id
    ):
        raise ForbiddenError(
            "You cannot access policies of another department.",
            error_code="SCOPE_FORBIDDEN",
        )
    if requested_department_id is not None:
        return PolicyReadScope(
            allow_all_departments=False,
            allowed_department_id=actor.department_id,
            include_company_wide=False,
        )
    return PolicyReadScope(
        allow_all_departments=False,
        allowed_department_id=actor.department_id,
        include_company_wide=True,
    )


def assert_can_include_inactive_policy_search(actor: CurrentUser) -> None:
    """Only company-wide governance roles may inspect inactive/superseded policy versions."""
    if not actor.is_active:
        raise UnauthorizedError("Inactive account.", error_code="INACTIVE_ACCOUNT")
    if actor.role not in _COMPANY_WIDE_READ_ROLES:
        raise ForbiddenError(
            "Only procurement, finance, or system admin roles may search inactive policy versions.",
            error_code="INSUFFICIENT_ROLE",
        )


# ---------------------------------------------------------------------------
# Phase 5 AI Analysis Job Queue Access Policies
# ---------------------------------------------------------------------------


def assert_can_trigger_ai_job(
    actor: CurrentUser,
    *,
    requester_id: uuid.UUID,
    department_id: uuid.UUID,
) -> None:
    """Authorize non-admin actors with request read scope to enqueue AI analysis jobs."""
    if not actor.is_active:
        raise UnauthorizedError("Inactive account.", error_code="INACTIVE_ACCOUNT")
    if actor.role == Role.SYSTEM_ADMIN:
        raise ForbiddenError(
            "System administrators cannot trigger operational AI analysis jobs.",
            error_code="INSUFFICIENT_ROLE",
        )
    assert_can_read_purchase_request(
        actor, requester_id=requester_id, department_id=department_id
    )


def assert_can_cancel_ai_job(
    actor: CurrentUser,
    *,
    requested_by: uuid.UUID,
    requester_id: uuid.UUID,
    department_id: uuid.UUID,
) -> None:
    """Authorize job owner, request owner, department manager, procurement, or finance to cancel."""
    if not actor.is_active:
        raise UnauthorizedError("Inactive account.", error_code="INACTIVE_ACCOUNT")
    if actor.role == Role.SYSTEM_ADMIN:
        raise ForbiddenError(
            "System administrators cannot cancel operational AI analysis jobs.",
            error_code="INSUFFICIENT_ROLE",
        )
    if actor.id in {requested_by, requester_id}:
        return
    if actor.role in {Role.PROCUREMENT_OFFICER, Role.FINANCE_OFFICER}:
        return
    if actor.role == Role.DEPARTMENT_MANAGER and actor.department_id == department_id:
        return
    raise ForbiddenError(
        "You are not authorized to cancel this AI analysis job.",
        error_code="SCOPE_FORBIDDEN",
    )


def assert_can_read_ai_job(
    actor: CurrentUser,
    *,
    requester_id: uuid.UUID,
    department_id: uuid.UUID,
) -> None:
    """Enforce purchase request read scope when inspecting AI job status."""
    if not actor.is_active:
        raise UnauthorizedError("Inactive account.", error_code="INACTIVE_ACCOUNT")
    assert_can_read_purchase_request(
        actor, requester_id=requester_id, department_id=department_id
    )


def assert_can_read_ai_result(
    actor: CurrentUser,
    *,
    requester_id: uuid.UUID,
    department_id: uuid.UUID,
) -> None:
    """Enforce least-privilege and department/owner scope on published AI results."""
    if not actor.is_active:
        raise UnauthorizedError("Inactive account.", error_code="INACTIVE_ACCOUNT")
    if actor.role == Role.SYSTEM_ADMIN:
        raise ForbiddenError(
            "System administrators cannot view commercial AI document extraction "
            "or summary results.",
            error_code="INSUFFICIENT_ROLE",
        )
    assert_can_read_purchase_request(
        actor, requester_id=requester_id, department_id=department_id
    )


def resolve_ai_review_queue_scope(
    actor: CurrentUser,
    requested_department_id: uuid.UUID | None,
) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    """Resolve server-side `(requester_id, department_id)` filter for pending AI reviews."""
    if not actor.is_active:
        raise UnauthorizedError("Inactive account.", error_code="INACTIVE_ACCOUNT")
    if actor.role == Role.SYSTEM_ADMIN:
        raise ForbiddenError(
            "System administrators cannot access commercial AI extraction review queues.",
            error_code="INSUFFICIENT_ROLE",
        )
    return resolve_purchase_request_list_scope(actor, requested_department_id)


# --- Phase 6 Step 1A: Central Operational Task Authorization ---


def assert_can_access_operational_tasks(actor: CurrentUser) -> None:
    """Enforce active account and block system_admin from operational task contents."""
    if not actor.is_active:
        raise UnauthorizedError("Inactive account.", error_code="INACTIVE_ACCOUNT")
    if actor.role == Role.SYSTEM_ADMIN:
        raise ForbiddenError(
            "System administrators cannot access operational task contents or actions.",
            error_code="ADMIN_TASK_ACCESS_PROHIBITED",
        )


def assert_can_create_operational_task(
    actor: CurrentUser,
    *,
    target_department_id: uuid.UUID,
    assigned_user_id: uuid.UUID | None,
    assigned_role: Role | None,
) -> None:
    """Authorize standalone OPERATIONAL_TASK creation under least-privilege boundaries."""
    assert_can_access_operational_tasks(actor)
    if assigned_role == Role.SYSTEM_ADMIN:
        raise ForbiddenError(
            "Operational tasks cannot be assigned to the system_admin role.",
            error_code="ADMIN_TASK_ASSIGNMENT_PROHIBITED",
        )

    if actor.role == Role.EMPLOYEE:
        if target_department_id != actor.department_id:
            raise ForbiddenError(
                "Employees can only create operational tasks within their own department.",
                error_code="SCOPE_FORBIDDEN",
            )
        if assigned_user_id is not None and assigned_user_id != actor.id:
            raise ForbiddenError(
                "Employees cannot assign operational tasks to other users.",
                error_code="SCOPE_FORBIDDEN",
            )
        return

    if actor.role == Role.DEPARTMENT_MANAGER:
        if target_department_id != actor.department_id and assigned_user_id is not None:
            raise ForbiddenError(
                "Department managers cannot directly assign tasks to specific users "
                "in another department; hand off to the target department queue instead.",
                error_code="SCOPE_FORBIDDEN",
            )
        return

    if actor.role in {Role.PROCUREMENT_OFFICER, Role.FINANCE_OFFICER}:
        return

    raise ForbiddenError(  # pragma: no cover
        "Your role is not authorized to create operational tasks.",
        error_code="INSUFFICIENT_ROLE",
    )


def assert_can_view_operational_task(
    actor: CurrentUser,
    *,
    task_type: str,
    task_status: str,
    created_by_user_id: uuid.UUID,
    completed_by_user_id: uuid.UUID | None,
    origin_department_id: uuid.UUID,
    assigned_department_id: uuid.UUID,
    assigned_user_id: uuid.UUID | None,
    assigned_role: str | None,
    procurement_requester_id: uuid.UUID | None = None,
    actor_already_decided_workflow: bool = False,
    leave_employee_user_id: uuid.UUID | None = None,
    actor_already_decided_leave: bool = False,
) -> None:
    """Enforce RBAC, department/owner scope, and SoD when reading a single operational task."""
    assert_can_access_operational_tasks(actor)

    if task_type == "PROCUREMENT_APPROVAL":
        if actor.role == Role.EMPLOYEE:
            raise ForbiddenError(
                "Employees cannot access procurement approval task projections.",
                error_code="SCOPE_FORBIDDEN",
            )
        if assigned_role != actor.role.value:
            raise ForbiddenError(
                "You do not have access to this procurement approval task.",
                error_code="SCOPE_FORBIDDEN",
            )
        if (
            actor.role == Role.DEPARTMENT_MANAGER
            and assigned_department_id != actor.department_id
        ):
            raise ForbiddenError(
                "Department managers can only view approval tasks for their own department.",
                error_code="SCOPE_FORBIDDEN",
            )
        # Allow the actor who completed this exact step to inspect its closed record
        if task_status in {"COMPLETED", "CANCELLED"} and completed_by_user_id == actor.id:
            return
        if procurement_requester_id is not None and procurement_requester_id == actor.id:
            raise ForbiddenError(
                "Requester cannot access their own procurement approval task (SoD).",
                error_code="SOD_VIOLATION",
            )
        if actor_already_decided_workflow:
            raise ForbiddenError(
                "You have already decided another step on this workflow (SoD).",
                error_code="SOD_VIOLATION",
            )
        return

    if task_type == "LEAVE_APPROVAL":
        if actor.role not in {Role.DEPARTMENT_MANAGER, Role.HR_OFFICER}:
            raise ForbiddenError(
                "You do not have access to this leave approval task.",
                error_code="SCOPE_FORBIDDEN",
            )
        if assigned_role != actor.role.value:
            raise ForbiddenError(
                "You do not have access to this leave approval task.",
                error_code="SCOPE_FORBIDDEN",
            )
        if actor.role == Role.DEPARTMENT_MANAGER:
            if assigned_user_id is not None:
                if assigned_user_id != actor.id:
                    raise ForbiddenError(
                        "This leave approval task is assigned to another manager.",
                        error_code="SCOPE_FORBIDDEN",
                    )
            elif assigned_department_id != actor.department_id:
                raise ForbiddenError(
                    "Department managers can only view leave approval tasks for their department.",
                    error_code="SCOPE_FORBIDDEN",
                )
        if task_status in {"COMPLETED", "CANCELLED"} and completed_by_user_id == actor.id:
            return
        if leave_employee_user_id is not None and leave_employee_user_id == actor.id:
            raise ForbiddenError(
                "Employee cannot access their own leave approval task (SoD).",
                error_code="SOD_VIOLATION",
            )
        if actor_already_decided_leave:
            raise ForbiddenError(
                "You have already approved an earlier step on this leave request (SoD).",
                error_code="SOD_DUPLICATE_APPROVER",
            )
        return

    # Standalone OPERATIONAL_TASK visibility
    if actor.role == Role.EMPLOYEE:
        if created_by_user_id == actor.id or assigned_user_id == actor.id:
            return
        if (
            assigned_user_id is None
            and assigned_role == Role.EMPLOYEE.value
            and assigned_department_id == actor.department_id
        ):
            return
        raise ForbiddenError(
            "You do not have access to this operational task.",
            error_code="SCOPE_FORBIDDEN",
        )

    if actor.role == Role.DEPARTMENT_MANAGER:
        if (
            assigned_department_id == actor.department_id
            or origin_department_id == actor.department_id
            or created_by_user_id == actor.id
            or assigned_user_id == actor.id
        ):
            return
        raise ForbiddenError(
            "Department managers can only view operational tasks linked to their department.",
            error_code="SCOPE_FORBIDDEN",
        )

    if actor.role in {Role.PROCUREMENT_OFFICER, Role.FINANCE_OFFICER}:
        if (
            assigned_department_id == actor.department_id
            or origin_department_id == actor.department_id
            or created_by_user_id == actor.id
            or assigned_user_id == actor.id
            or assigned_role == actor.role.value
        ):
            return
        raise ForbiddenError(
            "You do not have access to this operational task.",
            error_code="SCOPE_FORBIDDEN",
        )

    raise ForbiddenError(  # pragma: no cover
        "You do not have access to this operational task.",
        error_code="SCOPE_FORBIDDEN",
    )


def assert_can_update_operational_task_status(
    actor: CurrentUser,
    *,
    task_type: str,
    created_by_user_id: uuid.UUID,
    assigned_department_id: uuid.UUID,
    assigned_user_id: uuid.UUID | None,
    assigned_role: str | None,
    target_status: str,
) -> None:
    """Authorize manual status updates on OPERATIONAL_TASK; strictly forbid approval projections."""
    assert_can_access_operational_tasks(actor)
    if task_type in {"PROCUREMENT_APPROVAL", "LEAVE_APPROVAL"}:
        raise ConflictError(
            "Approval tasks are system-managed projections and cannot be "
            "modified independently of their domain workflow service.",
            error_code="APPROVAL_TASK_SYSTEM_MANAGED",
        )

    if actor.role == Role.EMPLOYEE:
        if assigned_user_id == actor.id:
            return
        if (
            created_by_user_id == actor.id
            and assigned_user_id is None
            and target_status == "CANCELLED"
        ):
            return
        raise ForbiddenError(
            "Employees can only update status on tasks assigned to them.",
            error_code="SCOPE_FORBIDDEN",
        )

    if actor.role == Role.DEPARTMENT_MANAGER:
        if (
            assigned_department_id == actor.department_id
            or assigned_user_id == actor.id
            or (created_by_user_id == actor.id and target_status == "CANCELLED")
        ):
            return
        raise ForbiddenError(
            "Department managers can only update tasks assigned to their department.",
            error_code="SCOPE_FORBIDDEN",
        )

    if actor.role in {Role.PROCUREMENT_OFFICER, Role.FINANCE_OFFICER}:
        if (
            assigned_department_id == actor.department_id
            or assigned_user_id == actor.id
            or assigned_role == actor.role.value
            or (created_by_user_id == actor.id and target_status == "CANCELLED")
        ):
            return
        raise ForbiddenError(
            "You do not have permission to update this operational task.",
            error_code="SCOPE_FORBIDDEN",
        )

    raise ForbiddenError(  # pragma: no cover
        "You do not have permission to update this operational task.",
        error_code="INSUFFICIENT_ROLE",
    )


def assert_can_assign_or_handoff_operational_task(
    actor: CurrentUser,
    *,
    task_type: str,
    current_assigned_department_id: uuid.UUID,
    current_assigned_role: str | None,
    target_department_id: uuid.UUID,
    target_user_id: uuid.UUID | None,
    target_role: Role | None,
) -> None:
    """Authorize task assignment or cross-department handoff on OPERATIONAL_TASK."""
    assert_can_access_operational_tasks(actor)
    if task_type in {"PROCUREMENT_APPROVAL", "LEAVE_APPROVAL"}:
        raise ConflictError(
            "Approval tasks are system-managed projections and cannot be "
            "assigned or handed off independently of their domain workflow service.",
            error_code="APPROVAL_TASK_SYSTEM_MANAGED",
        )
    if target_role == Role.SYSTEM_ADMIN:
        raise ForbiddenError(
            "Operational tasks cannot be assigned to the system_admin role.",
            error_code="ADMIN_TASK_ASSIGNMENT_PROHIBITED",
        )

    if actor.role == Role.EMPLOYEE:
        raise ForbiddenError(
            "Employees cannot assign or hand off operational tasks.",
            error_code="INSUFFICIENT_ROLE",
        )

    if actor.role == Role.DEPARTMENT_MANAGER:
        if current_assigned_department_id != actor.department_id:
            raise ForbiddenError(
                "Department managers can only assign or hand off tasks currently owned "
                "by their department.",
                error_code="SCOPE_FORBIDDEN",
            )
        if target_department_id != actor.department_id and target_user_id is not None:
            raise ForbiddenError(
                "Department managers cannot assign cross-department handoffs to specific "
                "users outside their department; route to the department queue instead.",
                error_code="SCOPE_FORBIDDEN",
            )
        return

    if actor.role in {Role.PROCUREMENT_OFFICER, Role.FINANCE_OFFICER}:
        if (
            current_assigned_department_id == actor.department_id
            or current_assigned_role == actor.role.value
        ):
            return
        raise ForbiddenError(
            "You can only assign or hand off tasks owned by your department or role pool.",
            error_code="SCOPE_FORBIDDEN",
        )

    raise ForbiddenError(  # pragma: no cover
        "Your role is not authorized to assign or hand off operational tasks.",
        error_code="INSUFFICIENT_ROLE",
    )


# ---------------------------------------------------------------------------
# Phase 6 Step 2B: HR Profile, Work Calendar, Policy & Balance Authorization
# ---------------------------------------------------------------------------

_HR_OPERATIONAL_ROLES = frozenset(
    {
        Role.EMPLOYEE,
        Role.DEPARTMENT_MANAGER,
        Role.PROCUREMENT_OFFICER,
        Role.FINANCE_OFFICER,
        Role.HR_OFFICER,
    }
)


@dataclass(frozen=True)
class HREmployeeListScope:
    """Server-enforced scope filter for listing employee HR profiles and balances."""

    allow_all: bool
    department_id: uuid.UUID | None
    manager_user_id: uuid.UUID | None
    only_user_id: uuid.UUID | None
    include_direct_reports_of: uuid.UUID | None


@dataclass(frozen=True)
class ProjectedHRProfileSensitiveFields:
    """Role-filtered HR lifecycle fields preventing over-exposure to non-HR roles."""

    hire_date: date | None
    termination_date: date | None
    is_restricted_view: bool


def assert_can_access_hr_domain(actor: CurrentUser) -> None:
    """Fail-closed HR domain entry guard; strictly blocks inactive users and system_admin."""
    if not actor.is_active:
        raise UnauthorizedError("Inactive account.", error_code="INACTIVE_ACCOUNT")
    if actor.role == Role.SYSTEM_ADMIN:
        raise ForbiddenError(
            "System administrators cannot access operational HR profiles, "
            "leave policies, calendars, or balances.",
            error_code="ADMIN_HR_ACCESS_PROHIBITED",
        )
    if actor.role not in _HR_OPERATIONAL_ROLES:
        raise ForbiddenError(  # pragma: no cover
            "Your role is not authorized to access the HR module.",
            error_code="INSUFFICIENT_ROLE",
        )


def assert_can_manage_hr_records(actor: CurrentUser) -> None:
    """Only active hr_officer actors may create or modify HR profiles, policies, or calendars."""
    assert_can_access_hr_domain(actor)
    if actor.role != Role.HR_OFFICER:
        raise ForbiddenError(
            "Only hr_officer actors can create or modify HR records.",
            error_code="INSUFFICIENT_ROLE",
        )


def assert_can_read_hr_catalog(
    actor: CurrentUser, *, include_inactive: bool = False
) -> None:
    """Active operational roles may read active HR catalogs; inactive rows require hr_officer."""
    assert_can_access_hr_domain(actor)
    if include_inactive and actor.role != Role.HR_OFFICER:
        raise ForbiddenError(
            "Only hr_officer actors can inspect inactive HR policies, leave types, or calendars.",
            error_code="INSUFFICIENT_ROLE",
        )


def can_read_employee_profile(
    actor: CurrentUser,
    *,
    target_user_id: uuid.UUID,
    target_department_id: uuid.UUID,
    target_manager_user_id: uuid.UUID | None,
) -> bool:
    """Return True if actor has read scope over the target employee HR profile."""
    if not actor.is_active or actor.role not in _HR_OPERATIONAL_ROLES:
        return False
    if actor.role == Role.HR_OFFICER:
        return True
    if actor.id == target_user_id:
        return True
    if actor.role == Role.DEPARTMENT_MANAGER:
        return (
            actor.department_id == target_department_id
            or target_manager_user_id == actor.id
        )
    return False


def assert_can_read_employee_profile(
    actor: CurrentUser,
    *,
    target_user_id: uuid.UUID,
    target_department_id: uuid.UUID,
    target_manager_user_id: uuid.UUID | None,
) -> None:
    """Enforce fail-closed read scope on an employee HR profile (prevents cross-scope IDOR)."""
    assert_can_access_hr_domain(actor)
    if not can_read_employee_profile(
        actor,
        target_user_id=target_user_id,
        target_department_id=target_department_id,
        target_manager_user_id=target_manager_user_id,
    ):
        raise ForbiddenError(
            "You do not have access to this employee HR profile.",
            error_code="SCOPE_FORBIDDEN",
        )


def resolve_employee_profile_list_scope(
    actor: CurrentUser,
    *,
    requested_department_id: uuid.UUID | None = None,
    requested_manager_user_id: uuid.UUID | None = None,
) -> HREmployeeListScope:
    """Compute server-enforced filter for listing employee HR profiles or balances."""
    assert_can_access_hr_domain(actor)

    if actor.role == Role.HR_OFFICER:
        return HREmployeeListScope(
            allow_all=True,
            department_id=requested_department_id,
            manager_user_id=requested_manager_user_id,
            only_user_id=None,
            include_direct_reports_of=None,
        )

    if actor.role == Role.DEPARTMENT_MANAGER:
        if (
            requested_department_id is not None
            and requested_department_id != actor.department_id
        ):
            raise ForbiddenError(
                "Department managers cannot list HR records in another department.",
                error_code="SCOPE_FORBIDDEN",
            )
        if (
            requested_manager_user_id is not None
            and requested_manager_user_id != actor.id
        ):
            raise ForbiddenError(
                "Department managers cannot query another manager's reporting hierarchy.",
                error_code="SCOPE_FORBIDDEN",
            )
        if requested_manager_user_id == actor.id:
            return HREmployeeListScope(
                allow_all=False,
                department_id=requested_department_id,
                manager_user_id=actor.id,
                only_user_id=None,
                include_direct_reports_of=None,
            )
        if requested_department_id == actor.department_id:
            return HREmployeeListScope(
                allow_all=False,
                department_id=actor.department_id,
                manager_user_id=None,
                only_user_id=None,
                include_direct_reports_of=None,
            )
        return HREmployeeListScope(
            allow_all=False,
            department_id=actor.department_id,
            manager_user_id=None,
            only_user_id=None,
            include_direct_reports_of=actor.id,
        )

    # EMPLOYEE, PROCUREMENT_OFFICER, FINANCE_OFFICER: strictly self-service
    if (
        requested_department_id is not None
        and requested_department_id != actor.department_id
    ):
        raise ForbiddenError(
            "You cannot query HR records for another department.",
            error_code="SCOPE_FORBIDDEN",
        )
    if requested_manager_user_id is not None:
        raise ForbiddenError(
            "You are not authorized to filter HR records by manager.",
            error_code="SCOPE_FORBIDDEN",
        )
    return HREmployeeListScope(
        allow_all=False,
        department_id=None,
        manager_user_id=None,
        only_user_id=actor.id,
        include_direct_reports_of=None,
    )


def project_employee_profile_fields_for_actor(
    actor: CurrentUser,
    *,
    target_user_id: uuid.UUID,
    hire_date: date,
    termination_date: date | None,
) -> ProjectedHRProfileSensitiveFields:
    """Protect HR lifecycle dates by exposing them only to hr_officer and the profile owner."""
    if actor.role == Role.HR_OFFICER or actor.id == target_user_id:
        return ProjectedHRProfileSensitiveFields(
            hire_date=hire_date,
            termination_date=termination_date,
            is_restricted_view=False,
        )
    return ProjectedHRProfileSensitiveFields(
        hire_date=None,
        termination_date=None,
        is_restricted_view=True,
    )


def assert_can_read_leave_balance(
    actor: CurrentUser,
    *,
    employee_user_id: uuid.UUID,
    employee_department_id: uuid.UUID,
    employee_manager_user_id: uuid.UUID | None,
) -> None:
    """Enforce HR scope on reading an employee's leave balance summary."""
    assert_can_read_employee_profile(
        actor,
        target_user_id=employee_user_id,
        target_department_id=employee_department_id,
        target_manager_user_id=employee_manager_user_id,
    )


def assert_can_read_leave_balance_ledger(
    actor: CurrentUser,
    *,
    employee_user_id: uuid.UUID,
) -> None:
    """Only hr_officer and the balance owner may inspect detailed balance ledger entries."""
    assert_can_access_hr_domain(actor)
    if actor.role == Role.HR_OFFICER or actor.id == employee_user_id:
        return
    raise ForbiddenError(
        "Only hr_officer or the employee owner can view detailed leave balance ledger entries.",
        error_code="SCOPE_FORBIDDEN",
    )


# ---------------------------------------------------------------------------
# Phase 6 Step 2C: Leave Request & Approval Workflow Authorization (RBAC/SoD)
# ---------------------------------------------------------------------------


def assert_can_create_leave_request(actor: CurrentUser) -> None:
    """Any active operational employee role may create a leave request (system_admin banned)."""
    assert_can_access_hr_domain(actor)


def can_read_leave_request(
    actor: CurrentUser,
    *,
    employee_user_id: uuid.UUID,
    department_id: uuid.UUID,
    manager_user_id: uuid.UUID | None,
    current_approver_user_id: uuid.UUID | None,
) -> bool:
    """Return True if actor has read scope over the target leave request."""
    if not actor.is_active or actor.role not in _HR_OPERATIONAL_ROLES:
        return False
    if actor.role == Role.HR_OFFICER:
        return True
    if actor.id == employee_user_id:
        return True
    if actor.role == Role.DEPARTMENT_MANAGER:
        return (
            actor.department_id == department_id
            or manager_user_id == actor.id
            or current_approver_user_id == actor.id
        )
    return False


def assert_can_read_leave_request(
    actor: CurrentUser,
    *,
    employee_user_id: uuid.UUID,
    department_id: uuid.UUID,
    manager_user_id: uuid.UUID | None,
    current_approver_user_id: uuid.UUID | None,
) -> None:
    """Enforce fail-closed read scope on a leave request and its approval timeline."""
    assert_can_access_hr_domain(actor)
    if not can_read_leave_request(
        actor,
        employee_user_id=employee_user_id,
        department_id=department_id,
        manager_user_id=manager_user_id,
        current_approver_user_id=current_approver_user_id,
    ):
        raise ForbiddenError(
            "You do not have access to this leave request.",
            error_code="SCOPE_FORBIDDEN",
        )


def assert_can_edit_leave_request(
    actor: CurrentUser,
    *,
    employee_user_id: uuid.UUID,
) -> None:
    """Only the active employee owner may edit or submit a DRAFT/NEEDS_REVISION leave request."""
    assert_can_access_hr_domain(actor)
    if actor.id != employee_user_id:
        raise ForbiddenError(
            "Only the leave request owner can edit or submit this leave request.",
            error_code="SCOPE_FORBIDDEN",
        )


def assert_can_list_pending_leave_approvals(actor: CurrentUser) -> None:
    """Only department_manager and hr_officer have pending leave approval queues."""
    assert_can_access_hr_domain(actor)
    if actor.role not in {Role.DEPARTMENT_MANAGER, Role.HR_OFFICER}:
        raise ForbiddenError(
            "Your role does not have a leave approval queue.",
            error_code="INSUFFICIENT_ROLE",
        )


def authorize_leave_decision(
    actor: CurrentUser,
    *,
    employee_user_id: uuid.UUID,
    target_department_id: uuid.UUID,
    current_approver_role: str | None,
    current_approver_user_id: uuid.UUID | None,
    prior_approver_ids: Collection[uuid.UUID],
) -> None:
    """Enforce RBAC, reporting/department scope, and SoD on a leave approval decision."""
    assert_can_access_hr_domain(actor)

    if actor.id == employee_user_id:
        raise ForbiddenError(
            "Employees cannot approve, reject, or revise their own leave request (SoD).",
            error_code="SOD_VIOLATION",
        )

    if actor.id in prior_approver_ids:
        raise ForbiddenError(
            "You have already approved an earlier step on this leave request (SoD).",
            error_code="SOD_DUPLICATE_APPROVER",
        )

    if current_approver_role is None or actor.role.value != current_approver_role:
        raise ForbiddenError(
            "Your role is not authorized to decide this leave approval step.",
            error_code="INSUFFICIENT_ROLE",
        )

    if current_approver_role == Role.DEPARTMENT_MANAGER.value:
        if current_approver_user_id is not None:
            if actor.id != current_approver_user_id:
                raise ForbiddenError(
                    "Only the assigned manager can decide this leave request.",
                    error_code="SCOPE_FORBIDDEN",
                )
        elif actor.department_id != target_department_id:
            raise ForbiddenError(
                "Department managers can only decide leave requests in their own department.",
                error_code="SCOPE_FORBIDDEN",
            )


def assert_can_cancel_leave_request(
    actor: CurrentUser,
    *,
    employee_user_id: uuid.UUID,
    status: str,
    has_started: bool,
) -> None:
    """Authorize leave cancellation; started APPROVED leaves may only be cancelled by hr_officer."""
    assert_can_access_hr_domain(actor)
    if status == "APPROVED" and has_started:
        if actor.role != Role.HR_OFFICER:
            raise ForbiddenError(
                "An approved leave that has already started can only be cancelled by hr_officer.",
                error_code="APPROVED_LEAVE_STARTED_HR_ONLY",
            )
        return
    if actor.id == employee_user_id or actor.role == Role.HR_OFFICER:
        return
    raise ForbiddenError(
        "Only the leave request owner or hr_officer can cancel this leave request.",
        error_code="SCOPE_FORBIDDEN",
    )
