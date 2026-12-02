/**
 * HR Officer-only management panels rendered inside /hr strictly when user.role === "hr_officer":
 * - Leave Balances, Accrual Grant (POST /hr/balances/accrue), Manual Adjustment (POST /hr/balances/{id}/adjust), Ledger
 * - Leave Types & Versioned Leave Policies (create, publish new version, soft deactivate)
 * - Work Calendars & Public Holidays (create, update/soft deactivate)
 */

import { zodResolver } from "@hookform/resolvers/zod";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Calendar, History, Plus, RefreshCw, ShieldOff, SlidersHorizontal } from "lucide-react";
import { useMemo, useRef, useState } from "react";
import { useForm } from "react-hook-form";
import { z } from "zod";
import { ConfirmDialog } from "../ui/ConfirmDialog";
import { EmptyState, ErrorAlert, LoadingSkeleton, StatusBadge } from "../ui/Feedback";
import { useToast } from "../ui/Toast";
import { ApiError, generateIdempotencyKey } from "../../lib/apiClient";
import {
  ACCRUAL_MODE_LABEL,
  formatDateTimeTr,
  formatDateTr,
  formatWeekendDaysTr,
  LEAVE_LEDGER_LABEL,
  shortUuid,
} from "../../lib/formatters";
import {
  adjustLeaveBalance,
  createLeavePolicy,
  createLeavePolicyVersion,
  createLeaveType,
  createPublicHoliday,
  createWorkCalendar,
  deactivateLeavePolicy,
  listHrBalances,
  listLeaveBalanceLedger,
  listLeavePolicies,
  listLeaveTypes,
  listPublicHolidays,
  listWorkCalendars,
  runLeaveAccrual,
  updateLeaveType,
} from "../../lib/hrApi";
import type {
  AccrualMode,
  EmployeeProfileRead,
  LeaveBalanceRead,
  LeavePolicyRead,
  LeaveTypeRead,
} from "../../types/api";

// ---------------------------------------------------------------------------
// 1. HR Balances, Accrual & Manual Adjustment Panel
// ---------------------------------------------------------------------------

const accrualSchema = z.object({
  employee_user_id: z.string().min(1, "Çalışan seçimi zorunludur."),
  leave_type_id: z.string().min(1, "İzin türü zorunludur."),
  accrual_year: z.coerce.number().int().min(2000).max(2200),
  as_of_date: z.string().min(1, "Referans tarihi zorunludur."),
  prior_unused_days: z.string().regex(/^\d+(\.\d{1,2})?$/, "Geçerli gün değeri girin (örn: 0 veya 3.50)."),
  reason: z.string().trim().min(3, "Gerekçe en az 3 karakter olmalıdır."),
});

const adjustSchema = z.object({
  delta_days: z
    .string()
    .trim()
    .regex(/^-?\d+(\.\d{1,2})?$/, "Pozitif veya negatif gün değeri girin (örn: 2.00 veya -1.50).")
    .refine((v) => Number(v) !== 0, "Düzeltme miktarı 0 olamaz."),
  reason: z.string().trim().min(3, "Gerekçe en az 3 karakter olmalıdır."),
});

type AccrualFormValues = z.infer<typeof accrualSchema>;
type AdjustFormValues = z.infer<typeof adjustSchema>;

