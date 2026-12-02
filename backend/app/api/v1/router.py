"""Version 1 API router aggregation."""

from __future__ import annotations

from fastapi import APIRouter

from app.api.v1 import (
    ai,
    approvals,
    audit,
    auth,
    budgets,
    departments,
    documents,
    fx_rates,
    health,
    hr,
    notifications,
    policy_rules,
    requests,
    tasks,
    users,
    vendors,
)

api_v1_router = APIRouter(prefix="/api/v1")
api_v1_router.include_router(health.router)
api_v1_router.include_router(auth.router)
api_v1_router.include_router(departments.router)
api_v1_router.include_router(users.router)
api_v1_router.include_router(audit.router)
api_v1_router.include_router(requests.router)
api_v1_router.include_router(approvals.router)
api_v1_router.include_router(notifications.router)
api_v1_router.include_router(tasks.router)
api_v1_router.include_router(hr.router)
api_v1_router.include_router(documents.router)
api_v1_router.include_router(budgets.router)
api_v1_router.include_router(fx_rates.router)
api_v1_router.include_router(vendors.router)
api_v1_router.include_router(policy_rules.router)
api_v1_router.include_router(ai.router)
