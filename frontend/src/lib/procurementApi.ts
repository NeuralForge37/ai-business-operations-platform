/**
 * Typed REST API wrappers for Procurement Lifecycle (3D-1) and Documents, Vendors,
 * Budgets, and FX Rates (3D-2).
 *
 * Strictly mirrors verified backend endpoints in:
 * - backend/app/api/v1/requests.py
 * - backend/app/api/v1/documents.py
 * - backend/app/api/v1/vendors.py
 * - backend/app/api/v1/budgets.py
 * - backend/app/api/v1/fx_rates.py
 * - backend/app/api/v1/departments.py
 *
 * Security invariants:
 * - Financial inputs MUST be passed as exact Decimal strings (never JS float).
 * - Optimistic locking mutations send `expected_version` / `expected_request_version`.
 * - Document upload uses raw FormData (never JSON Content-Type).
 * - Document download uses authenticated Blob fetch (never unauthenticated <a> href).
 */

import type {
  BudgetCreatePayload,
  BudgetRead,
  BudgetUpdatePayload,
  DepartmentRead,
  DocumentDeactivatePayload,
  DocumentMetadataUpdatePayload,
  DocumentRead,
  DocumentUploadPayload,
  FXRateRead,
  FXRateUpsertPayload,
  PurchaseRequestCancelPayload,
  PurchaseRequestCreatePayload,
  PurchaseRequestRead,
  PurchaseRequestStatus,
  PurchaseRequestUpdatePayload,
  RequestApprovalHistoryRead,
  RuleEvaluationRead,
  SubmitRequestResponse,
  VendorCreatePayload,
  VendorRead,
  VendorStatusUpdatePayload,
} from "../types/api";
import { apiDownloadBlob, apiRequest, type DownloadedBlobResult } from "./apiClient";

// ---------------------------------------------------------------------------
// Purchase Requests (3D-1)
// ---------------------------------------------------------------------------

export interface ListPurchaseRequestsParams {
  department_id?: string | null;
  status?: PurchaseRequestStatus | null;
}

export async function listPurchaseRequests(
  params: ListPurchaseRequestsParams = {}
): Promise<PurchaseRequestRead[]> {
  return apiRequest<PurchaseRequestRead[]>("/requests", {
    method: "GET",
    query: {
      department_id: params.department_id ?? undefined,
      status: params.status ?? undefined,
    },
  });
}

export async function getPurchaseRequest(requestId: string): Promise<PurchaseRequestRead> {
  return apiRequest<PurchaseRequestRead>(`/requests/${encodeURIComponent(requestId)}`, {
    method: "GET",
  });
}

export async function createPurchaseRequest(
  payload: PurchaseRequestCreatePayload
): Promise<PurchaseRequestRead> {
  return apiRequest<PurchaseRequestRead>("/requests", {
    method: "POST",
    body: payload,
  });
}

export async function updatePurchaseRequest(
  requestId: string,
  payload: PurchaseRequestUpdatePayload
): Promise<PurchaseRequestRead> {
  return apiRequest<PurchaseRequestRead>(`/requests/${encodeURIComponent(requestId)}`, {
    method: "PATCH",
    body: payload,
  });
}

export async function evaluatePurchaseRequest(
  requestId: string,
  expectedVersion?: number
): Promise<RuleEvaluationRead> {
  return apiRequest<RuleEvaluationRead>(
    `/requests/${encodeURIComponent(requestId)}/evaluate`,
    {
      method: "POST",
      body: expectedVersion !== undefined ? { expected_version: expectedVersion } : {},
    }
  );
}

export async function listPurchaseRequestEvaluations(
  requestId: string
): Promise<RuleEvaluationRead[]> {
  return apiRequest<RuleEvaluationRead[]>(
    `/requests/${encodeURIComponent(requestId)}/evaluations`,
    {
      method: "GET",
    }
  );
}

export async function getPurchaseRequestApprovals(
  requestId: string
): Promise<RequestApprovalHistoryRead> {
  return apiRequest<RequestApprovalHistoryRead>(
    `/requests/${encodeURIComponent(requestId)}/approvals`,
    {
      method: "GET",
    }
  );
}

export async function submitPurchaseRequest(
  requestId: string,
  expectedVersion: number,
  idempotencyKey: string
): Promise<SubmitRequestResponse> {
  return apiRequest<SubmitRequestResponse>(
    `/requests/${encodeURIComponent(requestId)}/submit`,
    {
      method: "POST",
      body: { expected_version: expectedVersion },
      idempotencyKey,
    }
  );
}

export async function cancelPurchaseRequest(
  requestId: string,
  payload: PurchaseRequestCancelPayload,
  idempotencyKey: string
): Promise<PurchaseRequestRead> {
  return apiRequest<PurchaseRequestRead>(
    `/requests/${encodeURIComponent(requestId)}/cancel`,
    {
      method: "POST",
      body: payload,
      idempotencyKey,
    }
  );
}

export async function cancelApprovedPurchaseRequest(
  requestId: string,
  payload: PurchaseRequestCancelPayload,
  idempotencyKey: string
): Promise<PurchaseRequestRead> {
  return apiRequest<PurchaseRequestRead>(
    `/requests/${encodeURIComponent(requestId)}/cancel-approved`,
    {
      method: "POST",
      body: payload,
      idempotencyKey,
    }
  );
}

// ---------------------------------------------------------------------------
// Procurement Documents (3D-2)
// ---------------------------------------------------------------------------

