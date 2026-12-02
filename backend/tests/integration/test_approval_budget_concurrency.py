"""Concurrency & rollback tests for atomic final-step budget reservation races."""

from __future__ import annotations

import io
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.core.authorization import CurrentUser
from app.core.database import create_session_factory
from app.core.exceptions import ConflictError
from app.models.approval import ApprovalDecision, ApprovalStep, ApprovalWorkflow
from app.models.audit import AuditLog
from app.models.procurement import DepartmentBudget, PurchaseRequest
from app.models.user import Role, User
from app.schemas.approval import ApprovalDecisionCreateRequest
from app.services.audit_service import AuditService
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from sqlalchemy import func, select

from tests.conftest import SeededTestWorld, login_as


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _actor(user: User, role: Role) -> CurrentUser:
    return CurrentUser(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        role=role,
        department_id=user.department_id,
        token_version=user.token_version,
        is_active=user.is_active,
    )


def _quote_pdf(tag: str) -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue() + f"\n% {tag}".encode("ascii")


def _prepare_final_step_request(
    client: TestClient,
    world: SeededTestWorld,
    *,
    amount: str,
    vendor_id: str,
    title: str,
) -> tuple[str, str, int, str]:
    today = datetime.now(UTC).date()
    quarter = ((today.month - 1) // 3) + 1
    future = (today + timedelta(days=30)).isoformat()

    emp_tok, _ = login_as(client, world.employee_eng.email)
    mgr_tok, _ = login_as(client, world.manager_eng.email)
    proc_tok, _ = login_as(client, world.procurement.email)

    r_pr = client.post(
        "/api/v1/requests",
        headers=_auth(emp_tok),
        json={
            "title": title,
            "description": "Concurrent budget race validation request.",
            "category": "IT_EQUIPMENT",
            "currency": "TRY",
            "declared_amount": amount,
            "vendor_id": vendor_id,
            "fiscal_year": today.year,
            "fiscal_quarter": quarter,
            "items": [
                {
                    "description": "Cluster Hardware",
                    "quantity": "1.0000",
                    "unit": "lot",
                    "unit_price": amount,
                    "tax_rate": "0.0000",
                }
            ],
        },
    )
    assert r_pr.status_code == 201, r_pr.text
    pr_id = str(r_pr.json()["id"])

    for i in range(2):
        assert (
            client.post(
                f"/api/v1/requests/{pr_id}/documents",
                headers=_auth(emp_tok),
                files={"file": (f"q{i}.pdf", _quote_pdf(f"{pr_id}-{i}"), "application/pdf")},
                data={
                    "doc_type": "QUOTE",
                    "document_number": f"QR-{uuid.uuid4().hex[:6]}",
                    "document_amount": amount,
                    "document_currency": "TRY",
                    "valid_until": future,
                },
            ).status_code
            == 201
        )

    sub = client.post(
        f"/api/v1/requests/{pr_id}/submit",
        headers=_auth(emp_tok),
        json={"expected_version": 3},
    ).json()
    wf = sub["workflow"]

    # Approve Step 1 (manager) and Step 2 (procurement) so request sits right before final Step 3
    d1 = client.post(
        f"/api/v1/approvals/steps/{wf['steps'][0]['id']}/decide",
        headers=_auth(mgr_tok),
        json={
            "decision": "APPROVE",
            "reason": "Manager clears Step 1 before race.",
            "expected_request_version": sub["version"],
        },
    ).json()
    d2 = client.post(
        f"/api/v1/approvals/steps/{wf['steps'][1]['id']}/decide",
        headers=_auth(proc_tok),
        json={
            "decision": "APPROVE",
            "reason": "Procurement clears Step 2 before race.",
            "expected_request_version": d1["new_request_version"],
        },
    ).json()

    final_step_id = str(wf["steps"][2]["id"])
    return pr_id, final_step_id, int(d2["new_request_version"]), str(wf["id"])


def test_two_concurrent_final_approvals_race_single_budget_atomically(
    test_app: FastAPI,
    seeded_world: SeededTestWorld,
) -> None:
    """Two 45,000 TRY requests race simultaneously for a 48,000 TRY budget on final approval."""
    with TestClient(test_app) as client:
        today = datetime.now(UTC).date()
        quarter = ((today.month - 1) // 3) + 1
        fin_tok, _ = login_as(client, seeded_world.finance.email)
        proc_tok, _ = login_as(client, seeded_world.procurement.email)

        r_bgt = client.post(
            "/api/v1/budgets",
            headers=_auth(fin_tok),
            json={
                "department_id": str(seeded_world.dept_eng.id),
                "fiscal_year": today.year,
                "fiscal_quarter": quarter,
                "category": "IT_EQUIPMENT",
                "currency": "TRY",
                "allocated_amount": "48000.00",
            },
        )
        assert r_bgt.status_code == 201
        budget_id = uuid.UUID(r_bgt.json()["id"])

        r_v = client.post(
            "/api/v1/vendors",
            headers=_auth(proc_tok),
            json={"name": "Race Vendor Co", "tax_id": "1231231230", "status": "APPROVED"},
        )
        assert r_v.status_code == 201
        vendor_id = str(r_v.json()["id"])

        pr1_id, step1_id, ver1, _ = _prepare_final_step_request(
            client, seeded_world, amount="45000.00", vendor_id=vendor_id, title="Race Request A"
        )
        pr2_id, step2_id, ver2, _ = _prepare_final_step_request(
            client, seeded_world, amount="45000.00", vendor_id=vendor_id, title="Race Request B"
        )

    # Execute both final finance approvals concurrently via Barrier(2)
    container = test_app.state.container
    fin_actor = _actor(seeded_world.finance, Role.FINANCE_OFFICER)
    barrier = threading.Barrier(2)

    def _approve_final(args: tuple[str, int]) -> str:
        step_id_str, expected_ver = args
        barrier.wait(timeout=10)
        try:
            res = container.approval_service.decide_step(
                actor=fin_actor,
                step_id=uuid.UUID(step_id_str),
                payload=ApprovalDecisionCreateRequest(
                    decision="APPROVE",
                    reason="Concurrent final budget commitment race.",
                    expected_request_version=expected_ver,
                ),
                idempotency_key=None,
                client_ip="127.0.0.1",
            )
            return f"OK:{res.request_id}"
        except ConflictError as exc:
            return f"CONFLICT:{exc.error_code}"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(_approve_final, [(step1_id, ver1), (step2_id, ver2)]))

    ok_outcomes = [o for o in outcomes if o.startswith("OK:")]
    conflict_outcomes = [o for o in outcomes if o == "CONFLICT:BUDGET_EXHAUSTED_ON_APPROVAL"]
    assert len(ok_outcomes) == 1
    assert len(conflict_outcomes) == 1

    winner_id = uuid.UUID(ok_outcomes[0].split(":", 1)[1])
    loser_id = uuid.UUID(pr2_id if str(winner_id) == pr1_id else pr1_id)

    sf = create_session_factory(container.engine)
    with sf() as db:
        budget = db.execute(
            select(DepartmentBudget).where(DepartmentBudget.id == budget_id)
        ).scalar_one()
        assert budget.committed_amount == Decimal("45000.00")
        assert budget.version == 2

        winner_req = db.execute(
            select(PurchaseRequest).where(PurchaseRequest.id == winner_id)
        ).scalar_one()
        loser_req = db.execute(
            select(PurchaseRequest).where(PurchaseRequest.id == loser_id)
        ).scalar_one()
        assert winner_req.status == "APPROVED"
        assert loser_req.status == "IN_REVIEW"

        # Zero ApprovalDecision for losing final step
        loser_step = db.execute(
            select(ApprovalStep).where(
                ApprovalStep.request_id == loser_id,
                ApprovalStep.is_final_step.is_(True),
            )
        ).scalar_one()
        assert loser_step.status == "PENDING"
        assert (
            db.execute(
                select(func.count(ApprovalDecision.id)).where(
                    ApprovalDecision.step_id == loser_step.id
                )
            ).scalar_one()
            == 0
        )

        # Isolated audit log persisted even after budget rollback
        exhausted_events = db.execute(
            select(func.count(AuditLog.id)).where(
                AuditLog.event_type == "APPROVAL_BLOCKED_BUDGET_EXHAUSTED"
            )
        ).scalar_one()
        assert exhausted_events == 1
        assert AuditService.verify_chain(db).valid is True


def test_http_budget_exhausted_rollback_and_same_step_concurrency(
    test_app: FastAPI,
    seeded_world: SeededTestWorld,
) -> None:
    """Verify HTTP 409 BUDGET_EXHAUSTED_ON_APPROVAL and 4-thread contention on one step."""
    with TestClient(test_app) as client:
        today = datetime.now(UTC).date()
        quarter = ((today.month - 1) // 3) + 1
        fin_tok, _ = login_as(client, seeded_world.finance.email)
        proc_tok, _ = login_as(client, seeded_world.procurement.email)

        # Allocate 30,000 TRY budget, then race/approve a 35,000 TRY request -> rollback
        r_bgt = client.post(
            "/api/v1/budgets",
            headers=_auth(fin_tok),
            json={
                "department_id": str(seeded_world.dept_eng.id),
                "fiscal_year": today.year,
                "fiscal_quarter": quarter,
                "category": "IT_EQUIPMENT",
                "currency": "TRY",
                "allocated_amount": "30000.00",
            },
        )
        assert r_bgt.status_code == 201
        budget_id = uuid.UUID(r_bgt.json()["id"])

        r_v = client.post(
            "/api/v1/vendors",
            headers=_auth(proc_tok),
            json={"name": "Rollback Vendor Co", "tax_id": "4564564560", "status": "APPROVED"},
        )
        assert r_v.status_code == 201
        vendor_id = str(r_v.json()["id"])

        # Start at 38,000 (35,000 triggers R003 <=10% warning -> 3-step chain with finance Step 3),
        # then Finance trims allocation to 30,000 before Step 3!
        assert (
            client.patch(
                f"/api/v1/budgets/{budget_id}",
                headers=_auth(fin_tok),
                json={
                    "allocated_amount": "38000.00",
                    "expected_version": 1,
                    "reason": "Initial Q allocation before mid-review trim.",
                },
            ).status_code
            == 200
        )

        pr_id, step3_id, ver3, wf_id = _prepare_final_step_request(
            client, seeded_world, amount="35000.00", vendor_id=vendor_id, title="Trimmed Budget Req"
        )

        # Finance trims budget down to 30,000 before final approval
        assert (
            client.patch(
                f"/api/v1/budgets/{budget_id}",
                headers=_auth(fin_tok),
                json={
                    "allocated_amount": "30000.00",
                    "expected_version": 2,
                    "reason": "Mid-quarter budget freeze reduced available room.",
                },
            ).status_code
            == 200
        )

        # HTTP final approval returns 409 BUDGET_EXHAUSTED_ON_APPROVAL with clean rollback
        r_fail = client.post(
            f"/api/v1/approvals/steps/{step3_id}/decide",
            headers=_auth(fin_tok),
            json={
                "decision": "APPROVE",
                "reason": "Attempting approval on trimmed budget.",
                "expected_request_version": ver3,
            },
        )
        assert r_fail.status_code == 409
        assert r_fail.json()["error"]["code"] == "BUDGET_EXHAUSTED_ON_APPROVAL"
        assert (
            client.get(f"/api/v1/budgets/{budget_id}", headers=_auth(fin_tok)).json()[
                "committed_amount"
            ]
            == "0.00"
        )

        # Finance restores budget to 40,000 so we test 4 concurrent identical Step 3 retries
        assert (
            client.patch(
                f"/api/v1/budgets/{budget_id}",
                headers=_auth(fin_tok),
                json={
                    "allocated_amount": "40000.00",
                    "expected_version": 3,
                    "reason": "Emergency supplement approved for hardware cluster.",
                },
            ).status_code
            == 200
        )

    container = test_app.state.container
    fin_actor = _actor(seeded_world.finance, Role.FINANCE_OFFICER)
    barrier = threading.Barrier(4)

    def _same_step_race(idx: int) -> str:
        barrier.wait(timeout=10)
        try:
            res = container.approval_service.decide_step(
                actor=fin_actor,
                step_id=uuid.UUID(step3_id),
                payload=ApprovalDecisionCreateRequest(
                    decision="APPROVE",
                    reason="Parallel identical submission with shared key.",
                    expected_request_version=ver3,
                ),
                idempotency_key="shared-concurrent-idem-01",
                client_ip="127.0.0.1",
            )
            return f"OK:{res.new_request_version}"
        except ConflictError as exc:  # pragma: no cover
            return f"ERR:{exc.error_code}"

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_same_step_race, range(4)))

    assert results == [f"OK:{ver3 + 1}"] * 4
    sf = create_session_factory(container.engine)
    with sf() as db:
        b_end = db.execute(
            select(DepartmentBudget).where(DepartmentBudget.id == budget_id)
        ).scalar_one()
        assert b_end.committed_amount == Decimal("35000.00")
        wf_end = db.execute(
            select(ApprovalWorkflow).where(ApprovalWorkflow.id == uuid.UUID(wf_id))
        ).scalar_one()
        assert wf_end.current_request_version == ver3 + 1
        assert AuditService.verify_chain(db).valid is True
