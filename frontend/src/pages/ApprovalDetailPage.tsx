/**
 * Approval Step Detail & Human-in-the-Loop Decision Page (/approvals/:stepId):
 * - Loads real pending step, purchase request detail (GET /requests/{id}), and approval history (GET /requests/{id}/approvals).
 * - Executes APPROVE, REQUEST_REVISION, and REJECT via POST /approvals/steps/{step_id}/decide
 *   with expected_request_version, Idempotency-Key, mandatory reason validation (min 5 chars),
 *   explicit confirmation dialog, double-click lock, and 409 VERSION_CONFLICT recovery.
 */

import { zodResolver } from "@hookform/resolvers/zod";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertCircle,
  ArrowLeft,
  CheckCircle2,
  Clock,
  FileText,
  RefreshCw,
  RotateCcw,
  ShieldCheck,
  XCircle,
} from "lucide-react";
import { useRef, useState } from "react";
import { useForm } from "react-hook-form";
import { Link, useParams } from "react-router-dom";
import { z } from "zod";
import { ConfirmDialog } from "../components/ui/ConfirmDialog";
import { EmptyState, ErrorAlert, LoadingSkeleton, StatusBadge } from "../components/ui/Feedback";
import { useToast } from "../components/ui/Toast";
import { useAuth } from "../context/AuthContext";
import { ApiError, generateIdempotencyKey } from "../lib/apiClient";
import {
  decideApprovalStep,
  getDepartmentById,
  getPurchaseRequestDetail,
  getRequestApprovalHistory,
  getUserById,
  listPendingApprovals,
} from "../lib/approvalsApi";
import {
  APPROVAL_DECISION_LABEL,
  APPROVAL_STEP_STATUS_LABEL,
  APPROVAL_STEP_STATUS_TONE,
  BUDGET_RESERVATION_LABEL,
  formatDateTimeTr,
  formatDateTr,
  formatMoneyTr,
  formatRoleLabel,
  RISK_LEVEL_LABEL,
  RISK_LEVEL_TONE,
  shortUuid,
} from "../lib/formatters";
import type { ApprovalDecisionActionResponse, ApprovalDecisionType } from "../types/api";

const decisionFormSchema = z.object({
  reason: z
    .string()
    .trim()
    .min(5, "Karar gerekçesi en az 5 karakter olmalıdır.")
    .max(1000, "Karar gerekçesi en fazla 1000 karakter olabilir."),
});

type DecisionFormValues = z.infer<typeof decisionFormSchema>;

