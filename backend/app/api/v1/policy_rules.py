"""Policy rule configuration endpoints."""

from __future__ import annotations

import json
from typing import Any, cast

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import get_client_ip_dep, get_container, get_current_user, get_db
from app.core.authorization import CurrentUser
from app.core.container import AppContainer
from app.models.procurement import PolicyRule, PolicyRuleType
from app.schemas.procurement import PolicyRuleRead, PolicyRuleUpdateRequest

router = APIRouter(prefix="/policy-rules", tags=["policy-rules"])


def _to_policy_rule_read(rule: PolicyRule) -> PolicyRuleRead:
    cfg = cast(dict[str, Any], json.loads(rule.config_json))
    return PolicyRuleRead(
        id=rule.id,
        rule_code=rule.rule_code,
        name=rule.name,
        version=rule.version,
        rule_type=PolicyRuleType(rule.rule_type),
        config=cfg,
        is_active=rule.is_active,
        updated_by=rule.updated_by,
        created_at=rule.created_at,
        updated_at=rule.updated_at,
    )


@router.get("", response_model=list[PolicyRuleRead])
def list_policy_rules(
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[PolicyRuleRead]:
    _ = actor
    rows = container.reference_service.list_policy_rules(db)
    return [_to_policy_rule_read(r) for r in rows]


@router.patch("/{rule_code}", response_model=PolicyRuleRead)
def update_policy_rule(
    rule_code: str,
    payload: PolicyRuleUpdateRequest,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> PolicyRuleRead:
    rule = container.reference_service.update_policy_rule(
        actor=actor,
        rule_code=rule_code,
        payload=payload,
        client_ip=client_ip,
    )
    return _to_policy_rule_read(rule)
