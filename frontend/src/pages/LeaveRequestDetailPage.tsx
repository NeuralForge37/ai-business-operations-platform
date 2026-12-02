/**
 * Leave Request Detail & Workflow Actions (/leave/requests/:requestId):
 * - Displays real LeaveRequestRead, frozen calendar_snapshot, and immutable LeaveApprovalEventRead timeline.
 * - Owner actions: edit DRAFT/NEEDS_REVISION (PATCH), separate Submit (POST /submit), Cancel (POST /cancel).
 * - Manager/HR actions: APPROVE, REQUEST_REVISION, REJECT (POST /decide) with SoD guard & ConfirmDialog.
 * - Handles 409 VERSION_CONFLICT with explicit reload recovery and double-click locking.
 */

import { zodResolver } from "@hookform/resolvers/zod";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertCircle,
  ArrowLeft,
  Ban,
  CheckCircle2,
  Clock,
  Pencil,
  RefreshCw,
  RotateCcw,
  Send,
  XCircle,
} from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { useForm } from "react-hook-form";
import { Link, useParams } from "react-router-dom";
import { z } from "zod";
import { ConfirmDialog } from "../components/ui/ConfirmDialog";
import { EmptyState, ErrorAlert, LoadingSkeleton, StatusBadge } from "../components/ui/Feedback";
import { useToast } from "../components/ui/Toast";
import { useAuth } from "../context/AuthContext";
import { ApiError, generateIdempotencyKey } from "../lib/apiClient";
import {
  formatDateTimeTr,
  formatDateTr,
  formatRoleLabel,
  LEAVE_DECISION_LABEL,
  LEAVE_EVENT_LABEL,
  LEAVE_STATUS_LABEL,
  LEAVE_STATUS_TONE,
  shortUuid,
} from "../lib/formatters";
import {
  cancelLeaveRequest,
  decideLeaveRequest,
  getLeaveRequestById,
  listLeaveRequestEvents,
  listLeaveTypes,
  submitLeaveRequest,
  updateLeaveRequest,
} from "../lib/hrApi";
import type { LeaveCancelResultRead, LeaveDecisionAction } from "../types/api";

const editDraftSchema = z
  .object({
    leave_type_id: z.string().min(1, "İzin türü zorunludur."),
    start_date: z.string().min(1, "Başlangıç tarihi zorunludur."),
    end_date: z.string().min(1, "Bitiş tarihi zorunludur."),
    start_half_day: z.boolean(),
    end_half_day: z.boolean(),
    reason: z.string().max(1000, "Açıklama en fazla 1000 karakter olabilir."),
  })
  .superRefine((data, ctx) => {
    if (data.end_date < data.start_date) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ["end_date"],
        message: "Bitiş tarihi başlangıç tarihinden önce olamaz.",
      });
    }
    if (data.start_date.slice(0, 4) !== data.end_date.slice(0, 4)) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ["end_date"],
        message: "İzin talebi aynı takvim yılı içinde kalmalıdır.",
      });
    }
    if (data.start_date === data.end_date && data.start_half_day && data.end_half_day) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ["end_half_day"],
        message: "Tek günlük talepte hem başlangıç hem bitiş yarım gün seçilemez.",
      });
    }
  });

const cancelSchema = z.object({
  reason: z
    .string()
    .trim()
    .min(3, "İptal gerekçesi en az 3 karakter olmalıdır.")
    .max(1000, "İptal gerekçesi en fazla 1000 karakter olabilir."),
});

type EditDraftValues = z.infer<typeof editDraftSchema>;
type CancelValues = z.infer<typeof cancelSchema>;

type PendingConfirm =
  | { kind: "submit"; expectedVersion: number }
  | {
      kind: "decide";
      decision: LeaveDecisionAction;
      comment: string | null;
      expectedVersion: number;
    }
  | { kind: "cancel"; reason: string; expectedVersion: number };