export function ApprovalDetailPage() {
  const { stepId = "" } = useParams<{ stepId: string }>();
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const { pushToast } = useToast();

  const [pendingDecision, setPendingDecision] = useState<{
    decision: ApprovalDecisionType;
    reason: string;
    expectedRequestVersion: number;
  } | null>(null);
  const [completedResult, setCompletedResult] =
    useState<ApprovalDecisionActionResponse | null>(null);
  const [versionConflict, setVersionConflict] = useState(false);

  const decideInFlightRef = useRef(false);

  const pendingListQuery = useQuery({
    queryKey: ["approvals", "pending"],
    queryFn: () => listPendingApprovals(100, 0),
    enabled: Boolean(user),
  });

  const pendingItem = pendingListQuery.data?.find((item) => item.step_id === stepId) ?? null;
  const requestId = pendingItem?.request_id ?? completedResult?.request_id ?? "";

  const requestQuery = useQuery({
    queryKey: ["request", requestId],
    queryFn: () => getPurchaseRequestDetail(requestId),
    enabled: Boolean(requestId),
  });

  const historyQuery = useQuery({
    queryKey: ["request-approvals", requestId],
    queryFn: () => getRequestApprovalHistory(requestId),
    enabled: Boolean(requestId),
  });

  const departmentId = pendingItem?.department_id ?? requestQuery.data?.department_id ?? "";
  const requesterId = pendingItem?.requester_id ?? requestQuery.data?.requester_id ?? "";

  const departmentQuery = useQuery({
    queryKey: ["department", departmentId],
    queryFn: () => getDepartmentById(departmentId),
    enabled: Boolean(departmentId),
    staleTime: 60_000,
  });

  const requesterQuery = useQuery({
    queryKey: ["user", requesterId],
    queryFn: () => getUserById(requesterId),
    enabled: Boolean(requesterId),
    staleTime: 60_000,
  });

  const form = useForm<DecisionFormValues>({
    resolver: zodResolver(decisionFormSchema),
    defaultValues: { reason: "" },
  });

  async function reloadAllApprovalData() {
    setVersionConflict(false);
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ["approvals"] }),
      queryClient.invalidateQueries({ queryKey: ["request", requestId] }),
      queryClient.invalidateQueries({ queryKey: ["request-approvals", requestId] }),
      queryClient.invalidateQueries({ queryKey: ["tasks"] }),
      queryClient.invalidateQueries({ queryKey: ["overview"] }),
      queryClient.invalidateQueries({ queryKey: ["notifications"] }),
    ]);
  }

  const decideMutation = useMutation({
    mutationFn: async (params: {
      decision: ApprovalDecisionType;
      reason: string;
      expectedRequestVersion: number;
    }) => {
      const idemKey = generateIdempotencyKey("apr_decide");
      return decideApprovalStep(
        stepId,
        {
          decision: params.decision,
          reason: params.reason,
          expected_request_version: params.expectedRequestVersion,
        },
        idemKey
      );
    },
    onSuccess: async (res) => {
      setPendingDecision(null);
      setVersionConflict(false);
      setCompletedResult(res);
      form.reset({ reason: "" });
      pushToast(
        "success",
        `${res.request_number} için "${APPROVAL_DECISION_LABEL[res.decision.decision]}" kararı kaydedildi.`
      );
      await reloadAllApprovalData();
    },
    onError: (err) => {
      setPendingDecision(null);
      if (err instanceof ApiError && err.status === 409 && err.code === "VERSION_CONFLICT") {
        setVersionConflict(true);
      }
    },
    onSettled: () => {
      decideInFlightRef.current = false;
    },
  });

  function requestDecisionConfirm(decision: ApprovalDecisionType) {
    if (decideInFlightRef.current || decideMutation.isPending) return;
    void form.handleSubmit((values) => {
      const expectedVersion =
        requestQuery.data?.version ?? pendingItem?.current_request_version ?? 1;
      setPendingDecision({
        decision,
        reason: values.reason.trim(),
        expectedRequestVersion: expectedVersion,
      });
    })();
  }

  function confirmAndSendDecision() {
    if (!pendingDecision || decideInFlightRef.current || decideMutation.isPending) return;
    decideInFlightRef.current = true;
    decideMutation.mutate(pendingDecision);
  }

  if (!user) return null;

  if (pendingListQuery.isLoading) {
    return <LoadingSkeleton rows={6} label="Onay adımı yükleniyor..." />;
  }

  if (pendingListQuery.isError) {
    return (
      <div className="space-y-4">
        <Link
          to="/approvals"
          className="inline-flex min-h-[44px] items-center gap-1.5 text-sm font-medium text-blue-800 hover:underline"
        >
          <ArrowLeft className="h-4 w-4" aria-hidden="true" />
          Onay Merkezine Dön
        </Link>
        <ErrorAlert
          error={pendingListQuery.error}
          title="Onay kuyruğu yüklenemedi"
          onRetry={() => void pendingListQuery.refetch()}
        />
      </div>
    );
  }

  if (!pendingItem && !completedResult) {
    return (
      <div className="space-y-4">
        <Link
          to="/approvals"
          className="inline-flex min-h-[44px] items-center gap-1.5 text-sm font-medium text-blue-800 hover:underline"
        >
          <ArrowLeft className="h-4 w-4" aria-hidden="true" />
          Onay Merkezine Dön
        </Link>
        <EmptyState
          title="Bekleyen onay adımı bulunamadı"
          description="Bu onay adımı zaten sonuçlandırılmış, iptal edilmiş veya yetki kapsamınız dışında olabilir."
          action={
            <Link
              to="/approvals"
              className="inline-flex min-h-[44px] items-center justify-center rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900"
            >
              Onay Kuyruğuna Dön
            </Link>
          }
        />
      </div>
    );
  }

  const req = requestQuery.data;
  const activeWorkflow = historyQuery.data?.workflows.at(-1) ?? null;
  const departmentLabel = departmentQuery.data
    ? `${departmentQuery.data.name} (${departmentQuery.data.code})`
    : shortUuid(departmentId);
  const requesterLabel = requesterQuery.data
    ? `${requesterQuery.data.full_name} (${requesterQuery.data.email})`
    : shortUuid(requesterId);

  const displayRequestNumber =
    pendingItem?.request_number ?? req?.request_number ?? completedResult?.request_number ?? "";
  const displayTitle = pendingItem?.title ?? req?.title ?? "";
  const displayAmount = pendingItem?.declared_amount ?? req?.declared_amount ?? null;
  const displayCurrency = pendingItem?.currency ?? req?.currency ?? "TRY";
  const displayVersion =
    req?.version ??
    pendingItem?.current_request_version ??
    completedResult?.new_request_version ??
    1;

  return (
    <div className="space-y-5">
      {/* Top Navigation */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <Link
          to="/approvals"
          className="inline-flex min-h-[44px] items-center gap-1.5 text-sm font-medium text-blue-800 hover:underline"
        >
          <ArrowLeft className="h-4 w-4" aria-hidden="true" />
          Onay Merkezine Dön
        </Link>
        <button
          type="button"
          onClick={() => void reloadAllApprovalData()}
          disabled={pendingListQuery.isFetching || requestQuery.isFetching}
          className="inline-flex min-h-[44px] items-center gap-2 rounded-md border border-slate-300 bg-white px-3.5 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
        >
          <RefreshCw
            className={`h-4 w-4 ${requestQuery.isFetching ? "animate-spin" : ""}`}
            aria-hidden="true"
          />
          Güncel Veriyi Yenile
        </button>
      </div>

      {/* Explicit 409 VERSION_CONFLICT Banner */}
      {versionConflict ? (
        <div
          role="alert"
          className="rounded-lg border border-orange-300 bg-orange-50 p-4 text-sm text-orange-950"
        >
          <p className="font-semibold">
            Kayıt Başka Bir Kullanıcı Tarafından Değiştirildi (409 VERSION_CONFLICT)
          </p>
          <p className="mt-1">
            Bu satın alma talebinin sürümü siz incelerken değişti. Güncel tutar, açıklama ve
            onay durumunu görmek için veriyi yeniden yükleyin.
          </p>
          <button
            type="button"
            onClick={() => void reloadAllApprovalData()}
            className="mt-3 inline-flex min-h-[44px] items-center gap-2 rounded-md border border-orange-400 bg-white px-3.5 py-2 text-xs font-semibold text-orange-900 hover:bg-orange-100"
          >
            <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
            Güncel Veriyi Yeniden Yükle
          </button>
        </div>
      ) : null}

      {decideMutation.isError && !versionConflict ? (
        <ErrorAlert error={decideMutation.error} title="Onay kararı kaydedilemedi" />
      ) : null}

      {/* Completed Action Confirmation Summary */}
      {completedResult ? (
        <section
          role="status"
          className="rounded-lg border border-emerald-300 bg-emerald-50 p-5 text-sm text-emerald-950"
        >
          <div className="flex items-start gap-3">
            <ShieldCheck className="mt-0.5 h-5 w-5 shrink-0 text-emerald-800" aria-hidden="true" />
            <div className="min-w-0 flex-1">
              <h3 className="font-semibold">
                Karar Başarıyla Kaydedildi ({completedResult.request_number})
              </h3>
              <p className="mt-1">
                Seçilen karar:{" "}
                <strong>{APPROVAL_DECISION_LABEL[completedResult.decision.decision]}</strong> ·
                Yeni talep durumu: <strong>{completedResult.request_status}</strong> · Sürüm:{" "}
                <span className="font-mono">
                  v{completedResult.previous_request_version} → v{completedResult.new_request_version}
                </span>
              </p>
              <p className="mt-1 text-xs text-emerald-900">
                Bütçe Rezervasyonu:{" "}
                {BUDGET_RESERVATION_LABEL[completedResult.reservation_status] ??
                  completedResult.reservation_status}
                {completedResult.reserved_amount
                  ? ` (${formatMoneyTr(completedResult.reserved_amount, "TRY")})`
                  : ""}
              </p>
              <div className="mt-3">
                <Link
                  to="/approvals"
                  className="inline-flex min-h-[44px] items-center justify-center rounded-md bg-emerald-800 px-4 py-2 text-xs font-semibold text-white hover:bg-emerald-900"
                >
                  Onay Kuyruğuna Dön
                </Link>
              </div>
            </div>
          </div>
        </section>
      ) : null}

      {/* Request Summary Header */}
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-mono text-xs font-semibold text-blue-900">
                {displayRequestNumber}
              </span>
              {pendingItem ? (
                <StatusBadge
                  label={`Adım ${pendingItem.step_order} / ${pendingItem.total_steps}`}
                  tone="warning"
                />
              ) : null}
              {pendingItem?.is_final_step ? (
                <StatusBadge label="Son Onay Adımı" tone="info" />
              ) : null}
              {(pendingItem?.risk_level ?? req?.risk_level) ? (
                <StatusBadge
                  label={
                    RISK_LEVEL_LABEL[(pendingItem?.risk_level ?? req?.risk_level)!] ??
                    String(pendingItem?.risk_level ?? req?.risk_level)
                  }
                  tone={
                    RISK_LEVEL_TONE[(pendingItem?.risk_level ?? req?.risk_level)!] ?? "neutral"
                  }
                />
              ) : null}
              <span className="rounded bg-slate-100 px-2 py-0.5 font-mono text-xs text-slate-600">
                v{displayVersion}
              </span>
            </div>
            <h2 className="mt-2 text-lg font-semibold text-slate-900">{displayTitle}</h2>
          </div>

          <div className="rounded-lg border border-slate-200 bg-slate-50 px-4 py-2.5 text-left sm:text-right">
            <p className="text-[11px] font-medium text-slate-500 uppercase">Beyan Edilen Tutar</p>
            <p className="mt-0.5 text-xl font-bold text-slate-900 tabular-nums">
              {formatMoneyTr(displayAmount, displayCurrency)}
            </p>
            {(pendingItem?.base_currency_amount ?? req?.base_currency_amount) &&
            displayCurrency !== "TRY" ? (
              <p className="text-xs text-slate-600 tabular-nums">
                TL Eşdeğeri:{" "}
                {formatMoneyTr(
                  pendingItem?.base_currency_amount ?? req?.base_currency_amount,
                  "TRY"
                )}
              </p>
            ) : null}
          </div>
        </div>

        <dl className="mt-5 grid grid-cols-1 gap-4 border-t border-slate-200 pt-4 text-sm sm:grid-cols-2 lg:grid-cols-4">
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Departman</dt>
            <dd className="mt-1 font-medium text-slate-900">{departmentLabel}</dd>
          </div>
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Talep Sahibi</dt>
            <dd className="mt-1 font-medium text-slate-900">{requesterLabel}</dd>
          </div>
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Kategori</dt>
            <dd className="mt-1 font-medium text-slate-900">
              {pendingItem?.category ?? req?.category ?? "—"}
            </dd>
          </div>
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Gerekli Onay Rolü</dt>
            <dd className="mt-1 font-medium text-slate-900">
              {pendingItem ? formatRoleLabel(pendingItem.required_role) : "—"}
            </dd>
          </div>
          {req ? (
            <>
              <div>
                <dt className="text-xs font-medium text-slate-500 uppercase">Bütçe Dönemi</dt>
                <dd className="mt-1 text-slate-800 tabular-nums">
                  {req.fiscal_year} / Q{req.fiscal_quarter}
                </dd>
              </div>
              <div>
                <dt className="text-xs font-medium text-slate-500 uppercase">İhtiyaç Tarihi</dt>
                <dd className="mt-1 text-slate-800 tabular-nums">
                  {formatDateTr(req.needed_by_date)}
                </dd>
              </div>
              <div>
                <dt className="text-xs font-medium text-slate-500 uppercase">Tedarikçi</dt>
                <dd className="mt-1 text-slate-800">
                  {req.vendor_name_input || (req.vendor_id ? shortUuid(req.vendor_id) : "Belirtilmedi")}
                </dd>
              </div>
              <div>
                <dt className="text-xs font-medium text-slate-500 uppercase">Gönderim Zamanı</dt>
                <dd className="mt-1 text-slate-800 tabular-nums">
                  {formatDateTimeTr(req.submitted_at)}
                </dd>
              </div>
            </>
          ) : null}
        </dl>

        {/* Full Request Description & Line Items */}
        {requestQuery.isLoading ? (
          <div className="mt-5 border-t border-slate-200 pt-4">
            <LoadingSkeleton rows={3} label="Talep açıklaması ve kalemleri yükleniyor..." />
          </div>
        ) : requestQuery.isError ? (
          <div className="mt-5 border-t border-slate-200 pt-4">
            <ErrorAlert
              error={requestQuery.error}
              title="Satın alma talep detayı alınamadı"
              onRetry={() => void requestQuery.refetch()}
            />
          </div>
        ) : req ? (
          <div className="mt-5 space-y-4 border-t border-slate-200 pt-4">
            <div>
              <h3 className="flex items-center gap-1.5 text-xs font-semibold text-slate-600 uppercase">
                <FileText className="h-3.5 w-3.5" aria-hidden="true" />
                Talep Açıklaması
              </h3>
              <p className="mt-1.5 whitespace-pre-wrap text-sm text-slate-800">
                {req.description}
              </p>
            </div>

            {req.items.length > 0 ? (
              <div>
                <h3 className="mb-2 text-xs font-semibold text-slate-600 uppercase">
                  Talep Kalemleri ({req.items.length})
                </h3>
                {/* Desktop items table */}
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
                          <td className="px-3 py-2 font-medium text-slate-900">
                            {line.description}
                          </td>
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

                {/* Mobile items cards */}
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
        ) : null}
      </section>

      {/* Human-in-the-Loop Decision Panel */}
      {pendingItem && !completedResult ? (
        <section className="rounded-lg border border-slate-200 bg-white p-5">
          <h3 className="text-base font-semibold text-slate-900">Onay Kararı</h3>
          <p className="mt-0.5 text-sm text-slate-600">
            Onaylama, revizyon isteme veya reddetme işlemleri için en az 5 karakterlik gerekçe
            girilmesi backend politikası gereği zorunludur.
          </p>

          <form className="mt-4 space-y-4" onSubmit={(e) => e.preventDefault()} noValidate>
            <div>
              <label
                htmlFor="approval-decision-reason"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Karar Gerekçesi (En az 5 karakter) <span className="text-rose-600">*</span>
              </label>
              <textarea
                id="approval-decision-reason"
                rows={3}
                {...form.register("reason")}
                placeholder="Kararınızın dayanağını, bütçe/tedarikçi değerlendirmesini veya revizyon talebini açıkça yazın..."
                className="w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900 focus:border-blue-700 focus:outline-none"
              />
              {form.formState.errors.reason ? (
                <p
                  role="alert"
                  className="mt-1 flex items-center gap-1 text-xs text-rose-700"
                >
                  <AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />
                  {form.formState.errors.reason.message}
                </p>
              ) : null}
            </div>

            <div className="flex flex-col gap-2.5 sm:flex-row">
              <button
                type="button"
                disabled={decideMutation.isPending}
                onClick={() => requestDecisionConfirm("APPROVE")}
                className="inline-flex min-h-[44px] flex-1 items-center justify-center gap-2 rounded-md bg-emerald-700 px-4 py-2 text-sm font-semibold text-white hover:bg-emerald-800 disabled:opacity-50"
              >
                <CheckCircle2 className="h-4 w-4" aria-hidden="true" />
                Onayla
              </button>
              <button
                type="button"
                disabled={decideMutation.isPending}
                onClick={() => requestDecisionConfirm("REQUEST_REVISION")}
                className="inline-flex min-h-[44px] flex-1 items-center justify-center gap-2 rounded-md bg-amber-700 px-4 py-2 text-sm font-semibold text-white hover:bg-amber-800 disabled:opacity-50"
              >
                <RotateCcw className="h-4 w-4" aria-hidden="true" />
                Revizyon İste
              </button>
              <button
                type="button"
                disabled={decideMutation.isPending}
                onClick={() => requestDecisionConfirm("REJECT")}
                className="inline-flex min-h-[44px] flex-1 items-center justify-center gap-2 rounded-md bg-rose-700 px-4 py-2 text-sm font-semibold text-white hover:bg-rose-800 disabled:opacity-50"
              >
                <XCircle className="h-4 w-4" aria-hidden="true" />
                Reddet
              </button>
            </div>
          </form>
        </section>
      ) : null}

      {/* Approval Workflow Chain & History */}
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="flex items-center gap-2">
          <Clock className="h-4 w-4 text-blue-800" aria-hidden="true" />
          <h3 className="text-base font-semibold text-slate-900">
            Onay Zinciri ve Karar Geçmişi
          </h3>
        </div>

        <div className="mt-4">
          {historyQuery.isLoading ? (
            <LoadingSkeleton rows={3} label="Onay zinciri yükleniyor..." />
          ) : historyQuery.isError ? (
            <ErrorAlert
              error={historyQuery.error}
              title="Onay geçmişi alınamadı"
              onRetry={() => void historyQuery.refetch()}
            />
          ) : !activeWorkflow ? (
            <EmptyState
              title="Onay zinciri bilgisi bulunamadı"
              description="Bu talep için kayıtlı onay döngüsü henüz oluşmamış."
            />
          ) : (
            <div className="space-y-4">
              <div className="flex flex-wrap items-center gap-2 text-xs text-slate-600">
                <StatusBadge label={`Döngü #${activeWorkflow.cycle_no}`} tone="neutral" />
                <StatusBadge
                  label={
                    BUDGET_RESERVATION_LABEL[activeWorkflow.reservation_status] ??
                    activeWorkflow.reservation_status
                  }
                  tone={activeWorkflow.reservation_status === "COMMITTED" ? "success" : "neutral"}
                />
                {activeWorkflow.reserved_amount ? (
                  <span className="font-medium text-slate-800 tabular-nums">
                    Ayrılan Bütçe: {formatMoneyTr(activeWorkflow.reserved_amount, "TRY")}
                  </span>
                ) : null}
              </div>

              <ol className="divide-y divide-slate-200 rounded-lg border border-slate-200">
                {activeWorkflow.steps.map((st) => {
                  const decision = activeWorkflow.decisions.find((d) => d.step_id === st.id);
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
                        {decision?.reason ? (
                          <p className="mt-0.5 text-xs text-slate-600">
                            Gerekçe: {decision.reason}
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

      <ConfirmDialog
        open={pendingDecision !== null}
        title={
          pendingDecision?.decision === "APPROVE"
            ? "Satın alma adımını onaylıyorsunuz"
            : pendingDecision?.decision === "REJECT"
              ? "Satın alma talebini reddediyorsunuz"
              : "Satın alma talebi için revizyon istiyorsunuz"
        }
        description="Bu insan onayı kararı değiştirilemez denetim zincirine kaydedilecektir. Devam etmek istiyor musunuz?"
        details={
          pendingDecision ? (
            <dl className="space-y-1.5">
              <div className="flex justify-between gap-2">
                <dt className="text-slate-500">Talep:</dt>
                <dd className="font-semibold text-slate-900">{displayRequestNumber}</dd>
              </div>
              <div className="flex justify-between gap-2">
                <dt className="text-slate-500">Tutar:</dt>
                <dd className="font-semibold text-slate-900 tabular-nums">
                  {formatMoneyTr(displayAmount, displayCurrency)}
                </dd>
              </div>
              <div className="flex justify-between gap-2">
                <dt className="text-slate-500">Karar:</dt>
                <dd className="font-semibold text-slate-900">
                  {APPROVAL_DECISION_LABEL[pendingDecision.decision]}
                </dd>
              </div>
              <div className="flex justify-between gap-2">
                <dt className="text-slate-500">Beklenen Sürüm:</dt>
                <dd className="font-mono text-slate-900">
                  v{pendingDecision.expectedRequestVersion}
                </dd>
              </div>
              <div className="border-t border-slate-200 pt-1.5">
                <dt className="text-slate-500">Gerekçe:</dt>
                <dd className="mt-0.5 text-slate-800">{pendingDecision.reason}</dd>
              </div>
            </dl>
          ) : null
        }
        confirmLabel={
          pendingDecision ? `${APPROVAL_DECISION_LABEL[pendingDecision.decision]} Kararını Gönder` : "Onayla"
        }
        tone={
          pendingDecision?.decision === "REJECT"
            ? "danger"
            : pendingDecision?.decision === "REQUEST_REVISION"
              ? "warning"
              : "primary"
        }
        busy={decideMutation.isPending}
        onConfirm={confirmAndSendDecision}
        onCancel={() => {
          if (!decideMutation.isPending) setPendingDecision(null);
        }}
      />
    </div>
  );
}
