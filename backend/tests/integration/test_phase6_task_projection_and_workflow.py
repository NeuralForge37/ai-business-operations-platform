"""Integration tests for Phase 6 Step 1A: approval projection, tasks, RBAC/SoD, concurrency."""

from __future__ import annotations

import io
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from app.core.authorization import CurrentUser
from app.core.database import run_locked_write_transaction
from app.core.exceptions import ConflictError, ForbiddenError
from app.models.approval import (
    ApprovalDecision,
    ApprovalStep,
    ApprovalWorkflow,
    Notification,
    NotificationSourceDomain,
)
from app.models.procurement import DepartmentBudget, PurchaseRequest, PurchaseRequestStatus
from app.models.task import (
    OperationalTask,
    OperationalTaskEvent,
    TaskEventType,
    TaskPriority,
    TaskResolutionCode,
    TaskStatus,
    TaskType,
)
from app.models.user import Role, User
from app.schemas.approval import ApprovalDecisionCreateRequest
from app.schemas.procurement import PurchaseRequestCancelRequest
from app.schemas.task import (
    OperationalTaskAssignRequest,
    OperationalTaskCreateRequest,
    OperationalTaskHandoffRequest,
    OperationalTaskStatusUpdateRequest,
)
from app.services.audit_service import AuditService
from app.services.notification_service import NotificationService
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import NameObject, TextStringObject
from sqlalchemy import func, select, text
from sqlalchemy.exc import DatabaseError, IntegrityError
from sqlalchemy.orm import Session

