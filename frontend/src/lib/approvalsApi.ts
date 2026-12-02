/** Typed REST wrappers for /api/v1/approvals and supporting read-only request detail endpoints. */

import type {
  ApprovalDecisionActionResponse,
  ApprovalDecisionCreatePayload,
  DepartmentRead,
  PendingApprovalItemRead,
  PurchaseRequestRead,
  RequestApprovalHistoryRead,
  UserRead,
} from "../types/api";
import { apiRequest } from "./apiClient";

export async function listPendingApprovals(
  limit = 100,
  offset = 0
): Promise<PendingApprovalItemRead[]> {
  return apiRequest<PendingApprovalItemRead[]>("/approvals/pending", {
    method: "GET",
    query: { limit, offset },
  });
}

export async function decideApprovalStep(
  stepId: string,
  payload: ApprovalDecisionCreatePayload,
  idempotencyKey: string
): Promise<ApprovalDecisionActionResponse> {
  return apiRequest<ApprovalDecisionActionResponse>(
    `/approvals/steps/${encodeURIComponent(stepId)}/decide`,
    {
      method: "POST",
      body: payload,
      idempotencyKey,
    }
  );
}

export async function getPurchaseRequestDetail(
  requestId: string
): Promise<PurchaseRequestRead> {
  return apiRequest<PurchaseRequestRead>(`/requests/${encodeURIComponent(requestId)}`, {
    method: "GET",
  });
}

export async function getRequestApprovalHistory(
  requestId: string
): Promise<RequestApprovalHistoryRead> {
  return apiRequest<RequestApprovalHistoryRead>(
    `/requests/${encodeURIComponent(requestId)}/approvals`,
    {
      method: "GET",
    }
  );
}

export async function getDepartmentById(departmentId: string): Promise<DepartmentRead> {
  return apiRequest<DepartmentRead>(`/departments/${encodeURIComponent(departmentId)}`, {
    method: "GET",
  });
}

export async function getUserById(userId: string): Promise<UserRead> {
  return apiRequest<UserRead>(`/users/${encodeURIComponent(userId)}`, {
    method: "GET",
  });
}
