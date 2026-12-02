"""Integration security tests for document upload, download, rollback cleanup, and reconcile."""

from __future__ import annotations

import hashlib
import io
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from app.core.database import create_session_factory
from app.models.audit import AuditLog
from app.models.document import Document
from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject, TextStringObject
from sqlalchemy import func, select

from tests.conftest import SeededTestWorld, login_as


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _pdf_bytes(*, malicious_js: bool = False) -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    if malicious_js:
        writer._root_object.update(
            {
                NameObject("/OpenAction"): DictionaryObject(
                    {
                        NameObject("/S"): NameObject("/JavaScript"),
                        NameObject("/JS"): TextStringObject("app.alert('xss')"),
                    }
                )
            }
        )
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color=(40, 140, 220)).save(buf, format="PNG")
    return buf.getvalue()


def _create_draft_request(
    client: TestClient, token: str, *, title: str = "Laptop Order"
) -> dict[str, object]:
    today = datetime.now(UTC).date()
    quarter = ((today.month - 1) // 3) + 1
    resp = client.post(
        "/api/v1/requests",
        headers=_auth(token),
        json={
            "title": title,
            "description": "Procurement request for integration document tests.",
            "category": "IT_EQUIPMENT",
            "currency": "TRY",
            "declared_amount": "15000.00",
            "fiscal_year": today.year,
            "fiscal_quarter": quarter,
            "items": [
                {
                    "description": "Workstation Laptop",
                    "quantity": "1.0000",
                    "unit": "unit",
                    "unit_price": "15000.00",
                    "tax_rate": "0.0000",
                }
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    return dict(resp.json())


def test_document_upload_metadata_download_rbac_and_rejections(
    client: TestClient,
    seeded_world: SeededTestWorld,
) -> None:
    emp_eng_tok, _ = login_as(client, seeded_world.employee_eng.email)
    emp_fin_tok, _ = login_as(client, seeded_world.employee_fin.email)
    mgr_eng_tok, _ = login_as(client, seeded_world.manager_eng.email)
    proc_tok, _ = login_as(client, seeded_world.procurement.email)
    admin_tok, _ = login_as(client, seeded_world.admin.email)

    pr = _create_draft_request(client, emp_eng_tok)
    req_id = str(pr["id"])
    assert pr["version"] == 1

    # 1. Magic-byte spoofing (.pdf with EXE bytes) -> 415 + rejected audit recorded
    r_spoof = client.post(
        f"/api/v1/requests/{req_id}/documents",
        headers=_auth(emp_eng_tok),
        files={"file": ("fake.pdf", b"MZ\x90\x00not_a_pdf", "application/pdf")},
        data={"doc_type": "QUOTE"},
    )
    assert r_spoof.status_code == 415

    # 2. Dangerous PDF with /OpenAction /JavaScript -> 422
    r_js_pdf = client.post(
        f"/api/v1/requests/{req_id}/documents",
        headers=_auth(emp_eng_tok),
        files={"file": ("evil.pdf", _pdf_bytes(malicious_js=True), "application/pdf")},
        data={"doc_type": "QUOTE"},
    )
    assert r_js_pdf.status_code == 422

    # 3. Invalid document_amount -> 422 INVALID_DOCUMENT_AMOUNT
    r_bad_amt = client.post(
        f"/api/v1/requests/{req_id}/documents",
        headers=_auth(emp_eng_tok),
        files={"file": ("quote1.pdf", _pdf_bytes(), "application/pdf")},
        data={"doc_type": "QUOTE", "document_amount": "NaN"},
    )
    assert r_bad_amt.status_code == 422

    # 3b. Oversized upload -> 413 Payload Too Large + audit logged
    container = client.app.state.container
    orig_max_bytes = container.settings.MAX_UPLOAD_BYTES
    container.settings.MAX_UPLOAD_BYTES = 16
    try:
        r_big = client.post(
            f"/api/v1/requests/{req_id}/documents",
            headers=_auth(emp_eng_tok),
            files={"file": ("big.pdf", _pdf_bytes(), "application/pdf")},
            data={"doc_type": "QUOTE"},
        )
        assert r_big.status_code == 413
    finally:
        container.settings.MAX_UPLOAD_BYTES = orig_max_bytes

    # 4. Valid PDF upload succeeds (201), stores USER_DECLARED provenance, bumps request version
    valid_pdf = _pdf_bytes()
    r_up1 = client.post(
        f"/api/v1/requests/{req_id}/documents",
        headers=_auth(emp_eng_tok),
        files={"file": ("../../etc/teklif?.pdf", valid_pdf, "application/pdf")},
        data={
            "doc_type": "QUOTE",
            "document_number": "Q-2026-01",
            "document_amount": "15000.00",
            "document_currency": "TRY",
            "valid_until": "2027-12-31",
        },
    )
    assert r_up1.status_code == 201, r_up1.text
    doc1 = r_up1.json()
    doc1_id = doc1["id"]
    assert doc1["metadata_source"] == "USER_DECLARED"
    assert doc1["original_filename_sanitized"] == "teklif.pdf"
    assert doc1["mime_type_verified"] == "application/pdf"
    assert doc1["sha256_hash"] == hashlib.sha256(valid_pdf).hexdigest()
    assert doc1["page_count"] == 1

    # Request version bumped 1 -> 2
    assert (
        client.get(f"/api/v1/requests/{req_id}", headers=_auth(emp_eng_tok)).json()["version"] == 2
    )

    # 5. Same SHA-256 on same request rejected as 409 DUPLICATE_DOCUMENT_IN_REQUEST
    r_dup_req = client.post(
        f"/api/v1/requests/{req_id}/documents",
        headers=_auth(emp_eng_tok),
        files={"file": ("teklif_copy.pdf", valid_pdf, "application/pdf")},
        data={"doc_type": "QUOTE"},
    )
    assert r_dup_req.status_code == 409
    assert r_dup_req.json()["error"]["code"] == "DUPLICATE_DOCUMENT_IN_REQUEST"

    # 6. PNG upload succeeds (201) -> version 2 -> 3
    r_up2 = client.post(
        f"/api/v1/requests/{req_id}/documents",
        headers=_auth(emp_eng_tok),
        files={"file": ("scan.png", _png_bytes(), "image/png")},
        data={"doc_type": "SPEC"},
    )
    assert r_up2.status_code == 201
    doc2_id = r_up2.json()["id"]
    assert r_up2.json()["image_width"] == 32
    assert r_up2.json()["image_height"] == 32
    assert (
        client.get(f"/api/v1/requests/{req_id}", headers=_auth(emp_eng_tok)).json()["version"] == 3
    )

    # 7. Other user cannot upload or download (403); system_admin CANNOT download (403)
    assert (
        client.post(
            f"/api/v1/requests/{req_id}/documents",
            headers=_auth(mgr_eng_tok),
            files={"file": ("other.png", _png_bytes(), "image/png")},
            data={"doc_type": "OTHER"},
        ).status_code
        == 403
    )
    assert (
        client.get(f"/api/v1/documents/{doc1_id}/download", headers=_auth(emp_fin_tok)).status_code
        == 403
    )
    r_admin_dl = client.get(f"/api/v1/documents/{doc1_id}/download", headers=_auth(admin_tok))
    assert r_admin_dl.status_code == 403
    assert r_admin_dl.json()["error"]["code"] == "INSUFFICIENT_ROLE"

    # 8. Authorized download streams exact bytes with security headers and writes audit log
    r_dl = client.get(f"/api/v1/documents/{doc1_id}/download", headers=_auth(mgr_eng_tok))
    assert r_dl.status_code == 200
    assert r_dl.content == valid_pdf
    assert "attachment" in r_dl.headers["content-disposition"].lower()
    assert r_dl.headers["x-content-type-options"] == "nosniff"
    assert "no-store" in r_dl.headers["cache-control"].lower()

    # 9. Metadata update & deactivate both bump request version (3 -> 4 -> 5)
    r_meta = client.patch(
        f"/api/v1/documents/{doc1_id}/metadata",
        headers=_auth(emp_eng_tok),
        json={
            "expected_request_version": 3,
            "doc_type": "QUOTE",
            "document_number": "Q-2026-01-REV",
            "document_amount": "15000.00",
            "document_currency": "TRY",
        },
    )
    assert r_meta.status_code == 200
    assert (
        client.get(f"/api/v1/requests/{req_id}", headers=_auth(emp_eng_tok)).json()["version"] == 4
    )

    r_deact = client.post(
        f"/api/v1/documents/{doc2_id}/deactivate",
        headers=_auth(emp_eng_tok),
        json={"expected_request_version": 4, "reason": "Uploaded wrong image page"},
    )
    assert r_deact.status_code == 200
    assert r_deact.json()["is_active"] is False
    assert (
        client.get(f"/api/v1/requests/{req_id}", headers=_auth(emp_eng_tok)).json()["version"] == 5
    )

    # 10. List documents endpoint & IDOR check
    r_docs_list = client.get(
        f"/api/v1/requests/{req_id}/documents", headers=_auth(mgr_eng_tok)
    )
    assert r_docs_list.status_code == 200
    assert len(r_docs_list.json()) == 2
    assert (
        client.get(
            f"/api/v1/requests/{req_id}/documents", headers=_auth(emp_fin_tok)
        ).status_code
        == 403
    )

    # 11. Metadata update & deactivate guards: stale version, inactive doc, missing doc
    assert (
        client.patch(
            f"/api/v1/documents/{doc1_id}/metadata",
            headers=_auth(emp_eng_tok),
            json={
                "expected_request_version": 4,
                "doc_type": "QUOTE",
                "document_number": "STALE",
            },
        ).status_code
        == 409
    )
    assert (
        client.patch(
            f"/api/v1/documents/{doc2_id}/metadata",
            headers=_auth(emp_eng_tok),
            json={"expected_request_version": 5, "doc_type": "OTHER"},
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/api/v1/documents/{doc2_id}/deactivate",
            headers=_auth(emp_eng_tok),
            json={"expected_request_version": 5, "reason": "Idempotent inactive check"},
        ).status_code
        == 200
    )
    assert (
        client.patch(
            f"/api/v1/documents/{uuid.uuid4()}/metadata",
            headers=_auth(emp_eng_tok),
            json={"expected_request_version": 5, "doc_type": "QUOTE"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/documents/{uuid.uuid4()}/deactivate",
            headers=_auth(emp_eng_tok),
            json={"expected_request_version": 5, "reason": "Missing doc check"},
        ).status_code
        == 403
    )
    assert (
        client.get(
            f"/api/v1/documents/{uuid.uuid4()}/download", headers=_auth(mgr_eng_tok)
        ).status_code
        == 403
    )
    assert (
        client.get(
            f"/api/v1/documents/{uuid.uuid4()}/download", headers=_auth(proc_tok)
        ).status_code
        == 404
    )

    # Audit table contains DOCUMENT_UPLOAD_REJECTED and DOCUMENT_DOWNLOADED, chain is valid
    session_factory = create_session_factory(client.app.state.container.engine)
    with session_factory() as db:
        rejected = db.execute(
            select(func.count(AuditLog.id)).where(
                AuditLog.event_type == "DOCUMENT_UPLOAD_REJECTED"
            )
        ).scalar_one()
        downloaded = db.execute(
            select(func.count(AuditLog.id)).where(
                AuditLog.event_type == "DOCUMENT_DOWNLOADED"
            )
        ).scalar_one()
        assert rejected >= 3
        assert downloaded >= 1

    assert client.get("/api/v1/audit/verify", headers=_auth(admin_tok)).json()["valid"] is True


def test_upload_db_failure_cleans_disk_and_reconcile_detects_anomalies(
    client: TestClient,
    seeded_world: SeededTestWorld,
) -> None:
    emp_tok, _ = login_as(client, seeded_world.employee_eng.email)
    admin_tok, _ = login_as(client, seeded_world.admin.email)
    pr = _create_draft_request(client, emp_tok)
    req_id = str(pr["id"])

    # Simulate DB failure on upload: set MAX_DOCUMENTS_PER_REQUEST = 0 cleanly via settings
    container = client.app.state.container
    orig_max = container.settings.MAX_DOCUMENTS_PER_REQUEST
    container.settings.MAX_DOCUMENTS_PER_REQUEST = 0
    try:
        r_fail = client.post(
            f"/api/v1/requests/{req_id}/documents",
            headers=_auth(emp_tok),
            files={"file": ("rollback.pdf", _pdf_bytes(), "application/pdf")},
            data={"doc_type": "QUOTE"},
        )
        assert r_fail.status_code == 422
    finally:
        container.settings.MAX_DOCUMENTS_PER_REQUEST = orig_max

    # Clean disk: no orphan files remain after DB rollback!
    r_rec_clean = client.get(
        "/api/v1/documents/reconcile?stale_temp_seconds=0", headers=_auth(admin_tok)
    )
    assert r_rec_clean.status_code == 200
    assert r_rec_clean.json()["orphan_files"] == []
    assert r_rec_clean.json()["missing_files"] == []
    assert r_rec_clean.json()["stale_temp_files"] == []

    # Non-admin cannot call /documents/reconcile
    assert client.get("/api/v1/documents/reconcile", headers=_auth(emp_tok)).status_code == 403

    # Upload one valid file so we can test reconcile detecting missing + orphan + stale temp files
    r_ok = client.post(
        f"/api/v1/requests/{req_id}/documents",
        headers=_auth(emp_tok),
        files={"file": ("valid.png", _png_bytes(), "image/png")},
        data={"doc_type": "OTHER"},
    )
    assert r_ok.status_code == 201
    doc_id = uuid.UUID(r_ok.json()["id"])

    storage_root = Path(container.settings.UPLOAD_STORAGE_DIR)
    session_factory = create_session_factory(container.engine)
    with session_factory() as db:
        stored_key = db.execute(
            select(Document.storage_key).where(Document.id == doc_id)
        ).scalar_one()

    # Delete stored file to create a "missing_file", create an orphan file, and a stale .tmp
    container.storage.resolve_safe_path(stored_key).unlink()
    assert (
        client.get(
            f"/api/v1/documents/{doc_id}/download", headers=_auth(emp_tok)
        ).status_code
        == 404
    )
    orphan_rel = "2026/06/orphan_artifact.pdf"
    orphan_path = storage_root / orphan_rel
    orphan_path.parent.mkdir(parents=True, exist_ok=True)
    orphan_path.write_bytes(b"%PDF-1.4\n")
    stale_tmp = container.storage.create_temp_path()
    stale_tmp.write_bytes(b"partial")
    time.sleep(0.05)

    r_rec = client.get(
        "/api/v1/documents/reconcile?stale_temp_seconds=0", headers=_auth(admin_tok)
    )
    assert r_rec.status_code == 200
    body = r_rec.json()
    assert stored_key in body["missing_files"]
    assert orphan_rel in body["orphan_files"]
    assert any(stale_tmp.name in item for item in body["stale_temp_files"])