from tests.conftest import SeededTestWorld, login_as


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _period() -> tuple[int, int, str]:
    today = datetime.now(UTC).date()
    return today.year, ((today.month - 1) // 3) + 1, today.isoformat()


def _clean_pdf(tag: str) -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    page[NameObject("/Tag")] = TextStringObject(tag)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _as_actor(user: User) -> CurrentUser:
    return CurrentUser(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        role=Role(user.role),
        department_id=user.department_id,
        token_version=user.token_version,
        is_active=user.is_active,
    )


def _setup_budget_and_vendor(
    client: TestClient,
    world: SeededTestWorld,
    *,
    budget_amount: str = "500000.00",
    category: str = "IT_EQUIPMENT",
) -> tuple[str, str]:
    year, quarter, _ = _period()
    fin_tok, _ = login_as(client, world.finance.email)
    proc_tok, _ = login_as(client, world.procurement.email)

    r_bgt = client.post(
        "/api/v1/budgets",
        headers=_auth(fin_tok),
        json={
            "department_id": str(world.dept_eng.id),
            "fiscal_year": year,
            "fiscal_quarter": quarter,
            "category": category,
            "currency": "TRY",
            "allocated_amount": budget_amount,
        },
    )
    assert r_bgt.status_code == 201, r_bgt.text

    r_v = client.post(
        "/api/v1/vendors",
        headers=_auth(proc_tok),
        json={
            "name": f"Vendor-{uuid.uuid4().hex[:6]}",
            "tax_id": str(uuid.uuid4().int % 10**10).zfill(10),
            "status": "APPROVED",
        },
    )
    assert r_v.status_code == 201, r_v.text
    return str(r_bgt.json()["id"]), str(r_v.json()["id"])


def _create_req_with_quotes(
    client: TestClient,
    token: str,
    *,
    amount: str,
    vendor_id: str,
    quote_count: int,
    title: str = "Phase 6 Projected Purchase",
    category: str = "IT_EQUIPMENT",
) -> dict[str, object]:
    year, quarter, _ = _period()
    r_pr = client.post(
        "/api/v1/requests",
        headers=_auth(token),
        json={
            "title": title,
            "description": "Integration test purchase request.",
            "category": category,
            "vendor_id": vendor_id,
            "currency": "TRY",
            "declared_amount": amount,
            "fiscal_year": year,
            "fiscal_quarter": quarter,
            "items": [
                {
                    "description": "Hardware unit",
                    "quantity": "1.000",
                    "unit": "unit",
                    "unit_price": amount,
                    "tax_rate": "0.0000",
                }
            ],
        },
    )
    assert r_pr.status_code == 201, r_pr.text
    pr_id = str(r_pr.json()["id"])
    future = (datetime.now(UTC).date() + timedelta(days=30)).isoformat()
    for idx in range(quote_count):
        r_doc = client.post(
            f"/api/v1/requests/{pr_id}/documents",
            headers=_auth(token),
            data={
                "doc_type": "QUOTE",
                "document_number": f"Q-{idx + 1}-{uuid.uuid4().hex[:4]}",
                "document_amount": amount,
                "document_currency": "TRY",
                "valid_until": future,
            },
            files={
                "file": (
                    f"quote_{idx}_{uuid.uuid4().hex[:4]}.pdf",
                    _clean_pdf(f"q-{pr_id}-{idx}"),
                    "application/pdf",
                )
            },
        )
        assert r_doc.status_code == 201, r_doc.text
    latest = client.get(f"/api/v1/requests/{pr_id}", headers=_auth(token))
    assert latest.status_code == 200, latest.text
    return dict(latest.json())


def test_approval_submit_multi_step_approve_revision_reject_and_in_review_cancel_atomic_projection(
    test_app: FastAPI,
    client: TestClient,
    seeded_world: SeededTestWorld,
) -> None:
    container = test_app.state.container
    _, vendor_id = _setup_budget_and_vendor(client, seeded_world, budget_amount="500000.00")

    emp_tok, _ = login_as(client, seeded_world.employee_eng.email)
    mgr_tok, _ = login_as(client, seeded_world.manager_eng.email)
    proc_tok, _ = login_as(client, seeded_world.procurement.email)
    fin_tok, _ = login_as(client, seeded_world.finance.email)

    # 1. Three-step approval flow (>= 100,000 TRY -> dept_mgr -> procurement -> finance)
    req_data = _create_req_with_quotes(
        client, emp_tok, amount="120000.00", vendor_id=vendor_id, quote_count=3
    )
    req_id = uuid.UUID(str(req_data["id"]))
    v_pre = int(str(req_data["version"]))

    r_sub = client.post(
        f"/api/v1/requests/{req_id}/submit",
        headers={**_auth(emp_tok), "Idempotency-Key": "p6-sub-3step-0001"},
        json={"expected_version": v_pre},
    )
    assert r_sub.status_code == 200, r_sub.text
    v_sub = int(r_sub.json()["version"])
    wf = r_sub.json()["workflow"]
    steps = wf["steps"]
    assert len(steps) == 3
    step1_id = uuid.UUID(steps[0]["id"])
    step2_id = uuid.UUID(steps[1]["id"])
    step3_id = uuid.UUID(steps[2]["id"])

    # Idempotent retry of submit produces zero duplicate tasks, events, or notifications
    r_sub_dup = client.post(
        f"/api/v1/requests/{req_id}/submit",
        headers={**_auth(emp_tok), "Idempotency-Key": "p6-sub-3step-0001"},
        json={"expected_version": v_pre},
    )
    assert r_sub_dup.status_code == 200

    with container.session_factory() as db:
        req_tasks = list(
            db.execute(
                select(OperationalTask)
                .where(OperationalTask.purchase_request_id == req_id)
                .order_by(OperationalTask.created_at.asc())
            )
            .scalars()
            .all()
        )
        assert len(req_tasks) == 1
        t1 = req_tasks[0]
        assert t1.task_type == TaskType.PROCUREMENT_APPROVAL.value
        assert t1.approval_step_id == step1_id
        assert t1.status == TaskStatus.OPEN.value
        assert t1.resolution_code is None
        assert t1.due_at is None  # Decision #3: no invented SLA
        assert t1.assigned_role == Role.DEPARTMENT_MANAGER.value
        assert t1.assigned_user_id is None
        assert t1.origin_department_id == seeded_world.dept_eng.id
        assert t1.assigned_department_id == seeded_world.dept_eng.id

        t1_events = list(
            db.execute(
                select(OperationalTaskEvent).where(OperationalTaskEvent.task_id == t1.id)
            )
            .scalars()
            .all()
        )
        assert len(t1_events) == 1
        assert t1_events[0].event_type == TaskEventType.TASK_CREATED.value
        assert t1_events[0].audit_log_id is not None
        assert t1_events[0].source_approval_event_id is not None

        mgr_notifs = list(
            db.execute(
                select(Notification).where(
                    Notification.recipient_user_id == seeded_world.manager_eng.id,
                    Notification.request_id == req_id,
                )
            )
            .scalars()
            .all()
        )
        assert len(mgr_notifs) == 1
        assert mgr_notifs[0].event_id is not None
        assert mgr_notifs[0].task_id == t1.id
        assert mgr_notifs[0].task_event_id == t1_events[0].id
        assert mgr_notifs[0].dedup_key is not None

    # Step 1 APPROVE -> Step 1 task COMPLETED(APPROVED), Step 2 task OPEN(procurement_officer)
    r_d1 = client.post(
        f"/api/v1/approvals/steps/{step1_id}/decide",
        headers={**_auth(mgr_tok), "Idempotency-Key": "p6-dec-step1-0001"},
        json={
            "decision": "APPROVE",
            "reason": "Department scope validated.",
            "expected_request_version": v_sub,
        },
    )
    assert r_d1.status_code == 200, r_d1.text

    # Idempotent replay on Step 1 does not duplicate Step 2 task or notifications
    r_d1_dup = client.post(
        f"/api/v1/approvals/steps/{step1_id}/decide",
        headers={**_auth(mgr_tok), "Idempotency-Key": "p6-dec-step1-0001"},
        json={
            "decision": "APPROVE",
            "reason": "Department scope validated.",
            "expected_request_version": v_sub,
        },
    )
    assert r_d1_dup.status_code == 200

    with container.session_factory() as db:
        t1_after = db.execute(
            select(OperationalTask).where(OperationalTask.approval_step_id == step1_id)
        ).scalar_one()
        t2 = db.execute(
            select(OperationalTask).where(OperationalTask.approval_step_id == step2_id)
        ).scalar_one()
        assert t1_after.status == TaskStatus.COMPLETED.value
        assert t1_after.resolution_code == TaskResolutionCode.APPROVED.value
        assert t1_after.completed_by_user_id == seeded_world.manager_eng.id
        assert t1_after.completed_at is not None
        assert t1_after.version == 2
        assert t2.status == TaskStatus.OPEN.value
        assert t2.assigned_role == Role.PROCUREMENT_OFFICER.value
        assert t2.due_at is None

    # Step 2 APPROVE -> Step 2 COMPLETED, Step 3 OPEN
    r_d2 = client.post(
        f"/api/v1/approvals/steps/{step2_id}/decide",
        headers={**_auth(proc_tok), "Idempotency-Key": "p6-dec-step2-0001"},
        json={
            "decision": "APPROVE",
            "reason": "Quotes verified.",
            "expected_request_version": v_sub + 1,
        },
    )
    assert r_d2.status_code == 200, r_d2.text

    # Step 3 final APPROVE -> Step 3 COMPLETED(APPROVED), zero open tasks remain
    r_d3 = client.post(
        f"/api/v1/approvals/steps/{step3_id}/decide",
        headers={**_auth(fin_tok), "Idempotency-Key": "p6-dec-step3-0001"},
        json={
            "decision": "APPROVE",
            "reason": "Budget reserved.",
            "expected_request_version": v_sub + 2,
        },
    )
    assert r_d3.status_code == 200, r_d3.text

    with container.session_factory() as db:
        all_req_tasks = list(
            db.execute(
                select(OperationalTask).where(
                    OperationalTask.purchase_request_id == req_id
                )
            )
            .scalars()
            .all()
        )
        assert len(all_req_tasks) == 3
        assert all(
            t.status == TaskStatus.COMPLETED.value
            and t.resolution_code == TaskResolutionCode.APPROVED.value
            for t in all_req_tasks
        )
        assert (
            db.execute(
                select(OperationalTask).where(OperationalTask.approval_step_id == step3_id)
            )
            .scalar_one()
            .completed_by_user_id
            == seeded_world.finance.id
        )

    # Backward-compatible existing GET /api/v1/notifications returns request_id & event_id
    r_notif_api = client.get("/api/v1/notifications", headers=_auth(emp_tok))
    assert r_notif_api.status_code == 200
    emp_notifs = r_notif_api.json()
    assert len(emp_notifs) >= 1
    assert emp_notifs[0]["request_id"] == str(req_id)
    assert emp_notifs[0]["event_id"] is not None
    assert emp_notifs[0]["source_domain"] == NotificationSourceDomain.PROCUREMENT_APPROVAL.value

    # 2. REQUEST_REVISION -> COMPLETED + resolution_code=REVISION_REQUESTED
    req_rev_data = _create_req_with_quotes(
        client, emp_tok, amount="15000.00", vendor_id=vendor_id, quote_count=1, title="Rev Test"
    )
    req_rev_id = uuid.UUID(str(req_rev_data["id"]))
    v_rev_pre = int(str(req_rev_data["version"]))
    r_sub_rev = client.post(
        f"/api/v1/requests/{req_rev_id}/submit",
        headers=_auth(emp_tok),
        json={"expected_version": v_rev_pre},
    )
    assert r_sub_rev.status_code == 200, r_sub_rev.text
    rev_step_id = uuid.UUID(r_sub_rev.json()["workflow"]["steps"][0]["id"])
    r_rev = client.post(
        f"/api/v1/approvals/steps/{rev_step_id}/decide",
        headers=_auth(mgr_tok),
        json={
            "decision": "REQUEST_REVISION",
            "reason": "Clarify specification.",
            "expected_request_version": int(r_sub_rev.json()["version"]),
        },
    )
    assert r_rev.status_code == 200, r_rev.text
    with container.session_factory() as db:
        t_rev = db.execute(
            select(OperationalTask).where(OperationalTask.approval_step_id == rev_step_id)
        ).scalar_one()
        assert t_rev.status == TaskStatus.COMPLETED.value
        assert t_rev.resolution_code == TaskResolutionCode.REVISION_REQUESTED.value

    # 3. REJECT -> COMPLETED + resolution_code=REJECTED
    req_rej_data = _create_req_with_quotes(
        client, emp_tok, amount="15000.00", vendor_id=vendor_id, quote_count=1, title="Rej Test"
    )
    req_rej_id = uuid.UUID(str(req_rej_data["id"]))
    v_rej_pre = int(str(req_rej_data["version"]))
    r_sub_rej = client.post(
        f"/api/v1/requests/{req_rej_id}/submit",
        headers=_auth(emp_tok),
        json={"expected_version": v_rej_pre},
    )
    assert r_sub_rej.status_code == 200, r_sub_rej.text
    rej_step_id = uuid.UUID(r_sub_rej.json()["workflow"]["steps"][0]["id"])
    r_rej = client.post(
        f"/api/v1/approvals/steps/{rej_step_id}/decide",
        headers=_auth(mgr_tok),
        json={
            "decision": "REJECT",
            "reason": "Not aligned with quarterly plan.",
            "expected_request_version": int(r_sub_rej.json()["version"]),
        },
    )
    assert r_rej.status_code == 200, r_rej.text
    with container.session_factory() as db:
        t_rej = db.execute(
            select(OperationalTask).where(OperationalTask.approval_step_id == rej_step_id)
        ).scalar_one()
        assert t_rej.status == TaskStatus.COMPLETED.value
        assert t_rej.resolution_code == TaskResolutionCode.REJECTED.value

    # 4. IN_REVIEW owner cancellation via RequestService.cancel_request -> CANCELLED
    req_can_data = _create_req_with_quotes(
        client, emp_tok, amount="15000.00", vendor_id=vendor_id, quote_count=1, title="Cancel Test"
    )
    req_can_id = uuid.UUID(str(req_can_data["id"]))
    v_can_pre = int(str(req_can_data["version"]))
    r_sub_can = client.post(
        f"/api/v1/requests/{req_can_id}/submit",
        headers=_auth(emp_tok),
        json={"expected_version": v_can_pre},
    )
    assert r_sub_can.status_code == 200, r_sub_can.text
    can_step_id = uuid.UUID(r_sub_can.json()["workflow"]["steps"][0]["id"])

    r_can = client.post(
        f"/api/v1/requests/{req_can_id}/cancel",
        headers={**_auth(emp_tok), "Idempotency-Key": "p6-cancel-inreview-01"},
        json={
            "expected_version": int(r_sub_can.json()["version"]),
            "reason": "No longer required.",
        },
    )
    assert r_can.status_code == 200, r_can.text

    with container.session_factory() as db:
        t_can = db.execute(
            select(OperationalTask).where(OperationalTask.approval_step_id == can_step_id)
        ).scalar_one()
        assert t_can.status == TaskStatus.CANCELLED.value
        assert t_can.resolution_code == TaskResolutionCode.CANCELLED_BY_REQUESTER.value
        assert t_can.completed_by_user_id == seeded_world.employee_eng.id

        can_events = list(
            db.execute(
                select(OperationalTaskEvent)
                .where(OperationalTaskEvent.task_id == t_can.id)
                .order_by(OperationalTaskEvent.created_at.asc())
            )
            .scalars()
            .all()
        )
        assert [ev.event_type for ev in can_events] == [
            TaskEventType.TASK_CREATED.value,
            TaskEventType.CANCELLED.value,
        ]
        assert all(ev.audit_log_id is not None for ev in can_events)
        assert AuditService.verify_chain(db).valid is True


def test_projection_failure_rolls_back_entire_submit_decide_and_cancel_atomically(
    test_app: FastAPI,
    client: TestClient,
    seeded_world: SeededTestWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = test_app.state.container
    budget_id_str, vendor_id = _setup_budget_and_vendor(
        client, seeded_world, budget_amount="50000.00"
    )
    budget_id = uuid.UUID(budget_id_str)
    emp_tok, _ = login_as(client, seeded_world.employee_eng.email)
    emp_actor = _as_actor(seeded_world.employee_eng)
    mgr_actor = _as_actor(seeded_world.manager_eng)

    # Case A: Forced failure during submit projection rolls back entire submit transaction
    req_data = _create_req_with_quotes(
        client, emp_tok, amount="20000.00", vendor_id=vendor_id, quote_count=1, title="Rollback A"
    )
    req_id = uuid.UUID(str(req_data["id"]))
    v_req_pre = int(str(req_data["version"]))

    def _boom_open(*args: object, **kwargs: object) -> object:
        raise RuntimeError("simulated submit projection failure")

    monkeypatch.setattr(
        container.task_workflow_service,
        "prepare_approval_step_task_open_in_tx",
        _boom_open,
    )
    with pytest.raises(RuntimeError, match="simulated submit projection failure"):
        container.approval_service.submit_request(
            actor=emp_actor,
            request_id=req_id,
            expected_version=v_req_pre,
            idempotency_key="p6-rb-sub-0001",
            client_ip="127.0.0.1",
        )
    monkeypatch.undo()

    with container.session_factory() as db:
        req_row = db.execute(
            select(PurchaseRequest).where(PurchaseRequest.id == req_id)
        ).scalar_one()
        assert req_row.status == PurchaseRequestStatus.DRAFT.value
        assert req_row.version == v_req_pre
        assert (
            db.execute(
                select(func.count(ApprovalWorkflow.id)).where(
                    ApprovalWorkflow.request_id == req_id
                )
            ).scalar_one()
            == 0
        )
        assert (
            db.execute(
                select(func.count(OperationalTask.id)).where(
                    OperationalTask.purchase_request_id == req_id
                )
            ).scalar_one()
            == 0
        )
        assert (
            db.execute(
                select(func.count(Notification.id)).where(Notification.request_id == req_id)
            ).scalar_one()
            == 0
        )
        assert AuditService.verify_chain(db).valid is True

    # Now submit cleanly so Case B & Case C have an active PENDING step + projected task
    sub_res = container.approval_service.submit_request(
        actor=emp_actor,
        request_id=req_id,
        expected_version=v_req_pre,
        idempotency_key="p6-rb-sub-0002",
        client_ip="127.0.0.1",
    )
    v_req_sub = sub_res.version
    step_id = sub_res.workflow.steps[0].id

    # Case B: Forced failure during final approve event write rolls back budget & decision
    def _boom_close_evt(*args: object, **kwargs: object) -> object:
        raise RuntimeError("simulated decide event failure")

    monkeypatch.setattr(
        container.task_workflow_service,
        "record_approval_task_close_event_in_tx",
        _boom_close_evt,
    )
    with pytest.raises(RuntimeError, match="simulated decide event failure"):
        container.approval_service.decide_step(
            actor=mgr_actor,
            step_id=step_id,
            payload=ApprovalDecisionCreateRequest(
                decision="APPROVE",  # type: ignore[arg-type]
                reason="Approve then rollback",
                expected_request_version=v_req_sub,
            ),
            idempotency_key="p6-rb-dec-0001",
            client_ip="127.0.0.1",
        )
    monkeypatch.undo()

    with container.session_factory() as db:
        bgt = db.execute(
            select(DepartmentBudget).where(DepartmentBudget.id == budget_id)
        ).scalar_one()
        assert bgt.committed_amount == Decimal("0.00")
        step_row = db.execute(
            select(ApprovalStep).where(ApprovalStep.id == step_id)
        ).scalar_one()
        assert step_row.status == "PENDING"
        assert (
            db.execute(
                select(func.count(ApprovalDecision.id)).where(
                    ApprovalDecision.step_id == step_id
                )
            ).scalar_one()
            == 0
        )
        task_row = db.execute(
            select(OperationalTask).where(OperationalTask.approval_step_id == step_id)
        ).scalar_one()
        assert task_row.status == TaskStatus.OPEN.value
        assert task_row.version == 1
        assert AuditService.verify_chain(db).valid is True

    # Case C: Forced failure during IN_REVIEW cancel projection rolls back cancellation
    def _boom_cancel(*args: object, **kwargs: object) -> object:
        raise RuntimeError("simulated cancel projection failure")

    monkeypatch.setattr(
        container.task_workflow_service,
        "prepare_cancel_workflow_tasks_in_tx",
        _boom_cancel,
    )
    with pytest.raises(RuntimeError, match="simulated cancel projection failure"):
        container.request_service.cancel_request(
            actor=emp_actor,
            request_id=req_id,
            payload=PurchaseRequestCancelRequest(
                expected_version=v_req_sub, reason="Try cancel with crash"
            ),
            client_ip="127.0.0.1",
            idempotency_key="p6-rb-can-0001",
        )
    monkeypatch.undo()

    with container.session_factory() as db:
        req_row = db.execute(
            select(PurchaseRequest).where(PurchaseRequest.id == req_id)
        ).scalar_one()
        assert req_row.status == PurchaseRequestStatus.IN_REVIEW.value
        assert req_row.version == v_req_sub
        step_row = db.execute(
            select(ApprovalStep).where(ApprovalStep.id == step_id)
        ).scalar_one()
        assert step_row.status == "PENDING"
        task_row = db.execute(
            select(OperationalTask).where(OperationalTask.approval_step_id == step_id)
        ).scalar_one()
        assert task_row.status == TaskStatus.OPEN.value
        assert AuditService.verify_chain(db).valid is True

    # Case D: Budget exhaustion on final approve keeps projected task OPEN after rollback
    # Submit 40,000 request while full 50,000 budget is available, then approve req_id (20,000)
    # first so remaining budget is 30,000 when req_big reaches final approval.
    req_big_data = _create_req_with_quotes(
        client, emp_tok, amount="40000.00", vendor_id=vendor_id, quote_count=2, title="Budget Block"
    )
    req_big_id = uuid.UUID(str(req_big_data["id"]))
    v_big_pre = int(str(req_big_data["version"]))
    sub_big = container.approval_service.submit_request(
        actor=emp_actor,
        request_id=req_big_id,
        expected_version=v_big_pre,
        idempotency_key="p6-rb-big-sub",
        client_ip="127.0.0.1",
    )
    v_big_sub = sub_big.version
    s1_big = sub_big.workflow.steps[0].id
    s2_big = sub_big.workflow.steps[1].id
    # Now approve req_id (20,000) so only 30,000 remains in the 50,000 budget
    container.approval_service.decide_step(
        actor=mgr_actor,
        step_id=step_id,
        payload=ApprovalDecisionCreateRequest(
            decision="APPROVE",  # type: ignore[arg-type]
            reason="Legitimate approval",
            expected_request_version=v_req_sub,
        ),
        idempotency_key="p6-rb-dec-0002",
        client_ip="127.0.0.1",
    )
    container.approval_service.decide_step(
        actor=mgr_actor,
        step_id=s1_big,
        payload=ApprovalDecisionCreateRequest(
            decision="APPROVE",  # type: ignore[arg-type]
            reason="Mgr ok",
            expected_request_version=v_big_sub,
        ),
        idempotency_key="p6-rb-big-s1",
        client_ip="127.0.0.1",
    )
    with pytest.raises(ConflictError) as exc_bgt:
        container.approval_service.decide_step(
            actor=_as_actor(seeded_world.procurement),
            step_id=s2_big,
            payload=ApprovalDecisionCreateRequest(
                decision="APPROVE",  # type: ignore[arg-type]
                reason="Exceeds remaining budget",
                expected_request_version=v_big_sub + 1,
            ),
            idempotency_key="p6-rb-big-s2",
            client_ip="127.0.0.1",
        )
    assert exc_bgt.value.error_code == "BUDGET_EXHAUSTED_ON_APPROVAL"
    with container.session_factory() as db:
        t_big_s2 = db.execute(
            select(OperationalTask).where(OperationalTask.approval_step_id == s2_big)
        ).scalar_one()
        assert t_big_s2.status == TaskStatus.OPEN.value
        assert AuditService.verify_chain(db).valid is True


def test_procurement_approval_task_forbids_direct_mutation_and_enforces_sod_and_admin_block(
    test_app: FastAPI,
    client: TestClient,
    seeded_world: SeededTestWorld,
) -> None:
    container = test_app.state.container
    task_svc = container.task_workflow_service
    _, vendor_id = _setup_budget_and_vendor(client, seeded_world, budget_amount="300000.00")

    emp_tok, _ = login_as(client, seeded_world.employee_eng.email)
    req_data = _create_req_with_quotes(
        client, emp_tok, amount="15000.00", vendor_id=vendor_id, quote_count=1
    )
    req_id = uuid.UUID(str(req_data["id"]))
    sub = container.approval_service.submit_request(
        actor=_as_actor(seeded_world.employee_eng),
        request_id=req_id,
        expected_version=int(str(req_data["version"])),
        idempotency_key="p6-guard-sub-01",
        client_ip="127.0.0.1",
    )
    step_id = sub.workflow.steps[0].id

    with container.session_factory() as db:
        task_row = db.execute(
            select(OperationalTask).where(OperationalTask.approval_step_id == step_id)
        ).scalar_one()
        task_id = task_row.id

    mgr_eng = _as_actor(seeded_world.manager_eng)
    mgr_fin = _as_actor(seeded_world.manager_fin)
    emp_eng = _as_actor(seeded_world.employee_eng)
    admin = _as_actor(seeded_world.admin)

    # Direct status update, assign, and handoff on PROCUREMENT_APPROVAL are strictly blocked
    with pytest.raises(ConflictError) as exc_upd:
        task_svc.update_task_status(
            actor=mgr_eng,
            task_id=task_id,
            payload=OperationalTaskStatusUpdateRequest(
                status=TaskStatus.COMPLETED, expected_version=1
            ),
            client_ip="127.0.0.1",
        )
    assert exc_upd.value.error_code == "APPROVAL_TASK_SYSTEM_MANAGED"

    with pytest.raises(ConflictError) as exc_asg:
        task_svc.assign_task(
            actor=mgr_eng,
            task_id=task_id,
            payload=OperationalTaskAssignRequest(
                assigned_user_id=seeded_world.manager_eng.id, expected_version=1
            ),
            client_ip="127.0.0.1",
        )
    assert exc_asg.value.error_code == "APPROVAL_TASK_SYSTEM_MANAGED"

    with pytest.raises(ConflictError) as exc_ho:
        task_svc.handoff_task(
            actor=mgr_eng,
            task_id=task_id,
            payload=OperationalTaskHandoffRequest(
                target_department_id=seeded_world.dept_fin.id,
                expected_version=1,
                reason="Attempt illegal handoff of approval projection",
            ),
            client_ip="127.0.0.1",
        )
    assert exc_ho.value.error_code == "APPROVAL_TASK_SYSTEM_MANAGED"

    # system_admin receives 403 on all read and write task operations
    with container.session_factory() as db:
        with pytest.raises(ForbiddenError) as exc_adm_list:
            task_svc.list_tasks(db, actor=admin)
        assert exc_adm_list.value.error_code == "ADMIN_TASK_ACCESS_PROHIBITED"

        with pytest.raises(ForbiddenError) as exc_adm_get:
            task_svc.get_task(db, actor=admin, task_id=task_id)
        assert exc_adm_get.value.error_code == "ADMIN_TASK_ACCESS_PROHIBITED"

        with pytest.raises(ForbiddenError) as exc_adm_ev:
            task_svc.list_task_events(db, actor=admin, task_id=task_id)
        assert exc_adm_ev.value.error_code == "ADMIN_TASK_ACCESS_PROHIBITED"

    with pytest.raises(ForbiddenError) as exc_adm_create:
        task_svc.create_task(
            actor=admin,
            payload=OperationalTaskCreateRequest(
                title="Admin forbidden task",
                assigned_department_id=seeded_world.dept_eng.id,
            ),
            client_ip="127.0.0.1",
        )
    assert exc_adm_create.value.error_code == "ADMIN_TASK_ACCESS_PROHIBITED"

    # Authorized department manager sees the approval task; other dept manager & requester cannot
    with container.session_factory() as db:
        mgr_tasks = task_svc.list_tasks(db, actor=mgr_eng)
        assert [t.id for t in mgr_tasks] == [task_id]
        read_t = task_svc.get_task(db, actor=mgr_eng, task_id=task_id)
        assert read_t.is_system_managed is True

        assert task_svc.list_tasks(db, actor=mgr_fin) == []
        with pytest.raises(ForbiddenError) as exc_other_mgr:
            task_svc.get_task(db, actor=mgr_fin, task_id=task_id)
        assert exc_other_mgr.value.error_code == "SCOPE_FORBIDDEN"

        assert task_svc.list_tasks(db, actor=emp_eng) == []
        with pytest.raises(ForbiddenError) as exc_emp_view:
            task_svc.get_task(db, actor=emp_eng, task_id=task_id)
        assert exc_emp_view.value.error_code == "SCOPE_FORBIDDEN"

    # SoD: when manager_eng submits own request, they must NOT see own approval task
    mgr_tok, _ = login_as(client, seeded_world.manager_eng.email)
    mgr_req_data = _create_req_with_quotes(
        client, mgr_tok, amount="15000.00", vendor_id=vendor_id, quote_count=1, title="Mgr Self"
    )
    mgr_req_id = uuid.UUID(str(mgr_req_data["id"]))
    mgr_sub = container.approval_service.submit_request(
        actor=mgr_eng,
        request_id=mgr_req_id,
        expected_version=int(str(mgr_req_data["version"])),
        idempotency_key="p6-sod-mgr-sub",
        client_ip="127.0.0.1",
    )
    mgr_self_step = mgr_sub.workflow.steps[0]
    with container.session_factory() as db:
        self_task = db.execute(
            select(OperationalTask).where(
                OperationalTask.approval_step_id == mgr_self_step.id
            )
        ).scalar_one()
        # Note: approval chain skips dept_manager when no other dept_manager exists in ENG,
        # routing to procurement_officer; verify mgr_eng cannot access it AND procurement can.
        assert self_task.id not in {t.id for t in task_svc.list_tasks(db, actor=mgr_eng)}
        assert self_task.id in {
            t.id
            for t in task_svc.list_tasks(db, actor=_as_actor(seeded_world.procurement))
        }


def test_standalone_task_lifecycle_handoff_idor_idempotency_concurrency_and_notif_dedup(
    test_app: FastAPI,
    client: TestClient,
    seeded_world: SeededTestWorld,
) -> None:
    container = test_app.state.container
    task_svc = container.task_workflow_service

    mgr_eng = _as_actor(seeded_world.manager_eng)
    emp_eng = _as_actor(seeded_world.employee_eng)
    emp_fin = _as_actor(seeded_world.employee_fin)
    mgr_fin = _as_actor(seeded_world.manager_fin)
    fin_officer = _as_actor(seeded_world.finance)

    past_due = datetime.now(UTC) - timedelta(hours=4)

    # 1. Idempotent task creation + payload conflict detection
    create_payload = OperationalTaskCreateRequest(
        title="Audit supplier ISO certificates",
        description="Collect valid ISO-27001 letters before quarter close.",
        priority=TaskPriority.HIGH,
        assigned_department_id=seeded_world.dept_eng.id,
        assigned_user_id=seeded_world.employee_eng.id,
        due_at=past_due,
    )
    t_created = task_svc.create_task(
        actor=mgr_eng,
        payload=create_payload,
        client_ip="127.0.0.1",
        idempotency_key="p6-create-idem-001",
    )
    assert t_created.version == 1
    assert t_created.status == TaskStatus.OPEN
    assert t_created.is_overdue is True
    assert t_created.is_system_managed is False

    # Replay with exact same key & payload returns same task with zero duplicate events/notifs
    t_replay = task_svc.create_task(
        actor=mgr_eng,
        payload=create_payload,
        client_ip="127.0.0.1",
        idempotency_key="p6-create-idem-001",
    )
    assert t_replay.id == t_created.id

    with pytest.raises(ConflictError) as exc_idem_conflict:
        task_svc.create_task(
            actor=mgr_eng,
            payload=OperationalTaskCreateRequest(
                title="Different title with reused key",
                assigned_department_id=seeded_world.dept_eng.id,
            ),
            client_ip="127.0.0.1",
            idempotency_key="p6-create-idem-001",
        )
    assert exc_idem_conflict.value.error_code == "IDEMPOTENCY_KEY_CONFLICT"

    # Backward-compatible Notification API exposes task-only notification to employee_eng
    emp_tok, _ = login_as(client, seeded_world.employee_eng.email)
    r_emp_notifs = client.get("/api/v1/notifications", headers=_auth(emp_tok))
    assert r_emp_notifs.status_code == 200
    emp_notifs = r_emp_notifs.json()
    assert len(emp_notifs) == 1
    assert emp_notifs[0]["source_domain"] == NotificationSourceDomain.OPERATIONAL_TASK.value
    assert emp_notifs[0]["request_id"] is None
    assert emp_notifs[0]["event_id"] is None
    assert emp_notifs[0]["task_id"] == str(t_created.id)
    assert emp_notifs[0]["task_event_id"] is not None

    # 2. Cross-department IDOR protection (emp_fin and mgr_fin blocked before handoff)
    with container.session_factory() as db:
        with pytest.raises(ForbiddenError):
            task_svc.get_task(db, actor=emp_fin, task_id=t_created.id)
        with pytest.raises(ForbiddenError):
            task_svc.get_task(db, actor=mgr_fin, task_id=t_created.id)
        with pytest.raises(ForbiddenError):
            task_svc.list_tasks(
                db, actor=mgr_fin, department_id=seeded_world.dept_eng.id
            )
        overdue_list = task_svc.list_tasks(db, actor=emp_eng, overdue_only=True)
        assert [t.id for t in overdue_list] == [t_created.id]

    # 3. Employee updates status OPEN -> IN_PROGRESS (version 1 -> 2), cannot hand off
    t_in_prog = task_svc.update_task_status(
        actor=emp_eng,
        task_id=t_created.id,
        payload=OperationalTaskStatusUpdateRequest(
            status=TaskStatus.IN_PROGRESS, expected_version=1, note="Started collection."
        ),
        client_ip="127.0.0.1",
        idempotency_key="p6-status-idem-001",
    )
    assert t_in_prog.version == 2
    assert t_in_prog.status == TaskStatus.IN_PROGRESS

    # Replay same status idempotency key succeeds without incrementing version
    t_in_prog_dup = task_svc.update_task_status(
        actor=emp_eng,
        task_id=t_created.id,
        payload=OperationalTaskStatusUpdateRequest(
            status=TaskStatus.IN_PROGRESS, expected_version=1, note="Started collection."
        ),
        client_ip="127.0.0.1",
        idempotency_key="p6-status-idem-001",
    )
    assert t_in_prog_dup.version == 2

    with pytest.raises(ForbiddenError) as exc_emp_ho:
        task_svc.handoff_task(
            actor=emp_eng,
            task_id=t_created.id,
            payload=OperationalTaskHandoffRequest(
                target_department_id=seeded_world.dept_fin.id,
                expected_version=2,
                reason="Employees cannot hand off",
            ),
            client_ip="127.0.0.1",
        )
    assert exc_emp_ho.value.error_code == "INSUFFICIENT_ROLE"

    # 4. Concurrent optimistic-lock race on status update (expected_version=2)
    def _race_update(idx: int) -> str:
        try:
            task_svc.update_task_status(
                actor=mgr_eng,
                task_id=t_created.id,
                payload=OperationalTaskStatusUpdateRequest(
                    status=TaskStatus.BLOCKED,
                    expected_version=2,
                    note=f"Race update {idx}",
                ),
                client_ip="127.0.0.1",
                idempotency_key=f"p6-race-status-00{idx}",
            )
            return "OK"
        except ConflictError as exc:
            return exc.error_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(_race_update, (1, 2)))
    assert sorted(outcomes) == ["OK", "VERSION_CONFLICT"]

    # 5. Cross-department handoff ENG -> FIN (version 3 -> 4)
    # Manager cannot target a specific user in another dept, but can route to FIN dept queue
    with pytest.raises(ForbiddenError):
        task_svc.handoff_task(
            actor=mgr_eng,
            task_id=t_created.id,
            payload=OperationalTaskHandoffRequest(
                target_department_id=seeded_world.dept_fin.id,
                assigned_user_id=seeded_world.employee_fin.id,
                expected_version=3,
                reason="Direct cross-dept user assign disallowed for dept_manager",
            ),
            client_ip="127.0.0.1",
        )

    t_handed = task_svc.handoff_task(
        actor=mgr_eng,
        task_id=t_created.id,
        payload=OperationalTaskHandoffRequest(
            target_department_id=seeded_world.dept_fin.id,
            assigned_role=Role.FINANCE_OFFICER,
            expected_version=3,
            reason="Finance compliance verification required.",
        ),
        client_ip="127.0.0.1",
        idempotency_key="p6-handoff-idem-001",
    )
    assert t_handed.version == 4
    assert t_handed.origin_department_id == seeded_world.dept_eng.id
    assert t_handed.assigned_department_id == seeded_world.dept_fin.id
    assert t_handed.assigned_role == Role.FINANCE_OFFICER.value
    assert t_handed.assigned_user_id is None

    # Finance manager can now assign inside FIN department (version 4 -> 5)
    t_assigned = task_svc.assign_task(
        actor=mgr_fin,
        task_id=t_created.id,
        payload=OperationalTaskAssignRequest(
            assigned_user_id=seeded_world.finance.id,
            assigned_role=Role.FINANCE_OFFICER,
            expected_version=4,
            note="Assigned to finance officer for sign-off.",
        ),
        client_ip="127.0.0.1",
        idempotency_key="p6-assign-idem-001",
    )
    assert t_assigned.version == 5
    assert t_assigned.assigned_user_id == seeded_world.finance.id

    # Finance officer completes the task (version 5 -> 6) -> overdue becomes False
    t_done = task_svc.update_task_status(
        actor=fin_officer,
        task_id=t_created.id,
        payload=OperationalTaskStatusUpdateRequest(
            status=TaskStatus.COMPLETED, expected_version=5, note="Certificates verified."
        ),
        client_ip="127.0.0.1",
        idempotency_key="p6-complete-idem-001",
    )
    assert t_done.version == 6
    assert t_done.status == TaskStatus.COMPLETED
    assert t_done.resolution_code == TaskResolutionCode.MANUAL_COMPLETED
    assert t_done.completed_at is not None
    assert t_done.completed_by_user_id == seeded_world.finance.id
    assert t_done.is_overdue is False

    # Terminal transition rejected
    with pytest.raises(ConflictError) as exc_term:
        task_svc.update_task_status(
            actor=fin_officer,
            task_id=t_created.id,
            payload=OperationalTaskStatusUpdateRequest(
                status=TaskStatus.OPEN, expected_version=6
            ),
            client_ip="127.0.0.1",
        )
    assert exc_term.value.error_code == "INVALID_TASK_TRANSITION"

    # 6. Notification deduplication: service-level idempotency AND DB unique index enforcement
    with container.session_factory() as db:
        events = task_svc.list_task_events(db, actor=mgr_eng, task_id=t_created.id)
        assert [e.event_type for e in events] == [
            TaskEventType.TASK_CREATED,
            TaskEventType.STATUS_CHANGED,
            TaskEventType.STATUS_CHANGED,
            TaskEventType.HANDED_OFF,
            TaskEventType.ASSIGNED,
            TaskEventType.COMPLETED,
        ]
        assert all(e.audit_log_id is not None for e in events)
        first_ev_id = events[0].id

    dedup_key = f"custom-dedup:{t_created.id}:ping"

    def _dedup_tx(tx_db: Session) -> int:
        first = NotificationService.create_in_tx(
            tx_db,
            recipient_user_ids=(seeded_world.employee_eng.id, seeded_world.employee_eng.id),
            source_domain=NotificationSourceDomain.OPERATIONAL_TASK,
            task_id=t_created.id,
            task_event_id=first_ev_id,
            dedup_key=dedup_key,
            notification_type="TASK_PING",
            title="Ping once",
            body_safe="Single notification only.",
            now=datetime.now(UTC),
        )
        tx_db.flush()
        second = NotificationService.create_in_tx(
            tx_db,
            recipient_user_ids=(seeded_world.employee_eng.id,),
            source_domain=NotificationSourceDomain.OPERATIONAL_TASK,
            task_id=t_created.id,
            task_event_id=first_ev_id,
            dedup_key=dedup_key,
            notification_type="TASK_PING",
            title="Ping duplicate",
            body_safe="Must be skipped.",
            now=datetime.now(UTC),
        )
        tx_db.flush()
        return len(first) + len(second)

    assert run_locked_write_transaction(container.engine, _dedup_tx) == 1

    # Raw DB duplicate insert with same (recipient_user_id, dedup_key) hits unique index
    def _raw_dup_notif(tx_db: Session) -> None:
        tx_db.add(
            Notification(
                recipient_user_id=seeded_world.employee_eng.id,
                source_domain=NotificationSourceDomain.OPERATIONAL_TASK.value,
                request_id=None,
                event_id=None,
                task_id=t_created.id,
                task_event_id=first_ev_id,
                dedup_key=dedup_key,
                notification_type="TASK_PING",
                title="Raw duplicate",
                body_safe="Should fail DB constraint.",
                is_read=False,
                created_at=datetime.now(UTC),
            )
        )
        tx_db.flush()

    with pytest.raises(IntegrityError):
        run_locked_write_transaction(container.engine, _raw_dup_notif)

    # 7. DB immutability triggers prevent UPDATE/DELETE on operational_task_events
    with container.engine.begin() as conn, pytest.raises((DatabaseError, IntegrityError)):
        conn.execute(text("UPDATE operational_task_events SET note_safe = 'forged'"))
    with container.engine.begin() as conn, pytest.raises((DatabaseError, IntegrityError)):
        conn.execute(text("DELETE FROM operational_task_events"))

    # 8. Every OperationalTaskEvent links to a real audit_log and full audit chain is valid
    with container.session_factory() as db:
        orphan_events = db.execute(
            select(func.count(OperationalTaskEvent.id)).where(
                OperationalTaskEvent.audit_log_id.is_(None)
            )
        ).scalar_one()
        assert orphan_events == 0
        verify = AuditService.verify_chain(db)
        assert verify.valid is True
        assert verify.checked_count > 0
