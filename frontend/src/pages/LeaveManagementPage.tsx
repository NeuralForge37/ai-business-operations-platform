/**
 * Leave Management Workspace (/leave) strictly wired to /api/v1/hr endpoints:
 * - Balances & immutable balance ledger (/hr/balances/me, /hr/balances/{id}/ledger)
 * - Deterministic working-day preview (/hr/previews/working-days) — zero frontend day math
 * - Separate DRAFT creation (POST /hr/leave-requests) and explicit Submit (POST /submit)
 * - Pending leave approvals tab strictly restricted to department_manager and hr_officer
 */

import { zodResolver } from "@hookform/resolvers/zod";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { ColumnDef } from "@tanstack/react-table";
import {
  AlertCircle,
  ArrowRight,
  Calculator,
  CalendarDays,
  CheckCircle2,
  FilePlus2,
  History,
  RefreshCw,
  Send,
  Wallet,
} from "lucide-react";
import { useMemo, useRef, useState } from "react";
import { useForm } from "react-hook-form";
import { Link } from "react-router-dom";
import { z } from "zod";
import { ConfirmDialog } from "../components/ui/ConfirmDialog";
import { ResponsiveDataTable } from "../components/ui/DataTable";
import { EmptyState, ErrorAlert, LoadingSkeleton, StatusBadge } from "../components/ui/Feedback";
import { useToast } from "../components/ui/Toast";
import { useAuth } from "../context/AuthContext";
import { ApiError, generateIdempotencyKey } from "../lib/apiClient";
import {
  formatDateTimeTr,
  formatDateTr,
  formatRoleLabel,
  LEAVE_LEDGER_LABEL,
  LEAVE_STATUS_LABEL,
  LEAVE_STATUS_TONE,
  shortUuid,
} from "../lib/formatters";
import {
  createLeaveRequest,
  getMyEmployeeProfile,
  listHrLeaveRequests,
  listLeaveBalanceLedger,
  listLeaveTypes,
  listMyBalances,
  listPendingLeaveRequests,
  previewWorkingDays,
  submitLeaveRequest,
} from "../lib/hrApi";
import type {
  LeaveBalanceRead,
  LeaveRequestRead,
  LeaveRequestStatus,
  WorkingDayPreviewRead,
} from "../types/api";

type LeaveTab = "requests" | "balances" | "pending";

const leaveDraftSchema = z
  .object({
    leave_type_id: z.string().min(1, "İzin türü seçimi zorunludur."),
    start_date: z.string().min(1, "Başlangıç tarihi zorunludur."),
    end_date: z.string().min(1, "Bitiş tarihi zorunludur."),
    start_half_day: z.boolean(),
    end_half_day: z.boolean(),
    reason: z.string().max(1000, "Açıklama en fazla 1000 karakter olabilir."),
  })
  .superRefine((data, ctx) => {
    if (data.start_date && data.end_date) {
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
          message: "İzin talebi aynı takvim yılı içinde kalmalıdır (yıllar arası bölerek gönderin).",
        });
      }
      if (data.start_date === data.end_date && data.start_half_day && data.end_half_day) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ["end_half_day"],
          message: "Tek günlük talepte hem başlangıç hem bitiş yarım gün seçilemez.",
        });
      }
    }
  });

type LeaveDraftFormValues = z.infer<typeof leaveDraftSchema>;

