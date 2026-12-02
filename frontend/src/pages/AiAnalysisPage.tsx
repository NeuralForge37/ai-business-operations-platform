/**
 * Advisory AI Analysis Panel (/ai) — Paket 3D-3.
 *
 * Security & Scope invariants:
 * - Strictly restricted to PROCUREMENT_ROLES (employee, department_manager, procurement_officer,
 *   finance_officer); system_admin and hr_officer NEVER trigger any AI or department API calls.
 * - Never calls GET /departments for employee or department_manager.
 * - Never assumes an embedded background worker; clearly displays QUEUED status without fake
 *   completion or infinite spinners.
 * - Handles AI_SUMMARY_STALE and AI_ANALYSIS_STALE by clearing stale cache entries and prompting
 *   for a fresh run rather than displaying outdated results.
 * - Pending Human Reviews tab (GET /ai/reviews/pending) is strictly READ-ONLY (no fake decision
 *   buttons because backend exposes no review-decision POST endpoint).
 * - Never stores commercial AI data in localStorage/sessionStorage.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  Ban,
  Clock,
  ExternalLink,
  FileSearch,
  Info,
  Play,
  RefreshCw,
  ShieldAlert,
  Sparkles,
} from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { AiDocumentAnalysisCard } from "../components/ai/AiDocumentAnalysisCard";
import { AiSummaryCard } from "../components/ai/AiSummaryCard";
import { ConfirmDialog } from "../components/ui/ConfirmDialog";
import { EmptyState, ErrorAlert, LoadingSkeleton, StatusBadge } from "../components/ui/Feedback";
import { useToast } from "../components/ui/Toast";
import { useAuth } from "../context/AuthContext";
import {
  cancelAiJob,
  getAiJobStatus,
  getDocumentAiAnalysis,
  getRequestAiSummary,
  listPendingAiReviews,
  listRequestAiJobs,
  listRequestDocumentAiAnalyses,
  triggerDocumentAiAnalysis,
  triggerRequestAiSummary,
} from "../lib/aiApi";
import { ApiError, generateIdempotencyKey } from "../lib/apiClient";
import {
  AI_DEDUP_LABEL,
  AI_JOB_STATUS_LABEL,
  AI_JOB_STATUS_TONE,
  AI_JOB_TYPE_LABEL,
  DOCUMENT_TYPE_LABEL,
  formatDateTimeTr,
  isAiJobActive,
  PURCHASE_STATUS_LABEL,
  shortUuid,
} from "../lib/formatters";
import {
  listDepartmentsReference,
  listPurchaseRequests,
  listRequestDocuments,
} from "../lib/procurementApi";
import type { AIJobPublicRead, DocumentAIAnalysisView } from "../types/api";

export function AiAnalysisPage() {
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const { pushToast } = useToast();
  const [searchParams, setSearchParams] = useSearchParams();

  const role = user?.role;
  const isAllowedAiRole =
    role === "employee" ||
    role === "department_manager" ||
    role === "procurement_officer" ||
    role === "finance_officer";
  const canFilterDepartments =
    role === "procurement_officer" || role === "finance_officer";

  const [activeTab, setActiveTab] = useState<"request_ai" | "pending_reviews">("request_ai");
  const [selectedRequestId, setSelectedRequestId] = useState<string>(
    () => searchParams.get("requestId") ?? ""
  );

  // Pending reviews filters
  const [reviewDeptFilter, setReviewDeptFilter] = useState<string>("");
  const [reviewLimit, setReviewLimit] = useState<number>(50);

  // Cancel job state
  const [cancelTargetJob, setCancelTargetJob] = useState<AIJobPublicRead | null>(null);
  const [cancelReason, setCancelReason] = useState("");
  const [confirmCancelOpen, setConfirmCancelOpen] = useState(false);

  // Single-document inspection state (via GET /documents/{id}/ai-analysis)
  const [inspectedDocId, setInspectedDocId] = useState<string | null>(null);
  const [inspectedDocAnalysis, setInspectedDocAnalysis] =
    useState<DocumentAIAnalysisView | null>(null);
  const [inspectedDocStatus, setInspectedDocStatus] = useState<
    "idle" | "loading" | "not_found" | "stale" | "error"
  >("idle");
  const [inspectedDocError, setInspectedDocError] = useState<unknown>(null);

  const [refreshingJobId, setRefreshingJobId] = useState<string | null>(null);
  const actionInFlightRef = useRef(false);

  const requestsQuery = useQuery({
    queryKey: ["ai", "requests-list"],
    queryFn: () => listPurchaseRequests(),
    enabled: Boolean(user) && isAllowedAiRole && activeTab === "request_ai",
  });

  // Auto-select first request when none selected
  const effectiveRequestId = useMemo(() => {
    const list = requestsQuery.data ?? [];
    if (selectedRequestId) return selectedRequestId;
    return list[0]?.id ?? "";
  }, [requestsQuery.data, selectedRequestId]);

  const documentsQuery = useQuery({
    queryKey: ["ai", "request-documents", effectiveRequestId],
    queryFn: () => listRequestDocuments(effectiveRequestId),
    enabled: Boolean(user) && isAllowedAiRole && activeTab === "request_ai" && Boolean(effectiveRequestId),
  });

  const jobsQuery = useQuery({
    queryKey: ["ai", "request-jobs", effectiveRequestId],
    queryFn: () => listRequestAiJobs(effectiveRequestId),
    enabled: Boolean(user) && isAllowedAiRole && activeTab === "request_ai" && Boolean(effectiveRequestId),
  });

  const analysesQuery = useQuery({
    queryKey: ["ai", "request-analyses", effectiveRequestId],
    queryFn: () => listRequestDocumentAiAnalyses(effectiveRequestId),
    enabled: Boolean(user) && isAllowedAiRole && activeTab === "request_ai" && Boolean(effectiveRequestId),
  });

  const summaryQuery = useQuery({
    queryKey: ["ai", "request-summary", effectiveRequestId],
    queryFn: () => getRequestAiSummary(effectiveRequestId),
    enabled: Boolean(user) && isAllowedAiRole && activeTab === "request_ai" && Boolean(effectiveRequestId),
  });

  // Clear stale summary cache explicitly whenever backend reports AI_SUMMARY_STALE
  useEffect(() => {
    if (
      summaryQuery.isError &&
      summaryQuery.error instanceof ApiError &&
      summaryQuery.error.code === "AI_SUMMARY_STALE"
    ) {
      queryClient.setQueryData(["ai", "request-summary", effectiveRequestId], undefined);
    }
  }, [summaryQuery.isError, summaryQuery.error, queryClient, effectiveRequestId]);

  // Pending reviews tab queries
  const departmentsQuery = useQuery({
    queryKey: ["ai", "departments-ref"],
    queryFn: listDepartmentsReference,
    enabled:
      Boolean(user) &&
      isAllowedAiRole &&
      canFilterDepartments &&
      activeTab === "pending_reviews",
    staleTime: 60_000,
  });

  const pendingReviewsQuery = useQuery({
    queryKey: ["ai", "pending-reviews", reviewDeptFilter, reviewLimit],
    queryFn: () =>
      listPendingAiReviews({
        department_id: canFilterDepartments && reviewDeptFilter ? reviewDeptFilter : undefined,
        limit: reviewLimit,
      }),
    enabled: Boolean(user) && isAllowedAiRole && activeTab === "pending_reviews",
  });

  async function refreshRequestAiData(reqId: string) {
    if (!reqId) return;
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ["ai", "request-jobs", reqId] }),
      queryClient.invalidateQueries({ queryKey: ["ai", "request-analyses", reqId] }),
      queryClient.invalidateQueries({ queryKey: ["ai", "request-summary", reqId] }),
      queryClient.invalidateQueries({ queryKey: ["ai", "pending-reviews"] }),
    ]);
  }

  const triggerDocAnalysisMutation = useMutation({
    mutationFn: async (params: { requestId: string; documentId: string }) => {
      const idemKey = generateIdempotencyKey("ai_doc");
      return triggerDocumentAiAnalysis(params.requestId, params.documentId, idemKey, {
        prompt_version: "v1",
      });
    },
    onSuccess: async (res, vars) => {
      pushToast(
        "success",
        `${AI_DEDUP_LABEL[res.deduplicated_by]} (${AI_JOB_STATUS_LABEL[res.job.status]}).`
      );
      await refreshRequestAiData(vars.requestId);
    },
    onSettled: () => {
      actionInFlightRef.current = false;
    },
  });

  const triggerSummaryMutation = useMutation({
    mutationFn: async (reqId: string) => {
      const idemKey = generateIdempotencyKey("ai_sum");
      return triggerRequestAiSummary(reqId, idemKey, { prompt_version: "v1" });
    },
    onSuccess: async (res, reqId) => {
      pushToast(
        "success",
        `Talep özeti: ${AI_DEDUP_LABEL[res.deduplicated_by]} (${AI_JOB_STATUS_LABEL[res.job.status]}).`
      );
      await refreshRequestAiData(reqId);
    },
    onSettled: () => {
      actionInFlightRef.current = false;
    },
  });

  const cancelJobMutation = useMutation({
    mutationFn: async (params: { jobId: string; reason: string }) =>
      cancelAiJob(params.jobId, params.reason || null),
    onSuccess: async (cancelled) => {
      setConfirmCancelOpen(false);
      setCancelTargetJob(null);
      setCancelReason("");
      pushToast("info", `AI işi (${shortUuid(cancelled.id)}) iptal edildi.`);
      await refreshRequestAiData(cancelled.request_id);
    },
    onError: () => {
      setConfirmCancelOpen(false);
    },
    onSettled: () => {
      actionInFlightRef.current = false;
    },
  });

  function handleSelectRequest(reqId: string) {
    setSelectedRequestId(reqId);
    setInspectedDocId(null);
    setInspectedDocAnalysis(null);
    setInspectedDocStatus("idle");
    setInspectedDocError(null);
    if (reqId) {
      setSearchParams({ requestId: reqId }, { replace: true });
    } else {
      setSearchParams({}, { replace: true });
    }
  }

  function handleTriggerDocAnalysis(documentId: string) {
    if (!effectiveRequestId || actionInFlightRef.current || triggerDocAnalysisMutation.isPending) {
      return;
    }
    actionInFlightRef.current = true;
    triggerDocAnalysisMutation.mutate({ requestId: effectiveRequestId, documentId });
  }

  function handleTriggerSummary() {
    if (!effectiveRequestId || actionInFlightRef.current || triggerSummaryMutation.isPending) {
      return;
    }
    actionInFlightRef.current = true;
    triggerSummaryMutation.mutate(effectiveRequestId);
  }

  function handleConfirmCancelJob() {
    if (!cancelTargetJob || actionInFlightRef.current || cancelJobMutation.isPending) return;
    actionInFlightRef.current = true;
    cancelJobMutation.mutate({
      jobId: cancelTargetJob.id,
      reason: cancelReason.trim(),
    });
  }

  async function handleRefreshSingleJob(jobId: string) {
    if (refreshingJobId !== null) return;
    setRefreshingJobId(jobId);
    try {
      const updated = await getAiJobStatus(jobId);
      pushToast(
        "info",
        `İş durumu yenilendi: ${AI_JOB_STATUS_LABEL[updated.status] ?? updated.status}`
      );
      await refreshRequestAiData(updated.request_id);
    } catch (err) {
      if (err instanceof ApiError) {
        pushToast("error", err.userMessage);
      }
    } finally {
      setRefreshingJobId(null);
    }
  }

  async function handleInspectSingleDocAnalysis(documentId: string) {
    setInspectedDocId(documentId);
    setInspectedDocAnalysis(null);
    setInspectedDocError(null);
    setInspectedDocStatus("loading");
    try {
      const view = await getDocumentAiAnalysis(documentId);
      setInspectedDocAnalysis(view);
      setInspectedDocStatus("idle");
    } catch (err) {
      if (err instanceof ApiError && err.code === "AI_ANALYSIS_STALE") {
        setInspectedDocStatus("stale");
        await queryClient.invalidateQueries({
          queryKey: ["ai", "request-analyses", effectiveRequestId],
        });
      } else if (err instanceof ApiError && err.code === "AI_ANALYSIS_NOT_FOUND") {
        setInspectedDocStatus("not_found");
      } else {
        setInspectedDocStatus("error");
        setInspectedDocError(err);
      }
    }
  }

  if (!user || !isAllowedAiRole) {
    return null;
  }

  const requests = requestsQuery.data ?? [];
  const selectedRequest = requests.find((r) => r.id === effectiveRequestId) ?? null;
  const documents = documentsQuery.data ?? [];
  const docNameMap = new Map(documents.map((d) => [d.id, d.original_filename_sanitized]));
  const jobs = jobsQuery.data ?? [];
  const hasQueuedJobs = jobs.some((j) => j.status === "QUEUED");
  const analyses = analysesQuery.data ?? [];

  const summaryError = summaryQuery.isError ? summaryQuery.error : null;
  const isSummaryNotFound =
    summaryError instanceof ApiError && summaryError.code === "AI_SUMMARY_NOT_FOUND";
  const isSummaryStale =
    summaryError instanceof ApiError && summaryError.code === "AI_SUMMARY_STALE";

  const mutationError =
    triggerDocAnalysisMutation.error ??
    triggerSummaryMutation.error ??
    cancelJobMutation.error ??
    null;

  return (
    <div className="space-y-6">
      {/* Page Header & Tabs */}
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <Sparkles className="h-5 w-5 text-blue-800" aria-hidden="true" />
              <h2 className="text-lg font-semibold text-slate-900">AI Analiz Paneli</h2>
              <StatusBadge label="Danışma Amaçlı — Bağlayıcı Değildir" tone="info" />
            </div>
            <p className="mt-1 text-sm text-slate-600">
              Satın alma belgelerinin yapay zekâ çıkarımlarını, uyuşmazlık bulgularını, kaynaklı
              talep özetlerini ve bekleyen insan inceleme kuyruğunu yönetin. AI çıktıları onay,
              ret veya bütçe kararı yerine geçmez.
            </p>
          </div>
          {activeTab === "request_ai" && effectiveRequestId ? (
            <button
              type="button"
              onClick={() => void refreshRequestAiData(effectiveRequestId)}
              disabled={jobsQuery.isFetching || analysesQuery.isFetching || summaryQuery.isFetching}
              className="inline-flex min-h-[44px] shrink-0 items-center gap-2 rounded-md border border-slate-300 bg-white px-3.5 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
            >
              <RefreshCw
                className={`h-4 w-4 ${jobsQuery.isFetching ? "animate-spin" : ""}`}
                aria-hidden="true"
              />
              Durumları Yenile
            </button>
          ) : null}
        </div>

        <div
          role="tablist"
          aria-label="AI analiz görünümleri"
          className="mt-4 flex flex-wrap gap-2 border-t border-slate-200 pt-3"
        >
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "request_ai"}
            onClick={() => setActiveTab("request_ai")}
            className={`min-h-[44px] rounded-md px-3.5 py-2 text-xs font-semibold transition-colors ${
              activeTab === "request_ai"
                ? "bg-blue-800 text-white"
                : "border border-slate-300 bg-white text-slate-700 hover:bg-slate-50"
            }`}
          >
            Talep Bazlı AI Analiz
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "pending_reviews"}
            onClick={() => setActiveTab("pending_reviews")}
            className={`min-h-[44px] rounded-md px-3.5 py-2 text-xs font-semibold transition-colors ${
              activeTab === "pending_reviews"
                ? "bg-blue-800 text-white"
                : "border border-slate-300 bg-white text-slate-700 hover:bg-slate-50"
            }`}
          >
            Bekleyen İnsan İncelemeleri (Salt-Okunur)
          </button>
        </div>
      </section>

      {mutationError ? (
        <ErrorAlert error={mutationError} title="AI işlemi tamamlanamadı" />
      ) : null}

      {/* ================================================================= */}
      {/* TAB A: Request-Scoped AI Analysis & Summary                       */}
      {/* ================================================================= */}
      {activeTab === "request_ai" ? (
        <div className="space-y-5">
          {/* Request Selector */}
          <section className="rounded-lg border border-slate-200 bg-white p-4">
            {requestsQuery.isLoading ? (
              <LoadingSkeleton rows={2} label="Yetkili satın alma talepleri yükleniyor..." />
            ) : requestsQuery.isError ? (
              <ErrorAlert
                error={requestsQuery.error}
                title="Satın alma talepleri alınamadı"
                onRetry={() => void requestsQuery.refetch()}
              />
            ) : requests.length === 0 ? (
              <EmptyState
                title="Erişim kapsamınızda satın alma talebi bulunmuyor"
                description="AI belge analizi veya talep özeti başlatmak için önce yetki kapsamınızda en az bir satın alma talebi bulunmalıdır."
                action={
                  <Link
                    to="/procurement"
                    className="inline-flex min-h-[44px] items-center rounded-md bg-blue-800 px-4 py-2 text-xs font-semibold text-white hover:bg-blue-900"
                  >
                    Satın Alma Ekranına Git
                  </Link>
                }
              />
            ) : (
              <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
                <div className="flex-1">
                  <label
                    htmlFor="ai-request-select"
                    className="mb-1 block text-xs font-medium text-slate-700"
                  >
                    İncelenecek Satın Alma Talebi
                  </label>
                  <select
                    id="ai-request-select"
                    value={effectiveRequestId}
                    onChange={(e) => handleSelectRequest(e.target.value)}
                    className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
                  >
                    {requests.map((r) => (
                      <option key={r.id} value={r.id}>
                        {r.request_number} — {r.title} ({PURCHASE_STATUS_LABEL[r.status] ?? r.status} · v{r.version})
                      </option>
                    ))}
                  </select>
                </div>

                {selectedRequest ? (
                  <div className="flex flex-wrap items-center gap-2">
                    <Link
                      to={`/procurement/${selectedRequest.id}`}
                      className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md border border-slate-300 bg-white px-3.5 py-2 text-xs font-semibold text-slate-800 hover:bg-slate-50"
                    >
                      <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
                      Talep Detayı
                    </Link>
                    <button
                      type="button"
                      disabled={triggerSummaryMutation.isPending}
                      onClick={handleTriggerSummary}
                      className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md bg-blue-800 px-4 py-2 text-xs font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
                    >
                      <Sparkles className="h-4 w-4" aria-hidden="true" />
                      {triggerSummaryMutation.isPending
                        ? "Kuyruğa Alınıyor..."
                        : "Talep AI Özeti Oluştur"}
                    </button>
                  </div>
                ) : null}
              </div>
            )}
          </section>

          {effectiveRequestId ? (
            <>
              {/* Request Documents — Trigger Document Analysis */}
              <section className="rounded-lg border border-slate-200 bg-white p-5 space-y-3">
                <h3 className="text-base font-semibold text-slate-900">
                  Talep Belgeleri ve Belge AI Analizi Başlatma
                </h3>
                {documentsQuery.isLoading ? (
                  <LoadingSkeleton rows={2} label="Talep belgeleri yükleniyor..." />
                ) : documentsQuery.isError ? (
                  <ErrorAlert
                    error={documentsQuery.error}
                    title="Talep belgeleri alınamadı"
                    onRetry={() => void documentsQuery.refetch()}
                  />
                ) : documents.length === 0 ? (
                  <EmptyState
                    title="Bu talebe ekli belge bulunmuyor"
                    description="Belge AI çıkarımı başlatmak için satın alma talebine önce PDF, PNG veya JPEG belge eklenmelidir."
                  />
                ) : (
                  <ul className="divide-y divide-slate-200 rounded-lg border border-slate-200">
                    {documents.map((doc) => (
                      <li
                        key={doc.id}
                        className="flex flex-col gap-2.5 px-4 py-3 text-xs sm:flex-row sm:items-center sm:justify-between"
                      >
                        <div className="min-w-0">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="truncate font-semibold text-slate-900">
                              {doc.original_filename_sanitized}
                            </span>
                            <StatusBadge
                              label={DOCUMENT_TYPE_LABEL[doc.doc_type] ?? doc.doc_type}
                              tone="neutral"
                            />
                            <StatusBadge
                              label={doc.is_active ? "Aktif" : "Pasif"}
                              tone={doc.is_active ? "success" : "neutral"}
                            />
                          </div>
                          <p className="mt-0.5 text-slate-500">
                            {doc.mime_type_verified} · Belge No: {doc.document_number ?? "—"}
                          </p>
                        </div>

                        <div className="flex flex-wrap items-center gap-2 shrink-0">
                          <button
                            type="button"
                            onClick={() => void handleInspectSingleDocAnalysis(doc.id)}
                            className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md border border-slate-300 bg-white px-3 py-2 text-xs font-medium text-slate-800 hover:bg-slate-50"
                          >
                            <FileSearch className="h-3.5 w-3.5" aria-hidden="true" />
                            Sonucu Kontrol Et
                          </button>
                          {doc.is_active ? (
                            <button
                              type="button"
                              disabled={triggerDocAnalysisMutation.isPending}
                              onClick={() => handleTriggerDocAnalysis(doc.id)}
                              className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md border border-blue-300 bg-blue-50 px-3 py-2 text-xs font-semibold text-blue-900 hover:bg-blue-100 disabled:opacity-50"
                            >
                              <Play className="h-3.5 w-3.5" aria-hidden="true" />
                              Belge Analizi Başlat
                            </button>
                          ) : null}
                        </div>
                      </li>
                    ))}
                  </ul>
                )}

                {/* Single-Document Stale / Not Found / Inspected Banner */}
                {inspectedDocId && inspectedDocStatus === "stale" ? (
                  <div
                    role="status"
                    className="rounded-md border border-amber-300 bg-amber-50 p-3.5 text-xs text-amber-950"
                  >
                    <p className="font-semibold">
                      Belge AI Analizi Güncelliğini Yitirdi (AI_ANALYSIS_STALE)
                    </p>
                    <p className="mt-1">
                      {docNameMap.get(inspectedDocId) ?? shortUuid(inspectedDocId)} belgesi
                      güncellendiği veya pasifleştirildiği için önceki analiz artık geçerli
                      değildir. Yeni analiz başlatabilirsiniz.
                    </p>
                  </div>
                ) : inspectedDocId && inspectedDocStatus === "not_found" ? (
                  <div
                    role="status"
                    className="rounded-md border border-slate-200 bg-slate-50 p-3 text-xs text-slate-700"
                  >
                    Seçilen belge için yayınlanmış güncel bir AI analizi henüz bulunmuyor.
                  </div>
                ) : inspectedDocId && inspectedDocStatus === "error" ? (
                  <ErrorAlert error={inspectedDocError} title="Belge analizi sorgulanamadı" />
                ) : inspectedDocAnalysis ? (
                  <div className="pt-2">
                    <AiDocumentAnalysisCard
                      analysis={inspectedDocAnalysis}
                      documentName={docNameMap.get(inspectedDocAnalysis.document_id)}
                    />
                  </div>
                ) : null}
              </section>

              {/* AI Jobs Queue */}
              <section className="rounded-lg border border-slate-200 bg-white p-5 space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <Clock className="h-4 w-4 text-blue-800" aria-hidden="true" />
                    <h3 className="text-base font-semibold text-slate-900">
                      AI İş Kuyruğu ({jobs.length})
                    </h3>
                  </div>
                </div>

                {hasQueuedJobs ? (
                  <div
                    role="status"
                    className="flex items-start gap-2 rounded-md border border-blue-200 bg-blue-50/70 px-3.5 py-2.5 text-xs text-blue-950"
                  >
                    <Info className="mt-0.5 h-4 w-4 shrink-0 text-blue-800" aria-hidden="true" />
                    <p>
                      Kuyrukta bekleyen (<strong>QUEUED</strong>) işler arka plandaki AI işçi
                      süreci (worker) çalıştırıldığında işlenir. Durumu istediğiniz zaman
                      yenileyebilir veya aktif işi iptal edebilirsiniz.
                    </p>
                  </div>
                ) : null}

                {jobsQuery.isLoading ? (
                  <LoadingSkeleton rows={3} label="AI işleri yükleniyor..." />
                ) : jobsQuery.isError ? (
                  <ErrorAlert
                    error={jobsQuery.error}
                    title="AI iş kuyruğu alınamadı"
                    onRetry={() => void jobsQuery.refetch()}
                  />
                ) : jobs.length === 0 ? (
                  <EmptyState
                    title="Bu talep için AI analiz işi bulunmuyor"
                    description="Yukarıdan bir belge analizi veya talep özeti başlattığınızda iş kayıtları burada listelenecektir."
                  />
                ) : (
                  <ul className="space-y-2.5">
                    {jobs.map((job) => {
                      const active = isAiJobActive(job.status);
                      return (
                        <li
                          key={job.id}
                          className="rounded-lg border border-slate-200 bg-slate-50/60 p-3.5 text-xs"
                        >
                          <div className="flex flex-col gap-2.5 sm:flex-row sm:items-start sm:justify-between">
                            <div className="min-w-0 space-y-1">
                              <div className="flex flex-wrap items-center gap-2">
                                <span className="font-semibold text-slate-900">
                                  {AI_JOB_TYPE_LABEL[job.job_type] ?? job.job_type}
                                </span>
                                <StatusBadge
                                  label={AI_JOB_STATUS_LABEL[job.status] ?? job.status}
                                  tone={AI_JOB_STATUS_TONE[job.status] ?? "neutral"}
                                />
                                <span className="font-mono text-[11px] text-slate-500">
                                  Deneme: {job.attempt_count}/{job.max_attempts}
                                </span>
                              </div>
                              <p className="text-slate-600">
                                {job.document_id
                                  ? `Belge: ${docNameMap.get(job.document_id) ?? shortUuid(job.document_id)} · `
                                  : ""}
                                {job.provider_name} / {job.model_name} ({job.prompt_version}) ·{" "}
                                {formatDateTimeTr(job.created_at)}
                              </p>
                              {job.error_code || job.error_detail_safe ? (
                                <p className="rounded bg-rose-50 px-2.5 py-1.5 text-rose-900">
                                  <strong className="font-mono">{job.error_code ?? "HATA"}</strong>
                                  {job.error_detail_safe ? `: ${job.error_detail_safe}` : ""}
                                </p>
                              ) : null}
                            </div>

                            <div className="flex flex-wrap items-center gap-2 shrink-0">
                              <button
                                type="button"
                                disabled={refreshingJobId === job.id}
                                onClick={() => void handleRefreshSingleJob(job.id)}
                                className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md border border-slate-300 bg-white px-3 py-2 text-xs font-medium text-slate-800 hover:bg-slate-50 disabled:opacity-50"
                              >
                                <RefreshCw
                                  className={`h-3.5 w-3.5 ${refreshingJobId === job.id ? "animate-spin" : ""}`}
                                  aria-hidden="true"
                                />
                                Yenile
                              </button>
                              {active ? (
                                <button
                                  type="button"
                                  onClick={() => {
                                    setCancelTargetJob(job);
                                    setCancelReason("");
                                    setConfirmCancelOpen(true);
                                  }}
                                  className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md border border-rose-300 bg-rose-50 px-3 py-2 text-xs font-semibold text-rose-800 hover:bg-rose-100"
                                >
                                  <Ban className="h-3.5 w-3.5" aria-hidden="true" />
                                  İptal Et
                                </button>
                              ) : null}
                            </div>
                          </div>
                        </li>
                      );
                    })}
                  </ul>
                )}
              </section>

              {/* Current Advisory Request AI Summary */}
              <section className="space-y-3" aria-label="Talep AI özeti">
                <h3 className="text-base font-semibold text-slate-900">
                  Güncel Talep AI Yönetici Özeti
                </h3>
                {summaryQuery.isLoading ? (
                  <LoadingSkeleton rows={3} label="Talep AI özeti yükleniyor..." />
                ) : isSummaryStale ? (
                  <div
                    role="status"
                    className="rounded-lg border border-amber-300 bg-amber-50 p-4 text-sm text-amber-950 space-y-2"
                  >
                    <p className="flex items-center gap-2 font-semibold">
                      <AlertTriangle className="h-4 w-4 text-amber-700" aria-hidden="true" />
                      Önceki AI Özeti Güncelliğini Yitirdi (AI_SUMMARY_STALE)
                    </p>
                    <p className="text-xs">
                      Satın alma talebi, ekli belgeler, kural değerlendirmesi veya belge analizleri
                      değiştiği için eski özet gizlenmiştir. Güncel verilerle yeni bir danışma
                      özeti oluşturabilirsiniz.
                    </p>
                    <button
                      type="button"
                      disabled={triggerSummaryMutation.isPending}
                      onClick={handleTriggerSummary}
                      className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md bg-amber-800 px-3.5 py-2 text-xs font-semibold text-white hover:bg-amber-900"
                    >
                      <Sparkles className="h-3.5 w-3.5" aria-hidden="true" />
                      Güncel AI Özeti Başlat
                    </button>
                  </div>
                ) : isSummaryNotFound ? (
                  <EmptyState
                    title="Yayınlanmış güncel AI özeti bulunmuyor"
                    description="Talep için danışma amaçlı yönetici özeti ve politika atıflarını üretmek üzere 'Talep AI Özeti Oluştur' butonunu kullanabilirsiniz."
                  />
                ) : summaryQuery.isError ? (
                  <ErrorAlert
                    error={summaryQuery.error}
                    title="Talep AI özeti alınamadı"
                    onRetry={() => void summaryQuery.refetch()}
                  />
                ) : summaryQuery.data ? (
                  <AiSummaryCard summary={summaryQuery.data} />
                ) : null}
              </section>

              {/* Current Published Document AI Analyses */}
              <section className="space-y-3" aria-label="Güncel belge AI analizleri">
                <h3 className="text-base font-semibold text-slate-900">
                  Güncel Belge AI Analiz Sonuçları ({analyses.length})
                </h3>
                {analysesQuery.isLoading ? (
                  <LoadingSkeleton rows={4} label="Belge AI analizleri yükleniyor..." />
                ) : analysesQuery.isError ? (
                  <ErrorAlert
                    error={analysesQuery.error}
                    title="Belge AI analizleri alınamadı"
                    onRetry={() => void analysesQuery.refetch()}
                  />
                ) : analyses.length === 0 ? (
                  <EmptyState
                    title="Yayınlanmış güncel belge AI analizi bulunmuyor"
                    description="Tamamlanmış ve güncel belge çıkarım sonuçları oluştuğunda kanıt alıntıları ve uyuşmazlıklarıyla burada görüntülenecektir."
                  />
                ) : (
                  <div className="space-y-4">
                    {analyses.map((ana) => (
                      <AiDocumentAnalysisCard
                        key={ana.id}
                        analysis={ana}
                        documentName={docNameMap.get(ana.document_id)}
                      />
                    ))}
                  </div>
                )}
              </section>
            </>
          ) : null}
        </div>
      ) : null}

      {/* ================================================================= */}
      {/* TAB B: Pending Human Reviews Queue (STRICTLY READ-ONLY)           */}
      {/* ================================================================= */}
      {activeTab === "pending_reviews" ? (
        <div className="space-y-4">
          <div className="flex items-start gap-2.5 rounded-lg border border-amber-200 bg-amber-50/70 p-4 text-xs text-amber-950">
            <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-amber-800" aria-hidden="true" />
            <div>
              <p className="font-semibold">Salt-Okunur İnsan İnceleme Kuyruğu</p>
              <p className="mt-0.5">
                Bu liste henüz insan doğrulaması tamamlanmamış, düşük güven skorlu, uyuşmazlık
                içeren veya prompt-injection uyarısı taşıyan güncel AI belge analizlerini gösterir.
                Nihai kontrol ve onay işlemleri ilgili satın alma talebi ve Onay Merkezi üzerinden
                yürütülür.
              </p>
            </div>
          </div>

          <section className="rounded-lg border border-slate-200 bg-white p-4">
            <div className="flex flex-wrap items-end justify-between gap-3">
              <div className="flex flex-wrap items-end gap-3">
                {canFilterDepartments ? (
                  <div>
                    <label
                      htmlFor="ai-review-dept"
                      className="mb-1 block text-xs font-medium text-slate-700"
                    >
                      Departman Filtresi
                    </label>
                    <select
                      id="ai-review-dept"
                      value={reviewDeptFilter}
                      onChange={(e) => setReviewDeptFilter(e.target.value)}
                      className="min-h-[44px] rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
                    >
                      <option value="">Tüm Departmanlar</option>
                      {(departmentsQuery.data ?? []).map((d) => (
                        <option key={d.id} value={d.id}>
                          {d.name} ({d.code})
                        </option>
                      ))}
                    </select>
                  </div>
                ) : null}

                <div>
                  <label
                    htmlFor="ai-review-limit"
                    className="mb-1 block text-xs font-medium text-slate-700"
                  >
                    Kayıt Sınırı
                  </label>
                  <select
                    id="ai-review-limit"
                    value={reviewLimit}
                    onChange={(e) => setReviewLimit(Number(e.target.value))}
                    className="min-h-[44px] rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
                  >
                    <option value={20}>20 kayıt</option>
                    <option value={50}>50 kayıt</option>
                    <option value={100}>100 kayıt</option>
                    <option value={200}>200 kayıt</option>
                  </select>
                </div>
              </div>

              <button
                type="button"
                onClick={() => void pendingReviewsQuery.refetch()}
                disabled={pendingReviewsQuery.isFetching}
                className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
              >
                <RefreshCw
                  className={`h-3.5 w-3.5 ${pendingReviewsQuery.isFetching ? "animate-spin" : ""}`}
                  aria-hidden="true"
                />
                Kuyruğu Yenile
              </button>
            </div>
          </section>

          {pendingReviewsQuery.isLoading ? (
            <LoadingSkeleton rows={4} label="Bekleyen insan incelemeleri yükleniyor..." />
          ) : pendingReviewsQuery.isError ? (
            <ErrorAlert
              error={pendingReviewsQuery.error}
              title="Bekleyen insan inceleme kuyruğu alınamadı"
              onRetry={() => void pendingReviewsQuery.refetch()}
            />
          ) : (pendingReviewsQuery.data ?? []).length === 0 ? (
            <EmptyState
              title="Bekleyen AI insan incelemesi bulunmuyor"
              description="Erişim kapsamınızda insan incelemesi bekleyen güncel AI belge analizi yoktur."
            />
          ) : (
            <div className="space-y-4">
              {(pendingReviewsQuery.data ?? []).map((item) => (
                <AiDocumentAnalysisCard
                  key={item.id}
                  analysis={item}
                  showRequestLink
                />
              ))}
            </div>
          )}
        </div>
      ) : null}

      {/* Confirm Cancel Active AI Job Dialog */}
      <ConfirmDialog
        open={confirmCancelOpen && cancelTargetJob !== null}
        title="Aktif AI analiz işini iptal ediyorsunuz"
        description="Kuyrukta veya çalışmakta olan bu AI analiz işi atomik olarak iptal edilecektir."
        details={
          cancelTargetJob ? (
            <div className="space-y-2">
              <p className="text-xs text-slate-700">
                İş Türü: <strong>{AI_JOB_TYPE_LABEL[cancelTargetJob.job_type]}</strong> · Durum:{" "}
                <strong>{AI_JOB_STATUS_LABEL[cancelTargetJob.status]}</strong>
              </p>
              <div>
                <label
                  htmlFor="ai-cancel-reason"
                  className="mb-1 block text-xs font-medium text-slate-700"
                >
                  İptal Gerekçesi (Opsiyonel)
                </label>
                <input
                  id="ai-cancel-reason"
                  type="text"
                  maxLength={500}
                  value={cancelReason}
                  onChange={(e) => setCancelReason(e.target.value)}
                  placeholder="Örn. Yeni belge yükleneceği için iptal edildi."
                  className="min-h-[40px] w-full rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900"
                />
              </div>
            </div>
          ) : null
        }
        confirmLabel="İşi İptal Et"
        tone="danger"
        busy={cancelJobMutation.isPending}
        onConfirm={handleConfirmCancelJob}
        onCancel={() => {
          if (!cancelJobMutation.isPending) {
            setConfirmCancelOpen(false);
            setCancelTargetJob(null);
          }
        }}
      />
    </div>
  );
}
