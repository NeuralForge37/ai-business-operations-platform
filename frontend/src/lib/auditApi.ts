/**
 * Typed API wrappers for Paket 3D-4 Audit, Storage Reconciliation, and Policy Rules endpoints.
 *
 * Verified backend routes (NO fabricated /reports or POST /policy-rules routes):
 * - GET   /api/v1/audit/logs
 * - GET   /api/v1/audit/verify
 * - GET   /api/v1/documents/reconcile
 * - GET   /api/v1/policy-rules
 * - PATCH /api/v1/policy-rules/{rule_code}
 */

import type {
  AuditEventCategory,
  AuditLogListResponse,
  AuditVerifyResponse,
  PolicyRuleRead,
  PolicyRuleUpdatePayload,
  StorageReconciliationReport,
} from "../types/api";
import { apiRequest } from "./apiClient";

export interface FetchAuditLogsParams {
  event_category?: AuditEventCategory | "";
  event_type?: string;
  correlation_id?: string;
  limit?: number;
  offset?: number;
}

export async function fetchAuditLogs(
  params: FetchAuditLogsParams = {}
): Promise<AuditLogListResponse> {
  return apiRequest<AuditLogListResponse>("/audit/logs", {
    method: "GET",
    query: {
      event_category: params.event_category || undefined,
      event_type: params.event_type?.trim() || undefined,
      correlation_id: params.correlation_id?.trim() || undefined,
      limit: params.limit ?? 50,
      offset: params.offset ?? 0,
    },
  });
}

export async function verifyAuditChain(): Promise<AuditVerifyResponse> {
  return apiRequest<AuditVerifyResponse>("/audit/verify", {
    method: "GET",
  });
}

export async function reconcileDocumentStorage(
  staleTempSeconds = 300
): Promise<StorageReconciliationReport> {
  return apiRequest<StorageReconciliationReport>("/documents/reconcile", {
    method: "GET",
    query: {
      stale_temp_seconds: staleTempSeconds,
    },
  });
}

export async function fetchPolicyRules(): Promise<PolicyRuleRead[]> {
  return apiRequest<PolicyRuleRead[]>("/policy-rules", {
    method: "GET",
  });
}

export async function updatePolicyRule(
  ruleCode: string,
  payload: PolicyRuleUpdatePayload
): Promise<PolicyRuleRead> {
  return apiRequest<PolicyRuleRead>(
    `/policy-rules/${encodeURIComponent(ruleCode)}`,
    {
      method: "PATCH",
      body: payload,
    }
  );
}
