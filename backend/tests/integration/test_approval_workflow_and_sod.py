"""End-to-end integration tests for Phase 4 approval workflows, SoD, versioning, and RBAC."""

from __future__ import annotations

import io
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.core.database import create_session_factory, run_locked_write_transaction
from app.models.approval import ApprovalDecision, ApprovalWorkflow
from app.models.audit import AuditLog
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import NameObject, TextStringObject
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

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


def _setup_budget_and_vendor(
    client: TestClient,
    world: SeededTestWorld,
    *,
    budget_amount: str = "300000.00",
    vendor_status: str = "APPROVED",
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
            "status": vendor_status,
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
    title: str = "Cluster Compute Nodes",
    category: str = "IT_EQUIPMENT",
) -> dict[str, object]:
    year, quarter, _ = _period()
    r_pr = client.post(
        "/api/v1/requests",
        headers=_auth(token),
        json={
            "title": title,
            "description": "Enterprise procurement request for Phase 4 workflow test.",
            "category": category,
            "currency": "TRY",
            "declared_amount": amount,
            "vendor_id": vendor_id,
            "fiscal_year": year,
            "fiscal_quarter": quarter,
            "items": [
                {
                    "description": "Approved Hardware Item",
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
    future = (datetime.now(UTC).date() + timedelta(days=30)).isoformat()
    for i in range(quote_count):
        r_doc = client.post(
            f"/api/v1/requests/{pr_id}/documents",
            headers=_auth(token),
            files={
                "file": (
                    f"quote_{i}_{uuid.uuid4().hex[:4]}.pdf",
                    _clean_pdf(f"{pr_id}-q-{i}"),
                    "application/pdf",
                )
            },
            data={
                "doc_type": "QUOTE",
                "document_number": f"Q-{i + 1}-{uuid.uuid4().hex[:4]}",
                "document_amount": amount,
                "document_currency": "TRY",
                "valid_until": future,
            },
        )
        assert r_doc.status_code == 201, r_doc.text

    latest = client.get(f"/api/v1/requests/{pr_id}", headers=_auth(token))
    assert latest.status_code == 200
    return dict(latest.json())


def test_five_to_eight_version_progression_three_step_approval_and_idempotency(
    client: TestClient,
    seeded_world: SeededTestWorld,
) -> None:
    budget_id, vendor_id = _setup_budget_and_vendor(
        client, seeded_world, budget_amount="200000.00"
    )
    emp_tok, _ = login_as(client, seeded_world.employee_eng.email)
    mgr_tok, _ = login_as(client, seeded_world.manager_eng.email)
    proc_tok, _ = login_as(client, seeded_world.procurement.email)
    fin_tok, _ = login_as(client, seeded_world.finance.email)
    admin_tok, _ = login_as(client, seeded_world.admin.email)

    # 1. Create request (v1) + upload 3 valid quotes (v2, v3, v4) -> exact v4 pre-submit
    pr = _create_req_with_quotes(
        client,
        emp_tok,
        amount="120000.00",
        vendor_id=vendor_id,
        quote_count=3,
    )
    pr_id = str(pr["id"])
    assert pr["version"] == 4

    # Submit with expected_version=4 -> transitions to IN_REVIEW at exact version 5
    r_sub = client.post(
        f"/api/v1/requests/{pr_id}/submit",
        headers={**_auth(emp_tok), "Idempotency-Key": "sub-req-v5-key"},
        json={"expected_version": 4},
    )
    assert r_sub.status_code == 200, r_sub.text
    sub = r_sub.json()
    wf = sub["workflow"]
    assert sub["status"] == "IN_REVIEW"
    assert sub["version"] == 5
    assert wf["request_version_at_submit"] == 5
    assert wf["current_request_version"] == 5
    assert [s["required_role"] for s in wf["steps"]] == [
        "department_manager",
        "procurement_officer",
        "finance_officer",
    ]

    # Check RuleEvaluation.request_version == 5
    evals = client.get(f"/api/v1/requests/{pr_id}/evaluations", headers=_auth(emp_tok)).json()
    assert evals[0]["id"] == wf["evaluation_id"]
    assert evals[0]["request_version"] == 5

    # Idempotent submit replay returns same workflow cleanly
    r_sub_rep = client.post(
        f"/api/v1/requests/{pr_id}/submit",
        headers={**_auth(emp_tok), "Idempotency-Key": "sub-req-v5-key"},
        json={"expected_version": 4},
    )
    assert r_sub_rep.status_code == 200
    assert r_sub_rep.json()["workflow"]["id"] == wf["id"]

    step1_id = wf["steps"][0]["id"]
    step2_id = wf["steps"][1]["id"]
    step3_id = wf["steps"][2]["id"]

    # 2. Step 1 (department_manager) approves with expected_request_version=5 -> v6
    r_d1 = client.post(
        f"/api/v1/approvals/steps/{step1_id}/decide",
        headers=_auth(mgr_tok),
        json={
            "decision": "APPROVE",
            "reason": "Department manager confirms technical need.",
            "expected_request_version": 5,
        },
    )
    assert r_d1.status_code == 200, r_d1.text
    d1 = r_d1.json()
    assert d1["request_status"] == "IN_REVIEW"
    assert d1["previous_request_version"] == 5
    assert d1["new_request_version"] == 6
    assert d1["workflow_current_request_version"] == 6
    assert d1["reservation_status"] == "NONE"
    assert d1["decision"]["request_version"] == 5

    # Budget is NOT reserved on intermediate Step 1
    b_mid1 = client.get(f"/api/v1/budgets/{budget_id}", headers=_auth(fin_tok)).json()
    assert b_mid1["committed_amount"] == "0.00"

    # 5a. Attempt Step 2 with stale version 5 -> 409 VERSION_CONFLICT
    r_stale = client.post(
        f"/api/v1/approvals/steps/{step2_id}/decide",
        headers=_auth(proc_tok),
        json={
            "decision": "APPROVE",
            "reason": "Stale version must fail cleanly.",
            "expected_request_version": 5,
        },
    )
    assert r_stale.status_code == 409
    assert r_stale.json()["error"]["code"] == "VERSION_CONFLICT"

    # 3. Step 2 (procurement_officer) approves with expected_request_version=6 -> v7
    r_d2 = client.post(
        f"/api/v1/approvals/steps/{step2_id}/decide",
        headers=_auth(proc_tok),
        json={
            "decision": "APPROVE",
            "reason": "Vendor quotes verified against procurement tiers.",
            "expected_request_version": 6,
        },
    )
    assert r_d2.status_code == 200, r_d2.text
    d2 = r_d2.json()
    assert d2["request_status"] == "IN_REVIEW"
    assert d2["previous_request_version"] == 6
    assert d2["new_request_version"] == 7
    assert d2["workflow_current_request_version"] == 7
    assert d2["reservation_status"] == "NONE"
    assert d2["decision"]["request_version"] == 6

    # Budget STILL untouched after Step 2
    b_mid2 = client.get(f"/api/v1/budgets/{budget_id}", headers=_auth(fin_tok)).json()
    assert b_mid2["committed_amount"] == "0.00"

    # 4. Step 3 (finance_officer, final step) approves with version=7 -> v8 + reserves budget
    r_d3 = client.post(
        f"/api/v1/approvals/steps/{step3_id}/decide",
        headers={**_auth(fin_tok), "Idempotency-Key": "final-approve-idem-001"},
        json={
            "decision": "APPROVE",
            "reason": "Final finance approval with Q budget commitment.",
            "expected_request_version": 7,
        },
    )
    assert r_d3.status_code == 200, r_d3.text
    d3 = r_d3.json()
    assert d3["request_status"] == "APPROVED"
    assert d3["previous_request_version"] == 7
    assert d3["new_request_version"] == 8
    assert d3["workflow_status"] == "APPROVED"
    assert d3["workflow_current_request_version"] == 8
    assert d3["reservation_status"] == "COMMITTED"
    assert d3["reserved_amount"] == "120000.00"
    assert d3["decision"]["request_version"] == 7

    # Budget atomically committed
    b_final = client.get(f"/api/v1/budgets/{budget_id}", headers=_auth(fin_tok)).json()
    assert b_final["committed_amount"] == "120000.00"
    assert b_final["available_amount"] == "80000.00"
    assert b_final["version"] == 2

    # 5b. Stale version 5 decision after completion -> 409 VERSION_CONFLICT
    r_stale_after = client.post(
        f"/api/v1/approvals/steps/{step3_id}/decide",
        headers=_auth(fin_tok),
        json={
            "decision": "APPROVE",
            "reason": "Old version 5 replay must fail.",
            "expected_request_version": 5,
        },
    )
    assert r_stale_after.status_code == 409
    assert r_stale_after.json()["error"]["code"] == "VERSION_CONFLICT"

    # 6. Idempotent replay on Step 3 does NOT double-reserve budget
    r_idem_ok = client.post(
        f"/api/v1/approvals/steps/{step3_id}/decide",
        headers={**_auth(fin_tok), "Idempotency-Key": "final-approve-idem-001"},
        json={
            "decision": "APPROVE",
            "reason": "Final finance approval with Q budget commitment.",
            "expected_request_version": 7,
        },
    )
    assert r_idem_ok.status_code == 200
    assert (
        client.get(f"/api/v1/budgets/{budget_id}", headers=_auth(fin_tok)).json()[
            "committed_amount"
        ]
        == "120000.00"
    )

    # Mismatched payload with same Idempotency-Key -> 409 IDEMPOTENCY_KEY_CONFLICT
    r_idem_bad = client.post(
        f"/api/v1/approvals/steps/{step3_id}/decide",
        headers={**_auth(fin_tok), "Idempotency-Key": "final-approve-idem-001"},
        json={
            "decision": "REJECT",
            "reason": "Changed mind with reused idempotency key.",
            "expected_request_version": 7,
        },
    )
    assert r_idem_bad.status_code == 409
    assert r_idem_bad.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"

    # Verify history projection per role: employee hides budget, admin hides reason & budget
    hist_emp = client.get(f"/api/v1/requests/{pr_id}/approvals", headers=_auth(emp_tok)).json()
    assert hist_emp["version"] == 8
    assert hist_emp["workflows"][0]["request_version_at_submit"] == 5
    assert hist_emp["workflows"][0]["current_request_version"] == 8
    assert hist_emp["workflows"][0]["reserved_amount"] is None
    assert hist_emp["workflows"][0]["decisions"][2]["budget_reserved_amount"] is None

    hist_admin = client.get(
        f"/api/v1/requests/{pr_id}/approvals", headers=_auth(admin_tok)
    ).json()
    assert hist_admin["workflows"][0]["decisions"][0]["reason"] is None
    assert hist_admin["workflows"][0]["decisions"][0]["summary_only"] is True
    assert hist_admin["workflows"][0]["reserved_amount"] is None

    assert client.get("/api/v1/audit/verify", headers=_auth(admin_tok)).json()["valid"] is True


def test_single_step_approval_revision_cycle_rejection_and_cancellation(
    client: TestClient,
    seeded_world: SeededTestWorld,
) -> None:
    budget_id, vendor_id = _setup_budget_and_vendor(
        client, seeded_world, budget_amount="150000.00"
    )
    emp_eng_tok, _ = login_as(client, seeded_world.employee_eng.email)
    emp_fin_tok, _ = login_as(client, seeded_world.employee_fin.email)
    mgr_eng_tok, _ = login_as(client, seeded_world.manager_eng.email)
    proc_tok, _ = login_as(client, seeded_world.procurement.email)
    fin_tok, _ = login_as(client, seeded_world.finance.email)
    admin_tok, _ = login_as(client, seeded_world.admin.email)

    # A) Single-step (<= 25,000 TRY, LOW risk) end-to-end approval + finance cancellation
    pr1 = _create_req_with_quotes(
        client,
        emp_eng_tok,
        amount="10000.00",
        vendor_id=vendor_id,
        quote_count=1,
        title="Single Step Printer Lease",
    )
    sub1 = client.post(
        f"/api/v1/requests/{pr1['id']}/submit",
        headers=_auth(emp_eng_tok),
        json={"expected_version": pr1["version"]},
    )
    assert sub1.status_code == 200
    steps1 = sub1.json()["workflow"]["steps"]
    assert len(steps1) == 1
    assert steps1[0]["required_role"] == "department_manager"
    assert steps1[0]["is_final_step"] is True

    dec1 = client.post(
        f"/api/v1/approvals/steps/{steps1[0]['id']}/decide",
        headers=_auth(mgr_eng_tok),
        json={
            "decision": "APPROVE",
            "reason": "Single-step department approval within tier 1.",
            "expected_request_version": sub1.json()["version"],
        },
    )
    assert dec1.status_code == 200
    assert dec1.json()["request_status"] == "APPROVED"
    assert dec1.json()["reservation_status"] == "COMMITTED"
    assert dec1.json()["reserved_amount"] == "10000.00"

    # Only finance_officer may release committed budget via cancel-approved
    assert (
        client.post(
            f"/api/v1/requests/{pr1['id']}/cancel-approved",
            headers=_auth(emp_eng_tok),
            json={
                "expected_version": dec1.json()["new_request_version"],
                "reason": "Owner cannot directly cancel after budget commit.",
            },
        ).status_code
        == 403
    )
    r_rel = client.post(
        f"/api/v1/requests/{pr1['id']}/cancel-approved",
        headers={**_auth(fin_tok), "Idempotency-Key": "release-bgt-001"},
        json={
            "expected_version": dec1.json()["new_request_version"],
            "reason": "Vendor cancelled contract before PO issuance.",
        },
    )
    assert r_rel.status_code == 200
    assert r_rel.json()["status"] == "CANCELLED"
    # Idempotent replay on cancel-approved succeeds without negative committed_amount
    assert (
        client.post(
            f"/api/v1/requests/{pr1['id']}/cancel-approved",
            headers={**_auth(fin_tok), "Idempotency-Key": "release-bgt-001"},
            json={
                "expected_version": dec1.json()["new_request_version"],
                "reason": "Vendor cancelled contract before PO issuance.",
            },
        ).status_code
        == 200
    )
    assert (
        client.get(f"/api/v1/budgets/{budget_id}", headers=_auth(fin_tok)).json()[
            "committed_amount"
        ]
        == "0.00"
    )

    # B) REQUEST_REVISION invalidates Step 1 approval, freezes archived wf#1, opens cycle 2
    pr2 = _create_req_with_quotes(
        client,
        emp_eng_tok,
        amount="40000.00",
        vendor_id=vendor_id,
        quote_count=2,
        title="Mid Tier Switch Upgrade",
    )
    sub2 = client.post(
        f"/api/v1/requests/{pr2['id']}/submit",
        headers=_auth(emp_eng_tok),
        json={"expected_version": pr2["version"]},
    ).json()
    wf1_id = uuid.UUID(sub2["workflow"]["id"])
    wf1_ver_before_rev = sub2["version"]

    # Step 1 approves
    d_step1 = client.post(
        f"/api/v1/approvals/steps/{sub2['workflow']['steps'][0]['id']}/decide",
        headers=_auth(mgr_eng_tok),
        json={
            "decision": "APPROVE",
            "reason": "Manager approves cycle 1.",
            "expected_request_version": wf1_ver_before_rev,
        },
    ).json()

    # Step 2 (procurement) requests revision -> NEEDS_REVISION
    d_rev = client.post(
        f"/api/v1/approvals/steps/{sub2['workflow']['steps'][1]['id']}/decide",
        headers=_auth(proc_tok),
        json={
            "decision": "REQUEST_REVISION",
            "reason": "Clarify rack warranty SLA terms on quote 2.",
            "expected_request_version": d_step1["new_request_version"],
        },
    ).json()
    assert d_rev["request_status"] == "NEEDS_REVISION"
    assert d_rev["workflow_status"] == "REVISION_REQUESTED"
    frozen_wf1_version = d_rev["workflow_current_request_version"]

    # Check requester receives notification & another employee gets 403 marking it read
    notifs = client.get("/api/v1/notifications?unread_only=true", headers=_auth(emp_eng_tok)).json()
    rev_notif = next(n for n in notifs if n["notification_type"] == "REVISION_REQUESTED")
    assert "Clarify rack warranty" in rev_notif["body_safe"]
    assert (
        client.post(
            f"/api/v1/notifications/{rev_notif['id']}/read", headers=_auth(emp_fin_tok)
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/notifications/{rev_notif['id']}/read", headers=_auth(emp_eng_tok)
        ).json()["is_read"]
        is True
    )

    # Owner edits request in NEEDS_REVISION; archived wf#1.current_request_version MUST NOT change
    r_edit_rev = client.patch(
        f"/api/v1/requests/{pr2['id']}",
        headers=_auth(emp_eng_tok),
        json={
            "expected_version": d_rev["new_request_version"],
            "title": "Mid Tier Switch Upgrade + 5yr SLA",
            "description": "Updated specification with 5-year NBD hardware warranty.",
            "category": "IT_EQUIPMENT",
            "currency": "TRY",
            "declared_amount": "40000.00",
            "vendor_id": vendor_id,
            "fiscal_year": pr2["fiscal_year"],
            "fiscal_quarter": pr2["fiscal_quarter"],
            "items": [
                {
                    "description": "Managed L3 Switch + SLA",
                    "quantity": "1.0000",
                    "unit": "lot",
                    "unit_price": "40000.00",
                    "tax_rate": "0.0000",
                }
            ],
        },
    )
    assert r_edit_rev.status_code == 200
    assert r_edit_rev.json()["status"] == "NEEDS_REVISION"

    sf = create_session_factory(client.app.state.container.engine)
    with sf() as db:
        wf1_row = db.execute(
            select(ApprovalWorkflow).where(ApprovalWorkflow.id == wf1_id)
        ).scalar_one()
        assert wf1_row.current_request_version == frozen_wf1_version
        assert all(s.status in {"INVALIDATED", "REVISION_REQUESTED"} for s in wf1_row.steps)
        assert len(wf1_row.decisions) == 2

    # Re-submit starts cycle 2 with fresh PENDING Step 1 (prior manager approval was invalidated!)
    sub_c2 = client.post(
        f"/api/v1/requests/{pr2['id']}/submit",
        headers=_auth(emp_eng_tok),
        json={"expected_version": r_edit_rev.json()["version"]},
    ).json()
    assert sub_c2["workflow"]["cycle_no"] == 2
    assert sub_c2["workflow"]["steps"][0]["status"] == "PENDING"
    assert sub_c2["workflow"]["steps"][1]["status"] == "WAITING"

    # Owner pre-approval cancel during IN_REVIEW leaves budget at 0.00
    assert (
        client.post(
            f"/api/v1/requests/{pr2['id']}/cancel",
            headers=_auth(emp_eng_tok),
            json={
                "expected_version": sub_c2["version"],
                "reason": "Department postponed network refresh until Q4.",
            },
        ).status_code
        == 200
    )
    assert (
        client.get(f"/api/v1/budgets/{budget_id}", headers=_auth(fin_tok)).json()[
            "committed_amount"
        ]
        == "0.00"
    )

    # C) REJECTED is terminal and cannot be re-submitted or edited
    pr3 = _create_req_with_quotes(
        client,
        emp_eng_tok,
        amount="8000.00",
        vendor_id=vendor_id,
        quote_count=1,
        title="Rejected Printer Request",
    )
    sub3 = client.post(
        f"/api/v1/requests/{pr3['id']}/submit",
        headers=_auth(emp_eng_tok),
        json={"expected_version": pr3["version"]},
    ).json()
    rej = client.post(
        f"/api/v1/approvals/steps/{sub3['workflow']['steps'][0]['id']}/decide",
        headers=_auth(mgr_eng_tok),
        json={
            "decision": "REJECT",
            "reason": "Duplicate hardware already available in ENG lab.",
            "expected_request_version": sub3["version"],
        },
    ).json()
    assert rej["request_status"] == "REJECTED"
    r_resub_rej = client.post(
        f"/api/v1/requests/{pr3['id']}/submit",
        headers=_auth(emp_eng_tok),
        json={"expected_version": rej["new_request_version"]},
    )
    assert r_resub_rej.status_code == 409
    assert r_resub_rej.json()["error"]["code"] == "REQUEST_TERMINAL"

    assert client.get("/api/v1/audit/verify", headers=_auth(admin_tok)).json()["valid"] is True


def test_sod_role_change_bypass_rbac_idor_origin_and_blocked_submit(
    client: TestClient,
    seeded_world: SeededTestWorld,
) -> None:
    _budget_id, vendor_id = _setup_budget_and_vendor(
        client, seeded_world, budget_amount="200000.00"
    )
    emp_eng_tok, _ = login_as(client, seeded_world.employee_eng.email)
    mgr_eng_tok, _ = login_as(client, seeded_world.manager_eng.email)
    mgr_fin_tok, _ = login_as(client, seeded_world.manager_fin.email)
    proc_tok, _ = login_as(client, seeded_world.procurement.email)
    admin_tok, _ = login_as(client, seeded_world.admin.email)

    # 1. Blocked request (0 quotes -> R005 BLOCKING) fails submit cleanly with rollback
    pr_blocked = _create_req_with_quotes(
        client,
        emp_eng_tok,
        amount="12000.00",
        vendor_id=vendor_id,
        quote_count=0,
        title="Missing Quote Request",
    )
    r_sub_blk = client.post(
        f"/api/v1/requests/{pr_blocked['id']}/submit",
        headers=_auth(emp_eng_tok),
        json={"expected_version": pr_blocked["version"]},
    )
    assert r_sub_blk.status_code == 409
    assert r_sub_blk.json()["error"]["code"] == "BLOCKING_FINDINGS_PRESENT"
    assert (
        client.get(f"/api/v1/requests/{pr_blocked['id']}", headers=_auth(emp_eng_tok)).json()[
            "status"
        ]
        == "DRAFT"
    )

    # 2. Self-approval blocked even when requester holds the exact matching approver role
    year, quarter, _ = _period()
    fin_tok, _ = login_as(client, seeded_world.finance.email)
    assert (
        client.post(
            "/api/v1/budgets",
            headers=_auth(fin_tok),
            json={
                "department_id": str(seeded_world.dept_proc.id),
                "fiscal_year": year,
                "fiscal_quarter": quarter,
                "category": "IT_EQUIPMENT",
                "currency": "TRY",
                "allocated_amount": "200000.00",
            },
        ).status_code
        == 201
    )
    assert (
        client.post(
            "/api/v1/users",
            headers=_auth(admin_tok),
            json={
                "email": "mgr.proc@corp-test.example",
                "full_name": "Proc Dept Mgr",
                "password": seeded_world.password,
                "role": "department_manager",
                "department_id": str(seeded_world.dept_proc.id),
            },
        ).status_code
        == 201
    )
    assert (
        client.post(
            "/api/v1/users",
            headers=_auth(admin_tok),
            json={
                "email": "proc2@corp-test.example",
                "full_name": "Backup Proc Officer",
                "password": seeded_world.password,
                "role": "procurement_officer",
                "department_id": str(seeded_world.dept_proc.id),
            },
        ).status_code
        == 201
    )
    mgr_proc_tok, _ = login_as(client, "mgr.proc@corp-test.example", seeded_world.password)
    pr_proc = _create_req_with_quotes(
        client,
        proc_tok,
        amount="45000.00",
        vendor_id=vendor_id,
        quote_count=2,
        title="Procurement Officer Self-Check",
    )
    r_sub_proc = client.post(
        f"/api/v1/requests/{pr_proc['id']}/submit",
        headers=_auth(proc_tok),
        json={"expected_version": pr_proc["version"]},
    )
    assert r_sub_proc.status_code == 200, r_sub_proc.text
    sub_proc = r_sub_proc.json()
    d_mgr_proc = client.post(
        f"/api/v1/approvals/steps/{sub_proc['workflow']['steps'][0]['id']}/decide",
        headers=_auth(mgr_proc_tok),
        json={
            "decision": "APPROVE",
            "reason": "Proc manager approves Step 1.",
            "expected_request_version": sub_proc["version"],
        },
    )
    assert d_mgr_proc.status_code == 200
    r_proc_self = client.post(
        f"/api/v1/approvals/steps/{sub_proc['workflow']['steps'][1]['id']}/decide",
        headers=_auth(proc_tok),
        json={
            "decision": "APPROVE",
            "reason": "Requester with procurement_officer role attempts self-approval.",
            "expected_request_version": d_mgr_proc.json()["new_request_version"],
        },
    )
    assert r_proc_self.status_code == 403
    assert r_proc_self.json()["error"]["code"] == "SOD_VIOLATION"

    # 3. Valid multi-step request for ENG employee -> test RBAC, IDOR, Origin & Cross-Step SoD
    pr = _create_req_with_quotes(
        client,
        emp_eng_tok,
        amount="45000.00",
        vendor_id=vendor_id,
        quote_count=2,
        title="Cross Step SoD Security Test",
    )
    sub = client.post(
        f"/api/v1/requests/{pr['id']}/submit",
        headers=_auth(emp_eng_tok),
        json={"expected_version": pr["version"]},
    ).json()
    step1_id = sub["workflow"]["steps"][0]["id"]
    step2_id = sub["workflow"]["steps"][1]["id"]
    wf_id = sub["workflow"]["id"]

    # Self-approval attempt by requester
    r_self = client.post(
        f"/api/v1/approvals/steps/{step1_id}/decide",
        headers=_auth(emp_eng_tok),
        json={
            "decision": "APPROVE",
            "reason": "Self approval must fail SoD.",
            "expected_request_version": sub["version"],
        },
    )
    assert r_self.status_code == 403
    assert r_self.json()["error"]["code"] == "SOD_VIOLATION"

    # system_admin barred from pending queue, decision, and submit
    assert client.get("/api/v1/approvals/pending", headers=_auth(admin_tok)).status_code == 403
    assert client.get("/api/v1/approvals/pending", headers=_auth(emp_eng_tok)).status_code == 403
    r_admin_dec = client.post(
        f"/api/v1/approvals/steps/{step1_id}/decide",
        headers=_auth(admin_tok),
        json={
            "decision": "APPROVE",
            "reason": "Admin must be banned from approval.",
            "expected_request_version": sub["version"],
        },
    )
    assert r_admin_dec.status_code == 403
    assert r_admin_dec.json()["error"]["code"] == "ADMIN_APPROVAL_PROHIBITED"

    # Other department manager cannot see ENG item in inbox or decide it (SCOPE_FORBIDDEN)
    assert all(
        item["request_id"] != pr["id"]
        for item in client.get("/api/v1/approvals/pending", headers=_auth(mgr_fin_tok)).json()
    )
    r_other_mgr = client.post(
        f"/api/v1/approvals/steps/{step1_id}/decide",
        headers=_auth(mgr_fin_tok),
        json={
            "decision": "APPROVE",
            "reason": "Cross department approval must fail.",
            "expected_request_version": sub["version"],
        },
    )
    assert r_other_mgr.status_code == 403
    assert r_other_mgr.json()["error"]["code"] == "SCOPE_FORBIDDEN"

    # Untrusted Origin & invalid Content-Type blocked on FAZ 4 mutations
    assert (
        client.post(
            f"/api/v1/approvals/steps/{step1_id}/decide",
            headers={**_auth(mgr_eng_tok), "Origin": "https://attacker.example"},
            json={
                "decision": "APPROVE",
                "reason": "Bad origin check",
                "expected_request_version": sub["version"],
            },
        ).status_code
        == 403
    )

    # mgr_eng legitimately sees & approves Step 1
    assert any(
        item["request_id"] == pr["id"]
        for item in client.get("/api/v1/approvals/pending", headers=_auth(mgr_eng_tok)).json()
    )
    r_step1_ok = client.post(
        f"/api/v1/approvals/steps/{step1_id}/decide",
        headers=_auth(mgr_eng_tok),
        json={
            "decision": "APPROVE",
            "reason": "Step 1 approved by ENG manager.",
            "expected_request_version": sub["version"],
        },
    )
    assert r_step1_ok.status_code == 200
    v_after_step1 = r_step1_ok.json()["new_request_version"]

    # Cross-step SoD bypass attempt: system_admin changes mgr_eng -> procurement_officer
    r_role_chg = client.patch(
        f"/api/v1/users/{seeded_world.manager_eng.id}/role",
        headers=_auth(admin_tok),
        json={
            "role": "procurement_officer",
            "reason": "Testing cross-step SoD role transition",
        },
    )
    assert r_role_chg.status_code == 200
    # Old JWT immediately revoked (401 TOKEN_REVOKED)
    assert (
        client.get("/api/v1/approvals/pending", headers=_auth(mgr_eng_tok)).status_code == 401
    )

    # Re-login as newly promoted procurement_officer (same actor.id!)
    promoted_tok, _ = login_as(client, seeded_world.manager_eng.email)
    # Inbox hides already-decided workflow, and direct decide -> 403 SOD_DUPLICATE_APPROVER
    assert all(
        item["workflow_id"] != wf_id
        for item in client.get("/api/v1/approvals/pending", headers=_auth(promoted_tok)).json()
    )
    r_bypass = client.post(
        f"/api/v1/approvals/steps/{step2_id}/decide",
        headers=_auth(promoted_tok),
        json={
            "decision": "APPROVE",
            "reason": "Cross step SoD role change attempt must fail.",
            "expected_request_version": v_after_step1,
        },
    )
    assert r_bypass.status_code == 403
    assert r_bypass.json()["error"]["code"] == "SOD_DUPLICATE_APPROVER"

    # Verify DB-level constraint uq_approval_decisions_workflow_actor also physically blocks it
    engine = client.app.state.container.engine
    with pytest.raises(IntegrityError):
        run_locked_write_transaction(
            engine,
            lambda tx_db: tx_db.add(
                ApprovalDecision(
                    workflow_id=uuid.UUID(wf_id),
                    step_id=uuid.UUID(step2_id),
                    request_id=uuid.UUID(str(pr["id"])),
                    evaluation_id=uuid.UUID(sub["workflow"]["evaluation_id"]),
                    decided_by=seeded_world.manager_eng.id,
                    actor_role_at_decision="procurement_officer",
                    decision="APPROVE",
                    reason="Raw DB SoD bypass check",
                    request_version=v_after_step1,
                    payload_hash="f" * 64,
                )
            ),
        )

    assert client.get("/api/v1/audit/verify", headers=_auth(admin_tok)).json()["valid"] is True

    # Confirm AUTHZ_DENIED recorded security denials without losing audit logs after rollbacks
    sf = create_session_factory(engine)
    with sf() as db:
        denied = db.execute(
            select(func.count(AuditLog.id)).where(AuditLog.event_type == "AUTHZ_DENIED")
        ).scalar_one()
        assert denied >= 6


def test_cancel_request_idempotency_conflicts_and_filters(
    client: TestClient,
    seeded_world: SeededTestWorld,
) -> None:
    _bgt_id, vendor_id = _setup_budget_and_vendor(
        client, seeded_world, budget_amount="150000.00"
    )
    emp_tok, _ = login_as(client, seeded_world.employee_eng.email)
    mgr_tok, _ = login_as(client, seeded_world.manager_eng.email)

    pr = _create_req_with_quotes(
        client,
        emp_tok,
        amount="15000.00",
        vendor_id=vendor_id,
        quote_count=1,
        title="Cancelled Workstation Order",
    )
    pr_id = str(pr["id"])
    r_sub = client.post(
        f"/api/v1/requests/{pr_id}/submit",
        headers=_auth(emp_tok),
        json={"expected_version": int(str(pr["version"]))},
    )
    assert r_sub.status_code == 200
    v_review = r_sub.json()["version"]

    missing_id = uuid.uuid4()
    fin_tok, _ = login_as(client, seeded_world.finance.email)
    # Blind anti-enumeration: employee gets 403 on unknown ID, global reader gets 404
    assert client.get(f"/api/v1/requests/{missing_id}", headers=_auth(emp_tok)).status_code == 403
    assert client.get(f"/api/v1/requests/{missing_id}", headers=_auth(fin_tok)).status_code == 404
    r_miss_cancel = client.post(
        f"/api/v1/requests/{missing_id}/cancel",
        headers=_auth(emp_tok),
        json={"expected_version": 1, "reason": "Nonexistent target request"},
    )
    assert r_miss_cancel.status_code == 403

    r_ver_err = client.post(
        f"/api/v1/requests/{pr_id}/cancel",
        headers=_auth(emp_tok),
        json={"expected_version": v_review + 9, "reason": "Stale version attempt"},
    )
    assert r_ver_err.status_code == 409
    assert r_ver_err.json()["error"]["code"] == "VERSION_CONFLICT"

    cancel_headers = {**_auth(emp_tok), "Idempotency-Key": "cancel-idem-1"}
    cancel_body = {"expected_version": v_review, "reason": "Scope changed before decision"}
    r_cancel = client.post(
        f"/api/v1/requests/{pr_id}/cancel",
        headers=cancel_headers,
        json=cancel_body,
    )
    assert r_cancel.status_code == 200
    assert r_cancel.json()["status"] == "CANCELLED"
    assert r_cancel.json()["version"] == v_review + 1

    # Idempotent replay returns same cancelled request cleanly
    r_replay = client.post(
        f"/api/v1/requests/{pr_id}/cancel",
        headers=cancel_headers,
        json=cancel_body,
    )
    assert r_replay.status_code == 200
    assert r_replay.json()["version"] == v_review + 1

    # Reusing the same Idempotency-Key with altered reason -> 409
    r_idem_mismatch = client.post(
        f"/api/v1/requests/{pr_id}/cancel",
        headers=cancel_headers,
        json={"expected_version": v_review, "reason": "Different cancellation justification"},
    )
    assert r_idem_mismatch.status_code == 409
    assert r_idem_mismatch.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"

    # Cross-actor reuse of the same Idempotency-Key -> 403
    r_other_actor = client.post(
        f"/api/v1/requests/{pr_id}/cancel",
        headers={**_auth(mgr_tok), "Idempotency-Key": "cancel-idem-1"},
        json=cancel_body,
    )
    assert r_other_actor.status_code == 403
    assert r_other_actor.json()["error"]["code"] == "SCOPE_FORBIDDEN"

    # Re-cancelling an already CANCELLED request without replay key -> 409
    r_already = client.post(
        f"/api/v1/requests/{pr_id}/cancel",
        headers=_auth(emp_tok),
        json={"expected_version": v_review + 1, "reason": "Duplicate cancellation attempt"},
    )
    assert r_already.status_code == 409
    assert r_already.json()["error"]["code"] == "REQUEST_NOT_EDITABLE"

    r_list_cancelled = client.get("/api/v1/requests?status=CANCELLED", headers=_auth(emp_tok))
    assert r_list_cancelled.status_code == 200
    assert any(row["id"] == pr_id for row in r_list_cancelled.json())

