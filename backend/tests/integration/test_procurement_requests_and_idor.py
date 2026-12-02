"""Integration tests for Phase 3 reference data, purchase request CRUD, IDOR, and RBAC."""

from __future__ import annotations

from datetime import UTC, datetime

from app.core.database import create_session_factory
from app.models.audit import AuditLog
from app.seeds.demo_seed import seed_phase3_reference_data
from app.services.reference_service import ReferenceService
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from tests.conftest import SeededTestWorld, login_as


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _current_period() -> tuple[int, int, str]:
    today = datetime.now(UTC).date()
    quarter = ((today.month - 1) // 3) + 1
    return today.year, quarter, today.isoformat()


def _valid_png_bytes() -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (20, 20), color=(30, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


def _valid_pdf_bytes() -> bytes:
    import io

    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def test_reference_data_rbac_json_float_ban_and_optimistic_locking(
    client: TestClient,
    seeded_world: SeededTestWorld,
) -> None:
    year, quarter, today_iso = _current_period()
    fin_tok, _ = login_as(client, seeded_world.finance.email)
    proc_tok, _ = login_as(client, seeded_world.procurement.email)
    emp_tok, _ = login_as(client, seeded_world.employee_eng.email)
    mgr_tok, _ = login_as(client, seeded_world.manager_eng.email)
    admin_tok, _ = login_as(client, seeded_world.admin.email)

    # JSON float must be rejected for financial inputs (FX rate and budget)
    r_float_fx = client.post(
        "/api/v1/fx-rates",
        headers=_auth(fin_tok),
        json={
            "from_currency": "USD",
            "to_currency": "TRY",
            "rate": 34.5,
            "effective_date": today_iso,
            "source": "MANUAL",
        },
    )
    assert r_float_fx.status_code == 422

    # Unauthorized role cannot create FX rate -> 403 logged to isolated audit channel
    r_emp_fx = client.post(
        "/api/v1/fx-rates",
        headers=_auth(emp_tok),
        json={
            "from_currency": "USD",
            "to_currency": "TRY",
            "rate": "34.500000",
            "effective_date": today_iso,
            "source": "MANUAL",
        },
    )
    assert r_emp_fx.status_code == 403

    # Finance officer upserts USD/TRY and updates it
    r_fx = client.post(
        "/api/v1/fx-rates",
        headers=_auth(fin_tok),
        json={
            "from_currency": "USD",
            "to_currency": "TRY",
            "rate": "34.500000",
            "effective_date": today_iso,
            "source": "CBRT_MANUAL",
        },
    )
    assert r_fx.status_code == 201
    assert r_fx.json()["rate"] == "34.500000"

    r_fx_upd = client.post(
        "/api/v1/fx-rates",
        headers=_auth(fin_tok),
        json={
            "from_currency": "USD",
            "to_currency": "TRY",
            "rate": "34.750000",
            "effective_date": today_iso,
            "source": "CBRT_REVISED",
        },
    )
    assert r_fx_upd.status_code == 201
    assert r_fx_upd.json()["rate"] == "34.750000"
    assert len(client.get("/api/v1/fx-rates", headers=_auth(emp_tok)).json()) == 1

    # Vendor RBAC: finance cannot create vendor, procurement can
    r_fin_vendor = client.post(
        "/api/v1/vendors",
        headers=_auth(fin_tok),
        json={"name": "Blocked Fin", "tax_id": "1010101010", "status": "APPROVED"},
    )
    assert r_fin_vendor.status_code == 403

    r_vendor = client.post(
        "/api/v1/vendors",
        headers=_auth(proc_tok),
        json={"name": "TechSupply Ltd", "tax_id": "1010101010", "status": "UNVERIFIED"},
    )
    assert r_vendor.status_code == 201
    vendor_id = r_vendor.json()["id"]

    r_vendor_patch = client.patch(
        f"/api/v1/vendors/{vendor_id}/status",
        headers=_auth(proc_tok),
        json={"status": "APPROVED", "reason": "Verified tax registration and bank details"},
    )
    assert r_vendor_patch.status_code == 200
    assert r_vendor_patch.json()["status"] == "APPROVED"

    # Budget RBAC, JSON float ban, and optimistic locking
    r_float_bgt = client.post(
        "/api/v1/budgets",
        headers=_auth(fin_tok),
        json={
            "department_id": str(seeded_world.dept_eng.id),
            "fiscal_year": year,
            "fiscal_quarter": quarter,
            "category": "IT_EQUIPMENT",
            "currency": "TRY",
            "allocated_amount": 100000.5,
        },
    )
    assert r_float_bgt.status_code == 422

    r_bgt = client.post(
        "/api/v1/budgets",
        headers=_auth(fin_tok),
        json={
            "department_id": str(seeded_world.dept_eng.id),
            "fiscal_year": year,
            "fiscal_quarter": quarter,
            "category": "IT_EQUIPMENT",
            "currency": "TRY",
            "allocated_amount": "150000.00",
        },
    )
    assert r_bgt.status_code == 201
    budget_id = r_bgt.json()["id"]
    assert r_bgt.json()["version"] == 1
    assert r_bgt.json()["available_amount"] == "150000.00"

    # Employee cannot read budgets (403); manager cannot read another dept budget (403)
    assert client.get("/api/v1/budgets", headers=_auth(emp_tok)).status_code == 403
    assert client.get(f"/api/v1/budgets/{budget_id}", headers=_auth(mgr_tok)).status_code == 200
    assert (
        client.get(
            f"/api/v1/budgets?department_id={seeded_world.dept_fin.id}",
            headers=_auth(mgr_tok),
        ).status_code
        == 403
    )

    # Budget optimistic locking: stale version returns 409 VERSION_CONFLICT
    r_bgt_ok = client.patch(
        f"/api/v1/budgets/{budget_id}",
        headers=_auth(fin_tok),
        json={
            "allocated_amount": "175000.00",
            "expected_version": 1,
            "reason": "Quarterly Q-review approved additional engineering budget",
        },
    )
    assert r_bgt_ok.status_code == 200
    assert r_bgt_ok.json()["version"] == 2

    r_bgt_stale = client.patch(
        f"/api/v1/budgets/{budget_id}",
        headers=_auth(fin_tok),
        json={
            "allocated_amount": "200000.00",
            "expected_version": 1,
            "reason": "Stale version update must fail cleanly",
        },
    )
    assert r_bgt_stale.status_code == 409
    assert r_bgt_stale.json()["error"]["code"] == "VERSION_CONFLICT"

    # Policy rule update requires system_admin; seed Phase 3 rules & verify governance update
    assert (
        client.patch(
            "/api/v1/policy-rules/FX_STALENESS",
            headers=_auth(fin_tok),
            json={
                "config": {"fx_staleness_days": 15},
                "is_active": True,
                "reason": "Unauthorized finance attempt",
            },
        ).status_code
        == 403
    )
    seed_phase3_reference_data(client.app.state.container.settings)
    rules_list = client.get("/api/v1/policy-rules", headers=_auth(admin_tok)).json()
    assert len(rules_list) == 4
    r_rule_upd = client.patch(
        "/api/v1/policy-rules/FX_STALENESS",
        headers=_auth(admin_tok),
        json={
            "config": {"fx_staleness_days": 14},
            "is_active": True,
            "reason": "Tighten FX staleness threshold for demo quarter",
        },
    )
    assert r_rule_upd.status_code == 200
    assert r_rule_upd.json()["version"] == 2
    assert r_rule_upd.json()["config"]["fx_staleness_days"] == 14
    assert (
        client.patch(
            "/api/v1/policy-rules/UNKNOWN_RULE",
            headers=_auth(admin_tok),
            json={
                "config": {"x": 1},
                "is_active": True,
                "reason": "Nonexistent rule should return 404",
            },
        ).status_code
        == 404
    )

    # Extra ReferenceService error-branch checks (same FX pair, dup vendor, dup/non-TRY budget)
    assert (
        client.post(
            "/api/v1/fx-rates",
            headers=_auth(fin_tok),
            json={
                "from_currency": "TRY",
                "to_currency": "TRY",
                "rate": "1.000000",
                "effective_date": today_iso,
                "source": "BAD",
            },
        ).status_code
        == 422
    )
    assert len(client.get("/api/v1/vendors", headers=_auth(emp_tok)).json()) >= 1
    assert (
        client.get(f"/api/v1/vendors/{vendor_id}", headers=_auth(emp_tok)).status_code == 200
    )
    assert (
        client.post(
            "/api/v1/vendors",
            headers=_auth(proc_tok),
            json={"name": "Duplicate Tax", "tax_id": "1010101010", "status": "UNVERIFIED"},
        ).status_code
        == 409
    )
    assert (
        client.post(
            "/api/v1/budgets",
            headers=_auth(fin_tok),
            json={
                "department_id": str(seeded_world.dept_eng.id),
                "fiscal_year": year,
                "fiscal_quarter": quarter,
                "category": "NEW_CAT",
                "currency": "USD",
                "allocated_amount": "10000.00",
            },
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/budgets",
            headers=_auth(fin_tok),
            json={
                "department_id": str(seeded_world.dept_eng.id),
                "fiscal_year": year,
                "fiscal_quarter": quarter,
                "category": "IT_EQUIPMENT",
                "currency": "TRY",
                "allocated_amount": "50000.00",
            },
        ).status_code
        == 409
    )
    assert len(client.get("/api/v1/budgets", headers=_auth(mgr_tok)).json()) >= 1

    # Verify load_effective_policy_config merges updated FX_STALENESS rule
    session_factory = create_session_factory(client.app.state.container.engine)
    with session_factory() as db:
        merged_cfg, _snap = ReferenceService.load_effective_policy_config(db)
        assert merged_cfg["fx_staleness_days"] == 14
        denied_count = db.execute(
            select(func.count(AuditLog.id)).where(AuditLog.event_type == "AUTHZ_DENIED")
        ).scalar_one()
        assert denied_count >= 4

    assert client.get("/api/v1/audit/verify", headers=_auth(admin_tok)).json()["valid"] is True


def test_purchase_request_crud_idor_and_least_privilege(
    client: TestClient,
    seeded_world: SeededTestWorld,
) -> None:
    year, quarter, today_iso = _current_period()
    emp_eng_tok, _ = login_as(client, seeded_world.employee_eng.email)
    emp_fin_tok, _ = login_as(client, seeded_world.employee_fin.email)
    mgr_eng_tok, _ = login_as(client, seeded_world.manager_eng.email)
    mgr_fin_tok, _ = login_as(client, seeded_world.manager_fin.email)
    proc_tok, _ = login_as(client, seeded_world.procurement.email)
    fin_tok, _ = login_as(client, seeded_world.finance.email)
    admin_tok, _ = login_as(client, seeded_world.admin.email)

    # Seed FX rate for USD conversion snapshot
    assert (
        client.post(
            "/api/v1/fx-rates",
            headers=_auth(fin_tok),
            json={
                "from_currency": "USD",
                "to_currency": "TRY",
                "rate": "34.000000",
                "effective_date": today_iso,
                "source": "CBRT_MANUAL",
            },
        ).status_code
        == 201
    )

    # Create approved vendor
    v_resp = client.post(
        "/api/v1/vendors",
        headers=_auth(proc_tok),
        json={"name": "Global Servers", "tax_id": "4444555566", "status": "APPROVED"},
    )
    assert v_resp.status_code == 201
    vendor_id = v_resp.json()["id"]

    req_payload = {
        "title": "ENG Production Database Nodes",
        "description": "Two rackmount servers for database cluster.",
        "category": "IT_EQUIPMENT",
        "currency": "USD",
        "declared_amount": "1200.00",
        "vendor_id": vendor_id,
        "fiscal_year": year,
        "fiscal_quarter": quarter,
        "items": [
            {
                "description": "Rack Server Node",
                "quantity": "2.0000",
                "unit": "unit",
                "unit_price": "500.00",
                "tax_rate": "0.2000",
            }
        ],
    }

    # Least privilege: system_admin cannot create purchase requests
    assert (
        client.post("/api/v1/requests", headers=_auth(admin_tok), json=req_payload).status_code
        == 403
    )

    # Reject JSON float in line items
    bad_float_payload = {
        **req_payload,
        "items": [{**req_payload["items"][0], "unit_price": 500.5}],
    }
    assert (
        client.post(
            "/api/v1/requests", headers=_auth(emp_eng_tok), json=bad_float_payload
        ).status_code
        == 422
    )

    # emp_eng creates request -> PR-YYYY-000001 and USD->TRY FX snapshot = 40800.00
    r_create = client.post("/api/v1/requests", headers=_auth(emp_eng_tok), json=req_payload)
    assert r_create.status_code == 201
    pr = r_create.json()
    pr_id = pr["id"]
    assert pr["request_number"] == f"PR-{year}-000001"
    assert pr["computed_subtotal"] == "1000.00"
    assert pr["computed_tax_total"] == "200.00"
    assert pr["computed_total"] == "1200.00"
    assert pr["fx_rate_used"] == "34.000000"
    assert pr["base_currency_amount"] == "40800.00"
    assert pr["status"] == "DRAFT"
    assert pr["version"] == 1

    # emp_fin creates a second request -> PR-YYYY-000002
    r_create_2 = client.post(
        "/api/v1/requests",
        headers=_auth(emp_fin_tok),
        json={
            **req_payload,
            "currency": "TRY",
            "declared_amount": "5000.00",
            "items": [
                {
                    "description": "Audit Advisory",
                    "quantity": "1.0000",
                    "unit": "lot",
                    "unit_price": "5000.00",
                    "tax_rate": "0.0000",
                }
            ],
        },
    )
    assert r_create_2.status_code == 201
    pr2_id = r_create_2.json()["id"]
    assert r_create_2.json()["request_number"] == f"PR-{year}-000002"

    # Strict IDOR / RBAC visibility matrix
    assert client.get(f"/api/v1/requests/{pr_id}", headers=_auth(emp_fin_tok)).status_code == 403
    assert client.get(f"/api/v1/requests/{pr2_id}", headers=_auth(mgr_eng_tok)).status_code == 403
    assert client.get(f"/api/v1/requests/{pr_id}", headers=_auth(mgr_fin_tok)).status_code == 403
    assert client.get(f"/api/v1/requests/{pr_id}", headers=_auth(mgr_eng_tok)).status_code == 200
    assert client.get(f"/api/v1/requests/{pr_id}", headers=_auth(proc_tok)).status_code == 200
    assert client.get(f"/api/v1/requests/{pr_id}", headers=_auth(fin_tok)).status_code == 200
    assert client.get(f"/api/v1/requests/{pr_id}", headers=_auth(admin_tok)).status_code == 200

    # List scoping
    eng_list = client.get("/api/v1/requests", headers=_auth(emp_eng_tok)).json()
    assert [r["id"] for r in eng_list] == [pr_id]
    mgr_list = client.get("/api/v1/requests", headers=_auth(mgr_eng_tok)).json()
    assert [r["id"] for r in mgr_list] == [pr_id]
    proc_list = client.get("/api/v1/requests", headers=_auth(proc_tok)).json()
    assert len(proc_list) == 2

    # Only owner may edit; manager cannot edit employee's draft
    upd_payload = {
        **req_payload,
        "expected_version": 1,
        "currency": "TRY",
        "declared_amount": "15000.00",
        "items": [
            {
                "description": "Updated Rack Server",
                "quantity": "1.0000",
                "unit": "unit",
                "unit_price": "15000.00",
                "tax_rate": "0.0000",
            }
        ],
    }
    assert (
        client.patch(
            f"/api/v1/requests/{pr_id}", headers=_auth(mgr_eng_tok), json=upd_payload
        ).status_code
        == 403
    )

    r_upd = client.patch(f"/api/v1/requests/{pr_id}", headers=_auth(emp_eng_tok), json=upd_payload)
    assert r_upd.status_code == 200
    assert r_upd.json()["version"] == 2
    assert r_upd.json()["base_currency_amount"] == "15000.00"

    # Stale expected_version fails with 409 VERSION_CONFLICT
    r_stale = client.patch(
        f"/api/v1/requests/{pr_id}", headers=_auth(emp_eng_tok), json=upd_payload
    )
    assert r_stale.status_code == 409
    assert r_stale.json()["error"]["code"] == "VERSION_CONFLICT"

    # Cancel request transitions to CANCELLED and locks against further edits
    r_cancel = client.post(
        f"/api/v1/requests/{pr_id}/cancel",
        headers=_auth(emp_eng_tok),
        json={"expected_version": 2, "reason": "Project scope postponed to next fiscal quarter"},
    )
    assert r_cancel.status_code == 200
    assert r_cancel.json()["status"] == "CANCELLED"
    assert r_cancel.json()["version"] == 3

    r_after_cancel = client.patch(
        f"/api/v1/requests/{pr_id}",
        headers=_auth(emp_eng_tok),
        json={**upd_payload, "expected_version": 3},
    )
    assert r_after_cancel.status_code == 409
    assert r_after_cancel.json()["error"]["code"] == "REQUEST_NOT_EDITABLE"

    # Audit chain remains intact
    verify_resp = client.get("/api/v1/audit/verify", headers=_auth(admin_tok)).json()
    assert verify_resp["valid"] is True
