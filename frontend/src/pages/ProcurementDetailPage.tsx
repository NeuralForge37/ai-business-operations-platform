/**
 * Purchase Request Detail, Deterministic Rule Evaluation, Submit & Cancellation Page
 * (/procurement/:requestId) — Paket 3D-1.
 *
 * Security & Correctness invariants:
 * - Loads real detail (GET /requests/{id}), evaluations (GET /requests/{id}/evaluations),
 *   and approval history (GET /requests/{id}/approvals).
 * - Owner-only edit (PATCH /requests/{id}) strictly in DRAFT / NEEDS_REVISION with expected_version.
 * - Deterministic backend rule engine (POST /requests/{id}/evaluate) — never presented as AI.
 * - R007_DUPLICATE finding with evidence.details_restricted=true NEVER reveals or estimates hidden
 *   match counts; renders only backend-sanitized detail & visible_matched_request_numbers if present.
 * - Separate submit (POST /requests/{id}/submit) with ConfirmDialog, expected_version & Idempotency-Key.
 * - Normal cancel (POST /requests/{id}/cancel) for owner in DRAFT/NEEDS_REVISION/IN_REVIEW.
 * - Approved cancel (POST /requests/{id}/cancel-approved) strictly for finance_officer on APPROVED.
 * - Explicit 409 VERSION_CONFLICT recovery banner & double-click lock on all mutations.
 * - Does NOT duplicate Approval Center decision actions; keeps system_admin strictly read-only.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertCircle,
  ArrowLeft,
  Ban,
  CheckCircle2,
  ClipboardCheck,
  Clock,
  Edit3,
  FileText,
  Lock,
  RefreshCw,
  Send,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
} from "lucide-react";
import { useRef, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { ProcurementDocumentsPanel } from "../components/procurement/ProcurementDocumentsPanel";
import { PurchaseRequestForm } from "../components/procurement/PurchaseRequestForm";
import { ConfirmDialog } from "../components/ui/ConfirmDialog";
import { EmptyState, ErrorAlert, LoadingSkeleton, StatusBadge } from "../components/ui/Feedback";
import { useToast } from "../components/ui/Toast";
import { useAuth } from "../context/AuthContext";
import { ApiError, generateIdempotencyKey } from "../lib/apiClient";
import {
  APPROVAL_DECISION_LABEL,
  APPROVAL_STEP_STATUS_LABEL,
  APPROVAL_STEP_STATUS_TONE,
  BUDGET_RESERVATION_LABEL,
  FINDING_DATA_SOURCE_LABEL,
  FINDING_SEVERITY_LABEL,
  FINDING_SEVERITY_TONE,
  formatDateTimeTr,
  formatDateTr,
  formatMoneyTr,
  formatRoleLabel,
  PURCHASE_STATUS_LABEL,
  PURCHASE_STATUS_TONE,
  RISK_LEVEL_LABEL,
  RISK_LEVEL_TONE,
  shortUuid,
} from "../lib/formatters";
import {
  cancelApprovedPurchaseRequest,
  cancelPurchaseRequest,
  evaluatePurchaseRequest,
  getPurchaseRequest,
  getPurchaseRequestApprovals,
  listPurchaseRequestEvaluations,
  listVendorsReference,
  submitPurchaseRequest,
  updatePurchaseRequest,
} from "../lib/procurementApi";
import type {
  PurchaseRequestCreatePayload,
  RuleEvaluationRead,
  ValidationFindingRead,
} from "../types/api";

function FindingCard({ finding }: { finding: ValidationFindingRead }) {
  const isR007Restricted =
    finding.rule_code === "R007_DUPLICATE" && finding.evidence?.details_restricted === true;

  const visibleMatchedNumbers =
    isR007Restricted && Array.isArray(finding.evidence?.visible_matched_request_numbers)
      ? finding.evidence.visible_matched_request_numbers.map(String)
      : [];

  const unrestrictedMatchedNumbers =
    finding.rule_code === "R007_DUPLICATE" &&
    !isR007Restricted &&
    Array.isArray(finding.evidence?.matched_request_numbers)
      ? finding.evidence.matched_request_numbers.map(String)
      : [];

  return (
    <li className="rounded-lg border border-slate-200 bg-slate-50/70 p-3.5 text-sm">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-mono text-xs font-semibold text-slate-800">
              {finding.rule_code}
            </span>
            <StatusBadge
              label={finding.passed ? "Uygun" : FINDING_SEVERITY_LABEL[finding.severity]}
              tone={finding.passed ? "success" : FINDING_SEVERITY_TONE[finding.severity]}
            />
            <span className="rounded bg-white px-2 py-0.5 text-[11px] text-slate-600 ring-1 ring-slate-200">
              {FINDING_DATA_SOURCE_LABEL[finding.data_source] ?? finding.data_source}
            </span>
          </div>
          <p className="mt-1 font-semibold text-slate-900">{finding.title}</p>
        </div>
        <span className="font-mono text-[11px] text-slate-500">{finding.policy_ref}</span>
      </div>

      <p className="mt-1.5 text-xs text-slate-700">{finding.detail}</p>

      {isR007Restricted ? (
        <div className="mt-2 rounded-md border border-amber-200 bg-amber-50/80 px-3 py-2 text-xs text-amber-950">
          <p className="flex items-center gap-1.5 font-medium">
            <Lock className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            Kapsam dışı eşleşme ayrıntıları rolünüz için gizlenmiştir.
          </p>
          {visibleMatchedNumbers.length > 0 ? (
            <p className="mt-1 text-[11px] text-amber-900">
              Erişim kapsamınızdaki eşleşmeler:{" "}
              <span className="font-mono font-semibold">{visibleMatchedNumbers.join(", ")}</span>
            </p>
          ) : null}
        </div>
      ) : unrestrictedMatchedNumbers.length > 0 ? (
        <p className="mt-2 text-xs text-slate-600">
          Eşleşen talepler:{" "}
          <span className="font-mono font-semibold text-slate-800">
            {unrestrictedMatchedNumbers.join(", ")}
          </span>
        </p>
      ) : null}
    </li>
  );
}

export function ProcurementDetailPage() {
  const { requestId = "" } = useParams<{ requestId: string }>();
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const { pushToast } = useToast();

  const [isEditing, setIsEditing] = useState(false);
  const [versionConflict, setVersionConflict] = useState(false);
  const [selectedEvalId, setSelectedEvalId] = useState<string | null>(null);

  const [confirmSubmitOpen, setConfirmSubmitOpen] = useState(false);

  const [cancelReason, setCancelReason] = useState("");
  const [cancelReasonError, setCancelReasonError] = useState<string | null>(null);
  const [confirmCancelMode, setConfirmCancelMode] = useState<"normal" | "approved" | null>(null);

  const actionInFlightRef = useRef(false);

  const requestQuery = useQuery({
    queryKey: ["procurement", "request", requestId],
    queryFn: () => getPurchaseRequest(requestId),
    enabled: Boolean(user) && Boolean(requestId),
  });

  const evaluationsQuery = useQuery({
    queryKey: ["procurement", "evaluations", requestId],
    queryFn: () => listPurchaseRequestEvaluations(requestId),
    enabled: Boolean(user) && Boolean(requestId) && requestQuery.isSuccess,
  });

  const approvalsQuery = useQuery({
    queryKey: ["procurement", "approvals", requestId],
    queryFn: () => getPurchaseRequestApprovals(requestId),
    enabled: Boolean(user) && Boolean(requestId) && requestQuery.isSuccess,
  });

  const req = requestQuery.data;
  const role = user?.role;
  const isAdmin = role === "system_admin";
  const isHr = role === "hr_officer";
  const isFinance = role === "finance_officer";
  const isOwner = Boolean(user && req && user.id === req.requester_id);

  const canEdit = Boolean(
    req &&
      isOwner &&
      !isAdmin &&
      !isHr &&
      (req.status === "DRAFT" || req.status === "NEEDS_REVISION")
  );

  const canSubmit = canEdit;

  const canNormalCancel = Boolean(
    req &&
      isOwner &&
      !isAdmin &&
      !isHr &&
      (req.status === "DRAFT" || req.status === "NEEDS_REVISION" || req.status === "IN_REVIEW")
  );

  const canApprovedCancel = Boolean(req && isFinance && req.status === "APPROVED");

  const canEvaluate = Boolean(
    req &&
      !isAdmin &&
      (req.status === "DRAFT" ||
        req.status === "NEEDS_REVISION" ||
        req.status === "IN_REVIEW" ||
        req.status === "SUBMITTED" ||
        req.status === "ANALYZING")
  );

  const vendorsQuery = useQuery({
    queryKey: ["procurement", "vendors-ref"],
    queryFn: listVendorsReference,
    enabled: Boolean(user) && canEdit && isEditing,
    staleTime: 60_000,
  });

  async function refreshQueries() {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ["procurement", "request", requestId] }),
      queryClient.invalidateQueries({ queryKey: ["procurement", "evaluations", requestId] }),
      queryClient.invalidateQueries({ queryKey: ["procurement", "approvals", requestId] }),
      queryClient.invalidateQueries({ queryKey: ["procurement", "requests"] }),
      queryClient.invalidateQueries({ queryKey: ["approvals"] }),
      queryClient.invalidateQueries({ queryKey: ["tasks"] }),
      queryClient.invalidateQueries({ queryKey: ["notifications"] }),
      queryClient.invalidateQueries({ queryKey: ["overview"] }),
    ]);
  }

  async function reloadAllData() {
    setVersionConflict(false);
    await refreshQueries();
  }

  function handleConflictIfNeeded(err: unknown) {
    if (err instanceof ApiError && err.status === 409 && err.code === "VERSION_CONFLICT") {
      setVersionConflict(true);
    }
  }

  const updateMutation = useMutation({
    mutationFn: async (payload: PurchaseRequestCreatePayload) => {
      if (!req) throw new Error("Request not loaded");
      return updatePurchaseRequest(requestId, {
        ...payload,
        expected_version: req.version,
      });
    },
    onSuccess: async (updated) => {
      setIsEditing(false);
      setVersionConflict(false);
      pushToast("success", `${updated.request_number} (v${updated.version}) güncellendi.`);
      await reloadAllData();
    },
    onError: (err) => {
      handleConflictIfNeeded(err);
    },
    onSettled: () => {
      actionInFlightRef.current = false;
    },
  });

  const evaluateMutation = useMutation({
    mutationFn: async () => {
      if (!req) throw new Error("Request not loaded");
      return evaluatePurchaseRequest(requestId, req.version);
    },
    onSuccess: async (evaluation) => {
      setVersionConflict(false);
      setSelectedEvalId(evaluation.id);
      pushToast(
        "success",
        `Deterministik kural değerlendirmesi tamamlandı (${RISK_LEVEL_LABEL[evaluation.risk_level]} · Skor: ${evaluation.risk_score}).`
      );
      await reloadAllData();
    },
    onError: (err) => {
      handleConflictIfNeeded(err);
    },
    onSettled: () => {
      actionInFlightRef.current = false;
    },
  });

  const submitMutation = useMutation({
    mutationFn: async () => {
      if (!req) throw new Error("Request not loaded");
      const idemKey = generateIdempotencyKey("pr_submit");
      return submitPurchaseRequest(requestId, req.version, idemKey);
    },
    onSuccess: async (res) => {
      setConfirmSubmitOpen(false);
      setVersionConflict(false);
      setIsEditing(false);
      pushToast(
        "success",
        `${res.request_number} onaya gönderildi (${PURCHASE_STATUS_LABEL[res.status] ?? res.status}).`
      );
      await reloadAllData();
    },
    onError: (err) => {
      setConfirmSubmitOpen(false);
      handleConflictIfNeeded(err);
    },
    onSettled: () => {
      actionInFlightRef.current = false;
    },
  });

  const cancelMutation = useMutation({
    mutationFn: async (params: { mode: "normal" | "approved"; reason: string }) => {
      if (!req) throw new Error("Request not loaded");
      const idemKey = generateIdempotencyKey(
        params.mode === "approved" ? "pr_cancel_apr" : "pr_cancel"
      );
      const body = {
        expected_version: req.version,
        reason: params.reason,
      };
      return params.mode === "approved"
        ? cancelApprovedPurchaseRequest(requestId, body, idemKey)
        : cancelPurchaseRequest(requestId, body, idemKey);
    },
    onSuccess: async (cancelled, vars) => {
      setConfirmCancelMode(null);
      setCancelReason("");
      setCancelReasonError(null);
      setVersionConflict(false);
      setIsEditing(false);
      pushToast(
        "success",
        vars.mode === "approved"
          ? `${cancelled.request_number} onaylı iptal edildi ve ayrılan bütçe serbest bırakıldı.`
          : `${cancelled.request_number} iptal edildi.`
      );
      await reloadAllData();
    },
    onError: (err) => {
      setConfirmCancelMode(null);
      handleConflictIfNeeded(err);
    },
    onSettled: () => {
      actionInFlightRef.current = false;
    },
  });

  function handleUpdateSubmit(payload: PurchaseRequestCreatePayload) {
    if (!canEdit || actionInFlightRef.current || updateMutation.isPending) return;
    actionInFlightRef.current = true;
    updateMutation.mutate(payload);
  }

  function handleEvaluateClick() {
    if (!canEvaluate || actionInFlightRef.current || evaluateMutation.isPending) return;
    actionInFlightRef.current = true;
    evaluateMutation.mutate();
  }

  function handleConfirmSubmit() {
    if (!canSubmit || actionInFlightRef.current || submitMutation.isPending) return;
    actionInFlightRef.current = true;
    submitMutation.mutate();
  }

  function requestCancelConfirm(mode: "normal" | "approved") {
    const trimmed = cancelReason.trim();
    if (trimmed.length < 5) {
      setCancelReasonError("İptal gerekçesi en az 5 karakter olmalıdır.");
      return;
    }
    if (trimmed.length > 300) {
      setCancelReasonError("İptal gerekçesi en fazla 300 karakter olabilir.");
      return;
    }
    setCancelReasonError(null);
    setConfirmCancelMode(mode);
  }

  function handleConfirmCancel() {
    if (!confirmCancelMode || actionInFlightRef.current || cancelMutation.isPending) return;
    actionInFlightRef.current = true;
    cancelMutation.mutate({ mode: confirmCancelMode, reason: cancelReason.trim() });
  }

  if (!user) return null;

  if (requestQuery.isLoading) {
    return <LoadingSkeleton rows={6} label="Satın alma talebi detayı yükleniyor..." />;
  }

  if (requestQuery.isError) {
    return (
      <div className="space-y-4">
        <Link
          to="/procurement"
          className="inline-flex min-h-[44px] items-center gap-1.5 text-sm font-medium text-blue-800 hover:underline"
        >
          <ArrowLeft className="h-4 w-4" aria-hidden="true" />
          Satın Alma Listesine Dön
        </Link>
        <ErrorAlert
          error={requestQuery.error}
          title="Satın alma talebi alınamadı"
          onRetry={() => void requestQuery.refetch()}
        />
      </div>
    );
  }

  if (!req) {
    return (
      <EmptyState
        title="Satın alma talebi bulunamadı"
        description="İstenen satın alma talebi mevcut değil veya erişim kapsamınız dışında."
      />
    );
  }

  const evaluations: RuleEvaluationRead[] = evaluationsQuery.data ?? [];
  const activeEvaluation: RuleEvaluationRead | null =
    (selectedEvalId ? evaluations.find((e) => e.id === selectedEvalId) : null) ??
    evaluations[0] ??
    null;

  const workflows = approvalsQuery.data?.workflows ?? [];
  const latestWorkflow = workflows.at(-1) ?? null;

  const mutationError =
    updateMutation.error ??
    evaluateMutation.error ??
    submitMutation.error ??
    cancelMutation.error ??
    null;

  return (
    <div className="space-y-5">
      {/* Top Bar */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <Link
          to="/procurement"
          className="inline-flex min-h-[44px] items-center gap-1.5 text-sm font-medium text-blue-800 hover:underline"
        >
          <ArrowLeft className="h-4 w-4" aria-hidden="true" />
          Satın Alma Listesine Dön
        </Link>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => void reloadAllData()}
            disabled={requestQuery.isFetching}
            className="inline-flex min-h-[44px] items-center gap-2 rounded-md border border-slate-300 bg-white px-3.5 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
          >
            <RefreshCw
              className={`h-4 w-4 ${requestQuery.isFetching ? "animate-spin" : ""}`}
              aria-hidden="true"
            />
            Veriyi Yenile
          </button>
          {!isAdmin && !isHr ? (
            <Link
              to={`/ai?requestId=${encodeURIComponent(req.id)}`}
              className="inline-flex min-h-[44px] items-center gap-2 rounded-md border border-blue-300 bg-white px-3.5 py-2 text-sm font-semibold text-blue-900 hover:bg-blue-50"
            >
              <Sparkles className="h-4 w-4" aria-hidden="true" />
              AI Analiz Panelinde Aç
            </Link>
          ) : null}
          {canEdit ? (
            <button
              type="button"
              onClick={() => setIsEditing((prev) => !prev)}
              className="inline-flex min-h-[44px] items-center gap-2 rounded-md border border-blue-300 bg-blue-50 px-3.5 py-2 text-sm font-semibold text-blue-900 hover:bg-blue-100"
            >
              <Edit3 className="h-4 w-4" aria-hidden="true" />
              {isEditing ? "Düzenlemeyi Kapat" : "Taslağı Düzenle"}
            </button>
          ) : null}
        </div>
      </div>

      {/* Explicit 409 VERSION_CONFLICT Banner */}
      {versionConflict ? (
        <div
          role="alert"
          className="rounded-lg border border-orange-300 bg-orange-50 p-4 text-sm text-orange-950"
        >
          <p className="font-semibold">
            Kayıt Başka Bir İşlem Tarafından Güncellendi (409 VERSION_CONFLICT)
          </p>
          <p className="mt-1">
            Bu satın alma talebinin sürümü değişti. Güncel veriyi yüklemeden düzenleme, gönderim
            veya iptal yapılamaz.
          </p>
          <button
            type="button"
            onClick={() => void reloadAllData()}
            className="mt-3 inline-flex min-h-[44px] items-center gap-2 rounded-md border border-orange-400 bg-white px-3.5 py-2 text-xs font-semibold text-orange-900 hover:bg-orange-100"
          >
            <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
            Güncel Sürümü Yeniden Yükle
          </button>
        </div>
      ) : null}

      {mutationError && !versionConflict ? (
        <ErrorAlert error={mutationError} title="İşlem tamamlanamadı" />
      ) : null}

      {/* Read-only System Admin notice (defense-in-depth) */}
      {isAdmin ? (
        <div
          role="status"
          className="rounded-lg border border-slate-300 bg-slate-100 px-4 py-3 text-xs text-slate-700"
        >
          Sistem yöneticisi salt-okunur görünümündesiniz. Talep düzenleme, kural değerlendirme,
          onaya gönderim ve iptal işlemleri kapalıdır.
        </div>
      ) : null}

      {/* Summary Card */}
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-mono text-xs font-semibold text-blue-900">
                {req.request_number}
              </span>
              <StatusBadge
                label={PURCHASE_STATUS_LABEL[req.status] ?? req.status}
                tone={PURCHASE_STATUS_TONE[req.status] ?? "neutral"}
              />
              {req.risk_level ? (
                <StatusBadge
                  label={`${RISK_LEVEL_LABEL[req.risk_level]}${req.risk_score !== null ? ` (${req.risk_score})` : ""}`}
                  tone={RISK_LEVEL_TONE[req.risk_level]}
                />
              ) : null}
              <span className="rounded bg-slate-100 px-2 py-0.5 font-mono text-xs text-slate-600">
                v{req.version}
              </span>
            </div>
            <h2 className="mt-2 text-lg font-semibold text-slate-900">{req.title}</h2>
          </div>

          <div className="rounded-lg border border-slate-200 bg-slate-50 px-4 py-2.5 text-left sm:text-right">
            <p className="text-[11px] font-medium text-slate-500 uppercase">Beyan Edilen Tutar</p>
            <p className="mt-0.5 text-xl font-bold text-slate-900 tabular-nums">
              {formatMoneyTr(req.declared_amount, req.currency)}
            </p>
            <p className="text-xs text-slate-600 tabular-nums">
              Kalem Toplamı: {formatMoneyTr(req.computed_total, req.currency)}
            </p>
            {req.currency !== "TRY" && req.base_currency_amount ? (
              <p className="text-xs text-slate-600 tabular-nums">
                TL Eşdeğeri: {formatMoneyTr(req.base_currency_amount, "TRY")}
                {req.fx_rate_used ? ` (Kur: ${req.fx_rate_used})` : ""}
              </p>
            ) : null}
          </div>
        </div>

        <dl className="mt-5 grid grid-cols-1 gap-4 border-t border-slate-200 pt-4 text-sm sm:grid-cols-2 lg:grid-cols-4">
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Kategori</dt>
            <dd className="mt-1 font-medium text-slate-900">{req.category}</dd>
          </div>
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Bütçe Dönemi</dt>
            <dd className="mt-1 text-slate-800 tabular-nums">
              {req.fiscal_year} / Q{req.fiscal_quarter}
            </dd>
          </div>
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Tedarikçi</dt>
            <dd className="mt-1 text-slate-800">
              {req.vendor_name_input || (req.vendor_id ? shortUuid(req.vendor_id) : "Belirtilmedi")}
            </dd>
          </div>
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">İhtiyaç Tarihi</dt>
            <dd className="mt-1 text-slate-800 tabular-nums">
              {formatDateTr(req.needed_by_date)}
            </dd>
          </div>
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Hesaplanan Ara Toplam</dt>
            <dd className="mt-1 text-slate-800 tabular-nums">
              {formatMoneyTr(req.computed_subtotal, req.currency)}
            </dd>
          </div>
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Hesaplanan Vergi</dt>
            <dd className="mt-1 text-slate-800 tabular-nums">
              {formatMoneyTr(req.computed_tax_total, req.currency)}
            </dd>
          </div>
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Gönderim Zamanı</dt>
            <dd className="mt-1 text-slate-800 tabular-nums">
              {formatDateTimeTr(req.submitted_at)}
            </dd>
          </div>
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Son Güncelleme</dt>
            <dd className="mt-1 text-slate-800 tabular-nums">
              {formatDateTimeTr(req.updated_at)}
            </dd>
          </div>
        </dl>

        <div className="mt-5 space-y-4 border-t border-slate-200 pt-4">
          <div>
            <h3 className="flex items-center gap-1.5 text-xs font-semibold text-slate-600 uppercase">
              <FileText className="h-3.5 w-3.5" aria-hidden="true" />
              Talep Açıklaması
            </h3>
            <p className="mt-1.5 whitespace-pre-wrap text-sm text-slate-800">{req.description}</p>
          </div>

          {req.items.length > 0 ? (
            <div>
              <h3 className="mb-2 text-xs font-semibold text-slate-600 uppercase">
                Talep Kalemleri ({req.items.length})
              </h3>
              <div className="hidden overflow-x-auto rounded-lg border border-slate-200 md:block">
                <table className="w-full border-collapse text-left text-xs">
                  <thead className="border-b border-slate-200 bg-slate-50 text-slate-600 uppercase">
                    <tr>
                      <th className="px-3 py-2 font-semibold">Kalem</th>
                      <th className="px-3 py-2 font-semibold">Miktar</th>
                      <th className="px-3 py-2 font-semibold">Birim Fiyat</th>
                      <th className="px-3 py-2 font-semibold">Vergi</th>
                      <th className="px-3 py-2 text-right font-semibold">Satır Toplamı</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-200">
                    {req.items.map((line) => (
                      <tr key={line.id}>
                        <td className="px-3 py-2 font-medium text-slate-900">{line.description}</td>
                        <td className="px-3 py-2 text-slate-700 tabular-nums">
                          {line.quantity} {line.unit}
                        </td>
                        <td className="px-3 py-2 text-slate-700 tabular-nums">
                          {formatMoneyTr(line.unit_price, req.currency)}
                        </td>
                        <td className="px-3 py-2 text-slate-700 tabular-nums">
                          {formatMoneyTr(line.line_tax, req.currency)}
                        </td>
                        <td className="px-3 py-2 text-right font-semibold text-slate-900 tabular-nums">
                          {formatMoneyTr(line.line_total, req.currency)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>

              <div className="space-y-2 md:hidden">
                {req.items.map((line) => (
                  <div
                    key={line.id}
                    className="rounded-md border border-slate-200 bg-slate-50 p-3 text-xs"
                  >
                    <p className="font-semibold text-slate-900">{line.description}</p>
                    <div className="mt-1 flex justify-between text-slate-600 tabular-nums">
                      <span>
                        {line.quantity} {line.unit} × {formatMoneyTr(line.unit_price, req.currency)}
                      </span>
                      <span className="font-semibold text-slate-900">
                        {formatMoneyTr(line.line_total, req.currency)}
                      </span>
                    </div>
                  </div>
                ))}
              </div>
            </div>
          ) : null}
        </div>
      </section>

      {/* Owner Edit Form (DRAFT / NEEDS_REVISION only) */}
      {canEdit && isEditing ? (
        <section
          aria-label="Satın alma talebini düzenle"
          className="rounded-lg border border-blue-200 bg-white p-5"
        >
          <h3 className="mb-3 text-base font-semibold text-slate-900">
            Talebi Düzenle (Beklenen Sürüm: v{req.version})
          </h3>
          <PurchaseRequestForm
            mode="edit"
            initialRequest={req}
            vendors={vendorsQuery.data ?? []}
            vendorsLoading={vendorsQuery.isLoading}
            submitting={updateMutation.isPending}
            submitLabel="Değişiklikleri Kaydet"
            onSubmitPayload={handleUpdateSubmit}
            onCancel={() => setIsEditing(false)}
          />
        </section>
      ) : null}

      {/* Separate Lifecycle Actions: Submit & Cancel */}
      {canSubmit || canNormalCancel || canApprovedCancel ? (
        <section className="rounded-lg border border-slate-200 bg-white p-5 space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h3 className="text-base font-semibold text-slate-900">Talep Yaşam Döngüsü İşlemleri</h3>
              <p className="mt-0.5 text-xs text-slate-600">
                Onaya gönderim ve iptal işlemleri benzersiz Idempotency-Key ve sürüm kontrolü
                (v{req.version}) ile yürütülür.
              </p>
            </div>
            {canSubmit ? (
              <button
                type="button"
                disabled={submitMutation.isPending || cancelMutation.isPending}
                onClick={() => setConfirmSubmitOpen(true)}
                className="inline-flex min-h-[44px] items-center gap-2 rounded-md bg-emerald-700 px-4 py-2 text-sm font-semibold text-white hover:bg-emerald-800 disabled:opacity-50"
              >
                <Send className="h-4 w-4" aria-hidden="true" />
                Onaya Gönder
              </button>
            ) : null}
          </div>

          {canNormalCancel || canApprovedCancel ? (
            <div className="rounded-lg border border-rose-200 bg-rose-50/50 p-4 space-y-3">
              <div>
                <h4 className="text-sm font-semibold text-rose-950">
                  {canApprovedCancel
                    ? "Onaylı Talebi İptal Et ve Bütçeyi Serbest Bırak (Finans Yetkisi)"
                    : "Satın Alma Talebini İptal Et"}
                </h4>
                <p className="mt-0.5 text-xs text-rose-900/80">
                  {canApprovedCancel
                    ? "Bu işlem onaylanmış talebi CANCELLED durumuna alır ve ayrılmış departman bütçesini serbest bırakır."
                    : "İptal işlemi geri alınamaz. En az 5 karakterlik gerekçe girilmelidir."}
                </p>
              </div>
              <div>
                <label
                  htmlFor="pr-cancel-reason"
                  className="mb-1 block text-xs font-medium text-rose-950"
                >
                  İptal Gerekçesi (En az 5 karakter) <span className="text-rose-600">*</span>
                </label>
                <textarea
                  id="pr-cancel-reason"
                  rows={2}
                  value={cancelReason}
                  onChange={(e) => {
                    setCancelReason(e.target.value);
                    if (cancelReasonError) setCancelReasonError(null);
                  }}
                  placeholder="İptal nedenini açıkça belirtin..."
                  className="w-full rounded-md border border-rose-300 bg-white px-3 py-2 text-sm text-slate-900 focus:border-rose-600 focus:outline-none"
                />
                {cancelReasonError ? (
                  <p role="alert" className="mt-1 flex items-center gap-1 text-xs text-rose-700">
                    <AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />
                    {cancelReasonError}
                  </p>
                ) : null}
              </div>
              <div>
                <button
                  type="button"
                  disabled={cancelMutation.isPending || submitMutation.isPending}
                  onClick={() =>
                    requestCancelConfirm(canApprovedCancel ? "approved" : "normal")
                  }
                  className="inline-flex min-h-[44px] items-center gap-2 rounded-md bg-rose-700 px-4 py-2 text-sm font-semibold text-white hover:bg-rose-800 disabled:opacity-50"
                >
                  <Ban className="h-4 w-4" aria-hidden="true" />
                  {canApprovedCancel ? "Onaylı Talebi İptal Et" : "Talebi İptal Et"}
                </button>
              </div>
            </div>
          ) : null}
        </section>
      ) : null}

      {/* Procurement Documents Panel (Paket 3D-2) */}
      <ProcurementDocumentsPanel
        requestId={req.id}
        requestVersion={req.version}
        canManageDocuments={canEdit}
        isSystemAdmin={isAdmin}
        onRequestMutated={refreshQueries}
        onVersionConflict={() => setVersionConflict(true)}
      />

      {/* Deterministic Rule Evaluation Engine (NOT AI!) */}
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <div className="flex items-center gap-2">
              <ClipboardCheck className="h-4 w-4 text-blue-800" aria-hidden="true" />
              <h3 className="text-base font-semibold text-slate-900">
                Deterministik Kural Değerlendirmesi
              </h3>
            </div>
            <p className="mt-0.5 text-xs text-slate-600">
              Backend kural motoru bütçe, teklif eşiği, tedarikçi durumu, kur ve mükerrer belge
              kurallarını deterministik olarak değerlendirir (AI analizi değildir).
            </p>
          </div>
          {canEvaluate ? (
            <button
              type="button"
              disabled={evaluateMutation.isPending}
              onClick={handleEvaluateClick}
              className="inline-flex min-h-[44px] items-center gap-2 rounded-md border border-blue-300 bg-blue-50 px-4 py-2 text-sm font-semibold text-blue-900 hover:bg-blue-100 disabled:opacity-50"
            >
              <ShieldCheck className="h-4 w-4" aria-hidden="true" />
              {evaluateMutation.isPending
                ? "Kurallar Çalıştırılıyor..."
                : "Kural Değerlendirmesi Çalıştır"}
            </button>
          ) : null}
        </div>

        <div className="mt-4">
          {evaluationsQuery.isLoading ? (
            <LoadingSkeleton rows={3} label="Değerlendirme geçmişi yükleniyor..." />
          ) : evaluationsQuery.isError ? (
            <ErrorAlert
              error={evaluationsQuery.error}
              title="Kural değerlendirme geçmişi alınamadı"
              onRetry={() => void evaluationsQuery.refetch()}
            />
          ) : !activeEvaluation ? (
            <EmptyState
              title="Henüz kural değerlendirmesi çalıştırılmadı"
              description="Onaya göndermeden önce deterministik kural değerlendirmesini çalıştırarak engelleyici bulguları ve önerilen onay zincirini görebilirsiniz."
            />
          ) : (
            <div className="space-y-4">
              {evaluations.length > 1 ? (
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-xs font-medium text-slate-600">Değerlendirme Geçmişi:</span>
                  {evaluations.map((ev, idx) => (
                    <button
                      key={ev.id}
                      type="button"
                      onClick={() => setSelectedEvalId(ev.id)}
                      className={`min-h-[36px] rounded-md border px-2.5 py-1 text-xs font-medium ${
                        ev.id === activeEvaluation.id
                          ? "border-blue-700 bg-blue-800 text-white"
                          : "border-slate-300 bg-white text-slate-700 hover:bg-slate-50"
                      }`}
                    >
                      #{evaluations.length - idx} · v{ev.request_version} ({formatDateTimeTr(ev.evaluated_at)})
                    </button>
                  ))}
                </div>
              ) : null}

              <div className="grid grid-cols-1 gap-3 rounded-lg border border-slate-200 bg-slate-50 p-4 text-xs sm:grid-cols-2 lg:grid-cols-4">
                <div>
                  <p className="text-slate-500 uppercase">Risk Seviyesi / Skor</p>
                  <div className="mt-1 flex items-center gap-2">
                    <StatusBadge
                      label={RISK_LEVEL_LABEL[activeEvaluation.risk_level]}
                      tone={RISK_LEVEL_TONE[activeEvaluation.risk_level]}
                    />
                    <span className="font-mono font-semibold text-slate-900">
                      {activeEvaluation.risk_score}
                    </span>
                  </div>
                </div>
                <div>
                  <p className="text-slate-500 uppercase">Engelleyici Bulgu</p>
                  <p className="mt-1 flex items-center gap-1 font-semibold text-slate-900">
                    {activeEvaluation.has_blocking_findings ? (
                      <>
                        <ShieldAlert className="h-4 w-4 text-rose-700" aria-hidden="true" />
                        <span className="text-rose-700">Var (Gönderim Engelli)</span>
                      </>
                    ) : (
                      <>
                        <CheckCircle2 className="h-4 w-4 text-emerald-700" aria-hidden="true" />
                        <span className="text-emerald-800">Yok</span>
                      </>
                    )}
                  </p>
                </div>
                <div>
                  <p className="text-slate-500 uppercase">Önerilen Onay Zinciri</p>
                  <p className="mt-1 font-medium text-slate-900">
                    {activeEvaluation.recommended_approval_chain.length > 0
                      ? activeEvaluation.recommended_approval_chain
                          .map((r) => formatRoleLabel(r))
                          .join(" → ")
                      : "—"}
                  </p>
                </div>
                <div>
                  <p className="text-slate-500 uppercase">Değerlendirme Zamanı</p>
                  <p className="mt-1 text-slate-800 tabular-nums">
                    v{activeEvaluation.request_version} · {formatDateTimeTr(activeEvaluation.evaluated_at)}
                  </p>
                </div>
              </div>

              <ul className="space-y-2.5">
                {activeEvaluation.findings.map((f) => (
                  <FindingCard key={f.id} finding={f} />
                ))}
              </ul>
            </div>
          )}
        </div>
      </section>

      {/* Approval History (Read-Only — Decision execution stays in Approval Center) */}
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Clock className="h-4 w-4 text-blue-800" aria-hidden="true" />
            <h3 className="text-base font-semibold text-slate-900">Onay Zinciri ve Karar Geçmişi</h3>
          </div>
          {role === "department_manager" ||
          role === "procurement_officer" ||
          role === "finance_officer" ? (
            <Link
              to="/approvals"
              className="text-xs font-semibold text-blue-800 hover:underline"
            >
              Onay Merkezine Git →
            </Link>
          ) : null}
        </div>

        <div className="mt-4">
          {approvalsQuery.isLoading ? (
            <LoadingSkeleton rows={3} label="Onay geçmişi yükleniyor..." />
          ) : approvalsQuery.isError ? (
            <ErrorAlert
              error={approvalsQuery.error}
              title="Onay geçmişi alınamadı"
              onRetry={() => void approvalsQuery.refetch()}
            />
          ) : !latestWorkflow ? (
            <EmptyState
              title="Henüz onay döngüsü başlamadı"
              description="Talep onaya gönderildiğinde belirlenen onay adımları ve karar kayıtları burada görünecektir."
            />
          ) : (
            <div className="space-y-4">
              <div className="flex flex-wrap items-center gap-2 text-xs text-slate-600">
                <StatusBadge label={`Döngü #${latestWorkflow.cycle_no}`} tone="neutral" />
                <StatusBadge
                  label={
                    BUDGET_RESERVATION_LABEL[latestWorkflow.reservation_status] ??
                    latestWorkflow.reservation_status
                  }
                  tone={latestWorkflow.reservation_status === "COMMITTED" ? "success" : "neutral"}
                />
                {latestWorkflow.reserved_amount ? (
                  <span className="font-medium text-slate-800 tabular-nums">
                    Ayrılan Bütçe: {formatMoneyTr(latestWorkflow.reserved_amount, "TRY")}
                  </span>
                ) : null}
              </div>

              <ol className="divide-y divide-slate-200 rounded-lg border border-slate-200">
                {latestWorkflow.steps.map((st) => {
                  const decision = latestWorkflow.decisions.find((d) => d.step_id === st.id);
                  return (
                    <li
                      key={st.id}
                      className="flex flex-col gap-1.5 px-4 py-3 text-sm sm:flex-row sm:items-center sm:justify-between"
                    >
                      <div>
                        <p className="font-medium text-slate-900">
                          Adım {st.step_order}: {formatRoleLabel(st.required_role)}
                          {st.is_final_step ? " (Son Adım)" : ""}
                        </p>
                        {decision ? (
                          <p className="mt-0.5 text-xs text-slate-600">
                            Karar: <strong>{APPROVAL_DECISION_LABEL[decision.decision]}</strong>
                            {decision.summary_only
                              ? " · (Gerekçe rol kapsamı nedeniyle gizli)"
                              : decision.reason
                                ? ` · ${decision.reason}`
                                : ""}
                          </p>
                        ) : null}
                      </div>
                      <div className="flex items-center gap-2">
                        <StatusBadge
                          label={APPROVAL_STEP_STATUS_LABEL[st.status] ?? st.status}
                          tone={APPROVAL_STEP_STATUS_TONE[st.status] ?? "neutral"}
                        />
                        {st.decided_at ? (
                          <span className="text-xs text-slate-500 tabular-nums">
                            {formatDateTimeTr(st.decided_at)}
                          </span>
                        ) : null}
                      </div>
                    </li>
                  );
                })}
              </ol>
            </div>
          )}
        </div>
      </section>

      {/* Confirm Submit Dialog */}
      <ConfirmDialog
        open={confirmSubmitOpen}
        title="Satın alma talebini onaya gönderiyorsunuz"
        description="Talep deterministik kural kontrolünden geçirilerek onay iş akışına alınacaktır. Devam etmek istiyor musunuz?"
        details={
          <dl className="space-y-1.5">
            <div className="flex justify-between gap-2">
              <dt className="text-slate-500">Talep:</dt>
              <dd className="font-semibold text-slate-900">{req.request_number}</dd>
            </div>
            <div className="flex justify-between gap-2">
              <dt className="text-slate-500">Beyan Tutar:</dt>
              <dd className="font-semibold text-slate-900 tabular-nums">
                {formatMoneyTr(req.declared_amount, req.currency)}
              </dd>
            </div>
            <div className="flex justify-between gap-2">
              <dt className="text-slate-500">Beklenen Sürüm:</dt>
              <dd className="font-mono text-slate-900">v{req.version}</dd>
            </div>
          </dl>
        }
        confirmLabel="Onaya Gönder"
        tone="primary"
        busy={submitMutation.isPending}
        onConfirm={handleConfirmSubmit}
        onCancel={() => {
          if (!submitMutation.isPending) setConfirmSubmitOpen(false);
        }}
      />

      {/* Confirm Cancel / Approved-Cancel Dialog */}
      <ConfirmDialog
        open={confirmCancelMode !== null}
        title={
          confirmCancelMode === "approved"
            ? "Onaylı talebi iptal edip bütçeyi serbest bırakıyorsunuz"
            : "Satın alma talebini iptal ediyorsunuz"
        }
        description={
          confirmCancelMode === "approved"
            ? "Bu finans işlemi onaylanmış talebi kalıcı olarak iptal eder ve ayrılan departman bütçesini serbest bırakır."
            : "Bu işlem talebi kalıcı olarak CANCELLED durumuna taşır. Devam etmek istiyor musunuz?"
        }
        details={
          <dl className="space-y-1.5">
            <div className="flex justify-between gap-2">
              <dt className="text-slate-500">Talep:</dt>
              <dd className="font-semibold text-slate-900">{req.request_number}</dd>
            </div>
            <div className="flex justify-between gap-2">
              <dt className="text-slate-500">Beklenen Sürüm:</dt>
              <dd className="font-mono text-slate-900">v{req.version}</dd>
            </div>
            <div className="border-t border-slate-200 pt-1.5">
              <dt className="text-slate-500">Gerekçe:</dt>
              <dd className="mt-0.5 text-slate-800">{cancelReason.trim()}</dd>
            </div>
          </dl>
        }
        confirmLabel={
          confirmCancelMode === "approved" ? "Onaylı İptali Onayla" : "İptali Onayla"
        }
        tone="danger"
        busy={cancelMutation.isPending}
        onConfirm={handleConfirmCancel}
        onCancel={() => {
          if (!cancelMutation.isPending) setConfirmCancelMode(null);
        }}
      />
    </div>
  );
}
