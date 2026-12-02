/**
 * Typed REST API wrappers for Paket 3D-3: Advisory AI Analysis Panel.
 *
 * Strictly mirrors the 9 verified backend endpoints in backend/app/api/v1/ai.py.
 *
 * Security & Scope invariants:
 * - NEVER call any AI result/trigger/review endpoint for system_admin or hr_officer.
 * - All trigger calls attach a unique Idempotency-Key and JSON body.
 * - GET /ai/reviews/pending is strictly read-only (no review-decision POST exists on backend).
 * - No policy_documents router exists on backend; citations are read exclusively from RequestAISummaryView.
 */

import type {
  AIAnalysisTriggerPayload,
  AIJobEnqueuePublicResponse,
  AIJobPublicRead,
  DocumentAIAnalysisView,
  RequestAISummaryView,
} from "../types/api";
import { apiRequest } from "./apiClient";

export async function triggerDocumentAiAnalysis(
  requestId: string,
  documentId: string,
  idempotencyKey: string,
  payload: AIAnalysisTriggerPayload = {}
): Promise<AIJobEnqueuePublicResponse> {
  return apiRequest<AIJobEnqueuePublicResponse>(
    `/requests/${encodeURIComponent(requestId)}/documents/${encodeURIComponent(documentId)}/ai-analysis`,
    {
      method: "POST",
      body: payload,
      idempotencyKey,
    }
  );
}

export async function triggerRequestAiSummary(
  requestId: string,
  idempotencyKey: string,
  payload: AIAnalysisTriggerPayload = {}
): Promise<AIJobEnqueuePublicResponse> {
  return apiRequest<AIJobEnqueuePublicResponse>(
    `/requests/${encodeURIComponent(requestId)}/ai-summary`,
    {
      method: "POST",
      body: payload,
      idempotencyKey,
    }
  );
}

export async function listRequestAiJobs(requestId: string): Promise<AIJobPublicRead[]> {
  return apiRequest<AIJobPublicRead[]>(
    `/requests/${encodeURIComponent(requestId)}/ai-jobs`,
    {
      method: "GET",
    }
  );
}

export async function getAiJobStatus(jobId: string): Promise<AIJobPublicRead> {
  return apiRequest<AIJobPublicRead>(`/ai/jobs/${encodeURIComponent(jobId)}`, {
    method: "GET",
  });
}

export async function cancelAiJob(
  jobId: string,
  reason?: string | null
): Promise<AIJobPublicRead> {
  return apiRequest<AIJobPublicRead>(`/ai/jobs/${encodeURIComponent(jobId)}/cancel`, {
    method: "POST",
    body: reason && reason.trim() ? { reason: reason.trim() } : {},
  });
}

export async function getDocumentAiAnalysis(
  documentId: string
): Promise<DocumentAIAnalysisView> {
  return apiRequest<DocumentAIAnalysisView>(
    `/documents/${encodeURIComponent(documentId)}/ai-analysis`,
    {
      method: "GET",
    }
  );
}

export async function listRequestDocumentAiAnalyses(
  requestId: string
): Promise<DocumentAIAnalysisView[]> {
  return apiRequest<DocumentAIAnalysisView[]>(
    `/requests/${encodeURIComponent(requestId)}/ai-analyses`,
    {
      method: "GET",
    }
  );
}

export async function getRequestAiSummary(
  requestId: string
): Promise<RequestAISummaryView> {
  return apiRequest<RequestAISummaryView>(
    `/requests/${encodeURIComponent(requestId)}/ai-summary`,
    {
      method: "GET",
    }
  );
}

export interface ListPendingAiReviewsParams {
  department_id?: string | null;
  limit?: number;
}

export async function listPendingAiReviews(
  params: ListPendingAiReviewsParams = {}
): Promise<DocumentAIAnalysisView[]> {
  return apiRequest<DocumentAIAnalysisView[]>("/ai/reviews/pending", {
    method: "GET",
    query: {
      department_id: params.department_id ?? undefined,
      limit: params.limit ?? 50,
    },
  });
}