export function LeaveRequestDetailPage() {
  const { requestId = "" } = useParams<{ requestId: string }>();
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const { pushToast } = useToast();

  const [editOpen, setEditOpen] = useState(false);
  const [decisionComment, setDecisionComment] = useState("");
  const [decisionCommentError, setDecisionCommentError] = useState<string | null>(null);
  const [pendingConfirm, setPendingConfirm] = useState<PendingConfirm | null>(null);
  const [conflictDetected, setConflictDetected] = useState(false);
  const [cancelOutcome, setCancelOutcome] = useState<LeaveCancelResultRead | null>(null);

  const actionInFlightRef = useRef(false);

  const requestQuery = useQuery({
    queryKey: ["hr", "leave-request", requestId],
    queryFn: () => getLeaveRequestById(requestId),
    enabled: Boolean(user && requestId),
  });

  const eventsQuery = useQuery({
    queryKey: ["hr", "leave-request-events", requestId],
    queryFn: () => listLeaveRequestEvents(requestId),
    enabled: Boolean(user && requestId && requestQuery.isSuccess),
  });

  const leaveTypesQuery = useQuery({
    queryKey: ["hr", "leave-types", "active"],
    queryFn: () => listLeaveTypes(false),
    enabled: Boolean(user),
    staleTime: 60_000,
  });

  const leaveTypeMap = useMemo(() => {
    const map = new Map<string, { code: string; nameTr: string; allowHalfDay: boolean }>();
    for (const lt of leaveTypesQuery.data ?? []) {
      map.set(lt.id, { code: lt.code, nameTr: lt.name_tr, allowHalfDay: lt.allow_half_day });
    }
    return map;
  }, [leaveTypesQuery.data]);

  const editForm = useForm<EditDraftValues>({
    resolver: zodResolver(editDraftSchema),
    defaultValues: {
      leave_type_id: "",
      start_date: "",
      end_date: "",
      start_half_day: false,
      end_half_day: false,
      reason: "",
    },
  });

  const cancelForm = useForm<CancelValues>({
    resolver: zodResolver(cancelSchema),
    defaultValues: { reason: "" },
  });

  useEffect(() => {
    if (requestQuery.data && editOpen) {
      editForm.reset({
        leave_type_id: requestQuery.data.leave_type_id,
        start_date: requestQuery.data.start_date,
        end_date: requestQuery.data.end_date,
        start_half_day: requestQuery.data.start_half_day,
        end_half_day: requestQuery.data.end_half_day,
        reason: requestQuery.data.reason_safe,
      });
    }
  }, [requestQuery.data, editOpen, editForm]);

  async function refreshAllLeaveCaches() {
    setConflictDetected(false);
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ["hr", "leave-request", requestId] }),
      queryClient.invalidateQueries({ queryKey: ["hr", "leave-request-events", requestId] }),
      queryClient.invalidateQueries({ queryKey: ["hr", "leave-requests"] }),
      queryClient.invalidateQueries({ queryKey: ["hr", "balances"] }),
      queryClient.invalidateQueries({ queryKey: ["tasks"] }),
      queryClient.invalidateQueries({ queryKey: ["notifications"] }),
      queryClient.invalidateQueries({ queryKey: ["overview"] }),
    ]);
  }

  function handleVersionConflict(err: unknown) {
    if (err instanceof ApiError && err.status === 409 && err.code === "VERSION_CONFLICT") {
      setConflictDetected(true);
    }
  }

  const updateMutation = useMutation({
    mutationFn: (values: EditDraftValues) =>
      updateLeaveRequest(requestId, {
        expected_version: requestQuery.data!.version,
        leave_type_id: values.leave_type_id,
        start_date: values.start_date,
        end_date: values.end_date,
        start_half_day: values.start_half_day,
        end_half_day: values.end_half_day,
        reason: values.reason.trim(),
      }),
    onSuccess: async (updated) => {
      setEditOpen(false);
      setConflictDetected(false);
      queryClient.setQueryData(["hr", "leave-request", requestId], updated);
      pushToast("success", `${updated.request_number} güncellendi (v${updated.version}).`);
      await refreshAllLeaveCaches();
    },
    onError: handleVersionConflict,
    onSettled: () => {
      actionInFlightRef.current = false;
    },
  });

  const submitMutation = useMutation({
    mutationFn: (expectedVersion: number) =>
      submitLeaveRequest(requestId, expectedVersion, generateIdempotencyKey("leave_submit")),
    onSuccess: async (updated) => {
      setPendingConfirm(null);
      setConflictDetected(false);
      queryClient.setQueryData(["hr", "leave-request", requestId], updated);
      pushToast(
        "success",
        `${updated.request_number} onaya gönderildi (${LEAVE_STATUS_LABEL[updated.status]}).`
      );
      await refreshAllLeaveCaches();
    },
    onError: (err) => {
      setPendingConfirm(null);
      handleVersionConflict(err);
    },
    onSettled: () => {
      actionInFlightRef.current = false;
    },
  });

  const decideMutation = useMutation({
    mutationFn: (params: {
      decision: LeaveDecisionAction;
      comment: string | null;
      expectedVersion: number;
    }) =>
      decideLeaveRequest(
        requestId,
        {
          decision: params.decision,
          expected_version: params.expectedVersion,
          comment: params.comment,
        },
        generateIdempotencyKey("leave_decide")
      ),
    onSuccess: async (updated) => {
      setPendingConfirm(null);
      setConflictDetected(false);
      setDecisionComment("");
      setDecisionCommentError(null);
      queryClient.setQueryData(["hr", "leave-request", requestId], updated);
      pushToast(
        "success",
        `${updated.request_number} karar kaydedildi (${LEAVE_STATUS_LABEL[updated.status]}).`
      );
      await refreshAllLeaveCaches();
    },
    onError: (err) => {
      setPendingConfirm(null);
      handleVersionConflict(err);
    },
    onSettled: () => {
      actionInFlightRef.current = false;
    },
  });

  const cancelMutation = useMutation({
    mutationFn: (params: { reason: string; expectedVersion: number }) =>
      cancelLeaveRequest(
        requestId,
        {
          expected_version: params.expectedVersion,
          reason: params.reason,
        },
        generateIdempotencyKey("leave_cancel")
      ),
    onSuccess: async (result) => {
      setPendingConfirm(null);
      setConflictDetected(false);
      setCancelOutcome(result);
      cancelForm.reset({ reason: "" });
      queryClient.setQueryData(["hr", "leave-request", requestId], result.leave_request);
      pushToast("success", `${result.leave_request.request_number} iptal edildi.`);
      await refreshAllLeaveCaches();
    },
    onError: (err) => {
      setPendingConfirm(null);
      handleVersionConflict(err);
    },
    onSettled: () => {
      actionInFlightRef.current = false;
    },
  });

  const isAnyPending =
    updateMutation.isPending ||
    submitMutation.isPending ||
    decideMutation.isPending ||
    cancelMutation.isPending;

  function executeConfirmedAction() {
    if (!pendingConfirm || actionInFlightRef.current || isAnyPending) return;
    actionInFlightRef.current = true;
    if (pendingConfirm.kind === "submit") {
      submitMutation.mutate(pendingConfirm.expectedVersion);
    } else if (pendingConfirm.kind === "decide") {
      decideMutation.mutate({
        decision: pendingConfirm.decision,
        comment: pendingConfirm.comment,
        expectedVersion: pendingConfirm.expectedVersion,
      });
    } else {
      cancelMutation.mutate({
        reason: pendingConfirm.reason,
        expectedVersion: pendingConfirm.expectedVersion,
      });
    }
  }

  if (!user) return null;

  if (requestQuery.isLoading) {
    return <LoadingSkeleton rows={6} label="İzin talebi detayı yükleniyor..." />;
  }

  if (requestQuery.isError || !requestQuery.data) {
    return (
      <div className="space-y-4">
        <Link
          to="/leave"
          className="inline-flex min-h-[44px] items-center gap-1.5 text-sm font-medium text-blue-800 hover:underline"
        >
          <ArrowLeft className="h-4 w-4" aria-hidden="true" />
          İzin Yönetimine Dön
        </Link>
        <ErrorAlert
          error={requestQuery.error}
          title="İzin talebi detayı alınamadı"
          onRetry={() => void requestQuery.refetch()}
        />
      </div>
    );
  }

  const req = requestQuery.data;
  const lt = leaveTypeMap.get(req.leave_type_id);
  const isOwner = user.id === req.employee_user_id;
  const isEditable = isOwner && (req.status === "DRAFT" || req.status === "NEEDS_REVISION");
  const isPending = req.status === "PENDING_MANAGER" || req.status === "PENDING_HR";
  const isTerminal = req.status === "REJECTED" || req.status === "CANCELLED";

  const canDecideUx =
    isPending &&
    !isOwner &&
    req.current_approver_role === user.role &&
    (req.current_approver_user_id === null || req.current_approver_user_id === user.id);

  const todayIso = new Date().toISOString().slice(0, 10);
  const approvedHasStarted = req.status === "APPROVED" && todayIso >= req.start_date;
  const canCancelUx =
    !isTerminal &&
    (approvedHasStarted
      ? user.role === "hr_officer"
      : isOwner || user.role === "hr_officer");

  function openDecisionDialog(decision: LeaveDecisionAction) {
    const cleaned = decisionComment.trim();
    if ((decision === "REJECT" || decision === "REQUEST_REVISION") && cleaned.length < 3) {
      setDecisionCommentError(
        "Reddetme veya revizyon isteme işlemi için en az 3 karakterlik açıklama zorunludur."
      );
      return;
    }
    setDecisionCommentError(null);
    setPendingConfirm({
      kind: "decide",
      decision,
      comment: cleaned.length > 0 ? cleaned : null,
      expectedVersion: req.version,
    });
  }

  function handleSaveEdit(values: EditDraftValues) {
    if (actionInFlightRef.current || isAnyPending) return;
    actionInFlightRef.current = true;
    updateMutation.mutate(values);
  }

  const activeError =
    updateMutation.error ??
    submitMutation.error ??
    decideMutation.error ??
    cancelMutation.error;

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <Link
          to="/leave"
          className="inline-flex min-h-[44px] items-center gap-1.5 text-sm font-medium text-blue-800 hover:underline"
        >
          <ArrowLeft className="h-4 w-4" aria-hidden="true" />
          İzin Yönetimine Dön
        </Link>
        <button
          type="button"
          onClick={() => void refreshAllLeaveCaches()}
          disabled={requestQuery.isFetching}
          className="inline-flex min-h-[44px] items-center gap-2 rounded-md border border-slate-300 bg-white px-3.5 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50"
        >
          <RefreshCw
            className={`h-4 w-4 ${requestQuery.isFetching ? "animate-spin" : ""}`}
            aria-hidden="true"
          />
          Yenile
        </button>
      </div>

      {/* Explicit 409 VERSION_CONFLICT Recovery */}
      {conflictDetected ? (
        <div
          role="alert"
          className="rounded-lg border border-orange-300 bg-orange-50 p-4 text-sm text-orange-950"
        >
          <p className="font-semibold">Sürüm Çakışması (409 VERSION_CONFLICT)</p>
          <p className="mt-1">
            Bu izin talebi başka bir işlem tarafından güncellendi. Devam etmeden önce güncel
            talebi yeniden yükleyin.
          </p>
          <button
            type="button"
            onClick={() => void refreshAllLeaveCaches()}
            className="mt-3 inline-flex min-h-[44px] items-center gap-2 rounded-md border border-orange-400 bg-white px-3.5 py-2 text-xs font-semibold text-orange-900"
          >
            <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
            Güncel Veriyi Yeniden Yükle
          </button>
        </div>
      ) : null}

      {activeError && !conflictDetected ? (
        <ErrorAlert error={activeError} title="İzin işlemi tamamlanamadı" />
      ) : null}

      {/* Cancellation Balance Refund Report */}
      {cancelOutcome ? (
        <div
          role="status"
          className="rounded-lg border border-emerald-300 bg-emerald-50 p-4 text-sm text-emerald-950"
        >
          <p className="font-semibold">İzin Talebi İptal Edildi ({cancelOutcome.leave_request.request_number})</p>
          <p className="mt-1 text-xs">
            Serbest bırakılan bekleyen bakiye: <strong>{cancelOutcome.balance_released_days} gün</strong> ·
            İade edilen kullanılan bakiye: <strong>{cancelOutcome.balance_refunded_days} gün</strong>
            {!cancelOutcome.balance_refunded && approvedHasStarted
              ? " (Başlangıç tarihi gelmiş onaylı izinde otomatik iade yapılmaz; gerekirse İK manuel düzeltme uygular.)"
              : ""}
          </p>
        </div>
      ) : null}

      {/* Summary Card */}
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
          <div>
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-mono text-xs font-semibold text-blue-900">
                {req.request_number}
              </span>
              <StatusBadge
                label={LEAVE_STATUS_LABEL[req.status] ?? req.status}
                tone={LEAVE_STATUS_TONE[req.status] ?? "neutral"}
              />
              <span className="rounded bg-slate-100 px-2 py-0.5 font-mono text-xs text-slate-600">
                v{req.version}
              </span>
            </div>
            <h2 className="mt-2 text-lg font-semibold text-slate-900">
              {lt ? `${lt.nameTr} (${lt.code})` : `İzin Türü ${shortUuid(req.leave_type_id)}`}
            </h2>
            <p className="mt-1 whitespace-pre-wrap text-sm text-slate-600">
              {req.reason_safe || "Açıklama girilmemiş."}
            </p>
          </div>

          <div className="rounded-lg border border-slate-200 bg-slate-50 px-4 py-2.5 text-left sm:text-right">
            <p className="text-[11px] font-medium text-slate-500 uppercase">Hesaplanan Süre</p>
            <p className="mt-0.5 text-xl font-bold text-slate-900 tabular-nums">
              {req.requested_days} iş günü
            </p>
            <p className="text-xs text-slate-500 tabular-nums">Dönem: {req.accrual_year}</p>
          </div>
        </div>

        <dl className="mt-5 grid grid-cols-1 gap-4 border-t border-slate-200 pt-4 text-sm sm:grid-cols-2 lg:grid-cols-4">
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Başlangıç – Bitiş</dt>
            <dd className="mt-1 font-medium text-slate-900 tabular-nums">
              {formatDateTr(req.start_date)} – {formatDateTr(req.end_date)}
            </dd>
          </div>
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Yarım Gün Seçimi</dt>
            <dd className="mt-1 text-slate-800">
              {req.start_half_day || req.end_half_day
                ? `${req.start_half_day ? "Başlangıç yarım gün" : ""}${req.start_half_day && req.end_half_day ? " · " : ""}${req.end_half_day ? "Bitiş yarım gün" : ""}`
                : "Tam gün"}
            </dd>
          </div>
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Sıradaki Onay Rolü</dt>
            <dd className="mt-1 font-medium text-slate-900">
              {req.current_approver_role ? formatRoleLabel(req.current_approver_role) : "—"}
            </dd>
          </div>
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Gönderim / Sonuçlanma</dt>
            <dd className="mt-1 text-xs text-slate-700 tabular-nums">
              <p>Gönderim: {formatDateTimeTr(req.submitted_at)}</p>
              <p>Sonuç: {formatDateTimeTr(req.finalized_at)}</p>
            </dd>
          </div>
        </dl>

        {/* Owner Quick Actions for DRAFT / NEEDS_REVISION */}
        {isEditable ? (
          <div className="mt-5 flex flex-wrap gap-2.5 border-t border-slate-200 pt-4">
            <button
              type="button"
              disabled={isAnyPending}
              onClick={() => setEditOpen((v) => !v)}
              className="inline-flex min-h-[44px] items-center gap-2 rounded-md border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-800 hover:bg-slate-50"
            >
              <Pencil className="h-4 w-4" aria-hidden="true" />
              {editOpen ? "Düzenlemeyi Kapat" : "Taslağı Düzenle"}
            </button>
            <button
              type="button"
              disabled={isAnyPending}
              onClick={() =>
                setPendingConfirm({ kind: "submit", expectedVersion: req.version })
              }
              className="inline-flex min-h-[44px] items-center gap-2 rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
            >
              <Send className="h-4 w-4" aria-hidden="true" />
              Onaya Gönder
            </button>
          </div>
        ) : null}
      </section>

      {/* Owner Edit Form */}
      {isEditable && editOpen ? (
        <section className="rounded-lg border border-slate-200 bg-white p-5">
          <h3 className="text-base font-semibold text-slate-900">Taslağı Güncelle</h3>
          <form
            onSubmit={editForm.handleSubmit(handleSaveEdit)}
            className="mt-4 space-y-4"
            noValidate
          >
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
              <div>
                <label htmlFor="edit-lt" className="mb-1 block text-xs font-medium text-slate-700">
                  İzin Türü
                </label>
                <select
                  id="edit-lt"
                  {...editForm.register("leave_type_id")}
                  className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm"
                >
                  {(leaveTypesQuery.data ?? []).map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.name_tr} ({item.code})
                    </option>
                  ))}
                </select>
              </div>
              <div>
                <label htmlFor="edit-start" className="mb-1 block text-xs font-medium text-slate-700">
                  Başlangıç Tarihi
                </label>
                <input
                  id="edit-start"
                  type="date"
                  {...editForm.register("start_date")}
                  className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
                />
              </div>
              <div>
                <label htmlFor="edit-end" className="mb-1 block text-xs font-medium text-slate-700">
                  Bitiş Tarihi
                </label>
                <input
                  id="edit-end"
                  type="date"
                  {...editForm.register("end_date")}
                  className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
                />
                {editForm.formState.errors.end_date ? (
                  <p className="mt-1 text-xs text-rose-700">
                    {editForm.formState.errors.end_date.message}
                  </p>
                ) : null}
              </div>
            </div>
            <div>
              <label htmlFor="edit-reason" className="mb-1 block text-xs font-medium text-slate-700">
                Açıklama
              </label>
              <textarea
                id="edit-reason"
                rows={2}
                {...editForm.register("reason")}
                className="w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
              />
            </div>
            <button
              type="submit"
              disabled={isAnyPending}
              className="inline-flex min-h-[44px] items-center justify-center rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
            >
              {updateMutation.isPending ? "Kaydediliyor..." : "Değişiklikleri Kaydet"}
            </button>
          </form>
        </section>
      ) : null}

      {/* Manager / HR Decision Panel */}
      {canDecideUx ? (
        <section className="rounded-lg border border-slate-200 bg-white p-5">
          <h3 className="text-base font-semibold text-slate-900">İzin Onay Kararı</h3>
          <p className="mt-0.5 text-sm text-slate-600">
            Reddetme ve revizyon isteme işlemlerinde en az 3 karakterlik gerekçe zorunludur;
            onaylama işleminde not isteğe bağlıdır.
          </p>

          <div className="mt-4 space-y-4">
            <div>
              <label
                htmlFor="leave-decision-comment"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Karar Açıklaması
              </label>
              <textarea
                id="leave-decision-comment"
                rows={3}
                value={decisionComment}
                onChange={(e) => {
                  setDecisionComment(e.target.value);
                  setDecisionCommentError(null);
                }}
                placeholder="Onay notu veya ret/revizyon gerekçesi..."
                className="w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900"
              />
              {decisionCommentError ? (
                <p
                  role="alert"
                  className="mt-1 flex items-center gap-1 text-xs text-rose-700"
                >
                  <AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />
                  {decisionCommentError}
                </p>
              ) : null}
            </div>

            <div className="flex flex-col gap-2.5 sm:flex-row">
              <button
                type="button"
                disabled={isAnyPending}
                onClick={() => openDecisionDialog("APPROVE")}
                className="inline-flex min-h-[44px] flex-1 items-center justify-center gap-2 rounded-md bg-emerald-700 px-4 py-2 text-sm font-semibold text-white hover:bg-emerald-800 disabled:opacity-50"
              >
                <CheckCircle2 className="h-4 w-4" aria-hidden="true" />
                Onayla
              </button>
              <button
                type="button"
                disabled={isAnyPending}
                onClick={() => openDecisionDialog("REQUEST_REVISION")}
                className="inline-flex min-h-[44px] flex-1 items-center justify-center gap-2 rounded-md bg-amber-700 px-4 py-2 text-sm font-semibold text-white hover:bg-amber-800 disabled:opacity-50"
              >
                <RotateCcw className="h-4 w-4" aria-hidden="true" />
                Revizyon İste
              </button>
              <button
                type="button"
                disabled={isAnyPending}
                onClick={() => openDecisionDialog("REJECT")}
                className="inline-flex min-h-[44px] flex-1 items-center justify-center gap-2 rounded-md bg-rose-700 px-4 py-2 text-sm font-semibold text-white hover:bg-rose-800 disabled:opacity-50"
              >
                <XCircle className="h-4 w-4" aria-hidden="true" />
                Reddet
              </button>
            </div>
          </div>
        </section>
      ) : null}

      {/* Cancellation Panel */}
      {canCancelUx ? (
        <section className="rounded-lg border border-slate-200 bg-white p-5">
          <div className="flex items-center gap-2">
            <Ban className="h-4 w-4 text-rose-700" aria-hidden="true" />
            <h3 className="text-base font-semibold text-slate-900">İzin Talebini İptal Et</h3>
          </div>
          {approvedHasStarted ? (
            <p className="mt-1 text-xs text-amber-900">
              Başlangıç tarihi gelmiş onaylı izni yalnızca <strong>İnsan Kaynakları Uzmanı</strong>{" "}
              iptal edebilir; otomatik bakiye iadesi yapılmaz.
            </p>
          ) : null}
          <form
            onSubmit={cancelForm.handleSubmit((values) =>
              setPendingConfirm({
                kind: "cancel",
                reason: values.reason.trim(),
                expectedVersion: req.version,
              })
            )}
            className="mt-3 space-y-3"
            noValidate
          >
            <div>
              <label
                htmlFor="leave-cancel-reason"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                İptal Gerekçesi (En az 3 karakter) <span className="text-rose-600">*</span>
              </label>
              <input
                id="leave-cancel-reason"
                type="text"
                {...cancelForm.register("reason")}
                placeholder="İptal nedenini yazın..."
                className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
              />
              {cancelForm.formState.errors.reason ? (
                <p className="mt-1 text-xs text-rose-700">
                  {cancelForm.formState.errors.reason.message}
                </p>
              ) : null}
            </div>
            <button
              type="submit"
              disabled={isAnyPending}
              className="inline-flex min-h-[44px] items-center justify-center gap-2 rounded-md border border-rose-300 bg-rose-50 px-4 py-2 text-sm font-semibold text-rose-800 hover:bg-rose-100 disabled:opacity-50"
            >
              Talebimi İptal Et
            </button>
          </form>
        </section>
      ) : null}

      {/* Immutable Approval Timeline */}
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="flex items-center gap-2">
          <Clock className="h-4 w-4 text-blue-800" aria-hidden="true" />
          <h3 className="text-base font-semibold text-slate-900">
            İzin Onay Geçmişi (Değiştirilemez Denetim İzi)
          </h3>
        </div>

        <div className="mt-4">
          {eventsQuery.isLoading ? (
            <LoadingSkeleton rows={3} label="Onay geçmişi yükleniyor..." />
          ) : eventsQuery.isError ? (
            <ErrorAlert
              error={eventsQuery.error}
              title="Onay geçmişi yüklenemedi"
              onRetry={() => void eventsQuery.refetch()}
            />
          ) : (eventsQuery.data?.length ?? 0) === 0 ? (
            <EmptyState
              title="Henüz olay kaydı bulunmuyor"
              description="İzin talebi üzerindeki tüm gönderim, onay, ret ve iptal adımları burada görünür."
            />
          ) : (
            <ol className="divide-y divide-slate-200">
              {eventsQuery.data?.map((ev) => (
                <li key={ev.id} className="py-3 text-sm">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <StatusBadge
                        label={LEAVE_EVENT_LABEL[ev.event_type] ?? ev.event_type}
                        tone="info"
                      />
                      <span className="text-xs text-slate-600">
                        {ev.from_status ? `${LEAVE_STATUS_LABEL[ev.from_status]} → ` : ""}
                        {LEAVE_STATUS_LABEL[ev.to_status]}
                      </span>
                    </div>
                    <time className="text-xs text-slate-500 tabular-nums">
                      {formatDateTimeTr(ev.created_at)}
                    </time>
                  </div>
                  {ev.comment_safe ? (
                    <p className="mt-1.5 text-slate-700">{ev.comment_safe}</p>
                  ) : null}
                  <div className="mt-1 flex flex-wrap gap-3 text-xs text-slate-500">
                    <span>Rol: {formatRoleLabel(ev.actor_role)}</span>
                    <span className="font-mono">Denetim ID: {shortUuid(ev.audit_log_id)}</span>
                  </div>
                </li>
              ))}
            </ol>
          )}
        </div>
      </section>

      <ConfirmDialog
        open={pendingConfirm !== null}
        title={
          pendingConfirm?.kind === "submit"
            ? "İzin talebini onaya gönderin"
            : pendingConfirm?.kind === "cancel"
              ? "İzin talebini iptal etmek istediğinize emin misiniz?"
              : pendingConfirm?.decision === "APPROVE"
                ? "İzin talebini onaylıyorsunuz"
                : pendingConfirm?.decision === "REJECT"
                  ? "İzin talebini reddediyorsunuz"
                  : "İzin talebi için revizyon istiyorsunuz"
        }
        description={
          pendingConfirm?.kind === "submit"
            ? "Onaya gönderildiğinde bakiye düşen izin türlerinde talep edilen günler bekleyen bakiye olarak rezerve edilir."
            : pendingConfirm?.kind === "cancel"
              ? "İptal işlemi değiştirilemez denetim zincirine kaydedilir."
              : "Kararınız denetim zincirine işlenecek ve ilgili görev/bildirim kayıtları güncellenecektir."
        }
        confirmLabel={
          pendingConfirm?.kind === "submit"
            ? "Onaya Gönder"
            : pendingConfirm?.kind === "cancel"
              ? "İptali Onayla"
              : pendingConfirm
                ? `${LEAVE_DECISION_LABEL[pendingConfirm.decision]} Kararını Gönder`
                : "Onayla"
        }
        tone={
          pendingConfirm?.kind === "cancel" ||
          (pendingConfirm?.kind === "decide" && pendingConfirm.decision === "REJECT")
            ? "danger"
            : pendingConfirm?.kind === "decide" &&
                pendingConfirm.decision === "REQUEST_REVISION"
              ? "warning"
              : "primary"
        }
        busy={isAnyPending}
        onConfirm={executeConfirmedAction}
        onCancel={() => {
          if (!isAnyPending) setPendingConfirm(null);
        }}
      />
    </div>
  );
}
