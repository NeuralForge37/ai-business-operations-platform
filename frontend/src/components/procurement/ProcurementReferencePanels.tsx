/**
 * Role-scoped Procurement Reference Management Panels — Paket 3D-2:
 * - VendorsPanel: All authenticated roles read; ONLY procurement_officer creates/updates status.
 * - BudgetsPanel: finance_officer, procurement_officer, system_admin (company-wide) and
 *   department_manager (own department) read; ONLY finance_officer creates/updates (TRY + Decimal string + expected_version).
 *   NEVER mounted or queried for employee / hr_officer.
 * - FxRatesPanel: All authenticated roles read; ONLY finance_officer upserts (up to 6-decimal string).
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { ColumnDef } from "@tanstack/react-table";
import {
  AlertCircle,
  ArrowLeftRight,
  Building2,
  Edit3,
  Plus,
  RefreshCw,
  Store,
} from "lucide-react";
import { useMemo, useRef, useState } from "react";
import { ConfirmDialog } from "../ui/ConfirmDialog";
import { ResponsiveDataTable } from "../ui/DataTable";
import { ErrorAlert, LoadingSkeleton, StatusBadge } from "../ui/Feedback";
import { useToast } from "../ui/Toast";
import { useAuth } from "../../context/AuthContext";
import { ApiError } from "../../lib/apiClient";
import {
  formatDateTimeTr,
  formatDateTr,
  formatMoneyTr,
  shortUuid,
  VENDOR_STATUS_LABEL,
  VENDOR_STATUS_TONE,
} from "../../lib/formatters";
import {
  createBudget,
  createVendor,
  listBudgets,
  listDepartmentsReference,
  listFxRates,
  listVendorsReference,
  updateBudget,
  updateVendorStatus,
  upsertFxRate,
} from "../../lib/procurementApi";
import type {
  BudgetRead,
  CurrencyCode,
  FXRateRead,
  VendorRead,
  VendorStatus,
} from "../../types/api";
import { normalizeDecimalInput } from "./PurchaseRequestForm";

const MONEY_DECIMAL_RE = /^\d+(?:[.,]\d{1,2})?$/;
const FX_DECIMAL_RE = /^\d+(?:[.,]\d{1,6})?$/;

// ===========================================================================
// 1. Vendors Panel
// ===========================================================================

export function VendorsPanel() {
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const { pushToast } = useToast();

  const canManageVendors = user?.role === "procurement_officer";

  const [showCreate, setShowCreate] = useState(false);
  const [name, setName] = useState("");
  const [taxId, setTaxId] = useState("");
  const [status, setStatus] = useState<VendorStatus>("UNVERIFIED");
  const [defaultCurrency, setDefaultCurrency] = useState<CurrencyCode>("TRY");
  const [notes, setNotes] = useState("");
  const [createErr, setCreateErr] = useState<string | null>(null);

  const [statusTarget, setStatusTarget] = useState<VendorRead | null>(null);
  const [nextStatus, setNextStatus] = useState<VendorStatus>("APPROVED");
  const [statusNotes, setStatusNotes] = useState("");
  const [statusReason, setStatusReason] = useState("");
  const [statusErr, setStatusErr] = useState<string | null>(null);
  const [confirmStatusOpen, setConfirmStatusOpen] = useState(false);

  const inFlightRef = useRef(false);

  const vendorsQuery = useQuery({
    queryKey: ["procurement", "vendors"],
    queryFn: listVendorsReference,
    enabled: Boolean(user),
  });

  const createMutation = useMutation({
    mutationFn: async () =>
      createVendor({
        name: name.trim(),
        tax_id: taxId.trim() || null,
        status,
        default_currency: defaultCurrency,
        notes: notes.trim() || null,
      }),
    onSuccess: async (created) => {
      setShowCreate(false);
      setName("");
      setTaxId("");
      setStatus("UNVERIFIED");
      setDefaultCurrency("TRY");
      setNotes("");
      setCreateErr(null);
      pushToast("success", `"${created.name}" tedarikçi listesine eklendi.`);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["procurement", "vendors"] }),
        queryClient.invalidateQueries({ queryKey: ["procurement", "vendors-ref"] }),
      ]);
    },
    onSettled: () => {
      inFlightRef.current = false;
    },
  });

  const statusMutation = useMutation({
    mutationFn: async () => {
      if (!statusTarget) throw new Error("Vendor missing");
      return updateVendorStatus(statusTarget.id, {
        status: nextStatus,
        notes: statusNotes.trim() || null,
        reason: statusReason.trim(),
      });
    },
    onSuccess: async (updated) => {
      setConfirmStatusOpen(false);
      setStatusTarget(null);
      setStatusReason("");
      setStatusErr(null);
      pushToast(
        "success",
        `"${updated.name}" durumu "${VENDOR_STATUS_LABEL[updated.status]}" olarak güncellendi.`
      );
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["procurement", "vendors"] }),
        queryClient.invalidateQueries({ queryKey: ["procurement", "vendors-ref"] }),
      ]);
    },
    onError: () => {
      setConfirmStatusOpen(false);
    },
    onSettled: () => {
      inFlightRef.current = false;
    },
  });

  function handleCreateSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!canManageVendors || inFlightRef.current || createMutation.isPending) return;
    if (name.trim().length < 2) {
      setCreateErr("Tedarikçi adı en az 2 karakter olmalıdır.");
      return;
    }
    if (taxId.trim().length > 0 && taxId.trim().length < 5) {
      setCreateErr("Vergi kimlik numarası giriliyorsa en az 5 karakter olmalıdır.");
      return;
    }
    setCreateErr(null);
    inFlightRef.current = true;
    createMutation.mutate();
  }

  function handleOpenStatusEdit(vendor: VendorRead) {
    setStatusTarget(vendor);
    setNextStatus(vendor.status);
    setStatusNotes(vendor.notes ?? "");
    setStatusReason("");
    setStatusErr(null);
  }

  function handleStatusValidate(e: React.FormEvent) {
    e.preventDefault();
    if (statusReason.trim().length < 5) {
      setStatusErr("Durum değişikliği gerekçesi en az 5 karakter olmalıdır.");
      return;
    }
    setStatusErr(null);
    setConfirmStatusOpen(true);
  }

  function handleConfirmStatus() {
    if (!canManageVendors || inFlightRef.current || statusMutation.isPending) return;
    inFlightRef.current = true;
    statusMutation.mutate();
  }

  const columns = useMemo<ColumnDef<VendorRead, unknown>[]>(
    () => [
      {
        accessorKey: "name",
        header: "Tedarikçi",
        cell: (info) => {
          const v = info.row.original;
          return (
            <div>
              <p className="font-semibold text-slate-900">{v.name}</p>
              {v.notes ? <p className="text-xs text-slate-500">{v.notes}</p> : null}
            </div>
          );
        },
      },
      {
        accessorKey: "tax_id",
        header: "VKN",
        cell: (info) => (
          <span className="font-mono text-xs text-slate-700">
            {info.row.original.tax_id ?? "—"}
          </span>
        ),
      },
      {
        accessorKey: "status",
        header: "Durum",
        cell: (info) => {
          const s = info.getValue() as VendorStatus;
          return (
            <StatusBadge
              label={VENDOR_STATUS_LABEL[s] ?? s}
              tone={VENDOR_STATUS_TONE[s] ?? "neutral"}
            />
          );
        },
      },
      {
        accessorKey: "default_currency",
        header: "Para Birimi",
        cell: (info) => <span className="font-mono text-xs">{String(info.getValue())}</span>,
      },
      {
        accessorKey: "updated_at",
        header: "Güncelleme",
        cell: (info) => (
          <span className="text-xs text-slate-600 tabular-nums">
            {formatDateTimeTr(String(info.getValue()))}
          </span>
        ),
      },
      ...(canManageVendors
        ? [
            {
              id: "actions",
              header: "İşlem",
              cell: (info: { row: { original: VendorRead } }) => (
                <button
                  type="button"
                  onClick={() => handleOpenStatusEdit(info.row.original)}
                  className="inline-flex min-h-[36px] items-center gap-1 rounded-md border border-blue-300 bg-blue-50 px-2.5 py-1 text-xs font-semibold text-blue-900 hover:bg-blue-100"
                >
                  <Edit3 className="h-3.5 w-3.5" aria-hidden="true" />
                  Durum Güncelle
                </button>
              ),
            } as ColumnDef<VendorRead, unknown>,
          ]
        : []),
    ],
    [canManageVendors]
  );

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 bg-white p-4">
        <div className="flex items-center gap-2">
          <Store className="h-4 w-4 text-blue-800" aria-hidden="true" />
          <div>
            <h3 className="text-sm font-semibold text-slate-900">Tedarikçi Sicili</h3>
            <p className="text-xs text-slate-600">
              {canManageVendors
                ? "Satın Alma Uzmanı olarak yeni tedarikçi tanımlayabilir ve onay/engel durumlarını güncelleyebilirsiniz."
                : "Kayıtlı tedarikçileri salt-okunur görüntüleyebilirsiniz."}
            </p>
          </div>
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => void vendorsQuery.refetch()}
            disabled={vendorsQuery.isFetching}
            className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md border border-slate-300 bg-white px-3 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
          >
            <RefreshCw
              className={`h-3.5 w-3.5 ${vendorsQuery.isFetching ? "animate-spin" : ""}`}
              aria-hidden="true"
            />
            Yenile
          </button>
          {canManageVendors ? (
            <button
              type="button"
              onClick={() => setShowCreate((prev) => !prev)}
              className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md bg-blue-800 px-3.5 py-2 text-xs font-semibold text-white hover:bg-blue-900"
            >
              <Plus className="h-4 w-4" aria-hidden="true" />
              {showCreate ? "Formu Kapat" : "Yeni Tedarikçi"}
            </button>
          ) : null}
        </div>
      </div>

      {createMutation.isError ? (
        <ErrorAlert error={createMutation.error} title="Tedarikçi oluşturulamadı" />
      ) : null}
      {statusMutation.isError ? (
        <ErrorAlert error={statusMutation.error} title="Tedarikçi durumu güncellenemedi" />
      ) : null}

      {canManageVendors && showCreate ? (
        <form
          onSubmit={handleCreateSubmit}
          className="space-y-3 rounded-lg border border-blue-200 bg-white p-4"
          noValidate
        >
          <h4 className="text-sm font-semibold text-slate-900">Yeni Tedarikçi Ekle</h4>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
            <div className="sm:col-span-2">
              <label htmlFor="vend-name" className="mb-1 block text-xs font-medium text-slate-700">
                Tedarikçi Ünvanı <span className="text-rose-600">*</span>
              </label>
              <input
                id="vend-name"
                type="text"
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="Örn. Ege Teknoloji A.Ş."
                className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900"
              />
            </div>
            <div>
              <label htmlFor="vend-tax" className="mb-1 block text-xs font-medium text-slate-700">
                Vergi Kimlik No (Opsiyonel)
              </label>
              <input
                id="vend-tax"
                type="text"
                value={taxId}
                onChange={(e) => setTaxId(e.target.value)}
                placeholder="10 haneli VKN"
                className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900"
              />
            </div>
            <div>
              <label htmlFor="vend-status" className="mb-1 block text-xs font-medium text-slate-700">
                Başlangıç Durumu
              </label>
              <select
                id="vend-status"
                value={status}
                onChange={(e) => setStatus(e.target.value as VendorStatus)}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              >
                <option value="UNVERIFIED">Doğrulanmamış</option>
                <option value="APPROVED">Onaylı</option>
                <option value="BLOCKED">Engelli</option>
              </select>
            </div>
            <div>
              <label htmlFor="vend-curr" className="mb-1 block text-xs font-medium text-slate-700">
                Varsayılan Para Birimi
              </label>
              <select
                id="vend-curr"
                value={defaultCurrency}
                onChange={(e) => setDefaultCurrency(e.target.value as CurrencyCode)}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              >
                <option value="TRY">TRY</option>
                <option value="USD">USD</option>
                <option value="EUR">EUR</option>
              </select>
            </div>
            <div className="sm:col-span-3">
              <label htmlFor="vend-notes" className="mb-1 block text-xs font-medium text-slate-700">
                Notlar (Opsiyonel)
              </label>
              <input
                id="vend-notes"
                type="text"
                value={notes}
                onChange={(e) => setNotes(e.target.value)}
                className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900"
              />
            </div>
          </div>
          {createErr ? (
            <p role="alert" className="flex items-center gap-1 text-xs text-rose-700">
              <AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />
              {createErr}
            </p>
          ) : null}
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setShowCreate(false)}
              className="inline-flex min-h-[44px] items-center rounded-md border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-700"
            >
              Vazgeç
            </button>
            <button
              type="submit"
              disabled={createMutation.isPending}
              className="inline-flex min-h-[44px] items-center rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
            >
              {createMutation.isPending ? "Kaydediliyor..." : "Tedarikçi Oluştur"}
            </button>
          </div>
        </form>
      ) : null}

      {canManageVendors && statusTarget ? (
        <form
          onSubmit={handleStatusValidate}
          className="space-y-3 rounded-lg border border-amber-200 bg-amber-50/40 p-4"
          noValidate
        >
          <h4 className="text-sm font-semibold text-slate-900">
            Tedarikçi Durumu Güncelle: {statusTarget.name}
          </h4>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label
                htmlFor="vend-edit-status"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Yeni Durum
              </label>
              <select
                id="vend-edit-status"
                value={nextStatus}
                onChange={(e) => setNextStatus(e.target.value as VendorStatus)}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              >
                <option value="APPROVED">Onaylı</option>
                <option value="UNVERIFIED">Doğrulanmamış</option>
                <option value="BLOCKED">Engelli</option>
              </select>
            </div>
            <div>
              <label
                htmlFor="vend-edit-notes"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Güncel Not (Opsiyonel)
              </label>
              <input
                id="vend-edit-notes"
                type="text"
                value={statusNotes}
                onChange={(e) => setStatusNotes(e.target.value)}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              />
            </div>
            <div className="sm:col-span-2">
              <label
                htmlFor="vend-edit-reason"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Değişiklik Gerekçesi (En az 5 karakter) <span className="text-rose-600">*</span>
              </label>
              <input
                id="vend-edit-reason"
                type="text"
                value={statusReason}
                onChange={(e) => setStatusReason(e.target.value)}
                placeholder="Örn. Uyum ve vergi levhası doğrulaması tamamlandı."
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              />
            </div>
          </div>
          {statusErr ? (
            <p role="alert" className="flex items-center gap-1 text-xs text-rose-700">
              <AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />
              {statusErr}
            </p>
          ) : null}
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setStatusTarget(null)}
              className="inline-flex min-h-[44px] items-center rounded-md border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-700"
            >
              Vazgeç
            </button>
            <button
              type="submit"
              disabled={statusMutation.isPending}
              className="inline-flex min-h-[44px] items-center rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
            >
              Durumu Güncelle
            </button>
          </div>
        </form>
      ) : null}

      {vendorsQuery.isLoading ? (
        <LoadingSkeleton rows={4} label="Tedarikçiler yükleniyor..." />
      ) : vendorsQuery.isError ? (
        <ErrorAlert
          error={vendorsQuery.error}
          title="Tedarikçi listesi alınamadı"
          onRetry={() => void vendorsQuery.refetch()}
        />
      ) : (
        <ResponsiveDataTable
          data={vendorsQuery.data ?? []}
          columns={columns}
          searchPlaceholder="Tedarikçi adı veya VKN ile ara..."
          emptyTitle="Kayıtlı tedarikçi bulunmuyor"
          emptyDescription="Sistemde henüz tanımlanmış tedarikçi yok."
          getRowId={(v) => v.id}
          renderMobileCard={(v) => (
            <div className="space-y-2">
              <div className="flex items-start justify-between gap-2">
                <div>
                  <p className="text-sm font-semibold text-slate-900">{v.name}</p>
                  <p className="font-mono text-xs text-slate-500">VKN: {v.tax_id ?? "—"}</p>
                </div>
                <StatusBadge
                  label={VENDOR_STATUS_LABEL[v.status] ?? v.status}
                  tone={VENDOR_STATUS_TONE[v.status] ?? "neutral"}
                />
              </div>
              {canManageVendors ? (
                <button
                  type="button"
                  onClick={() => handleOpenStatusEdit(v)}
                  className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md border border-blue-300 bg-blue-50 px-3 py-2 text-xs font-semibold text-blue-900"
                >
                  <Edit3 className="h-3.5 w-3.5" aria-hidden="true" />
                  Durum Güncelle
                </button>
              ) : null}
            </div>
          )}
        />
      )}

      <ConfirmDialog
        open={confirmStatusOpen && statusTarget !== null}
        title="Tedarikçi durumunu güncelliyorsunuz"
        description="Bu değişiklik denetim zincirine kaydedilecektir. Engelli tedarikçiler kural değerlendirmesinde engelleyici bulgu üretir."
        confirmLabel="Durum Değişikliğini Kaydet"
        tone={nextStatus === "BLOCKED" ? "danger" : "primary"}
        busy={statusMutation.isPending}
        onConfirm={handleConfirmStatus}
        onCancel={() => {
          if (!statusMutation.isPending) setConfirmStatusOpen(false);
        }}
      />
    </div>
  );
}

// ===========================================================================
// 2. Budgets Panel (NEVER mounted or queried for employee / hr_officer)
// ===========================================================================

export function BudgetsPanel() {
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const { pushToast } = useToast();

  const role = user?.role;
  const canReadBudgets =
    role === "department_manager" ||
    role === "procurement_officer" ||
    role === "finance_officer" ||
    role === "system_admin";
  const canManageBudgets = role === "finance_officer";
  const canListDepartments =
    role === "procurement_officer" || role === "finance_officer" || role === "system_admin";

  const [deptFilter, setDeptFilter] = useState("");
  const [showCreate, setShowCreate] = useState(false);
  const [createDeptId, setCreateDeptId] = useState("");
  const [createYear, setCreateYear] = useState(String(new Date().getFullYear()));
  const [createQuarter, setCreateQuarter] = useState("1");
  const [createCategory, setCreateCategory] = useState("");
  const [createAmount, setCreateAmount] = useState("");
  const [createErr, setCreateErr] = useState<string | null>(null);

  const [editTarget, setEditTarget] = useState<BudgetRead | null>(null);
  const [editAmount, setEditAmount] = useState("");
  const [editReason, setEditReason] = useState("");
  const [editErr, setEditErr] = useState<string | null>(null);
  const [confirmEditOpen, setConfirmEditOpen] = useState(false);
  const [versionConflict, setVersionConflict] = useState(false);

  const inFlightRef = useRef(false);

  const budgetsQuery = useQuery({
    queryKey: ["procurement", "budgets", deptFilter],
    queryFn: () => listBudgets(canListDepartments && deptFilter ? deptFilter : undefined),
    enabled: Boolean(user) && canReadBudgets,
  });

  const departmentsQuery = useQuery({
    queryKey: ["procurement", "departments-ref"],
    queryFn: listDepartmentsReference,
    enabled: Boolean(user) && canListDepartments,
    staleTime: 60_000,
  });

  const departmentMap = useMemo(() => {
    const map = new Map<string, string>();
    for (const d of departmentsQuery.data ?? []) {
      map.set(d.id, `${d.name} (${d.code})`);
    }
    return map;
  }, [departmentsQuery.data]);

  const createMutation = useMutation({
    mutationFn: async () =>
      createBudget({
        department_id: createDeptId,
        fiscal_year: Number.parseInt(createYear, 10),
        fiscal_quarter: Number.parseInt(createQuarter, 10),
        category: createCategory.trim().toUpperCase(),
        currency: "TRY",
        allocated_amount: normalizeDecimalInput(createAmount),
      }),
    onSuccess: async (created) => {
      setShowCreate(false);
      setCreateDeptId("");
      setCreateCategory("");
      setCreateAmount("");
      setCreateErr(null);
      pushToast(
        "success",
        `${created.fiscal_year}/Q${created.fiscal_quarter} ${created.category} bütçesi oluşturuldu.`
      );
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["procurement", "budgets"] }),
        queryClient.invalidateQueries({ queryKey: ["overview"] }),
      ]);
    },
    onSettled: () => {
      inFlightRef.current = false;
    },
  });

  const updateMutation = useMutation({
    mutationFn: async () => {
      if (!editTarget) throw new Error("Budget not selected");
      return updateBudget(editTarget.id, {
        allocated_amount: normalizeDecimalInput(editAmount),
        expected_version: editTarget.version,
        reason: editReason.trim(),
      });
    },
    onSuccess: async (updated) => {
      setConfirmEditOpen(false);
      setEditTarget(null);
      setEditReason("");
      setEditErr(null);
      setVersionConflict(false);
      pushToast(
        "success",
        `${updated.category} bütçesi v${updated.version} olarak güncellendi.`
      );
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["procurement", "budgets"] }),
        queryClient.invalidateQueries({ queryKey: ["overview"] }),
      ]);
    },
    onError: (err) => {
      setConfirmEditOpen(false);
      if (err instanceof ApiError && err.status === 409 && err.code === "VERSION_CONFLICT") {
        setVersionConflict(true);
        void queryClient.invalidateQueries({ queryKey: ["procurement", "budgets"] });
      }
    },
    onSettled: () => {
      inFlightRef.current = false;
    },
  });

  if (!canReadBudgets) {
    return null;
  }

  function handleCreateSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!canManageBudgets || inFlightRef.current || createMutation.isPending) return;
    if (!createDeptId) {
      setCreateErr("Lütfen bir departman seçin.");
      return;
    }
    if (createCategory.trim().length < 2) {
      setCreateErr("Kategori en az 2 karakter olmalıdır.");
      return;
    }
    const normAmt = normalizeDecimalInput(createAmount);
    if (!MONEY_DECIMAL_RE.test(normAmt) || Number(normAmt) < 0) {
      setCreateErr("Tahsis tutarı 0 veya daha büyük geçerli bir TRY Decimal değeri olmalıdır.");
      return;
    }
    setCreateErr(null);
    inFlightRef.current = true;
    createMutation.mutate();
  }

  function handleEditValidate(e: React.FormEvent) {
    e.preventDefault();
    const normAmt = normalizeDecimalInput(editAmount);
    if (!MONEY_DECIMAL_RE.test(normAmt) || Number(normAmt) < 0) {
      setEditErr("Yeni tahsis tutarı 0 veya daha büyük geçerli bir Decimal değeri olmalıdır.");
      return;
    }
    if (editReason.trim().length < 5) {
      setEditErr("Güncelleme gerekçesi en az 5 karakter olmalıdır.");
      return;
    }
    setEditErr(null);
    setConfirmEditOpen(true);
  }

  function handleConfirmEdit() {
    if (!canManageBudgets || inFlightRef.current || updateMutation.isPending) return;
    inFlightRef.current = true;
    updateMutation.mutate();
  }

  const columns: ColumnDef<BudgetRead, unknown>[] = [
    {
      accessorKey: "department_id",
      header: "Departman",
      cell: (info) => {
        const id = String(info.getValue());
        return (
          <span className="font-medium text-slate-900">
            {departmentMap.get(id) ?? shortUuid(id)}
          </span>
        );
      },
    },
    {
      id: "period",
      header: "Dönem / Kategori",
      cell: (info) => {
        const b = info.row.original;
        return (
          <div>
            <p className="font-semibold text-slate-900">{b.category}</p>
            <p className="text-xs text-slate-500 tabular-nums">
              {b.fiscal_year} / Q{b.fiscal_quarter} · v{b.version}
            </p>
          </div>
        );
      },
    },
    {
      accessorKey: "allocated_amount",
      header: "Tahsis",
      cell: (info) => (
        <span className="font-semibold text-slate-900 tabular-nums">
          {formatMoneyTr(String(info.getValue()), info.row.original.currency)}
        </span>
      ),
    },
    {
      accessorKey: "committed_amount",
      header: "Ayrılan",
      cell: (info) => (
        <span className="text-slate-700 tabular-nums">
          {formatMoneyTr(String(info.getValue()), info.row.original.currency)}
        </span>
      ),
    },
    {
      accessorKey: "spent_amount",
      header: "Harcanan",
      cell: (info) => (
        <span className="text-slate-700 tabular-nums">
          {formatMoneyTr(String(info.getValue()), info.row.original.currency)}
        </span>
      ),
    },
    {
      accessorKey: "available_amount",
      header: "Kullanılabilir",
      cell: (info) => (
        <span className="font-semibold text-emerald-800 tabular-nums">
          {formatMoneyTr(String(info.getValue()), info.row.original.currency)}
        </span>
      ),
    },
    ...(canManageBudgets
      ? [
          {
            id: "actions",
            header: "İşlem",
            cell: (info: { row: { original: BudgetRead } }) => (
              <button
                type="button"
                onClick={() => {
                  const b = info.row.original;
                  setEditTarget(b);
                  setEditAmount(b.allocated_amount);
                  setEditReason("");
                  setEditErr(null);
                  setVersionConflict(false);
                }}
                className="inline-flex min-h-[36px] items-center gap-1 rounded-md border border-blue-300 bg-blue-50 px-2.5 py-1 text-xs font-semibold text-blue-900 hover:bg-blue-100"
              >
                <Edit3 className="h-3.5 w-3.5" aria-hidden="true" />
                Güncelle
              </button>
            ),
          } as ColumnDef<BudgetRead, unknown>,
        ]
      : []),
  ];

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 bg-white p-4">
        <div className="flex items-center gap-2">
          <Building2 className="h-4 w-4 text-blue-800" aria-hidden="true" />
          <div>
            <h3 className="text-sm font-semibold text-slate-900">Departman Bütçeleri (TRY)</h3>
            <p className="text-xs text-slate-600">
              {canManageBudgets
                ? "Finans Uzmanı olarak departman bütçesi oluşturabilir ve sürüm kontrollü (expected_version) tahsis güncelleyebilirsiniz."
                : role === "department_manager"
                  ? "Yalnızca kendi departmanınıza ait bütçeleri salt-okunur görüntüleyebilirsiniz."
                  : "Şirket genelindeki bütçeleri salt-okunur görüntüleyebilirsiniz."}
            </p>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {canListDepartments ? (
            <select
              aria-label="Bütçe departman filtresi"
              value={deptFilter}
              onChange={(e) => setDeptFilter(e.target.value)}
              className="min-h-[44px] rounded-md border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900"
            >
              <option value="">Tüm Departmanlar</option>
              {(departmentsQuery.data ?? []).map((d) => (
                <option key={d.id} value={d.id}>
                  {d.name} ({d.code})
                </option>
              ))}
            </select>
          ) : null}
          {canManageBudgets ? (
            <button
              type="button"
              onClick={() => setShowCreate((prev) => !prev)}
              className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md bg-blue-800 px-3.5 py-2 text-xs font-semibold text-white hover:bg-blue-900"
            >
              <Plus className="h-4 w-4" aria-hidden="true" />
              {showCreate ? "Formu Kapat" : "Yeni Bütçe"}
            </button>
          ) : null}
        </div>
      </div>

      {versionConflict ? (
        <div
          role="alert"
          className="rounded-lg border border-orange-300 bg-orange-50 p-4 text-sm text-orange-950"
        >
          <p className="font-semibold">
            Bütçe Başka Bir İşlem Tarafından Güncellendi (409 VERSION_CONFLICT)
          </p>
          <p className="mt-1 text-xs">
            Güncel sürüm ve tutarları görmek için bütçe listesini yenileyin ve işlemi tekrar deneyin.
          </p>
          <button
            type="button"
            onClick={() => {
              setVersionConflict(false);
              setEditTarget(null);
              void budgetsQuery.refetch();
            }}
            className="mt-2 inline-flex min-h-[44px] items-center gap-1.5 rounded-md border border-orange-400 bg-white px-3 py-1.5 text-xs font-semibold text-orange-900"
          >
            <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
            Bütçeleri Yeniden Yükle
          </button>
        </div>
      ) : null}

      {createMutation.isError ? (
        <ErrorAlert error={createMutation.error} title="Bütçe oluşturulamadı" />
      ) : null}
      {updateMutation.isError && !versionConflict ? (
        <ErrorAlert error={updateMutation.error} title="Bütçe güncellenemedi" />
      ) : null}

      {canManageBudgets && showCreate ? (
        <form
          onSubmit={handleCreateSubmit}
          className="space-y-3 rounded-lg border border-blue-200 bg-white p-4"
          noValidate
        >
          <h4 className="text-sm font-semibold text-slate-900">Yeni Departman Bütçesi (TRY)</h4>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-5">
            <div>
              <label htmlFor="bgt-dept" className="mb-1 block text-xs font-medium text-slate-700">
                Departman <span className="text-rose-600">*</span>
              </label>
              <select
                id="bgt-dept"
                value={createDeptId}
                onChange={(e) => setCreateDeptId(e.target.value)}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              >
                <option value="">Departman seçin...</option>
                {(departmentsQuery.data ?? []).map((d) => (
                  <option key={d.id} value={d.id}>
                    {d.name} ({d.code})
                  </option>
                ))}
              </select>
            </div>
            <div>
              <label htmlFor="bgt-year" className="mb-1 block text-xs font-medium text-slate-700">
                Mali Yıl <span className="text-rose-600">*</span>
              </label>
              <input
                id="bgt-year"
                type="number"
                min={2020}
                max={2100}
                value={createYear}
                onChange={(e) => setCreateYear(e.target.value)}
                className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900 tabular-nums"
              />
            </div>
            <div>
              <label htmlFor="bgt-q" className="mb-1 block text-xs font-medium text-slate-700">
                Çeyrek <span className="text-rose-600">*</span>
              </label>
              <select
                id="bgt-q"
                value={createQuarter}
                onChange={(e) => setCreateQuarter(e.target.value)}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              >
                <option value="1">Q1</option>
                <option value="2">Q2</option>
                <option value="3">Q3</option>
                <option value="4">Q4</option>
              </select>
            </div>
            <div>
              <label htmlFor="bgt-cat" className="mb-1 block text-xs font-medium text-slate-700">
                Kategori <span className="text-rose-600">*</span>
              </label>
              <input
                id="bgt-cat"
                type="text"
                value={createCategory}
                onChange={(e) => setCreateCategory(e.target.value)}
                placeholder="IT_HARDWARE"
                className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900 uppercase"
              />
            </div>
            <div>
              <label htmlFor="bgt-alloc" className="mb-1 block text-xs font-medium text-slate-700">
                Tahsis Tutarı (TRY) <span className="text-rose-600">*</span>
              </label>
              <input
                id="bgt-alloc"
                type="text"
                inputMode="decimal"
                value={createAmount}
                onChange={(e) => setCreateAmount(e.target.value)}
                placeholder="250000.00"
                className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900 tabular-nums"
              />
            </div>
          </div>
          {createErr ? (
            <p role="alert" className="flex items-center gap-1 text-xs text-rose-700">
              <AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />
              {createErr}
            </p>
          ) : null}
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setShowCreate(false)}
              className="inline-flex min-h-[44px] items-center rounded-md border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-700"
            >
              Vazgeç
            </button>
            <button
              type="submit"
              disabled={createMutation.isPending}
              className="inline-flex min-h-[44px] items-center rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
            >
              {createMutation.isPending ? "Kaydediliyor..." : "Bütçe Oluştur"}
            </button>
          </div>
        </form>
      ) : null}

      {canManageBudgets && editTarget ? (
        <form
          onSubmit={handleEditValidate}
          className="space-y-3 rounded-lg border border-blue-200 bg-slate-50 p-4"
          noValidate
        >
          <h4 className="text-sm font-semibold text-slate-900">
            Bütçe Güncelle: {editTarget.category} ({editTarget.fiscal_year}/Q
            {editTarget.fiscal_quarter} · Sürüm v{editTarget.version})
          </h4>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label
                htmlFor="bgt-edit-alloc"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Yeni Tahsis Tutarı (TRY) <span className="text-rose-600">*</span>
              </label>
              <input
                id="bgt-edit-alloc"
                type="text"
                inputMode="decimal"
                value={editAmount}
                onChange={(e) => setEditAmount(e.target.value)}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 tabular-nums"
              />
            </div>
            <div>
              <label
                htmlFor="bgt-edit-reason"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Güncelleme Gerekçesi (En az 5 karakter) <span className="text-rose-600">*</span>
              </label>
              <input
                id="bgt-edit-reason"
                type="text"
                value={editReason}
                onChange={(e) => setEditReason(e.target.value)}
                placeholder="Örn. Q2 ek sunucu bütçe revizyonu."
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              />
            </div>
          </div>
          {editErr ? (
            <p role="alert" className="flex items-center gap-1 text-xs text-rose-700">
              <AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />
              {editErr}
            </p>
          ) : null}
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setEditTarget(null)}
              className="inline-flex min-h-[44px] items-center rounded-md border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-700"
            >
              Vazgeç
            </button>
            <button
              type="submit"
              disabled={updateMutation.isPending}
              className="inline-flex min-h-[44px] items-center rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
            >
              Tahsis Güncelle
            </button>
          </div>
        </form>
      ) : null}

      {budgetsQuery.isLoading ? (
        <LoadingSkeleton rows={4} label="Bütçeler yükleniyor..." />
      ) : budgetsQuery.isError ? (
        <ErrorAlert
          error={budgetsQuery.error}
          title="Bütçe listesi alınamadı"
          onRetry={() => void budgetsQuery.refetch()}
        />
      ) : (
        <ResponsiveDataTable
          data={budgetsQuery.data ?? []}
          columns={columns}
          searchPlaceholder="Kategori ile ara..."
          emptyTitle="Bütçe kaydı bulunmuyor"
          emptyDescription="Erişim kapsamınızda tanımlanmış departman bütçesi bulunamadı."
          getRowId={(b) => b.id}
          renderMobileCard={(b) => (
            <div className="space-y-2 text-xs">
              <div className="flex items-start justify-between gap-2">
                <div>
                  <p className="text-sm font-semibold text-slate-900">{b.category}</p>
                  <p className="text-slate-600">
                    {departmentMap.get(b.department_id) ?? shortUuid(b.department_id)} ·{" "}
                    {b.fiscal_year}/Q{b.fiscal_quarter} (v{b.version})
                  </p>
                </div>
                <span className="font-semibold text-emerald-800 tabular-nums">
                  {formatMoneyTr(b.available_amount, b.currency)}
                </span>
              </div>
              <div className="flex flex-wrap gap-3 text-slate-600 tabular-nums">
                <span>Tahsis: {formatMoneyTr(b.allocated_amount, b.currency)}</span>
                <span>Ayrılan: {formatMoneyTr(b.committed_amount, b.currency)}</span>
                <span>Harcanan: {formatMoneyTr(b.spent_amount, b.currency)}</span>
              </div>
              {canManageBudgets ? (
                <button
                  type="button"
                  onClick={() => {
                    setEditTarget(b);
                    setEditAmount(b.allocated_amount);
                    setEditReason("");
                    setEditErr(null);
                  }}
                  className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md border border-blue-300 bg-blue-50 px-3 py-2 text-xs font-semibold text-blue-900"
                >
                  <Edit3 className="h-3.5 w-3.5" aria-hidden="true" />
                  Güncelle
                </button>
              ) : null}
            </div>
          )}
        />
      )}

      <ConfirmDialog
        open={confirmEditOpen && editTarget !== null}
        title="Departman bütçesi tahsisini güncelliyorsunuz"
        description="Tahsis değişikliği sürüm kontrolü (expected_version) ile uygulanacak ve denetim zincirine kaydedilecektir."
        confirmLabel="Bütçeyi Güncelle"
        tone="primary"
        busy={updateMutation.isPending}
        onConfirm={handleConfirmEdit}
        onCancel={() => {
          if (!updateMutation.isPending) setConfirmEditOpen(false);
        }}
      />
    </div>
  );
}

// ===========================================================================
// 3. FX Rates Panel
// ===========================================================================

export function FxRatesPanel() {
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const { pushToast } = useToast();

  const canManageFx = user?.role === "finance_officer";

  const [fromCurrency, setFromCurrency] = useState<CurrencyCode>("USD");
  const [toCurrency, setToCurrency] = useState<CurrencyCode>("TRY");
  const [rate, setRate] = useState("");
  const [effectiveDate, setEffectiveDate] = useState(
    () => new Date().toISOString().slice(0, 10)
  );
  const [source, setSource] = useState("TCMB");
  const [formErr, setFormErr] = useState<string | null>(null);

  const inFlightRef = useRef(false);

  const fxQuery = useQuery({
    queryKey: ["procurement", "fx-rates"],
    queryFn: listFxRates,
    enabled: Boolean(user),
  });

  const upsertMutation = useMutation({
    mutationFn: async () =>
      upsertFxRate({
        from_currency: fromCurrency,
        to_currency: toCurrency,
        rate: normalizeDecimalInput(rate),
        effective_date: effectiveDate,
        source: source.trim(),
      }),
    onSuccess: async (saved) => {
      setRate("");
      setFormErr(null);
      pushToast(
        "success",
        `${saved.from_currency}/${saved.to_currency} (${saved.effective_date}) kuru ${saved.rate} olarak kaydedildi.`
      );
      await queryClient.invalidateQueries({ queryKey: ["procurement", "fx-rates"] });
    },
    onSettled: () => {
      inFlightRef.current = false;
    },
  });

  function handleUpsertSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!canManageFx || inFlightRef.current || upsertMutation.isPending) return;
    if (fromCurrency === toCurrency) {
      setFormErr("Kaynak ve hedef para birimleri birbirinden farklı olmalıdır.");
      return;
    }
    const normRate = normalizeDecimalInput(rate);
    if (!FX_DECIMAL_RE.test(normRate) || Number(normRate) <= 0) {
      setFormErr("Kur sıfırdan büyük, en fazla 6 ondalık basamaklı bir sayı olmalıdır (ör. 38.452500).");
      return;
    }
    if (!effectiveDate) {
      setFormErr("Geçerlilik tarihi zorunludur.");
      return;
    }
    if (source.trim().length < 2) {
      setFormErr("Kaynak bilgisi en az 2 karakter olmalıdır (ör. TCMB).");
      return;
    }
    setFormErr(null);
    inFlightRef.current = true;
    upsertMutation.mutate();
  }

  const columns: ColumnDef<FXRateRead, unknown>[] = [
    {
      id: "pair",
      header: "Para Çifti",
      cell: (info) => (
        <span className="font-mono text-xs font-semibold text-blue-900">
          {info.row.original.from_currency} / {info.row.original.to_currency}
        </span>
      ),
    },
    {
      accessorKey: "rate",
      header: "Kur (6 Ondalık)",
      cell: (info) => (
        <span className="font-mono text-sm font-semibold text-slate-900 tabular-nums">
          {String(info.getValue())}
        </span>
      ),
    },
    {
      accessorKey: "effective_date",
      header: "Geçerlilik Tarihi",
      cell: (info) => (
        <span className="text-xs text-slate-700 tabular-nums">
          {formatDateTr(String(info.getValue()))}
        </span>
      ),
    },
    {
      accessorKey: "source",
      header: "Kaynak",
      cell: (info) => <span className="text-xs text-slate-700">{String(info.getValue())}</span>,
    },
    {
      accessorKey: "created_at",
      header: "Kayıt Zamanı",
      cell: (info) => (
        <span className="text-xs text-slate-500 tabular-nums">
          {formatDateTimeTr(String(info.getValue()))}
        </span>
      ),
    },
  ];

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 bg-white p-4">
        <div className="flex items-center gap-2">
          <ArrowLeftRight className="h-4 w-4 text-blue-800" aria-hidden="true" />
          <div>
            <h3 className="text-sm font-semibold text-slate-900">Deterministik Döviz Kurları</h3>
            <p className="text-xs text-slate-600">
              {canManageFx
                ? "Finans Uzmanı olarak kur tanımlayabilir veya aynı tarih ve para çifti için mevcut kuru güncelleyebilirsiniz (upsert)."
                : "Satın alma dönüşümlerinde kullanılan kayıtlı kurları salt-okunur görüntüleyebilirsiniz."}
            </p>
          </div>
        </div>
        <button
          type="button"
          onClick={() => void fxQuery.refetch()}
          disabled={fxQuery.isFetching}
          className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md border border-slate-300 bg-white px-3 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
        >
          <RefreshCw
            className={`h-3.5 w-3.5 ${fxQuery.isFetching ? "animate-spin" : ""}`}
            aria-hidden="true"
          />
          Yenile
        </button>
      </div>

      {upsertMutation.isError ? (
        <ErrorAlert error={upsertMutation.error} title="Döviz kuru kaydedilemedi" />
      ) : null}

      {canManageFx ? (
        <form
          onSubmit={handleUpsertSubmit}
          className="space-y-3 rounded-lg border border-blue-200 bg-white p-4"
          noValidate
        >
          <h4 className="text-sm font-semibold text-slate-900">
            Döviz Kuru Ekle / Güncelle (Upsert)
          </h4>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-5">
            <div>
              <label htmlFor="fx-from" className="mb-1 block text-xs font-medium text-slate-700">
                Kaynak Para Birimi
              </label>
              <select
                id="fx-from"
                value={fromCurrency}
                onChange={(e) => setFromCurrency(e.target.value as CurrencyCode)}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              >
                <option value="USD">USD</option>
                <option value="EUR">EUR</option>
                <option value="TRY">TRY</option>
              </select>
            </div>
            <div>
              <label htmlFor="fx-to" className="mb-1 block text-xs font-medium text-slate-700">
                Hedef Para Birimi
              </label>
              <select
                id="fx-to"
                value={toCurrency}
                onChange={(e) => setToCurrency(e.target.value as CurrencyCode)}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              >
                <option value="TRY">TRY</option>
                <option value="USD">USD</option>
                <option value="EUR">EUR</option>
              </select>
            </div>
            <div>
              <label htmlFor="fx-rate" className="mb-1 block text-xs font-medium text-slate-700">
                Kur (Maks. 6 Ondalık) <span className="text-rose-600">*</span>
              </label>
              <input
                id="fx-rate"
                type="text"
                inputMode="decimal"
                value={rate}
                onChange={(e) => setRate(e.target.value)}
                placeholder="38.452500"
                className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900 tabular-nums"
              />
            </div>
            <div>
              <label htmlFor="fx-date" className="mb-1 block text-xs font-medium text-slate-700">
                Geçerlilik Tarihi <span className="text-rose-600">*</span>
              </label>
              <input
                id="fx-date"
                type="date"
                value={effectiveDate}
                onChange={(e) => setEffectiveDate(e.target.value)}
                className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900"
              />
            </div>
            <div>
              <label htmlFor="fx-source" className="mb-1 block text-xs font-medium text-slate-700">
                Kaynak <span className="text-rose-600">*</span>
              </label>
              <input
                id="fx-source"
                type="text"
                value={source}
                onChange={(e) => setSource(e.target.value)}
                placeholder="TCMB"
                className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900"
              />
            </div>
          </div>
          {formErr ? (
            <p role="alert" className="flex items-center gap-1 text-xs text-rose-700">
              <AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />
              {formErr}
            </p>
          ) : null}
          <div className="flex justify-end">
            <button
              type="submit"
              disabled={upsertMutation.isPending}
              className="inline-flex min-h-[44px] items-center rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
            >
              {upsertMutation.isPending ? "Kaydediliyor..." : "Kuru Kaydet / Güncelle"}
            </button>
          </div>
        </form>
      ) : null}

      {fxQuery.isLoading ? (
        <LoadingSkeleton rows={4} label="Döviz kurları yükleniyor..." />
      ) : fxQuery.isError ? (
        <ErrorAlert
          error={fxQuery.error}
          title="Döviz kurları alınamadı"
          onRetry={() => void fxQuery.refetch()}
        />
      ) : (
        <ResponsiveDataTable
          data={fxQuery.data ?? []}
          columns={columns}
          searchPlaceholder="Kaynak veya para biriminde ara..."
          emptyTitle="Kayıtlı döviz kuru bulunmuyor"
          emptyDescription="Henüz kur tanımı yapılmamış."
          getRowId={(r) => r.id}
          renderMobileCard={(r) => (
            <div className="flex items-center justify-between gap-2 text-xs">
              <div>
                <p className="font-mono text-sm font-semibold text-blue-900">
                  {r.from_currency} / {r.to_currency}
                </p>
                <p className="text-slate-600">
                  {formatDateTr(r.effective_date)} · {r.source}
                </p>
              </div>
              <span className="font-mono text-sm font-bold text-slate-900 tabular-nums">
                {r.rate}
              </span>
            </div>
          )}
        />
      )}
    </div>
  );
}