export async function listRequestDocuments(requestId: string): Promise<DocumentRead[]> {
  return apiRequest<DocumentRead[]>(`/requests/${encodeURIComponent(requestId)}/documents`, {
    method: "GET",
  });
}

export async function uploadRequestDocument(
  requestId: string,
  payload: DocumentUploadPayload
): Promise<DocumentRead> {
  const formData = new FormData();
  formData.append("file", payload.file);
  formData.append("doc_type", payload.doc_type);
  if (payload.document_number && payload.document_number.trim()) {
    formData.append("document_number", payload.document_number.trim());
  }
  if (payload.vendor_tax_id_declared && payload.vendor_tax_id_declared.trim()) {
    formData.append("vendor_tax_id_declared", payload.vendor_tax_id_declared.trim());
  }
  if (payload.document_amount && payload.document_amount.trim()) {
    formData.append("document_amount", payload.document_amount.trim());
  }
  if (payload.document_currency) {
    formData.append("document_currency", payload.document_currency);
  }
  if (payload.document_date && payload.document_date.trim()) {
    formData.append("document_date", payload.document_date.trim());
  }
  if (payload.valid_until && payload.valid_until.trim()) {
    formData.append("valid_until", payload.valid_until.trim());
  }
  return apiRequest<DocumentRead>(`/requests/${encodeURIComponent(requestId)}/documents`, {
    method: "POST",
    body: formData,
  });
}

export async function updateDocumentMetadata(
  documentId: string,
  payload: DocumentMetadataUpdatePayload
): Promise<DocumentRead> {
  return apiRequest<DocumentRead>(`/documents/${encodeURIComponent(documentId)}/metadata`, {
    method: "PATCH",
    body: payload,
  });
}

export async function deactivateDocument(
  documentId: string,
  payload: DocumentDeactivatePayload
): Promise<DocumentRead> {
  return apiRequest<DocumentRead>(`/documents/${encodeURIComponent(documentId)}/deactivate`, {
    method: "POST",
    body: payload,
  });
}

export async function downloadDocumentBlob(
  documentId: string,
  fallbackFilename: string
): Promise<DownloadedBlobResult> {
  return apiDownloadBlob(`/documents/${encodeURIComponent(documentId)}/download`, {
    fallbackFilename,
  });
}

// ---------------------------------------------------------------------------
// Vendors (3D-2)
// ---------------------------------------------------------------------------

/** Read-only vendor reference list (all authenticated roles). */
export async function listVendorsReference(): Promise<VendorRead[]> {
  return apiRequest<VendorRead[]>("/vendors", { method: "GET" });
}

export async function getVendorById(vendorId: string): Promise<VendorRead> {
  return apiRequest<VendorRead>(`/vendors/${encodeURIComponent(vendorId)}`, {
    method: "GET",
  });
}

/** Strictly procurement_officer on backend. */
export async function createVendor(payload: VendorCreatePayload): Promise<VendorRead> {
  return apiRequest<VendorRead>("/vendors", {
    method: "POST",
    body: payload,
  });
}

/** Strictly procurement_officer on backend. */
export async function updateVendorStatus(
  vendorId: string,
  payload: VendorStatusUpdatePayload
): Promise<VendorRead> {
  return apiRequest<VendorRead>(`/vendors/${encodeURIComponent(vendorId)}/status`, {
    method: "PATCH",
    body: payload,
  });
}

// ---------------------------------------------------------------------------
// Departmental Budgets (3D-2)
// ---------------------------------------------------------------------------

/** Strictly finance_officer / procurement_officer / system_admin / department_manager (own dept). NEVER call for employee or hr_officer. */
export async function listBudgets(departmentId?: string | null): Promise<BudgetRead[]> {
  return apiRequest<BudgetRead[]>("/budgets", {
    method: "GET",
    query: {
      department_id: departmentId ?? undefined,
    },
  });
}

export async function getBudgetById(budgetId: string): Promise<BudgetRead> {
  return apiRequest<BudgetRead>(`/budgets/${encodeURIComponent(budgetId)}`, {
    method: "GET",
  });
}

/** Strictly finance_officer on backend (TRY only, Decimal string). */
export async function createBudget(payload: BudgetCreatePayload): Promise<BudgetRead> {
  return apiRequest<BudgetRead>("/budgets", {
    method: "POST",
    body: payload,
  });
}

/** Strictly finance_officer on backend (expected_version + reason >= 5 + Decimal string). */
export async function updateBudget(
  budgetId: string,
  payload: BudgetUpdatePayload
): Promise<BudgetRead> {
  return apiRequest<BudgetRead>(`/budgets/${encodeURIComponent(budgetId)}`, {
    method: "PATCH",
    body: payload,
  });
}

// ---------------------------------------------------------------------------
// FX Rates (3D-2)
// ---------------------------------------------------------------------------

/** All authenticated roles may list FX rates. */
export async function listFxRates(): Promise<FXRateRead[]> {
  return apiRequest<FXRateRead[]>("/fx-rates", { method: "GET" });
}

/** Strictly finance_officer on backend (upsert by from_currency/to_currency/effective_date). */
export async function upsertFxRate(payload: FXRateUpsertPayload): Promise<FXRateRead> {
  return apiRequest<FXRateRead>("/fx-rates", {
    method: "POST",
    body: payload,
  });
}

// ---------------------------------------------------------------------------
// Departments Reference
// ---------------------------------------------------------------------------

/** Role-scoped department list (ONLY call for procurement_officer / finance_officer / system_admin). */
export async function listDepartmentsReference(): Promise<DepartmentRead[]> {
  return apiRequest<DepartmentRead[]>("/departments", { method: "GET" });
}