export function HrBalancesAdminPanel({
  employees,
}: {
  employees: EmployeeProfileRead[];
}) {
  const queryClient = useQueryClient();
  const { pushToast } = useToast();

  const [yearFilter, setYearFilter] = useState(new Date().getFullYear());
  const [selectedBalance, setSelectedBalance] = useState<LeaveBalanceRead | null>(null);
  const [ledgerBalanceId, setLedgerBalanceId] = useState<string | null>(null);
  const [conflictDetected, setConflictDetected] = useState(false);
  const [pendingConfirm, setPendingConfirm] = useState<
    | { kind: "accrue"; values: AccrualFormValues }
    | { kind: "adjust"; balance: LeaveBalanceRead; values: AdjustFormValues }
    | null
  >(null);

  const inFlightRef = useRef(false);

  const balancesQuery = useQuery({
    queryKey: ["hr", "balances", "admin", yearFilter],
    queryFn: () => listHrBalances({ accrualYear: yearFilter, limit: 100 }),
  });

  const leaveTypesQuery = useQuery({
    queryKey: ["hr", "leave-types", "all"],
    queryFn: () => listLeaveTypes(true),
    staleTime: 60_000,
  });

  const ledgerQuery = useQuery({
    queryKey: ["hr", "balance-ledger", ledgerBalanceId],
    queryFn: () => listLeaveBalanceLedger(ledgerBalanceId!),
    enabled: Boolean(ledgerBalanceId),
  });

  const empNameMap = useMemo(() => {
    const m = new Map<string, string>();
    for (const e of employees) m.set(e.user_id, `${e.full_name} (${e.employee_number})`);
    return m;
  }, [employees]);

  const ltNameMap = useMemo(() => {
    const m = new Map<string, string>();
    for (const lt of leaveTypesQuery.data ?? []) m.set(lt.id, `${lt.name_tr} (${lt.code})`);
    return m;
  }, [leaveTypesQuery.data]);

  const accrualForm = useForm<AccrualFormValues>({
    resolver: zodResolver(accrualSchema),
    defaultValues: {
      employee_user_id: "",
      leave_type_id: "",
      accrual_year: new Date().getFullYear(),
      as_of_date: new Date().toISOString().slice(0, 10),
      prior_unused_days: "0.00",
      reason: "",
    },
  });

  const adjustForm = useForm<AdjustFormValues>({
    resolver: zodResolver(adjustSchema),
    defaultValues: { delta_days: "", reason: "" },
  });

  const accrueMutation = useMutation({
    mutationFn: (values: AccrualFormValues) =>
      runLeaveAccrual(
        {
          employee_user_id: values.employee_user_id,
          leave_type_id: values.leave_type_id,
          accrual_year: values.accrual_year,
          as_of_date: values.as_of_date,
          prior_unused_days: values.prior_unused_days,
          reason: values.reason.trim(),
        },
        generateIdempotencyKey("hr_accrue")
      ),
    onSuccess: async () => {
      setPendingConfirm(null);
      accrualForm.reset({
        ...accrualForm.getValues(),
        reason: "",
      });
      pushToast("success", "Dönem tahakkuku başarıyla işlendi.");
      await queryClient.invalidateQueries({ queryKey: ["hr", "balances"] });
    },
    onError: () => setPendingConfirm(null),
    onSettled: () => {
      inFlightRef.current = false;
    },
  });

  const adjustMutation = useMutation({
    mutationFn: (args: { balance: LeaveBalanceRead; values: AdjustFormValues }) =>
      adjustLeaveBalance(
        args.balance.id,
        {
          expected_version: args.balance.version,
          delta_days: args.values.delta_days.trim(),
          reason: args.values.reason.trim(),
        },
        generateIdempotencyKey("hr_adjust")
      ),
    onSuccess: async (updated) => {
      setPendingConfirm(null);
      setConflictDetected(false);
      setSelectedBalance(updated);
      adjustForm.reset({ delta_days: "", reason: "" });
      pushToast("success", `Bakiye düzeltmesi kaydedildi (Yeni kalan: ${updated.available_days} gün).`);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["hr", "balances"] }),
        queryClient.invalidateQueries({ queryKey: ["hr", "balance-ledger", updated.id] }),
      ]);
    },
    onError: (err) => {
      setPendingConfirm(null);
      if (err instanceof ApiError && err.status === 409 && err.code === "VERSION_CONFLICT") {
        setConflictDetected(true);
      }
    },
    onSettled: () => {
      inFlightRef.current = false;
    },
  });

  const busy = accrueMutation.isPending || adjustMutation.isPending;

  function confirmAction() {
    if (!pendingConfirm || inFlightRef.current || busy) return;
    inFlightRef.current = true;
    if (pendingConfirm.kind === "accrue") {
      accrueMutation.mutate(pendingConfirm.values);
    } else {
      adjustMutation.mutate({
        balance: pendingConfirm.balance,
        values: pendingConfirm.values,
      });
    }
  }

  return (
    <div className="space-y-5">
      {conflictDetected ? (
        <div role="alert" className="rounded-lg border border-orange-300 bg-orange-50 p-4 text-sm text-orange-950">
          <p className="font-semibold">Bakiye Sürüm Çakışması (409 VERSION_CONFLICT)</p>
          <p className="mt-1">Bakiye başka bir işlem tarafından güncellendi. Güncel bakiyeleri yeniden yükleyin.</p>
          <button
            type="button"
            onClick={() => {
              setConflictDetected(false);
              setSelectedBalance(null);
              void balancesQuery.refetch();
            }}
            className="mt-3 inline-flex min-h-[44px] items-center gap-2 rounded-md border border-orange-400 bg-white px-3.5 py-2 text-xs font-semibold text-orange-900"
          >
            <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
            Güncel Veriyi Yeniden Yükle
          </button>
        </div>
      ) : null}

      {accrueMutation.isError ? (
        <ErrorAlert error={accrueMutation.error} title="Tahakkuk işlemi başarısız" />
      ) : null}
      {adjustMutation.isError && !conflictDetected ? (
        <ErrorAlert error={adjustMutation.error} title="Bakiye düzeltmesi başarısız" />
      ) : null}

      {/* Accrual Grant Form */}
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <h3 className="text-base font-semibold text-slate-900">
          Dönem İzin Tahakkuku Çalıştır (POST /hr/balances/accrue)
        </h3>
        <form
          onSubmit={accrualForm.handleSubmit((values) =>
            setPendingConfirm({ kind: "accrue", values })
          )}
          className="mt-4 space-y-3"
          noValidate
        >
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
            <div>
              <label htmlFor="accrue-emp" className="mb-1 block text-xs font-medium text-slate-700">
                Çalışan
              </label>
              <select
                id="accrue-emp"
                {...accrualForm.register("employee_user_id")}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm"
              >
                <option value="">Seçin...</option>
                {employees.map((e) => (
                  <option key={e.user_id} value={e.user_id}>
                    {e.full_name} ({e.employee_number})
                  </option>
                ))}
              </select>
            </div>
            <div>
              <label htmlFor="accrue-lt" className="mb-1 block text-xs font-medium text-slate-700">
                İzin Türü
              </label>
              <select
                id="accrue-lt"
                {...accrualForm.register("leave_type_id")}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm"
              >
                <option value="">Seçin...</option>
                {(leaveTypesQuery.data ?? [])
                  .filter((l) => l.is_active)
                  .map((l) => (
                    <option key={l.id} value={l.id}>
                      {l.name_tr} ({l.code})
                    </option>
                  ))}
              </select>
            </div>
            <div>
              <label htmlFor="accrue-year" className="mb-1 block text-xs font-medium text-slate-700">
                Tahakkuk Yılı
              </label>
              <input
                id="accrue-year"
                type="number"
                {...accrualForm.register("accrual_year")}
                className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm tabular-nums"
              />
            </div>
            <div>
              <label htmlFor="accrue-date" className="mb-1 block text-xs font-medium text-slate-700">
                Referans Tarih (as_of_date)
              </label>
              <input
                id="accrue-date"
                type="date"
                {...accrualForm.register("as_of_date")}
                className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
              />
            </div>
          </div>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
            <div>
              <label htmlFor="accrue-carry" className="mb-1 block text-xs font-medium text-slate-700">
                Önceki Yıldan Kalan Gün
              </label>
              <input
                id="accrue-carry"
                type="text"
                {...accrualForm.register("prior_unused_days")}
                className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm tabular-nums"
              />
            </div>
            <div className="sm:col-span-2">
              <label htmlFor="accrue-reason" className="mb-1 block text-xs font-medium text-slate-700">
                Tahakkuk Gerekçesi (En az 3 karakter)
              </label>
              <input
                id="accrue-reason"
                type="text"
                {...accrualForm.register("reason")}
                placeholder="Örn: 2026 yılı yıllık izin tahakkuku"
                className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
              />
            </div>
          </div>

          <button
            type="submit"
            disabled={busy}
            className="inline-flex min-h-[44px] items-center gap-2 rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
          >
            <Plus className="h-4 w-4" aria-hidden="true" />
            Tahakkuku Çalıştır
          </button>
        </form>
      </section>

      {/* Balances List & Manual Adjustment */}
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <h3 className="text-base font-semibold text-slate-900">Personel İzin Bakiyeleri</h3>
          <div className="flex items-center gap-2">
            <input
              type="number"
              aria-label="İK bakiye yılı"
              value={yearFilter}
              onChange={(e) => {
                const n = Number.parseInt(e.target.value, 10);
                if (Number.isFinite(n)) setYearFilter(n);
              }}
              className="min-h-[44px] w-24 rounded-md border border-slate-300 px-3 py-1.5 text-sm tabular-nums"
            />
            <button
              type="button"
              onClick={() => void balancesQuery.refetch()}
              className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md border border-slate-300 bg-white px-3 py-2 text-xs font-medium text-slate-700"
            >
              <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
              Yenile
            </button>
          </div>
        </div>

        <div className="mt-4">
          {balancesQuery.isLoading ? (
            <LoadingSkeleton rows={4} label="Personel bakiyeleri yükleniyor..." />
          ) : balancesQuery.isError ? (
            <ErrorAlert error={balancesQuery.error} title="Bakiyeler yüklenemedi" />
          ) : (balancesQuery.data?.length ?? 0) === 0 ? (
            <EmptyState
              title={`${yearFilter} yılı için kayıtlı bakiye bulunmuyor`}
              description="Yukarıdaki tahakkuk formu ile personel için dönem bakiyesi oluşturabilirsiniz."
            />
          ) : (
            <div className="space-y-3">
              {balancesQuery.data?.map((bal) => (
                <div
                  key={bal.id}
                  className="flex flex-col gap-3 rounded-lg border border-slate-200 p-4 sm:flex-row sm:items-center sm:justify-between"
                >
                  <div className="min-w-0 text-sm">
                    <p className="font-semibold text-slate-900">
                      {empNameMap.get(bal.employee_user_id) ?? shortUuid(bal.employee_user_id)}
                    </p>
                    <p className="text-xs text-slate-600">
                      {ltNameMap.get(bal.leave_type_id) ?? shortUuid(bal.leave_type_id)} · v{bal.version}
                    </p>
                    <p className="mt-1 text-xs text-slate-700 tabular-nums">
                      Hak: {bal.entitled_days} · Devir: {bal.carryover_days} · Düzeltme:{" "}
                      {bal.adjustment_days} · Bekleyen: {bal.pending_days} · Kullanılan:{" "}
                      {bal.used_days} · <strong className="text-emerald-800">Kalan: {bal.available_days}</strong>
                    </p>
                  </div>

                  <div className="flex flex-wrap gap-2">
                    <button
                      type="button"
                      onClick={() => {
                        setSelectedBalance(bal);
                        adjustForm.reset({ delta_days: "", reason: "" });
                      }}
                      className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md border border-blue-300 bg-blue-50 px-3 py-2 text-xs font-semibold text-blue-900 hover:bg-blue-100"
                    >
                      <SlidersHorizontal className="h-3.5 w-3.5" aria-hidden="true" />
                      Bakiye Düzelt
                    </button>
                    <button
                      type="button"
                      onClick={() =>
                        setLedgerBalanceId(ledgerBalanceId === bal.id ? null : bal.id)
                      }
                      className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md border border-slate-300 bg-white px-3 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
                    >
                      <History className="h-3.5 w-3.5" aria-hidden="true" />
                      Hareket Defteri
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>

        {/* Selected Balance Manual Adjustment Form */}
        {selectedBalance ? (
          <form
            onSubmit={adjustForm.handleSubmit((values) =>
              setPendingConfirm({ kind: "adjust", balance: selectedBalance, values })
            )}
            className="mt-5 space-y-3 rounded-lg border border-blue-200 bg-blue-50/40 p-4"
            noValidate
          >
            <div className="flex items-center justify-between">
              <h4 className="text-sm font-semibold text-slate-900">
                Manuel Bakiye Düzeltmesi —{" "}
                {empNameMap.get(selectedBalance.employee_user_id) ??
                  shortUuid(selectedBalance.employee_user_id)}{" "}
                (v{selectedBalance.version})
              </h4>
              <button
                type="button"
                onClick={() => setSelectedBalance(null)}
                className="text-xs font-medium text-slate-600 hover:underline"
              >
                Kapat
              </button>
            </div>

            <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
              <div>
                <label htmlFor="adjust-delta" className="mb-1 block text-xs font-medium text-slate-700">
                  Gün Farkı (+ / -)
                </label>
                <input
                  id="adjust-delta"
                  type="text"
                  {...adjustForm.register("delta_days")}
                  placeholder="Örn: 2.00 veya -1.00"
                  className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm tabular-nums"
                />
                {adjustForm.formState.errors.delta_days ? (
                  <p className="mt-1 text-xs text-rose-700">
                    {adjustForm.formState.errors.delta_days.message}
                  </p>
                ) : null}
              </div>
              <div className="sm:col-span-2">
                <label htmlFor="adjust-reason" className="mb-1 block text-xs font-medium text-slate-700">
                  Denetim Gerekçesi (En az 3 karakter)
                </label>
                <input
                  id="adjust-reason"
                  type="text"
                  {...adjustForm.register("reason")}
                  placeholder="Düzeltme nedenini açıkça belirtin..."
                  className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm"
                />
                {adjustForm.formState.errors.reason ? (
                  <p className="mt-1 text-xs text-rose-700">
                    {adjustForm.formState.errors.reason.message}
                  </p>
                ) : null}
              </div>
            </div>

            <button
              type="submit"
              disabled={busy}
              className="inline-flex min-h-[44px] items-center justify-center rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
            >
              Düzeltmeyi Uygula
            </button>
          </form>
        ) : null}

        {/* Ledger Drawer */}
        {ledgerBalanceId ? (
          <div className="mt-5 border-t border-slate-200 pt-4">
            <h4 className="text-sm font-semibold text-slate-900">Bakiye Hareket Defteri</h4>
            {ledgerQuery.isLoading ? (
              <LoadingSkeleton rows={2} />
            ) : ledgerQuery.isError ? (
              <ErrorAlert error={ledgerQuery.error} title="Hareket defteri alınamadı" />
            ) : (
              <ul className="mt-2 divide-y divide-slate-200 text-xs">
                {(ledgerQuery.data ?? []).map((item) => (
                  <li key={item.id} className="py-2">
                    <div className="flex justify-between gap-2">
                      <StatusBadge
                        label={LEAVE_LEDGER_LABEL[item.entry_type] ?? item.entry_type}
                        tone="info"
                      />
                      <span className="text-slate-500 tabular-nums">
                        {formatDateTimeTr(item.created_at)}
                      </span>
                    </div>
                    <p className="mt-1 text-slate-800">{item.reason_safe}</p>
                  </li>
                ))}
              </ul>
            )}
          </div>
        ) : null}
      </section>

      <ConfirmDialog
        open={pendingConfirm !== null}
        title={
          pendingConfirm?.kind === "accrue"
            ? "Dönem tahakkukunu çalıştır"
            : "Manuel bakiye düzeltmesini onayla"
        }
        description="Bu finansal/İK bakiye işlemi değiştirilemez hareket defterine ve SHA-256 denetim zincirine işlenecektir."
        confirmLabel={pendingConfirm?.kind === "accrue" ? "Tahakkuku Onayla" : "Düzeltmeyi Onayla"}
        tone="warning"
        busy={busy}
        onConfirm={confirmAction}
        onCancel={() => {
          if (!busy) setPendingConfirm(null);
        }}
      />
    </div>
  );
}

// ---------------------------------------------------------------------------
// 2. HR Leave Types & Versioned Policies Panel
// ---------------------------------------------------------------------------

export function HrPoliciesAdminPanel() {
  const queryClient = useQueryClient();
  const { pushToast } = useToast();

  const [newTypeCode, setNewTypeCode] = useState("");
  const [newTypeTr, setNewTypeTr] = useState("");
  const [newTypeEn, setNewTypeEn] = useState("");
  const [newTypeSecondApproval, setNewTypeSecondApproval] = useState(false);

  const [polCode, setPolCode] = useState("");
  const [polLeaveTypeId, setPolLeaveTypeId] = useState("");
  const [polDays, setPolDays] = useState("14.00");
  const [polMode, setPolMode] = useState<AccrualMode>("ANNUAL_GRANT");
  const [polEffectiveFrom, setPolEffectiveFrom] = useState(new Date().toISOString().slice(0, 10));
  const [polReason, setPolReason] = useState("");

  const [deactivateTarget, setDeactivateTarget] = useState<LeavePolicyRead | null>(null);
  const [deactivateReason, setDeactivateReason] = useState("");

  const typesQuery = useQuery({
    queryKey: ["hr", "leave-types", "all"],
    queryFn: () => listLeaveTypes(true),
  });

  const policiesQuery = useQuery({
    queryKey: ["hr", "leave-policies", "all"],
    queryFn: () => listLeavePolicies({ includeInactive: true }),
  });

  const createTypeMutation = useMutation({
    mutationFn: () =>
      createLeaveType({
        code: newTypeCode.trim().toUpperCase(),
        name_tr: newTypeTr.trim(),
        name_en: newTypeEn.trim(),
        is_paid: true,
        deducts_from_balance: true,
        requires_second_approval: newTypeSecondApproval,
        second_approval_role: newTypeSecondApproval ? "hr_officer" : null,
        allow_half_day: true,
        min_notice_days: 0,
        is_active: true,
      }),
    onSuccess: async () => {
      setNewTypeCode("");
      setNewTypeTr("");
      setNewTypeEn("");
      pushToast("success", "Yeni izin türü eklendi.");
      await queryClient.invalidateQueries({ queryKey: ["hr", "leave-types"] });
    },
  });

  const toggleTypeMutation = useMutation({
    mutationFn: (lt: LeaveTypeRead) =>
      updateLeaveType(lt.id, {
        expected_version: lt.version,
        is_active: !lt.is_active,
        reason: lt.is_active ? "İK tarafından pasife alındı." : "İK tarafından aktife alındı.",
      }),
    onSuccess: async () => {
      pushToast("success", "İzin türü durumu güncellendi.");
      await queryClient.invalidateQueries({ queryKey: ["hr", "leave-types"] });
    },
  });

  const createPolicyMutation = useMutation({
    mutationFn: () =>
      createLeavePolicy({
        policy_code: polCode.trim().toUpperCase(),
        leave_type_id: polLeaveTypeId,
        min_tenure_months: 0,
        annual_entitlement_days: polDays.trim(),
        accrual_mode: polMode,
        effective_from: polEffectiveFrom,
        is_active: true,
        reason: polReason.trim(),
      }),
    onSuccess: async () => {
      setPolCode("");
      setPolReason("");
      pushToast("success", "İzin politikası v1 oluşturuldu.");
      await queryClient.invalidateQueries({ queryKey: ["hr", "leave-policies"] });
    },
  });

  const publishVersionMutation = useMutation({
    mutationFn: (pol: LeavePolicyRead) =>
      createLeavePolicyVersion(pol.policy_code, {
        min_tenure_months: pol.min_tenure_months,
        max_tenure_months: pol.max_tenure_months,
        annual_entitlement_days: pol.annual_entitlement_days,
        carryover_cap_days: pol.carryover_cap_days,
        accrual_mode: pol.accrual_mode,
        effective_from: new Date().toISOString().slice(0, 10),
        is_active: true,
        close_previous_version: true,
        reason: `Sürüm v${pol.version + 1} yayını`,
      }),
    onSuccess: async (created) => {
      pushToast("success", `${created.policy_code} v${created.version} yayınlandı.`);
      await queryClient.invalidateQueries({ queryKey: ["hr", "leave-policies"] });
    },
  });

  const deactivatePolicyMutation = useMutation({
    mutationFn: (args: { id: string; reason: string }) =>
      deactivateLeavePolicy(args.id, args.reason),
    onSuccess: async () => {
      setDeactivateTarget(null);
      setDeactivateReason("");
      pushToast("success", "İzin politikası pasife alındı.");
      await queryClient.invalidateQueries({ queryKey: ["hr", "leave-policies"] });
    },
  });

  const error =
    createTypeMutation.error ??
    toggleTypeMutation.error ??
    createPolicyMutation.error ??
    publishVersionMutation.error ??
    deactivatePolicyMutation.error;

  return (
    <div className="space-y-5">
      {error ? <ErrorAlert error={error} title="Politika/tür işlemi başarısız" /> : null}

      {/* Leave Types */}
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <h3 className="text-base font-semibold text-slate-900">İzin Türleri</h3>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            createTypeMutation.mutate();
          }}
          className="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-4"
        >
          <input
            type="text"
            required
            placeholder="Kod (örn: ANNUAL)"
            value={newTypeCode}
            onChange={(e) => setNewTypeCode(e.target.value)}
            className="min-h-[44px] rounded-md border border-slate-300 px-3 py-2 text-sm"
          />
          <input
            type="text"
            required
            placeholder="Türkçe Ad"
            value={newTypeTr}
            onChange={(e) => setNewTypeTr(e.target.value)}
            className="min-h-[44px] rounded-md border border-slate-300 px-3 py-2 text-sm"
          />
          <input
            type="text"
            required
            placeholder="İngilizce Ad"
            value={newTypeEn}
            onChange={(e) => setNewTypeEn(e.target.value)}
            className="min-h-[44px] rounded-md border border-slate-300 px-3 py-2 text-sm"
          />
          <button
            type="submit"
            disabled={createTypeMutation.isPending}
            className="min-h-[44px] rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
          >
            İzin Türü Ekle
          </button>
          <label className="flex items-center gap-2 text-xs text-slate-700 sm:col-span-4">
            <input
              type="checkbox"
              checked={newTypeSecondApproval}
              onChange={(e) => setNewTypeSecondApproval(e.target.checked)}
              className="h-4 w-4 rounded border-slate-300"
            />
            <span>İkinci onay (İK Uzmanı) gerektirsin</span>
          </label>
        </form>

        <div className="mt-4 space-y-2">
          {typesQuery.isLoading ? (
            <LoadingSkeleton rows={2} />
          ) : (
            (typesQuery.data ?? []).map((lt) => (
              <div
                key={lt.id}
                className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-slate-200 px-3 py-2.5 text-sm"
              >
                <div>
                  <span className="font-semibold text-slate-900">{lt.name_tr}</span>{" "}
                  <span className="font-mono text-xs text-slate-500">({lt.code} · v{lt.version})</span>
                  <div className="mt-1 flex flex-wrap gap-1.5">
                    <StatusBadge label={lt.is_active ? "Aktif" : "Pasif"} tone={lt.is_active ? "success" : "neutral"} />
                    {lt.requires_second_approval ? (
                      <StatusBadge label="2. Onay: İK" tone="info" />
                    ) : null}
                  </div>
                </div>
                <button
                  type="button"
                  disabled={toggleTypeMutation.isPending}
                  onClick={() => toggleTypeMutation.mutate(lt)}
                  className="min-h-[44px] rounded-md border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
                >
                  {lt.is_active ? "Pasife Al" : "Aktife Al"}
                </button>
              </div>
            ))
          )}
        </div>
      </section>

      {/* Versioned Leave Policies */}
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <h3 className="text-base font-semibold text-slate-900">Sürümlü İzin Politikaları</h3>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            createPolicyMutation.mutate();
          }}
          className="mt-3 space-y-3"
        >
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
            <input
              type="text"
              required
              placeholder="Politika Kodu (örn: TR_STD_ANNUAL)"
              value={polCode}
              onChange={(e) => setPolCode(e.target.value)}
              className="min-h-[44px] rounded-md border border-slate-300 px-3 py-2 text-sm"
            />
            <select
              required
              aria-label="Politika izin türü"
              value={polLeaveTypeId}
              onChange={(e) => setPolLeaveTypeId(e.target.value)}
              className="min-h-[44px] rounded-md border border-slate-300 bg-white px-3 py-2 text-sm"
            >
              <option value="">İzin türü seçin...</option>
              {(typesQuery.data ?? [])
                .filter((l) => l.is_active)
                .map((l) => (
                  <option key={l.id} value={l.id}>
                    {l.name_tr} ({l.code})
                  </option>
                ))}
            </select>
            <input
              type="text"
              required
              placeholder="Yıllık Hak Gün (örn: 14.00)"
              value={polDays}
              onChange={(e) => setPolDays(e.target.value)}
              className="min-h-[44px] rounded-md border border-slate-300 px-3 py-2 text-sm tabular-nums"
            />
          </div>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
            <select
              aria-label="Tahakkuk modu"
              value={polMode}
              onChange={(e) => setPolMode(e.target.value as AccrualMode)}
              className="min-h-[44px] rounded-md border border-slate-300 bg-white px-3 py-2 text-sm"
            >
              <option value="ANNUAL_GRANT">Yıllık Toplu Hak Ediş</option>
              <option value="MONTHLY_PRORATA">Aylık Oransal (Prorata)</option>
            </select>
            <input
              type="date"
              required
              value={polEffectiveFrom}
              onChange={(e) => setPolEffectiveFrom(e.target.value)}
              className="min-h-[44px] rounded-md border border-slate-300 px-3 py-2 text-sm"
            />
            <input
              type="text"
              required
              placeholder="Politika gerekçesi (en az 3 karakter)"
              value={polReason}
              onChange={(e) => setPolReason(e.target.value)}
              className="min-h-[44px] rounded-md border border-slate-300 px-3 py-2 text-sm"
            />
          </div>
          <button
            type="submit"
            disabled={createPolicyMutation.isPending}
            className="inline-flex min-h-[44px] items-center gap-2 rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
          >
            Politika Oluştur (v1)
          </button>
        </form>

        <div className="mt-4 space-y-2">
          {policiesQuery.isLoading ? (
            <LoadingSkeleton rows={2} />
          ) : (
            (policiesQuery.data ?? []).map((pol) => (
              <div
                key={pol.id}
                className="flex flex-col gap-2 rounded-md border border-slate-200 p-3 text-sm sm:flex-row sm:items-center sm:justify-between"
              >
                <div>
                  <p className="font-semibold text-slate-900">
                    {pol.policy_code} <span className="font-mono text-xs text-slate-500">v{pol.version}</span>
                  </p>
                  <p className="text-xs text-slate-600 tabular-nums">
                    {pol.annual_entitlement_days} gün · {ACCRUAL_MODE_LABEL[pol.accrual_mode]} ·{" "}
                    {formatDateTr(pol.effective_from)} – {formatDateTr(pol.effective_to)}
                  </p>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <StatusBadge
                    label={pol.is_active ? "Aktif" : "Pasif"}
                    tone={pol.is_active ? "success" : "neutral"}
                  />
                  <button
                    type="button"
                    disabled={publishVersionMutation.isPending}
                    onClick={() => publishVersionMutation.mutate(pol)}
                    className="min-h-[44px] rounded-md border border-blue-200 bg-blue-50 px-3 py-1.5 text-xs font-semibold text-blue-900"
                  >
                    Yeni Sürüm Yayınla
                  </button>
                  {pol.is_active ? (
                    <button
                      type="button"
                      onClick={() => {
                        setDeactivateTarget(pol);
                        setDeactivateReason("Politika sürümü yenilendiği için pasife alındı.");
                      }}
                      className="inline-flex min-h-[44px] items-center gap-1 rounded-md border border-rose-200 bg-rose-50 px-3 py-1.5 text-xs font-semibold text-rose-800"
                    >
                      <ShieldOff className="h-3.5 w-3.5" aria-hidden="true" />
                      Pasife Al
                    </button>
                  ) : null}
                </div>
              </div>
            ))
          )}
        </div>
      </section>

      <ConfirmDialog
        open={deactivateTarget !== null}
        title="İzin politikasını pasife al"
        description={`${deactivateTarget?.policy_code ?? ""} v${deactivateTarget?.version ?? ""} pasife alınacak; geçmiş kayıtlar silinmeden korunacaktır.`}
        details={
          <div>
            <label htmlFor="deact-reason" className="mb-1 block text-xs font-medium text-slate-700">
              Gerekçe (En az 3 karakter)
            </label>
            <input
              id="deact-reason"
              type="text"
              value={deactivateReason}
              onChange={(e) => setDeactivateReason(e.target.value)}
              className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm"
            />
          </div>
        }
        confirmLabel="Pasife Al"
        tone="danger"
        busy={deactivatePolicyMutation.isPending}
        onConfirm={() => {
          if (deactivateTarget && deactivateReason.trim().length >= 3) {
            deactivatePolicyMutation.mutate({
              id: deactivateTarget.id,
              reason: deactivateReason.trim(),
            });
          }
        }}
        onCancel={() => setDeactivateTarget(null)}
      />
    </div>
  );
}