export function LeaveManagementPage() {
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const { pushToast } = useToast();

  const canReviewApprovals =
    user !== null &&
    (user.role === "department_manager" || user.role === "hr_officer");

  const [activeTab, setActiveTab] = useState<LeaveTab>("requests");
  const [statusFilter, setStatusFilter] = useState<LeaveRequestStatus | "">("");
  const [pageOffset, setPageOffset] = useState(0);
  const pageLimit = 25;

  const [selectedYear, setSelectedYear] = useState<number>(new Date().getFullYear());
  const [selectedBalanceId, setSelectedBalanceId] = useState<string | null>(null);
  const [previewResult, setPreviewResult] = useState<WorkingDayPreviewRead | null>(null);
  const [submitCandidate, setSubmitCandidate] = useState<LeaveRequestRead | null>(null);
  const [submitConflict, setSubmitConflict] = useState(false);

  const actionInFlightRef = useRef(false);

  const myProfileQuery = useQuery({
    queryKey: ["hr", "employees", "me"],
    queryFn: getMyEmployeeProfile,
    enabled: Boolean(user),
  });

  const leaveTypesQuery = useQuery({
    queryKey: ["hr", "leave-types", "active"],
    queryFn: () => listLeaveTypes(false),
    enabled: Boolean(user),
    staleTime: 60_000,
  });

  const myBalancesQuery = useQuery({
    queryKey: ["hr", "balances", "me", selectedYear],
    queryFn: () => listMyBalances({ accrualYear: selectedYear }),
    enabled: Boolean(user),
  });

  const ledgerQuery = useQuery({
    queryKey: ["hr", "balance-ledger", selectedBalanceId],
    queryFn: () => listLeaveBalanceLedger(selectedBalanceId!),
    enabled: Boolean(user && selectedBalanceId),
  });

  const myRequestsQuery = useQuery({
    queryKey: ["hr", "leave-requests", "mine", statusFilter, pageOffset],
    queryFn: () =>
      listHrLeaveRequests({
        mineOnly: true,
        status: statusFilter,
        limit: pageLimit,
        offset: pageOffset,
      }),
    enabled: Boolean(user),
  });

  const pendingApprovalsQuery = useQuery({
    queryKey: ["hr", "leave-requests", "pending"],
    queryFn: () => listPendingLeaveRequests(50, 0),
    enabled: canReviewApprovals,
  });

  const leaveTypeMap = useMemo(() => {
    const map = new Map<string, { code: string; nameTr: string; deducts: boolean; allowHalfDay: boolean }>();
    for (const lt of leaveTypesQuery.data ?? []) {
      map.set(lt.id, {
        code: lt.code,
        nameTr: lt.name_tr,
        deducts: lt.deducts_from_balance,
        allowHalfDay: lt.allow_half_day,
      });
    }
    return map;
  }, [leaveTypesQuery.data]);

  const form = useForm<LeaveDraftFormValues>({
    resolver: zodResolver(leaveDraftSchema),
    defaultValues: {
      leave_type_id: "",
      start_date: "",
      end_date: "",
      start_half_day: false,
      end_half_day: false,
      reason: "",
    },
  });

  const watchedLeaveTypeId = form.watch("leave_type_id");
  const watchedStartDate = form.watch("start_date");
  const selectedLeaveType = watchedLeaveTypeId ? leaveTypeMap.get(watchedLeaveTypeId) : undefined;

  const matchingBalanceForForm = useMemo<LeaveBalanceRead | null>(() => {
    if (!watchedLeaveTypeId) return null;
    const year = watchedStartDate ? Number(watchedStartDate.slice(0, 4)) : selectedYear;
    return (
      (myBalancesQuery.data ?? []).find(
        (b) => b.leave_type_id === watchedLeaveTypeId && b.accrual_year === year
      ) ?? null
    );
  }, [myBalancesQuery.data, selectedYear, watchedLeaveTypeId, watchedStartDate]);

  const previewMutation = useMutation({
    mutationFn: async (values: LeaveDraftFormValues) => {
      const calendarCode = myProfileQuery.data?.calendar_code;
      if (!calendarCode) {
        throw new ApiError({
          status: 404,
          code: "EMPLOYEE_PROFILE_NOT_FOUND",
          message: "Employee profile required for working-day preview.",
          correlationId: null,
        });
      }
      return previewWorkingDays({
        calendar_code: calendarCode,
        start_date: values.start_date,
        end_date: values.end_date,
        leave_type_id: values.leave_type_id || null,
        start_half_day: values.start_half_day,
        end_half_day: values.end_half_day,
      });
    },
    onSuccess: (res) => {
      setPreviewResult(res);
    },
  });

  const createDraftMutation = useMutation({
    mutationFn: async (values: LeaveDraftFormValues) => {
      const idemKey = generateIdempotencyKey("leave_draft");
      return createLeaveRequest(
        {
          leave_type_id: values.leave_type_id,
          start_date: values.start_date,
          end_date: values.end_date,
          start_half_day: values.start_half_day,
          end_half_day: values.end_half_day,
          reason: values.reason.trim(),
        },
        idemKey
      );
    },
    onSuccess: async (created) => {
      setPreviewResult(null);
      form.reset({
        leave_type_id: "",
        start_date: "",
        end_date: "",
        start_half_day: false,
        end_half_day: false,
        reason: "",
      });
      pushToast(
        "success",
        `${created.request_number} taslak olarak oluşturuldu. İnceleyip ayrı olarak onaya gönderebilirsiniz.`
      );
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["hr", "leave-requests"] }),
        queryClient.invalidateQueries({ queryKey: ["overview"] }),
      ]);
    },
    onSettled: () => {
      actionInFlightRef.current = false;
    },
  });

  const submitDraftMutation = useMutation({
    mutationFn: async (req: LeaveRequestRead) => {
      const idemKey = generateIdempotencyKey("leave_submit");
      return submitLeaveRequest(req.id, req.version, idemKey);
    },
    onSuccess: async (submitted) => {
      setSubmitCandidate(null);
      setSubmitConflict(false);
      pushToast(
        "success",
        `${submitted.request_number} onaya gönderildi (${LEAVE_STATUS_LABEL[submitted.status]}).`
      );
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["hr", "leave-requests"] }),
        queryClient.invalidateQueries({ queryKey: ["hr", "balances"] }),
        queryClient.invalidateQueries({ queryKey: ["tasks"] }),
        queryClient.invalidateQueries({ queryKey: ["notifications"] }),
        queryClient.invalidateQueries({ queryKey: ["overview"] }),
      ]);
    },
    onError: (err) => {
      setSubmitCandidate(null);
      if (err instanceof ApiError && err.status === 409 && err.code === "VERSION_CONFLICT") {
        setSubmitConflict(true);
      }
    },
    onSettled: () => {
      actionInFlightRef.current = false;
    },
  });

  function handlePreviewClick() {
    void form.handleSubmit((values) => {
      previewMutation.mutate(values);
    })();
  }

  function handleCreateDraftSubmit(values: LeaveDraftFormValues) {
    if (actionInFlightRef.current || createDraftMutation.isPending) return;
    actionInFlightRef.current = true;
    createDraftMutation.mutate(values);
  }

  function confirmSubmitDraft() {
    if (!submitCandidate || actionInFlightRef.current || submitDraftMutation.isPending) return;
    actionInFlightRef.current = true;
    submitDraftMutation.mutate(submitCandidate);
  }

  const requestColumns = useMemo<ColumnDef<LeaveRequestRead, unknown>[]>(
    () => [
      {
        accessorKey: "request_number",
        header: "Talep No & Tür",
        cell: ({ row }) => {
          const r = row.original;
          const lt = leaveTypeMap.get(r.leave_type_id);
          return (
            <div>
              <Link
                to={`/leave/requests/${r.id}`}
                className="font-semibold text-blue-900 hover:underline"
              >
                {r.request_number}
              </Link>
              <p className="text-xs text-slate-600">
                {lt ? `${lt.nameTr} (${lt.code})` : shortUuid(r.leave_type_id)}
              </p>
            </div>
          );
        },
      },
      {
        accessorKey: "start_date",
        header: "Tarih Aralığı",
        cell: ({ row }) => {
          const r = row.original;
          return (
            <div className="text-xs tabular-nums">
              <p className="font-medium text-slate-900">
                {formatDateTr(r.start_date)} – {formatDateTr(r.end_date)}
              </p>
              {r.start_half_day || r.end_half_day ? (
                <p className="text-[11px] text-slate-500">
                  {r.start_half_day ? "Başlangıç yarım gün" : ""}
                  {r.start_half_day && r.end_half_day ? " · " : ""}
                  {r.end_half_day ? "Bitiş yarım gün" : ""}
                </p>
              ) : null}
            </div>
          );
        },
      },
      {
        accessorKey: "requested_days",
        header: "İş Günü",
        cell: ({ row }) => (
          <span className="font-semibold text-slate-900 tabular-nums">
            {row.original.requested_days} gün
          </span>
        ),
      },
      {
        accessorKey: "status",
        header: "Durum",
        cell: ({ row }) => {
          const st = row.original.status;
          return (
            <div className="space-y-0.5">
              <StatusBadge
                label={LEAVE_STATUS_LABEL[st] ?? st}
                tone={LEAVE_STATUS_TONE[st] ?? "neutral"}
              />
              {row.original.current_approver_role ? (
                <p className="text-[11px] text-slate-500">
                  Sıra: {formatRoleLabel(row.original.current_approver_role)}
                </p>
              ) : null}
            </div>
          );
        },
      },
      {
        id: "actions",
        header: "İşlem",
        enableSorting: false,
        cell: ({ row }) => {
          const r = row.original;
          const canSubmit = r.status === "DRAFT" || r.status === "NEEDS_REVISION";
          return (
            <div className="flex flex-wrap items-center gap-1.5">
              {canSubmit ? (
                <button
                  type="button"
                  disabled={submitDraftMutation.isPending}
                  onClick={() => setSubmitCandidate(r)}
                  className="inline-flex min-h-[36px] items-center gap-1 rounded-md bg-blue-800 px-2.5 py-1.5 text-xs font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
                >
                  <Send className="h-3.5 w-3.5" aria-hidden="true" />
                  Onaya Gönder
                </button>
              ) : null}
              <Link
                to={`/leave/requests/${r.id}`}
                className="inline-flex min-h-[36px] items-center gap-1 rounded-md border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-blue-800 hover:bg-blue-50"
              >
                Detay
                <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
              </Link>
            </div>
          );
        },
      },
    ],
    [leaveTypeMap, submitDraftMutation.isPending]
  );

  const pendingColumns = useMemo<ColumnDef<LeaveRequestRead, unknown>[]>(
    () => [
      {
        accessorKey: "request_number",
        header: "Talep No & Tür",
        cell: ({ row }) => {
          const r = row.original;
          const lt = leaveTypeMap.get(r.leave_type_id);
          return (
            <div>
              <Link
                to={`/leave/requests/${r.id}`}
                className="font-semibold text-blue-900 hover:underline"
              >
                {r.request_number}
              </Link>
              <p className="text-xs text-slate-600">
                {lt ? `${lt.nameTr} (${lt.code})` : shortUuid(r.leave_type_id)}
              </p>
            </div>
          );
        },
      },
      {
        accessorKey: "employee_user_id",
        header: "Çalışan",
        cell: ({ row }) => (
          <span className="font-mono text-xs text-slate-700">
            {shortUuid(row.original.employee_user_id)}
          </span>
        ),
      },
      {
        accessorKey: "start_date",
        header: "Tarihler & Gün",
        cell: ({ row }) => (
          <div className="text-xs tabular-nums">
            <p className="font-medium text-slate-900">
              {formatDateTr(row.original.start_date)} – {formatDateTr(row.original.end_date)}
            </p>
            <p className="text-slate-600">{row.original.requested_days} iş günü</p>
          </div>
        ),
      },
      {
        accessorKey: "status",
        header: "Onay Aşaması",
        cell: ({ row }) => (
          <StatusBadge
            label={LEAVE_STATUS_LABEL[row.original.status] ?? row.original.status}
            tone={LEAVE_STATUS_TONE[row.original.status] ?? "warning"}
          />
        ),
      },
      {
        id: "actions",
        header: "Karar",
        enableSorting: false,
        cell: ({ row }) => (
          <Link
            to={`/leave/requests/${row.original.id}`}
            className="inline-flex min-h-[36px] items-center gap-1 rounded-md bg-blue-800 px-3 py-1.5 text-xs font-semibold text-white hover:bg-blue-900"
          >
            İncele ve Karar Ver
            <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
          </Link>
        ),
      },
    ],
    [leaveTypeMap]
  );

  if (!user) return null;

  const myProfileMissing =
    myProfileQuery.isError &&
    myProfileQuery.error instanceof ApiError &&
    myProfileQuery.error.status === 404;

  const pendingCount = pendingApprovalsQuery.data?.length ?? 0;

  return (
    <div className="space-y-5">
      {/* Header & Tabs */}
      <section className="rounded-lg border border-slate-200 bg-white p-4 sm:p-5">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <h2 className="text-lg font-semibold text-slate-900">İzin Yönetimi</h2>
            <p className="mt-0.5 text-sm text-slate-600">
              Kendi izin bakiyeleriniz, hareket defteriniz, izin talepleriniz ve yetkinize göre onay
              kuyruğunuz.
            </p>
          </div>
          {myProfileQuery.data ? (
            <div className="flex flex-wrap items-center gap-2 text-xs text-slate-600">
              <StatusBadge label={`Takvim: ${myProfileQuery.data.calendar_code}`} tone="info" />
              <StatusBadge label={`Sicil: ${myProfileQuery.data.employee_number}`} tone="neutral" />
            </div>
          ) : null}
        </div>

        <div
          role="tablist"
          aria-label="İzin yönetimi sekmeleri"
          className="mt-4 flex flex-wrap gap-2 border-t border-slate-200 pt-4"
        >
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "requests"}
            onClick={() => setActiveTab("requests")}
            className={`inline-flex min-h-[44px] items-center gap-2 rounded-md px-4 py-2 text-sm font-medium transition-colors ${
              activeTab === "requests"
                ? "bg-blue-800 text-white"
                : "border border-slate-300 bg-white text-slate-700 hover:bg-slate-50"
            }`}
          >
            <CalendarDays className="h-4 w-4" aria-hidden="true" />
            İzin Taleplerim
          </button>

          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "balances"}
            onClick={() => setActiveTab("balances")}
            className={`inline-flex min-h-[44px] items-center gap-2 rounded-md px-4 py-2 text-sm font-medium transition-colors ${
              activeTab === "balances"
                ? "bg-blue-800 text-white"
                : "border border-slate-300 bg-white text-slate-700 hover:bg-slate-50"
            }`}
          >
            <Wallet className="h-4 w-4" aria-hidden="true" />
            İzin Bakiyelerim
          </button>

          {canReviewApprovals ? (
            <button
              type="button"
              role="tab"
              aria-selected={activeTab === "pending"}
              onClick={() => setActiveTab("pending")}
              className={`inline-flex min-h-[44px] items-center gap-2 rounded-md px-4 py-2 text-sm font-medium transition-colors ${
                activeTab === "pending"
                  ? "bg-blue-800 text-white"
                  : "border border-slate-300 bg-white text-slate-700 hover:bg-slate-50"
              }`}
            >
              <CheckCircle2 className="h-4 w-4" aria-hidden="true" />
              Bekleyen İzin Onayları
              {pendingCount > 0 ? (
                <span className="rounded-full bg-amber-100 px-2 py-0.5 text-xs font-semibold text-amber-900 tabular-nums">
                  {pendingCount}
                </span>
              ) : null}
            </button>
          ) : null}
        </div>
      </section>

      {/* Missing HR Profile Notice */}
      {myProfileMissing ? (
        <div
          role="alert"
          className="rounded-lg border border-amber-300 bg-amber-50 p-4 text-sm text-amber-950"
        >
          <p className="font-semibold">İK Personel Profiliniz Henüz Tanımlanmamış</p>
          <p className="mt-1">
            İzin günü önizleme ve yeni izin talebi oluşturma işlemleri için İnsan Kaynakları
            tarafından personel profili ve iş takvimi tanımlanması gereklidir.
          </p>
        </div>
      ) : null}

      {submitConflict ? (
        <div
          role="alert"
          className="rounded-lg border border-orange-300 bg-orange-50 p-4 text-sm text-orange-950"
        >
          <p className="font-semibold">Sürüm Çakışması (409 VERSION_CONFLICT)</p>
          <p className="mt-1">
            İzin talebi başka bir işlem tarafından güncellendi. Güncel talepleri yeniden yükleyin.
          </p>
          <button
            type="button"
            onClick={() => {
              setSubmitConflict(false);
              void myRequestsQuery.refetch();
            }}
            className="mt-3 inline-flex min-h-[44px] items-center gap-2 rounded-md border border-orange-400 bg-white px-3.5 py-2 text-xs font-semibold text-orange-900"
          >
            <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
            Güncel Veriyi Yeniden Yükle
          </button>
        </div>
      ) : null}

      {submitDraftMutation.isError && !submitConflict ? (
        <ErrorAlert error={submitDraftMutation.error} title="İzin talebi onaya gönderilemedi" />
      ) : null}

      {/* TAB 1: MY LEAVE REQUESTS & NEW DRAFT FORM */}
      {activeTab === "requests" ? (
        <div className="space-y-5">
          {/* New Draft Form */}
          <section className="rounded-lg border border-slate-200 bg-white p-5">
            <div className="flex items-center gap-2">
              <FilePlus2 className="h-5 w-5 text-blue-800" aria-hidden="true" />
              <div>
                <h3 className="text-base font-semibold text-slate-900">
                  Yeni İzin Talebi Taslağı Oluştur
                </h3>
                <p className="text-xs text-slate-500">
                  İş günü hesabı yalnızca backend iş takvimi motoruyla yapılır; talep önce{" "}
                  <strong>Taslak (DRAFT)</strong> olarak kaydedilir, ardından ayrı olarak onaya
                  gönderilir.
                </p>
              </div>
            </div>

            {createDraftMutation.isError ? (
              <div className="mt-4">
                <ErrorAlert error={createDraftMutation.error} title="Taslak oluşturulamadı" />
              </div>
            ) : null}

            {previewMutation.isError ? (
              <div className="mt-4">
                <ErrorAlert error={previewMutation.error} title="İş günü önizlemesi alınamadı" />
              </div>
            ) : null}

            <form
              onSubmit={form.handleSubmit(handleCreateDraftSubmit)}
              className="mt-4 space-y-4"
              noValidate
            >
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
                <div>
                  <label
                    htmlFor="leave-type-select"
                    className="mb-1 block text-xs font-medium text-slate-700"
                  >
                    İzin Türü <span className="text-rose-600">*</span>
                  </label>
                  <select
                    id="leave-type-select"
                    disabled={myProfileMissing}
                    {...form.register("leave_type_id", {
                      onChange: () => setPreviewResult(null),
                    })}
                    className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 disabled:bg-slate-100"
                  >
                    <option value="">İzin türü seçin...</option>
                    {(leaveTypesQuery.data ?? []).map((lt) => (
                      <option key={lt.id} value={lt.id}>
                        {lt.name_tr} ({lt.code})
                      </option>
                    ))}
                  </select>
                  {form.formState.errors.leave_type_id ? (
                    <p className="mt-1 flex items-center gap-1 text-xs text-rose-700">
                      <AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />
                      {form.formState.errors.leave_type_id.message}
                    </p>
                  ) : null}
                </div>

                <div>
                  <label
                    htmlFor="leave-start-date"
                    className="mb-1 block text-xs font-medium text-slate-700"
                  >
                    Başlangıç Tarihi <span className="text-rose-600">*</span>
                  </label>
                  <input
                    id="leave-start-date"
                    type="date"
                    disabled={myProfileMissing}
                    {...form.register("start_date", {
                      onChange: () => setPreviewResult(null),
                    })}
                    className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900 disabled:bg-slate-100"
                  />
                  {form.formState.errors.start_date ? (
                    <p className="mt-1 flex items-center gap-1 text-xs text-rose-700">
                      <AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />
                      {form.formState.errors.start_date.message}
                    </p>
                  ) : null}
                </div>

                <div>
                  <label
                    htmlFor="leave-end-date"
                    className="mb-1 block text-xs font-medium text-slate-700"
                  >
                    Bitiş Tarihi <span className="text-rose-600">*</span>
                  </label>
                  <input
                    id="leave-end-date"
                    type="date"
                    disabled={myProfileMissing}
                    {...form.register("end_date", {
                      onChange: () => setPreviewResult(null),
                    })}
                    className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900 disabled:bg-slate-100"
                  />
                  {form.formState.errors.end_date ? (
                    <p className="mt-1 flex items-center gap-1 text-xs text-rose-700">
                      <AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />
                      {form.formState.errors.end_date.message}
                    </p>
                  ) : null}
                </div>
              </div>

              <div className="flex flex-wrap gap-4">
                <label className="flex min-h-[44px] cursor-pointer items-center gap-2 text-sm text-slate-700">
                  <input
                    type="checkbox"
                    disabled={myProfileMissing || selectedLeaveType?.allowHalfDay === false}
                    {...form.register("start_half_day", {
                      onChange: () => setPreviewResult(null),
                    })}
                    className="h-4 w-4 rounded border-slate-300 text-blue-800"
                  />
                  <span>Başlangıç yarım gün</span>
                </label>

                <label className="flex min-h-[44px] cursor-pointer items-center gap-2 text-sm text-slate-700">
                  <input
                    type="checkbox"
                    disabled={myProfileMissing || selectedLeaveType?.allowHalfDay === false}
                    {...form.register("end_half_day", {
                      onChange: () => setPreviewResult(null),
                    })}
                    className="h-4 w-4 rounded border-slate-300 text-blue-800"
                  />
                  <span>Bitiş yarım gün</span>
                </label>
              </div>
              {form.formState.errors.end_half_day ? (
                <p className="flex items-center gap-1 text-xs text-rose-700">
                  <AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />
                  {form.formState.errors.end_half_day.message}
                </p>
              ) : null}

              <div>
                <label
                  htmlFor="leave-reason"
                  className="mb-1 block text-xs font-medium text-slate-700"
                >
                  Açıklama (Opsiyonel)
                </label>
                <textarea
                  id="leave-reason"
                  rows={2}
                  disabled={myProfileMissing}
                  {...form.register("reason")}
                  placeholder="Yıllık izin planı veya kısa açıklama..."
                  className="w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900 disabled:bg-slate-100"
                />
              </div>

              {/* Backend Deterministic Preview Result */}
              {previewResult ? (
                <div
                  role="status"
                  className="rounded-lg border border-blue-200 bg-blue-50/70 p-4 text-sm text-blue-950"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <p className="font-semibold">
                      Backend İş Günü Önizlemesi ({previewResult.calendar_code})
                    </p>
                    <span className="rounded-md bg-blue-800 px-2.5 py-1 text-xs font-bold text-white tabular-nums">
                      {previewResult.requested_days} iş günü
                    </span>
                  </div>
                  <dl className="mt-2 grid grid-cols-1 gap-2 text-xs sm:grid-cols-3">
                    <div>
                      <dt className="text-blue-800/80">Hafta Sonları</dt>
                      <dd className="font-medium tabular-nums">
                        {previewResult.weekend_dates.length} gün
                      </dd>
                    </div>
                    <div>
                      <dt className="text-blue-800/80">Resmi Tatiller</dt>
                      <dd className="font-medium tabular-nums">
                        Tam: {previewResult.full_holiday_dates.length} · Yarım:{" "}
                        {previewResult.half_holiday_dates.length}
                      </dd>
                    </div>
                    <div>
                      <dt className="text-blue-800/80">Backend Kalan Bakiye</dt>
                      <dd className="font-semibold tabular-nums">
                        {selectedLeaveType && !selectedLeaveType.deducts
                          ? "Bakiyeden düşmez"
                          : matchingBalanceForForm
                            ? `${matchingBalanceForForm.available_days} gün`
                            : "Tanımlı bakiye yok"}
                      </dd>
                    </div>
                  </dl>
                </div>
              ) : null}

              <div className="flex flex-col gap-2.5 sm:flex-row">
                <button
                  type="button"
                  disabled={myProfileMissing || previewMutation.isPending}
                  onClick={handlePreviewClick}
                  className="inline-flex min-h-[44px] items-center justify-center gap-2 rounded-md border border-blue-300 bg-blue-50 px-4 py-2 text-sm font-semibold text-blue-900 hover:bg-blue-100 disabled:opacity-50"
                >
                  <Calculator className="h-4 w-4" aria-hidden="true" />
                  {previewMutation.isPending ? "Hesaplanıyor..." : "İş Günü Önizle"}
                </button>
                <button
                  type="submit"
                  disabled={myProfileMissing || createDraftMutation.isPending}
                  className="inline-flex min-h-[44px] items-center justify-center gap-2 rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
                >
                  <FilePlus2 className="h-4 w-4" aria-hidden="true" />
                  {createDraftMutation.isPending ? "Kaydediliyor..." : "Taslak Olarak Kaydet"}
                </button>
              </div>
            </form>
          </section>

          {/* My Requests Filter + List */}
          <section className="space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-slate-200 bg-white p-4">
              <div className="flex flex-wrap items-center gap-3">
                <label className="flex items-center gap-2 text-xs font-medium text-slate-700">
                  <span>Durum:</span>
                  <select
                    aria-label="İzin durumu filtresi"
                    value={statusFilter}
                    onChange={(e) => {
                      setStatusFilter(e.target.value as LeaveRequestStatus | "");
                      setPageOffset(0);
                    }}
                    className="min-h-[44px] rounded-md border border-slate-300 bg-white px-3 py-1.5 text-sm text-slate-900"
                  >
                    <option value="">Tümü</option>
                    <option value="DRAFT">Taslak</option>
                    <option value="PENDING_MANAGER">Yönetici Onayında</option>
                    <option value="PENDING_HR">İK Onayında</option>
                    <option value="NEEDS_REVISION">Revizyon Gerekli</option>
                    <option value="APPROVED">Onaylandı</option>
                    <option value="REJECTED">Reddedildi</option>
                    <option value="CANCELLED">İptal Edildi</option>
                  </select>
                </label>
              </div>

              <button
                type="button"
                onClick={() => void myRequestsQuery.refetch()}
                disabled={myRequestsQuery.isFetching}
                className="inline-flex min-h-[44px] items-center gap-2 rounded-md border border-slate-300 bg-white px-3.5 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
              >
                <RefreshCw
                  className={`h-4 w-4 ${myRequestsQuery.isFetching ? "animate-spin" : ""}`}
                  aria-hidden="true"
                />
                Yenile
              </button>
            </div>

            {myRequestsQuery.isLoading ? (
              <LoadingSkeleton rows={5} label="İzin talepleri yükleniyor..." />
            ) : myRequestsQuery.isError ? (
              <ErrorAlert
                error={myRequestsQuery.error}
                title="İzin talepleri yüklenemedi"
                onRetry={() => void myRequestsQuery.refetch()}
              />
            ) : (
              <>
                <ResponsiveDataTable
                  data={myRequestsQuery.data ?? []}
                  columns={requestColumns}
                  searchPlaceholder="Talep numarası veya açıklamada ara..."
                  emptyTitle="İzin talebiniz bulunmuyor"
                  emptyDescription="Yukarıdaki formdan yeni bir izin talebi taslağı oluşturabilirsiniz."
                  getRowId={(r) => r.id}
                  renderMobileCard={(r) => {
                    const lt = leaveTypeMap.get(r.leave_type_id);
                    const canSubmit = r.status === "DRAFT" || r.status === "NEEDS_REVISION";
                    return (
                      <div className="space-y-2.5">
                        <div className="flex items-start justify-between gap-2">
                          <div>
                            <Link
                              to={`/leave/requests/${r.id}`}
                              className="text-sm font-semibold text-blue-900 hover:underline"
                            >
                              {r.request_number}
                            </Link>
                            <p className="text-xs text-slate-600">
                              {lt ? lt.nameTr : shortUuid(r.leave_type_id)}
                            </p>
                          </div>
                          <StatusBadge
                            label={LEAVE_STATUS_LABEL[r.status] ?? r.status}
                            tone={LEAVE_STATUS_TONE[r.status] ?? "neutral"}
                          />
                        </div>
                        <p className="text-xs text-slate-700 tabular-nums">
                          {formatDateTr(r.start_date)} – {formatDateTr(r.end_date)} ·{" "}
                          <strong>{r.requested_days} iş günü</strong>
                        </p>
                        <div className="flex flex-col gap-2 pt-1">
                          {canSubmit ? (
                            <button
                              type="button"
                              disabled={submitDraftMutation.isPending}
                              onClick={() => setSubmitCandidate(r)}
                              className="inline-flex min-h-[44px] w-full items-center justify-center gap-1.5 rounded-md bg-blue-800 px-3 py-2 text-sm font-semibold text-white hover:bg-blue-900"
                            >
                              <Send className="h-4 w-4" aria-hidden="true" />
                              Onaya Gönder
                            </button>
                          ) : null}
                          <Link
                            to={`/leave/requests/${r.id}`}
                            className="inline-flex min-h-[44px] w-full items-center justify-center gap-1.5 rounded-md border border-slate-200 bg-slate-50 px-3 py-2 text-sm font-medium text-blue-900"
                          >
                            Detayı Gör
                            <ArrowRight className="h-4 w-4" aria-hidden="true" />
                          </Link>
                        </div>
                      </div>
                    );
                  }}
                />
                <div className="flex items-center justify-between pt-1">
                  <button
                    type="button"
                    disabled={pageOffset === 0}
                    onClick={() => setPageOffset((o) => Math.max(0, o - pageLimit))}
                    className="inline-flex min-h-[44px] items-center rounded-md border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 disabled:opacity-40"
                  >
                    Önceki Sayfa
                  </button>
                  <span className="text-xs text-slate-500 tabular-nums">
                    Kayıt: {pageOffset + 1} – {pageOffset + (myRequestsQuery.data?.length ?? 0)}
                  </span>
                  <button
                    type="button"
                    disabled={(myRequestsQuery.data?.length ?? 0) < pageLimit}
                    onClick={() => setPageOffset((o) => o + pageLimit)}
                    className="inline-flex min-h-[44px] items-center rounded-md border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 disabled:opacity-40"
                  >
                    Sonraki Sayfa
                  </button>
                </div>
              </>
            )}
          </section>
        </div>
      ) : null}

      {/* TAB 2: MY BALANCES & IMMUTABLE LEDGER */}
      {activeTab === "balances" ? (
        <div className="space-y-5">
          <section className="rounded-lg border border-slate-200 bg-white p-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <label className="flex items-center gap-2 text-sm font-medium text-slate-700">
                <span>Tahakkuk Yılı:</span>
                <input
                  type="number"
                  aria-label="Tahakkuk yılı"
                  min={2000}
                  max={2200}
                  value={selectedYear}
                  onChange={(e) => {
                    const parsed = Number.parseInt(e.target.value, 10);
                    if (Number.isFinite(parsed)) {
                      setSelectedYear(parsed);
                      setSelectedBalanceId(null);
                    }
                  }}
                  className="min-h-[44px] w-28 rounded-md border border-slate-300 px-3 py-1.5 text-sm tabular-nums"
                />
              </label>
              <button
                type="button"
                onClick={() => void myBalancesQuery.refetch()}
                className="inline-flex min-h-[44px] items-center gap-2 rounded-md border border-slate-300 bg-white px-3.5 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50"
              >
                <RefreshCw className="h-4 w-4" aria-hidden="true" />
                Bakiyeleri Yenile
              </button>
            </div>
          </section>

          {myBalancesQuery.isLoading ? (
            <LoadingSkeleton rows={4} label="İzin bakiyeleri yükleniyor..." />
          ) : myBalancesQuery.isError ? (
            <ErrorAlert
              error={myBalancesQuery.error}
              title="İzin bakiyeleri alınamadı"
              onRetry={() => void myBalancesQuery.refetch()}
            />
          ) : (myBalancesQuery.data?.length ?? 0) === 0 ? (
            <EmptyState
              title={`${selectedYear} yılı için tanımlı izin bakiyesi bulunmuyor`}
              description="İnsan Kaynakları tarafından dönem tahakkuku yapıldığında bakiyeleriniz burada görüntülenecektir."
            />
          ) : (
            <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
              {myBalancesQuery.data?.map((bal) => {
                const lt = leaveTypeMap.get(bal.leave_type_id);
                const isSelected = selectedBalanceId === bal.id;
                return (
                  <article
                    key={bal.id}
                    className={`rounded-lg border p-5 transition-colors ${
                      isSelected
                        ? "border-blue-400 bg-blue-50/40"
                        : "border-slate-200 bg-white"
                    }`}
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div>
                        <h3 className="text-base font-semibold text-slate-900">
                          {lt ? `${lt.nameTr} (${lt.code})` : shortUuid(bal.leave_type_id)}
                        </h3>
                        <p className="text-xs text-slate-500">
                          {bal.accrual_year} · Sürüm v{bal.version}
                        </p>
                      </div>
                      <StatusBadge label={`Kalan: ${bal.available_days} gün`} tone="success" />
                    </div>

                    <dl className="mt-4 grid grid-cols-2 gap-3 border-t border-slate-200 pt-3 text-xs sm:grid-cols-3">
                      <div>
                        <dt className="text-slate-500">Hak Edilen</dt>
                        <dd className="mt-0.5 font-semibold text-slate-900 tabular-nums">
                          {bal.entitled_days} gün
                        </dd>
                      </div>
                      <div>
                        <dt className="text-slate-500">Devreden</dt>
                        <dd className="mt-0.5 font-semibold text-slate-900 tabular-nums">
                          {bal.carryover_days} gün
                        </dd>
                      </div>
                      <div>
                        <dt className="text-slate-500">İK Düzeltmesi</dt>
                        <dd className="mt-0.5 font-semibold text-slate-900 tabular-nums">
                          {bal.adjustment_days} gün
                        </dd>
                      </div>
                      <div>
                        <dt className="text-slate-500">Bekleyen (Rezerve)</dt>
                        <dd className="mt-0.5 font-semibold text-amber-800 tabular-nums">
                          {bal.pending_days} gün
                        </dd>
                      </div>
                      <div>
                        <dt className="text-slate-500">Kullanılan</dt>
                        <dd className="mt-0.5 font-semibold text-slate-900 tabular-nums">
                          {bal.used_days} gün
                        </dd>
                      </div>
                      <div>
                        <dt className="text-slate-500">Kullanılabilir</dt>
                        <dd className="mt-0.5 font-bold text-emerald-800 tabular-nums">
                          {bal.available_days} gün
                        </dd>
                      </div>
                    </dl>

                    <div className="mt-4">
                      <button
                        type="button"
                        onClick={() =>
                          setSelectedBalanceId(isSelected ? null : bal.id)
                        }
                        className="inline-flex min-h-[44px] w-full items-center justify-center gap-2 rounded-md border border-slate-300 bg-white px-3 py-2 text-xs font-semibold text-slate-800 hover:bg-slate-50"
                      >
                        <History className="h-4 w-4" aria-hidden="true" />
                        {isSelected ? "Hareket Geçmişini Gizle" : "Hareket Geçmişini Göster"}
                      </button>
                    </div>
                  </article>
                );
              })}
            </div>
          )}

          {/* Selected Balance Immutable Ledger */}
          {selectedBalanceId ? (
            <section className="rounded-lg border border-slate-200 bg-white p-5">
              <h3 className="text-base font-semibold text-slate-900">
                Bakiye Hareket Defteri (Değiştirilemez Ledger)
              </h3>
              <div className="mt-3">
                {ledgerQuery.isLoading ? (
                  <LoadingSkeleton rows={3} label="Bakiye hareketleri yükleniyor..." />
                ) : ledgerQuery.isError ? (
                  <ErrorAlert
                    error={ledgerQuery.error}
                    title="Bakiye hareketleri alınamadı"
                    onRetry={() => void ledgerQuery.refetch()}
                  />
                ) : (ledgerQuery.data?.length ?? 0) === 0 ? (
                  <EmptyState
                    title="Hareket kaydı bulunmuyor"
                    description="Bu bakiye üzerinde henüz tahakkuk, rezervasyon veya kullanım hareketi yok."
                  />
                ) : (
                  <ol className="divide-y divide-slate-200">
                    {ledgerQuery.data?.map((entry) => (
                      <li key={entry.id} className="py-3 text-sm">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <StatusBadge
                            label={LEAVE_LEDGER_LABEL[entry.entry_type] ?? entry.entry_type}
                            tone="info"
                          />
                          <time className="text-xs text-slate-500 tabular-nums">
                            {formatDateTimeTr(entry.created_at)}
                          </time>
                        </div>
                        <p className="mt-1 text-slate-800">{entry.reason_safe}</p>
                        <div className="mt-1.5 flex flex-wrap gap-3 text-xs text-slate-600 tabular-nums">
                          {entry.delta_entitled !== "0.00" ? (
                            <span>Hak Ediş: {entry.delta_entitled}</span>
                          ) : null}
                          {entry.delta_carryover !== "0.00" ? (
                            <span>Devir: {entry.delta_carryover}</span>
                          ) : null}
                          {entry.delta_adjustment !== "0.00" ? (
                            <span>Düzeltme: {entry.delta_adjustment}</span>
                          ) : null}
                          {entry.delta_pending !== "0.00" ? (
                            <span>Bekleyen: {entry.delta_pending}</span>
                          ) : null}
                          {entry.delta_used !== "0.00" ? (
                            <span>Kullanılan: {entry.delta_used}</span>
                          ) : null}
                          <span className="font-mono text-slate-400">
                            Denetim: {shortUuid(entry.audit_log_id)}
                          </span>
                        </div>
                      </li>
                    ))}
                  </ol>
                )}
              </div>
            </section>
          ) : null}
        </div>
      ) : null}

      {/* TAB 3: PENDING LEAVE APPROVALS (department_manager & hr_officer ONLY) */}
      {activeTab === "pending" && canReviewApprovals ? (
        <section className="space-y-4">
          <div className="flex justify-end">
            <button
              type="button"
              onClick={() => void pendingApprovalsQuery.refetch()}
              disabled={pendingApprovalsQuery.isFetching}
              className="inline-flex min-h-[44px] items-center gap-2 rounded-md border border-slate-300 bg-white px-3.5 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50"
            >
              <RefreshCw
                className={`h-4 w-4 ${pendingApprovalsQuery.isFetching ? "animate-spin" : ""}`}
                aria-hidden="true"
              />
              Onay Kuyruğunu Yenile
            </button>
          </div>

          {pendingApprovalsQuery.isLoading ? (
            <LoadingSkeleton rows={4} label="Bekleyen izin onayları yükleniyor..." />
          ) : pendingApprovalsQuery.isError ? (
            <ErrorAlert
              error={pendingApprovalsQuery.error}
              title="Bekleyen izin onayları alınamadı"
              onRetry={() => void pendingApprovalsQuery.refetch()}
            />
          ) : (
            <ResponsiveDataTable
              data={pendingApprovalsQuery.data ?? []}
              columns={pendingColumns}
              searchPlaceholder="Talep numarasında ara..."
              emptyTitle="Bekleyen izin onayı bulunmuyor"
              emptyDescription="Yetki ve görevler ayrılığı (SoD) kapsamınızda karar bekleyen izin talebi yok."
              getRowId={(r) => r.id}
              renderMobileCard={(r) => {
                const lt = leaveTypeMap.get(r.leave_type_id);
                return (
                  <div className="space-y-2.5">
                    <div className="flex items-start justify-between gap-2">
                      <div>
                        <Link
                          to={`/leave/requests/${r.id}`}
                          className="text-sm font-semibold text-blue-900 hover:underline"
                        >
                          {r.request_number}
                        </Link>
                        <p className="text-xs text-slate-600">
                          {lt ? lt.nameTr : shortUuid(r.leave_type_id)}
                        </p>
                      </div>
                      <StatusBadge
                        label={LEAVE_STATUS_LABEL[r.status] ?? r.status}
                        tone="warning"
                      />
                    </div>
                    <p className="text-xs text-slate-700 tabular-nums">
                      {formatDateTr(r.start_date)} – {formatDateTr(r.end_date)} ·{" "}
                      <strong>{r.requested_days} iş günü</strong>
                    </p>
                    <Link
                      to={`/leave/requests/${r.id}`}
                      className="inline-flex min-h-[44px] w-full items-center justify-center gap-1.5 rounded-md bg-blue-800 px-3 py-2 text-sm font-semibold text-white"
                    >
                      İncele ve Karar Ver
                      <ArrowRight className="h-4 w-4" aria-hidden="true" />
                    </Link>
                  </div>
                );
              }}
            />
          )}
        </section>
      ) : null}

      <ConfirmDialog
        open={submitCandidate !== null}
        title="İzin talebini onaya gönderin"
        description="Onaya gönderildiğinde bakiye düşen izin türleri için talep edilen gün sayısı backend tarafından bekleyen bakiye (pending_days) olarak rezerve edilir."
        details={
          submitCandidate ? (
            <dl className="space-y-1">
              <div className="flex justify-between">
                <dt className="text-slate-500">Talep:</dt>
                <dd className="font-semibold text-slate-900">{submitCandidate.request_number}</dd>
              </div>
              <div className="flex justify-between">
                <dt className="text-slate-500">Tarih:</dt>
                <dd className="tabular-nums">
                  {formatDateTr(submitCandidate.start_date)} –{" "}
                  {formatDateTr(submitCandidate.end_date)}
                </dd>
              </div>
              <div className="flex justify-between">
                <dt className="text-slate-500">İş Günü:</dt>
                <dd className="font-semibold tabular-nums">
                  {submitCandidate.requested_days} gün
                </dd>
              </div>
              <div className="flex justify-between">
                <dt className="text-slate-500">Sürüm:</dt>
                <dd className="font-mono">v{submitCandidate.version}</dd>
              </div>
            </dl>
          ) : null
        }
        confirmLabel="Onaya Gönder"
        busy={submitDraftMutation.isPending}
        onConfirm={confirmSubmitDraft}
        onCancel={() => {
          if (!submitDraftMutation.isPending) setSubmitCandidate(null);
        }}
      />
    </div>
  );
}
