"""End-to-end integration tests for deterministic evaluation, snapshots, R007 redaction."""

from __future__ import annotations

import io
import json
import uuid
from datetime import UTC, datetime, timedelta

from app.core.database import create_session_factory
from app.models.evaluation import RuleEvaluation
from app.models.procurement import DepartmentBudget
from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfWriter
from sqlalchemy import select

from tests.conftest import SeededTestWorld, login_as


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _mk_pdf(marker: str) -> bytes:
    from pypdf.generic import NameObject, TextStringObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    page[NameObject("/CustomTag")] = TextStringObject(marker)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _mk_png(color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (24, 24), color=color).save(buf, format="PNG")
    return buf.getvalue()


def test_rule_evaluation_snapshots_versioning_and_readonly_budget(
    client: TestClient,
    seeded_world: SeededTestWorld,
) -> None:
    today = datetime.now(UTC).date()
    quarter = ((today.month - 1) // 3) + 1
    expired_date = (today - timedelta(days=5)).isoformat()

    emp_eng_tok, _ = login_as(client, seeded_world.employee_eng.email)
    proc_tok, _ = login_as(client, seeded_world.procurement.email)
    fin_tok, _ = login_as(client, seeded_world.finance.email)
    admin_tok, _ = login_as(client, seeded_world.admin.email)

    # Create ENG IT_EQUIPMENT budget and APPROVED vendor
    r_bgt = client.post(
        "/api/v1/budgets",
        headers=_auth(fin_tok),
        json={
            "department_id": str(seeded_world.dept_eng.id),
            "fiscal_year": today.year,
            "fiscal_quarter": quarter,
            "category": "IT_EQUIPMENT",
            "currency": "TRY",
            "allocated_amount": "120000.00",
        },
    )
    assert r_bgt.status_code == 201
    budget_id = uuid.UUID(r_bgt.json()["id"])

    r_vendor = client.post(
        "/api/v1/vendors",
        headers=_auth(proc_tok),
        json={"name": "Anadolu Hardware", "tax_id": "7778889990", "status": "APPROVED"},
    )
    assert r_vendor.status_code == 201
    vendor_id = r_vendor.json()["id"]

    # Request > 25,000 TRY (30,000 TRY -> requires 2 quotes)
    r_pr = client.post(
        "/api/v1/requests",
        headers=_auth(emp_eng_tok),
        json={
            "title": "ENG Build Cluster Nodes",
            "description": "Compute cluster nodes for CI runners.",
            "category": "IT_EQUIPMENT",
            "currency": "TRY",
            "declared_amount": "30000.00",
            "vendor_id": vendor_id,
            "fiscal_year": today.year,
            "fiscal_quarter": quarter,
            "items": [
                {
                    "description": "Compute Node",
                    "quantity": "2.0000",
                    "unit": "unit",
                    "unit_price": "15000.00",
                    "tax_rate": "0.0000",
                }
            ],
        },
    )
    assert r_pr.status_code == 201
    pr_id = r_pr.json()["id"]

    # Attach 1 expired quote -> version 1 -> 2
    r_doc1 = client.post(
        f"/api/v1/requests/{pr_id}/documents",
        headers=_auth(emp_eng_tok),
        files={"file": ("quote_old.pdf", _mk_pdf("q1"), "application/pdf")},
        data={
            "doc_type": "QUOTE",
            "document_number": "Q-OLD-1",
            "document_amount": "30000.00",
            "document_currency": "TRY",
            "valid_until": expired_date,
        },
    )
    assert r_doc1.status_code == 201

    # Stale expected_version fails cleanly with 409 VERSION_CONFLICT
    r_stale_eval = client.post(
        f"/api/v1/requests/{pr_id}/evaluate",
        headers=_auth(emp_eng_tok),
        json={"expected_version": 1},
    )
    assert r_stale_eval.status_code == 409
    assert r_stale_eval.json()["error"]["code"] == "VERSION_CONFLICT"

    # system_admin cannot evaluate operational requests (403)
    assert (
        client.post(f"/api/v1/requests/{pr_id}/evaluate", headers=_auth(admin_tok)).status_code
        == 403
    )

    # First valid evaluation at version=2 -> fails R005 count (1 < 2 required -> COMPUTED)
    r_eval1 = client.post(
        f"/api/v1/requests/{pr_id}/evaluate",
        headers=_auth(emp_eng_tok),
        json={"expected_version": 2},
    )
    assert r_eval1.status_code == 200, r_eval1.text
    ev1 = r_eval1.json()
    digest1 = ev1["documents_digest"]
    findings_by_code = {f["rule_code"]: f for f in ev1["findings"]}
    assert findings_by_code["R005_QUOTE_COUNT"]["passed"] is False
    assert findings_by_code["R005_QUOTE_COUNT"]["data_source"] == "COMPUTED"
    assert findings_by_code["R003_BUDGET"]["passed"] is True

    # Draft evaluation must NEVER mutate budget committed_amount
    session_factory = create_session_factory(client.app.state.container.engine)
    with session_factory() as db:
        budget_row = db.execute(
            select(DepartmentBudget).where(DepartmentBudget.id == budget_id)
        ).scalar_one()
        assert str(budget_row.committed_amount) == "0.00"
        eval_row = db.execute(
            select(RuleEvaluation).where(RuleEvaluation.id == uuid.UUID(ev1["id"]))
        ).scalar_one()
        snap = json.loads(eval_row.input_snapshot_json)
        assert snap["request"]["request_number"] == r_pr.json()["request_number"]
        assert len(snap["active_documents"]) == 1

    # Add 2nd valid quote -> version 3; evaluate still fails R005 with USER_DECLARED (1st expired)
    future_date = (today + timedelta(days=30)).isoformat()
    assert (
        client.post(
            f"/api/v1/requests/{pr_id}/documents",
            headers=_auth(emp_eng_tok),
            files={"file": ("quote2.png", _mk_png((10, 200, 30)), "image/png")},
            data={
                "doc_type": "QUOTE",
                "document_number": "Q-NEW-2",
                "document_amount": "30000.00",
                "document_currency": "TRY",
                "valid_until": future_date,
            },
        ).status_code
        == 201
    )
    r_eval_exp = client.post(
        f"/api/v1/requests/{pr_id}/evaluate",
        headers=_auth(emp_eng_tok),
        json={"expected_version": 3},
    )
    assert r_eval_exp.status_code == 200
    f_exp = next(
        f for f in r_eval_exp.json()["findings"] if f["rule_code"] == "R005_QUOTE_COUNT"
    )
    assert f_exp["passed"] is False
    assert f_exp["data_source"] == "USER_DECLARED"

    # Update expired quote valid_until -> version becomes 4
    assert (
        client.patch(
            f"/api/v1/documents/{r_doc1.json()['id']}/metadata",
            headers=_auth(emp_eng_tok),
            json={
                "expected_request_version": 3,
                "doc_type": "QUOTE",
                "document_number": "Q-OLD-1",
                "document_amount": "30000.00",
                "document_currency": "TRY",
                "valid_until": future_date,
            },
        ).status_code
        == 200
    )

    # Re-evaluate at version 4 -> digest changes and all rules pass
    r_eval2 = client.post(
        f"/api/v1/requests/{pr_id}/evaluate",
        headers=_auth(emp_eng_tok),
        json={"expected_version": 4},
    )
    assert r_eval2.status_code == 200
    ev2 = r_eval2.json()
    assert ev2["documents_digest"] != digest1
    assert ev2["has_blocking_findings"] is False
    assert ev2["risk_score"] == 0
    assert ev2["risk_level"] == "LOW"
    assert ev2["recommended_approval_chain"] == ["department_manager", "procurement_officer"]

    assert (
        len(client.get(f"/api/v1/requests/{pr_id}/evaluations", headers=_auth(proc_tok)).json())
        == 3
    )

    # Cancel request and verify evaluation returns 409 REQUEST_NOT_EVALUABLE
    assert (
        client.post(
            f"/api/v1/requests/{pr_id}/cancel",
            headers=_auth(emp_eng_tok),
            json={"expected_version": 4, "reason": "Supplier discontinued selected hardware model"},
        ).status_code
        == 200
    )
    r_cancel_eval = client.post(
        f"/api/v1/requests/{pr_id}/evaluate",
        headers=_auth(emp_eng_tok),
    )
    assert r_cancel_eval.status_code == 409
    assert r_cancel_eval.json()["error"]["code"] == "REQUEST_NOT_EVALUABLE"

    assert client.get("/api/v1/audit/verify", headers=_auth(admin_tok)).json()["valid"] is True


def test_r007_duplicate_projection_redacts_cross_scope_details_and_match_count(
    client: TestClient,
    seeded_world: SeededTestWorld,
) -> None:
    today = datetime.now(UTC).date()
    quarter = ((today.month - 1) // 3) + 1

    emp_fin_tok, _ = login_as(client, seeded_world.employee_fin.email)
    emp_eng_tok, _ = login_as(client, seeded_world.employee_eng.email)
    proc_tok, _ = login_as(client, seeded_world.procurement.email)
    admin_tok, _ = login_as(client, seeded_world.admin.email)

    # Finance employee creates a request + attaches confidential invoice
    r_fin = client.post(
        "/api/v1/requests",
        headers=_auth(emp_fin_tok),
        json={
            "title": "FIN External Advisory",
            "description": "Confidential tax advisory engagement.",
            "category": "CONSULTING",
            "currency": "TRY",
            "declared_amount": "18000.00",
            "fiscal_year": today.year,
            "fiscal_quarter": quarter,
            "items": [
                {
                    "description": "Advisory retainer",
                    "quantity": "1.0000",
                    "unit": "lot",
                    "unit_price": "18000.00",
                    "tax_rate": "0.0000",
                }
            ],
        },
    )
    assert r_fin.status_code == 201
    fin_req = r_fin.json()
    shared_invoice_pdf = _mk_pdf("shared-secret-invoice")
    assert (
        client.post(
            f"/api/v1/requests/{fin_req['id']}/documents",
            headers=_auth(emp_fin_tok),
            files={"file": ("fin_inv.pdf", shared_invoice_pdf, "application/pdf")},
            data={
                "doc_type": "INVOICE",
                "document_number": "INV-2026-999",
                "vendor_tax_id_declared": "5556667778",
                "document_amount": "18000.00",
                "document_currency": "TRY",
            },
        ).status_code
        == 201
    )

    # Engineering employee uploads the identical file (cross-department duplicate)
    r_eng = client.post(
        "/api/v1/requests",
        headers=_auth(emp_eng_tok),
        json={
            "title": "ENG Duplicate Test",
            "description": "Engineering request uploading same PDF hash.",
            "category": "IT_EQUIPMENT",
            "currency": "TRY",
            "declared_amount": "18000.00",
            "fiscal_year": today.year,
            "fiscal_quarter": quarter,
            "items": [
                {
                    "description": "Workstation GPU",
                    "quantity": "1.0000",
                    "unit": "unit",
                    "unit_price": "18000.00",
                    "tax_rate": "0.0000",
                }
            ],
        },
    )
    assert r_eng.status_code == 201
    eng_req_id = r_eng.json()["id"]
    assert (
        client.post(
            f"/api/v1/requests/{eng_req_id}/documents",
            headers=_auth(emp_eng_tok),
            files={"file": ("eng_inv.pdf", shared_invoice_pdf, "application/pdf")},
            data={
                "doc_type": "INVOICE",
                "document_number": "INV-2026-999",
                "vendor_tax_id_declared": "5556667778",
                "document_amount": "18000.00",
                "document_currency": "TRY",
            },
        ).status_code
        == 201
    )

    # Evaluate as ENG employee -> must flag R007 WITHOUT leaking FIN request number or match_count
    r_eval_emp = client.post(
        f"/api/v1/requests/{eng_req_id}/evaluate", headers=_auth(emp_eng_tok)
    )
    assert r_eval_emp.status_code == 200
    f_r007_emp = next(
        f for f in r_eval_emp.json()["findings"] if f["rule_code"] == "R007_DUPLICATE"
    )
    assert f_r007_emp["passed"] is False
    ev_emp = f_r007_emp["evidence"]
    assert ev_emp["match_found"] is True
    assert ev_emp["details_restricted"] is True
    assert "match_count" not in ev_emp
    assert "matched_requests" not in ev_emp
    assert fin_req["request_number"] not in json.dumps(f_r007_emp)

    # Verify Procurement Officer (company-wide scope) CAN see the matched request number
    r_list_proc = client.get(
        f"/api/v1/requests/{eng_req_id}/evaluations", headers=_auth(proc_tok)
    )
    assert r_list_proc.status_code == 200
    f_r007_proc = next(
        f for f in r_list_proc.json()[0]["findings"] if f["rule_code"] == "R007_DUPLICATE"
    )
    ev_proc = f_r007_proc["evidence"]
    assert ev_proc["details_restricted"] is False
    assert fin_req["request_number"] in ev_proc["matched_request_numbers"]

    assert client.get("/api/v1/audit/verify", headers=_auth(admin_tok)).json()["valid"] is True