// ---------------------------------------------------------------------------
// 3. HR Work Calendars & Public Holidays Panel
// ---------------------------------------------------------------------------

export function HrCalendarsAdminPanel() {
  const queryClient = useQueryClient();
  const { pushToast } = useToast();

  const [selectedCalCode, setSelectedCalCode] = useState("");
  const [calCode, setCalCode] = useState("");
  const [calName, setCalName] = useState("");

  const [holDate, setHolDate] = useState("");
  const [holName, setHolName] = useState("");
  const [holFraction, setHolFraction] = useState<"1.00" | "0.50">("1.00");

  const calendarsQuery = useQuery({
    queryKey: ["hr", "work-calendars", "all"],
    queryFn: () => listWorkCalendars(true),
  });

  const activeCalendarCode = selectedCalCode || calendarsQuery.data?.[0]?.code || "";

  const holidaysQuery = useQuery({
    queryKey: ["hr", "holidays", activeCalendarCode],
    queryFn: () =>
      listPublicHolidays({
        calendarCode: activeCalendarCode,
        includeInactive: true,
      }),
    enabled: Boolean(activeCalendarCode),
  });

  const createCalMutation = useMutation({
    mutationFn: () =>
      createWorkCalendar({
        code: calCode.trim().toUpperCase(),
        name: calName.trim(),
        weekend_days: [5, 6],
        is_default: false,
        is_active: true,
      }),
    onSuccess: async (created) => {
      setCalCode("");
      setCalName("");
      setSelectedCalCode(created.code);
      pushToast("success", `İş takvimi (${created.code}) oluşturuldu.`);
      await queryClient.invalidateQueries({ queryKey: ["hr", "work-calendars"] });
    },
  });

  const createHolidayMutation = useMutation({
    mutationFn: () =>
      createPublicHoliday({
        calendar_code: activeCalendarCode,
        holiday_date: holDate,
        name: holName.trim(),
        day_fraction: holFraction,
        is_active: true,
      }),
    onSuccess: async () => {
      setHolDate("");
      setHolName("");
      pushToast("success", "Resmi tatil kaydı eklendi.");
      await queryClient.invalidateQueries({ queryKey: ["hr", "holidays", activeCalendarCode] });
    },
  });

  const error = createCalMutation.error ?? createHolidayMutation.error;

  return (
    <div className="space-y-5">
      {error ? <ErrorAlert error={error} title="Takvim/tatil işlemi başarısız" /> : null}

      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="flex items-center gap-2">
          <Calendar className="h-4 w-4 text-blue-800" aria-hidden="true" />
          <h3 className="text-base font-semibold text-slate-900">İş Takvimleri</h3>
        </div>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            createCalMutation.mutate();
          }}
          className="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-3"
        >
          <input
            type="text"
            required
            placeholder="Takvim Kodu (örn: TR_STD)"
            value={calCode}
            onChange={(e) => setCalCode(e.target.value)}
            className="min-h-[44px] rounded-md border border-slate-300 px-3 py-2 text-sm"
          />
          <input
            type="text"
            required
            placeholder="Takvim Adı"
            value={calName}
            onChange={(e) => setCalName(e.target.value)}
            className="min-h-[44px] rounded-md border border-slate-300 px-3 py-2 text-sm"
          />
          <button
            type="submit"
            disabled={createCalMutation.isPending}
            className="min-h-[44px] rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900"
          >
            Takvim Ekle
          </button>
        </form>

        <div className="mt-4 grid grid-cols-1 gap-2 sm:grid-cols-2">
          {(calendarsQuery.data ?? []).map((cal) => (
            <button
              key={cal.code}
              type="button"
              onClick={() => setSelectedCalCode(cal.code)}
              className={`min-h-[44px] rounded-lg border p-3 text-left text-sm transition-colors ${
                activeCalendarCode === cal.code
                  ? "border-blue-400 bg-blue-50/50"
                  : "border-slate-200 bg-white hover:bg-slate-50"
              }`}
            >
              <div className="flex items-center justify-between gap-2">
                <span className="font-semibold text-slate-900">
                  {cal.name} ({cal.code})
                </span>
                <StatusBadge
                  label={cal.is_default ? "Varsayılan" : cal.is_active ? "Aktif" : "Pasif"}
                  tone={cal.is_default ? "info" : cal.is_active ? "success" : "neutral"}
                />
              </div>
              <p className="mt-1 text-xs text-slate-500">
                Hafta Sonu: {formatWeekendDaysTr(cal.weekend_days)}
              </p>
            </button>
          ))}
        </div>
      </section>

      {activeCalendarCode ? (
        <section className="rounded-lg border border-slate-200 bg-white p-5">
          <h3 className="text-base font-semibold text-slate-900">
            Resmi Tatiller ({activeCalendarCode})
          </h3>
          <form
            onSubmit={(e) => {
              e.preventDefault();
              createHolidayMutation.mutate();
            }}
            className="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-4"
          >
            <input
              type="date"
              required
              value={holDate}
              onChange={(e) => setHolDate(e.target.value)}
              className="min-h-[44px] rounded-md border border-slate-300 px-3 py-2 text-sm"
            />
            <input
              type="text"
              required
              placeholder="Tatil Adı"
              value={holName}
              onChange={(e) => setHolName(e.target.value)}
              className="min-h-[44px] rounded-md border border-slate-300 px-3 py-2 text-sm"
            />
            <select
              aria-label="Tatil kesri"
              value={holFraction}
              onChange={(e) => setHolFraction(e.target.value as "1.00" | "0.50")}
              className="min-h-[44px] rounded-md border border-slate-300 bg-white px-3 py-2 text-sm"
            >
              <option value="1.00">Tam Gün (1.00)</option>
              <option value="0.50">Yarım Gün / Arefe (0.50)</option>
            </select>
            <button
              type="submit"
              disabled={createHolidayMutation.isPending}
              className="min-h-[44px] rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900"
            >
              Tatil Ekle
            </button>
          </form>

          <div className="mt-4 space-y-2">
            {holidaysQuery.isLoading ? (
              <LoadingSkeleton rows={2} />
            ) : (holidaysQuery.data?.length ?? 0) === 0 ? (
              <EmptyState
                title="Kayıtlı resmi tatil bulunmuyor"
                description="Bu takvim için tam gün veya yarım gün resmi tatil ekleyebilirsiniz."
              />
            ) : (
              holidaysQuery.data?.map((h) => (
                <div
                  key={h.id}
                  className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-slate-200 px-3 py-2 text-sm"
                >
                  <div>
                    <span className="font-semibold text-slate-900 tabular-nums">
                      {formatDateTr(h.holiday_date)}
                    </span>{" "}
                    — {h.name}
                  </div>
                  <div className="flex items-center gap-2">
                    <StatusBadge
                      label={h.day_fraction === "0.50" ? "Yarım Gün (0.50)" : "Tam Gün (1.00)"}
                      tone="info"
                    />
                    <StatusBadge
                      label={h.is_active ? "Aktif" : "Pasif"}
                      tone={h.is_active ? "success" : "neutral"}
                    />
                  </div>
                </div>
              ))
            )}
          </div>
        </section>
      ) : null}
    </div>
  );
}
