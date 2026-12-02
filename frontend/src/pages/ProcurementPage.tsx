/**
 * Purchase Requests List & Draft Creation Page (/procurement) — Paket 3D-1.
 *
 * Security & Scope invariants:
 * - Lists real purchase requests via GET /api/v1/requests (status + department_id filters).
 * - Only calls GET /api/v1/departments for company-wide roles (procurement_officer, finance_officer,
 *   system_admin); NEVER calls forbidden GET /departments list for employee/hr_officer.
 * - Creates strictly DRAFT requests via POST /api/v1/requests with Decimal strings; never auto-submits.
 * - Defense-in-depth: disables creation for system_admin & hr_officer even if rendered directly.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { ColumnDef } from "@tanstack/react-table";
import {
  ChevronLeft,
  ChevronRight,
  Eye,
  FilePlus2,
  RefreshCw,
  ShoppingCart,
} from "lucide-react";
import { useMemo, useRef, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import {
  BudgetsPanel,
  FxRatesPanel,
  VendorsPanel,
} from "../components/procurement/ProcurementReferencePanels";
import { PurchaseRequestForm } from "../components/procurement/PurchaseRequestForm";
import { ResponsiveDataTable } from "../components/ui/DataTable";
import { ErrorAlert, LoadingSkeleton, StatusBadge } from "../components/ui/Feedback";
import { useToast } from "../components/ui/Toast";
import { useAuth } from "../context/AuthContext";
import {
  formatDateTimeTr,
  formatMoneyTr,
  PURCHASE_STATUS_LABEL,
  PURCHASE_STATUS_TONE,
  RISK_LEVEL_LABEL,
  RISK_LEVEL_TONE,
  shortUuid,
} from "../lib/formatters";
import {
  createPurchaseRequest,
  listDepartmentsReference,
  listPurchaseRequests,
  listVendorsReference,
} from "../lib/procurementApi";
import type {
  PurchaseRequestCreatePayload,
  PurchaseRequestRead,
  PurchaseRequestStatus,
} from "../types/api";

const PAGE_SIZE = 10;

const STATUS_FILTER_OPTIONS: Array<{ value: PurchaseRequestStatus | "ALL"; label: string }> = [
  { value: "ALL", label: "Tüm Durumlar" },
  { value: "DRAFT", label: "Taslak" },
  { value: "IN_REVIEW", label: "Onay Sürecinde" },
  { value: "NEEDS_REVISION", label: "Revizyon Gerekli" },
  { value: "APPROVED", label: "Onaylandı" },
  { value: "REJECTED", label: "Reddedildi" },
  { value: "CANCELLED", label: "İptal Edildi" },
  { value: "SUBMITTED", label: "Gönderildi" },
  { value: "ANALYZING", label: "Analiz Ediliyor" },
];

export function ProcurementPage() {
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const { pushToast } = useToast();

  const [activeTab, setActiveTab] = useState<"requests" | "vendors" | "budgets" | "fx">("requests");
  const [statusFilter, setStatusFilter] = useState<PurchaseRequestStatus | "ALL">("ALL");
  const [departmentFilter, setDepartmentFilter] = useState<string>("");
  const [page, setPage] = useState(0);
  const [showCreateForm, setShowCreateForm] = useState(false);

  const createInFlightRef = useRef(false);

  const role = user?.role;
  const canCreate =
    role === "employee" ||
    role === "department_manager" ||
    role === "procurement_officer" ||
    role === "finance_officer";
  const canListDepartments =
    role === "procurement_officer" || role === "finance_officer" || role === "system_admin";
  const canSeeBudgetsTab =
    role === "department_manager" ||
    role === "procurement_officer" ||
    role === "finance_officer" ||
    role === "system_admin";

  const requestsQuery = useQuery({
    queryKey: ["procurement", "requests", statusFilter, departmentFilter],
    queryFn: () =>
      listPurchaseRequests({
        status: statusFilter === "ALL" ? undefined : statusFilter,
        department_id: canListDepartments && departmentFilter ? departmentFilter : undefined,
      }),
    enabled: Boolean(user) && activeTab === "requests",
  });

  const departmentsQuery = useQuery({
    queryKey: ["procurement", "departments-ref"],
    queryFn: listDepartmentsReference,
    enabled: Boolean(user) && canListDepartments && activeTab === "requests",
    staleTime: 60_000,
  });

  const vendorsQuery = useQuery({
    queryKey: ["procurement", "vendors-ref"],
    queryFn: listVendorsReference,
    enabled: Boolean(user) && canCreate && showCreateForm && activeTab === "requests",
    staleTime: 60_000,
  });

  const createMutation = useMutation({
    mutationFn: async (payload: PurchaseRequestCreatePayload) => createPurchaseRequest(payload),
    onSuccess: async (created) => {
      setShowCreateForm(false);
      setPage(0);
      pushToast(
        "success",
        `${created.request_number} taslak olarak oluşturuldu. Detay sayfasından kural değerlendirmesi yapıp ayrı olarak onaya gönderebilirsiniz.`
      );
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["procurement", "requests"] }),
        queryClient.invalidateQueries({ queryKey: ["overview"] }),
      ]);
      navigate(`/procurement/${created.id}`);
    },
    onSettled: () => {
      createInFlightRef.current = false;
    },
  });

  function handleCreateDraft(payload: PurchaseRequestCreatePayload) {
    if (!canCreate || createInFlightRef.current || createMutation.isPending) return;
    createInFlightRef.current = true;
    createMutation.mutate(payload);
  }

  const departmentMap = useMemo(() => {
    const map = new Map<string, string>();
    for (const dept of departmentsQuery.data ?? []) {
      map.set(dept.id, `${dept.name} (${dept.code})`);
    }
    return map;
  }, [departmentsQuery.data]);

  const allRequests = requestsQuery.data ?? [];
  const totalPages = Math.max(1, Math.ceil(allRequests.length / PAGE_SIZE));
  const safePage = Math.min(page, totalPages - 1);
  const paginatedRequests = useMemo(
    () => allRequests.slice(safePage * PAGE_SIZE, (safePage + 1) * PAGE_SIZE),
    [allRequests, safePage]
  );

  const columns = useMemo<ColumnDef<PurchaseRequestRead, unknown>[]>(
    () => [
      {
        accessorKey: "request_number",
        header: "Talep No",
        cell: (info) => {
          const req = info.row.original;
          return (
            <Link
              to={`/procurement/${req.id}`}
              className="font-mono text-xs font-semibold text-blue-800 hover:underline"
            >
              {req.request_number}
            </Link>
          );
        },
      },
      {
        accessorKey: "title",
        header: "Başlık ve Kategori",
        cell: (info) => {
          const req = info.row.original;
          return (
            <div className="min-w-0">
              <p className="truncate font-medium text-slate-900">{req.title}</p>
              <p className="text-xs text-slate-500">
                {req.category} · {req.fiscal_year}/Q{req.fiscal_quarter}
              </p>
            </div>
          );
        },
      },
      {
        accessorKey: "declared_amount",
        header: "Beyan Tutar",
        cell: (info) => {
          const req = info.row.original;
          return (
            <div className="tabular-nums">
              <p className="font-semibold text-slate-900">
                {formatMoneyTr(req.declared_amount, req.currency)}
              </p>
              {req.currency !== "TRY" && req.base_currency_amount ? (
                <p className="text-[11px] text-slate-500">
                  {formatMoneyTr(req.base_currency_amount, "TRY")}
                </p>
              ) : null}
            </div>
          );
        },
      },
      {
        accessorKey: "status",
        header: "Durum",
        cell: (info) => {
          const status = info.getValue() as PurchaseRequestStatus;
          return (
            <StatusBadge
              label={PURCHASE_STATUS_LABEL[status] ?? status}
              tone={PURCHASE_STATUS_TONE[status] ?? "neutral"}
            />
          );
        },
      },
      {
        accessorKey: "risk_level",
        header: "Risk",
        cell: (info) => {
          const level = info.row.original.risk_level;
          if (!level) return <span className="text-xs text-slate-400">Değerlendirilmedi</span>;
          return (
            <StatusBadge
              label={RISK_LEVEL_LABEL[level] ?? level}
              tone={RISK_LEVEL_TONE[level] ?? "neutral"}
            />
          );
        },
      },
      {
        accessorKey: "department_id",
        header: "Departman",
        cell: (info) => {
          const deptId = String(info.getValue());
          return (
            <span className="text-xs text-slate-700">
              {departmentMap.get(deptId) ?? shortUuid(deptId)}
            </span>
          );
        },
      },
      {
        id: "actions",
        header: "İşlem",
        cell: (info) => (
          <Link
            to={`/procurement/${info.row.original.id}`}
            className="inline-flex min-h-[36px] items-center gap-1 rounded-md border border-slate-300 bg-white px-2.5 py-1 text-xs font-semibold text-slate-800 hover:bg-slate-50"
          >
            <Eye className="h-3.5 w-3.5" aria-hidden="true" />
            Detay
          </Link>
        ),
      },
    ],
    [departmentMap]
  );

  if (!user) return null;

  return (
    <div className="space-y-6">
      {/* Header */}
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <ShoppingCart className="h-5 w-5 text-blue-800" aria-hidden="true" />
              <h2 className="text-lg font-semibold text-slate-900">Satın Alma Talepleri</h2>
            </div>
            <p className="mt-1 text-sm text-slate-600">
              Yetki kapsamınızdaki satın alma taleplerini, tedarikçileri, bütçeleri ve döviz
              kurlarını yönetin.
            </p>
          </div>
          {activeTab === "requests" ? (
            <div className="flex flex-wrap items-center gap-2">
              <button
                type="button"
                onClick={() => void requestsQuery.refetch()}
                disabled={requestsQuery.isFetching}
                className="inline-flex min-h-[44px] items-center gap-2 rounded-md border border-slate-300 bg-white px-3.5 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
              >
                <RefreshCw
                  className={`h-4 w-4 ${requestsQuery.isFetching ? "animate-spin" : ""}`}
                  aria-hidden="true"
                />
                Yenile
              </button>
              {canCreate ? (
                <button
                  type="button"
                  onClick={() => setShowCreateForm((prev) => !prev)}
                  className="inline-flex min-h-[44px] items-center gap-2 rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900"
                >
                  <FilePlus2 className="h-4 w-4" aria-hidden="true" />
                  {showCreateForm ? "Formu Kapat" : "Yeni Talep (Taslak)"}
                </button>
              ) : null}
            </div>
          ) : null}
        </div>

        {/* Role-scoped Procurement Tabs */}
        <div
          role="tablist"
          aria-label="Satın alma modül sekmeleri"
          className="mt-4 flex flex-wrap gap-2 border-t border-slate-200 pt-3"
        >
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "requests"}
            onClick={() => setActiveTab("requests")}
            className={`min-h-[44px] rounded-md px-3.5 py-2 text-xs font-semibold transition-colors ${
              activeTab === "requests"
                ? "bg-blue-800 text-white"
                : "border border-slate-300 bg-white text-slate-700 hover:bg-slate-50"
            }`}
          >
            Talepler
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "vendors"}
            onClick={() => setActiveTab("vendors")}
            className={`min-h-[44px] rounded-md px-3.5 py-2 text-xs font-semibold transition-colors ${
              activeTab === "vendors"
                ? "bg-blue-800 text-white"
                : "border border-slate-300 bg-white text-slate-700 hover:bg-slate-50"
            }`}
          >
            Tedarikçiler
          </button>
          {canSeeBudgetsTab ? (
            <button
              type="button"
              role="tab"
              aria-selected={activeTab === "budgets"}
              onClick={() => setActiveTab("budgets")}
              className={`min-h-[44px] rounded-md px-3.5 py-2 text-xs font-semibold transition-colors ${
                activeTab === "budgets"
                  ? "bg-blue-800 text-white"
                  : "border border-slate-300 bg-white text-slate-700 hover:bg-slate-50"
              }`}
            >
              Bütçeler
            </button>
          ) : null}
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "fx"}
            onClick={() => setActiveTab("fx")}
            className={`min-h-[44px] rounded-md px-3.5 py-2 text-xs font-semibold transition-colors ${
              activeTab === "fx"
                ? "bg-blue-800 text-white"
                : "border border-slate-300 bg-white text-slate-700 hover:bg-slate-50"
            }`}
          >
            Döviz Kurları
          </button>
        </div>
      </section>

      {activeTab === "vendors" ? <VendorsPanel /> : null}
      {activeTab === "budgets" && canSeeBudgetsTab ? <BudgetsPanel /> : null}
      {activeTab === "fx" ? <FxRatesPanel /> : null}

      {activeTab === "requests" ? (
        <>

      {/* Create Draft Form */}
      {canCreate && showCreateForm ? (
        <section
          aria-label="Yeni satın alma talebi oluştur"
          className="rounded-lg border border-blue-200 bg-white p-5 shadow-xs"
        >
          <div className="mb-4 border-b border-slate-200 pb-3">
            <h3 className="text-base font-semibold text-slate-900">
              Yeni Satın Alma Talebi Oluştur (Taslak)
            </h3>
            <p className="mt-0.5 text-xs text-slate-600">
              Bu işlem talebi yalnızca <strong>DRAFT (Taslak)</strong> durumunda kaydeder; onaya
              gönderim detay ekranından ayrı olarak yapılır.
            </p>
          </div>

          {createMutation.isError ? (
            <div className="mb-4">
              <ErrorAlert error={createMutation.error} title="Satın alma talebi oluşturulamadı" />
            </div>
          ) : null}

          <PurchaseRequestForm
            mode="create"
            vendors={vendorsQuery.data ?? []}
            vendorsLoading={vendorsQuery.isLoading}
            submitting={createMutation.isPending}
            submitLabel="Taslak Olarak Kaydet"
            onSubmitPayload={handleCreateDraft}
            onCancel={() => setShowCreateForm(false)}
          />
        </section>
      ) : null}

      {/* Filters */}
      <section className="rounded-lg border border-slate-200 bg-white p-4">
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
          <div>
            <label
              htmlFor="pr-filter-status"
              className="mb-1 block text-xs font-medium text-slate-700"
            >
              Durum Filtresi
            </label>
            <select
              id="pr-filter-status"
              value={statusFilter}
              onChange={(e) => {
                setStatusFilter(e.target.value as PurchaseRequestStatus | "ALL");
                setPage(0);
              }}
              className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
            >
              {STATUS_FILTER_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </div>

          {canListDepartments ? (
            <div>
              <label
                htmlFor="pr-filter-department"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Departman Filtresi
              </label>
              <select
                id="pr-filter-department"
                value={departmentFilter}
                onChange={(e) => {
                  setDepartmentFilter(e.target.value);
                  setPage(0);
                }}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              >
                <option value="">Tüm Departmanlar</option>
                {(departmentsQuery.data ?? []).map((dept) => (
                  <option key={dept.id} value={dept.id}>
                    {dept.name} ({dept.code})
                  </option>
                ))}
              </select>
            </div>
          ) : null}

          <div className="flex items-end">
            <p className="text-xs text-slate-500 tabular-nums">
              Toplam <strong>{allRequests.length}</strong> kayıt listelendi
            </p>
          </div>
        </div>
      </section>

      {/* Requests Table / Cards */}
      <section aria-label="Satın alma talep listesi" className="space-y-3">
        {requestsQuery.isLoading ? (
          <LoadingSkeleton rows={5} label="Satın alma talepleri yükleniyor..." />
        ) : requestsQuery.isError ? (
          <ErrorAlert
            error={requestsQuery.error}
            title="Satın alma talepleri alınamadı"
            onRetry={() => void requestsQuery.refetch()}
          />
        ) : (
          <>
            <ResponsiveDataTable
              data={paginatedRequests}
              columns={columns}
              searchPlaceholder="Talep no, başlık veya kategoride ara..."
              emptyTitle="Satın alma talebi bulunamadı"
              emptyDescription="Seçili filtrelere uygun satın alma talebi yok. Yetkiniz varsa yeni bir taslak oluşturabilirsiniz."
              getRowId={(row) => row.id}
              renderMobileCard={(req) => (
                <div className="space-y-2.5">
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0">
                      <p className="font-mono text-xs font-semibold text-blue-900">
                        {req.request_number}
                      </p>
                      <p className="mt-0.5 text-sm font-semibold text-slate-900">{req.title}</p>
                    </div>
                    <StatusBadge
                      label={PURCHASE_STATUS_LABEL[req.status] ?? req.status}
                      tone={PURCHASE_STATUS_TONE[req.status] ?? "neutral"}
                    />
                  </div>
                  <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-slate-600">
                    <span>
                      {req.category} · {req.fiscal_year}/Q{req.fiscal_quarter}
                    </span>
                    <span className="font-semibold text-slate-900 tabular-nums">
                      {formatMoneyTr(req.declared_amount, req.currency)}
                    </span>
                  </div>
                  <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 pt-2">
                    <span className="text-[11px] text-slate-500 tabular-nums">
                      Güncelleme: {formatDateTimeTr(req.updated_at)}
                    </span>
                    <Link
                      to={`/procurement/${req.id}`}
                      className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md border border-blue-300 bg-blue-50 px-3 py-2 text-xs font-semibold text-blue-900 hover:bg-blue-100"
                    >
                      <Eye className="h-3.5 w-3.5" aria-hidden="true" />
                      Detayı Aç
                    </Link>
                  </div>
                </div>
              )}
            />

            {allRequests.length > PAGE_SIZE ? (
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 bg-white px-4 py-3 text-xs text-slate-600">
                <span className="tabular-nums">
                  Sayfa {safePage + 1} / {totalPages} (Toplam {allRequests.length} kayıt)
                </span>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    disabled={safePage === 0}
                    onClick={() => setPage((p) => Math.max(0, p - 1))}
                    className="inline-flex min-h-[44px] items-center gap-1 rounded-md border border-slate-300 bg-white px-3 py-2 font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
                  >
                    <ChevronLeft className="h-4 w-4" aria-hidden="true" />
                    Önceki
                  </button>
                  <button
                    type="button"
                    disabled={safePage >= totalPages - 1}
                    onClick={() => setPage((p) => Math.min(totalPages - 1, p + 1))}
                    className="inline-flex min-h-[44px] items-center gap-1 rounded-md border border-slate-300 bg-white px-3 py-2 font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
                  >
                    Sonraki
                    <ChevronRight className="h-4 w-4" aria-hidden="true" />
                  </button>
                </div>
              </div>
            ) : null}
          </>
        )}
      </section>
        </>
      ) : null}
    </div>
  );
}
