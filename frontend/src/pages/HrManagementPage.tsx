/**
 * Human Resources Management Page (/hr) — accessible strictly to department_manager and hr_officer.
 * - Employees directory with employment_status filter, pagination, search, detail panel, and restricted-view protection.
 * - Never calls forbidden /departments or /users endpoints for hr_officer (strict backend RBAC alignment).
 * - HR Officer-only tabs: Profile create/edit, Balances/Accrual/Adjust, Policies/LeaveTypes, Calendars/Holidays.
 */

import { zodResolver } from "@hookform/resolvers/zod";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { ColumnDef } from "@tanstack/react-table";
import {
  AlertCircle,
  Calendar,
  FileText,
  Pencil,
  Plus,
  RefreshCw,
  ShieldCheck,
  Users,
  Wallet,
  X,
} from "lucide-react";
import { useMemo, useRef, useState } from "react";
import { useForm } from "react-hook-form";
import { z } from "zod";
import {
  HrBalancesAdminPanel,
  HrCalendarsAdminPanel,
  HrPoliciesAdminPanel,
} from "../components/hr/HrAdminPanels";
import { ResponsiveDataTable } from "../components/ui/DataTable";
import { ErrorAlert, LoadingSkeleton, StatusBadge } from "../components/ui/Feedback";
import { useToast } from "../components/ui/Toast";
import { useAuth } from "../context/AuthContext";
import { ApiError } from "../lib/apiClient";
import { getDepartmentById } from "../lib/approvalsApi";
import {
  EMPLOYMENT_STATUS_LABEL,
  EMPLOYMENT_STATUS_TONE,
  formatDateTr,
  formatRoleLabel,
  shortUuid,
} from "../lib/formatters";
import {
  createEmployeeProfile,
  listHrEmployees,
  listWorkCalendars,
  updateEmployeeProfile,
} from "../lib/hrApi";
import type { EmployeeProfileRead, EmploymentStatus } from "../types/api";

type HrTab = "employees" | "balances" | "policies" | "calendars";

const createProfileSchema = z.object({
  user_id: z.string().trim().min(8, "Geçerli kullanıcı UUID zorunludur."),
  employee_number: z.string().trim().min(2, "Sicil numarası en az 2 karakter olmalıdır."),
  job_title: z.string().trim().min(2, "Ünvan en az 2 karakter olmalıdır."),
  calendar_code: z.string().trim().min(2, "İş takvimi kodu zorunludur."),
  manager_user_id: z.string().optional(),
  employment_status: z.enum(["ACTIVE", "ON_LEAVE", "SUSPENDED", "TERMINATED"]),
  hire_date: z.string().min(1, "İşe giriş tarihi zorunludur."),
});

const editProfileSchema = z.object({
  job_title: z.string().trim().min(2, "Ünvan en az 2 karakter olmalıdır."),
  calendar_code: z.string().trim().min(2, "İş takvimi kodu zorunludur."),
  employment_status: z.enum(["ACTIVE", "ON_LEAVE", "SUSPENDED", "TERMINATED"]),
  manager_user_id: z.string().optional(),
  reason: z.string().trim().min(3, "Güncelleme gerekçesi en az 3 karakter olmalıdır."),
});

type CreateProfileValues = z.infer<typeof createProfileSchema>;
type EditProfileValues = z.infer<typeof editProfileSchema>;

export function HrManagementPage() {
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const { pushToast } = useToast();

  const isHrOfficer = user?.role === "hr_officer";
  const [activeTab, setActiveTab] = useState<HrTab>("employees");
  const [statusFilter, setStatusFilter] = useState<EmploymentStatus | "">("");
  const [pageOffset, setPageOffset] = useState(0);
  const pageLimit = 25;

  const [selectedEmployee, setSelectedEmployee] = useState<EmployeeProfileRead | null>(null);
  const [createOpen, setCreateOpen] = useState(false);
  const [editOpen, setEditOpen] = useState(false);
  const [profileConflict, setProfileConflict] = useState(false);

  const inFlightRef = useRef(false);

  const employeesQuery = useQuery({
    queryKey: ["hr", "employees", statusFilter, pageOffset],
    queryFn: () =>
      listHrEmployees({
        employmentStatus: statusFilter,
        limit: pageLimit,
        offset: pageOffset,
      }),
    enabled: Boolean(user),
  });

  // Safe own-department lookup (authorized for both department_manager and hr_officer for own dept)
  const ownDeptQuery = useQuery({
    queryKey: ["department", user?.department_id],
    queryFn: () => getDepartmentById(user!.department_id),
    enabled: Boolean(user?.department_id),
    staleTime: 60_000,
  });

  const calendarsQuery = useQuery({
    queryKey: ["hr", "work-calendars", "active"],
    queryFn: () => listWorkCalendars(false),
    enabled: isHrOfficer,
    staleTime: 60_000,
  });

  const createForm = useForm<CreateProfileValues>({
    resolver: zodResolver(createProfileSchema),
    defaultValues: {
      user_id: "",
      employee_number: "",
      job_title: "",
      calendar_code: "TR_STD",
      manager_user_id: "",
      employment_status: "ACTIVE",
      hire_date: new Date().toISOString().slice(0, 10),
    },
  });

  const editForm = useForm<EditProfileValues>({
    resolver: zodResolver(editProfileSchema),
    defaultValues: {
      job_title: "",
      calendar_code: "TR_STD",
      employment_status: "ACTIVE",
      manager_user_id: "",
      reason: "",
    },
  });

  const createProfileMutation = useMutation({
    mutationFn: (values: CreateProfileValues) =>
      createEmployeeProfile({
        user_id: values.user_id.trim(),
        employee_number: values.employee_number.trim().toUpperCase(),
        job_title: values.job_title.trim(),
        calendar_code: values.calendar_code.trim().toUpperCase(),
        manager_user_id: values.manager_user_id?.trim() || null,
        employment_status: values.employment_status,
        hire_date: values.hire_date,
      }),
    onSuccess: async (created) => {
      setCreateOpen(false);
      createForm.reset();
      pushToast("success", `${created.full_name} için personel profili oluşturuldu.`);
      await queryClient.invalidateQueries({ queryKey: ["hr", "employees"] });
    },
    onSettled: () => {
      inFlightRef.current = false;
    },
  });

  const updateProfileMutation = useMutation({
    mutationFn: (args: { target: EmployeeProfileRead; values: EditProfileValues }) =>
      updateEmployeeProfile(args.target.user_id, {
        expected_version: args.target.version,
        job_title: args.values.job_title.trim(),
        calendar_code: args.values.calendar_code.trim().toUpperCase(),
        employment_status: args.values.employment_status,
        manager_user_id: args.values.manager_user_id?.trim() || null,
        clear_manager: !args.values.manager_user_id?.trim(),
        reason: args.values.reason.trim(),
      }),
    onSuccess: async (updated) => {
      setEditOpen(false);
      setProfileConflict(false);
      setSelectedEmployee(updated);
      pushToast("success", `${updated.full_name} profili güncellendi (v${updated.version}).`);
      await queryClient.invalidateQueries({ queryKey: ["hr", "employees"] });
    },
    onError: (err) => {
      if (err instanceof ApiError && err.status === 409 && err.code === "VERSION_CONFLICT") {
        setProfileConflict(true);
      }
    },
    onSettled: () => {
      inFlightRef.current = false;
    },
  });

  function formatDeptLabel(deptId: string): string {
    if (ownDeptQuery.data && ownDeptQuery.data.id === deptId) {
      return `${ownDeptQuery.data.name} (${ownDeptQuery.data.code})`;
    }
    return shortUuid(deptId);
  }

  const columns = useMemo<ColumnDef<EmployeeProfileRead, unknown>[]>(
    () => [
      {
        accessorKey: "full_name",
        header: "Çalışan",
        cell: ({ row }) => {
          const emp = row.original;
          return (
            <div>
              <p className="font-semibold text-slate-900">{emp.full_name}</p>
              <p className="text-xs text-slate-500">{emp.email}</p>
            </div>
          );
        },
      },
      {
        accessorKey: "employee_number",
        header: "Sicil & Ünvan",
        cell: ({ row }) => (
          <div className="text-xs">
            <p className="font-mono font-medium text-slate-800">{row.original.employee_number}</p>
            <p className="text-slate-600">{row.original.job_title}</p>
          </div>
        ),
      },
      {
        accessorKey: "department_id",
        header: "Departman & Rol",
        cell: ({ row }) => (
          <div className="text-xs">
            <p className="font-medium text-slate-900">
              {formatDeptLabel(row.original.department_id)}
            </p>
            <p className="text-slate-500">{formatRoleLabel(row.original.role)}</p>
          </div>
        ),
      },
      {
        accessorKey: "employment_status",
        header: "Durum",
        cell: ({ row }) => (
          <StatusBadge
            label={
              EMPLOYMENT_STATUS_LABEL[row.original.employment_status] ??
              row.original.employment_status
            }
            tone={EMPLOYMENT_STATUS_TONE[row.original.employment_status] ?? "neutral"}
          />
        ),
      },
      {
        accessorKey: "calendar_code",
        header: "Takvim",
        cell: ({ row }) => (
          <span className="font-mono text-xs text-slate-700">{row.original.calendar_code}</span>
        ),
      },
      {
        id: "actions",
        header: "Detay",
        enableSorting: false,
        cell: ({ row }) => (
          <button
            type="button"
            onClick={() => {
              setSelectedEmployee(row.original);
              setEditOpen(false);
              setProfileConflict(false);
            }}
            className="inline-flex min-h-[36px] items-center rounded-md border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-blue-800 hover:bg-blue-50"
          >
            İncele
          </button>
        ),
      },
    ],
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [ownDeptQuery.data]
  );

  if (!user) return null;

  return (
    <div className="space-y-5">
      {/* Header & Role-Aware Tabs */}
      <section className="rounded-lg border border-slate-200 bg-white p-4 sm:p-5">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <h2 className="text-lg font-semibold text-slate-900">İnsan Kaynakları</h2>
            <p className="mt-0.5 text-sm text-slate-600">
              {isHrOfficer
                ? "Personel profilleri, izin bakiyeleri, sürümlü izin politikaları ve iş takvimleri yönetimi."
                : "Yetki kapsamınızdaki departman ve doğrudan bağlı ekip çalışanlarınızın profil listesi."}
            </p>
          </div>
          {isHrOfficer ? (
            <StatusBadge label="İK Yönetici Yetkisi" tone="info" />
          ) : (
            <StatusBadge label="Departman Yönetici Kapsamı" tone="neutral" />
          )}
        </div>

        <div
          role="tablist"
          aria-label="İnsan kaynakları sekmeleri"
          className="mt-4 flex flex-wrap gap-2 border-t border-slate-200 pt-4"
        >
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "employees"}
            onClick={() => setActiveTab("employees")}
            className={`inline-flex min-h-[44px] items-center gap-2 rounded-md px-4 py-2 text-sm font-medium ${
              activeTab === "employees"
                ? "bg-blue-800 text-white"
                : "border border-slate-300 bg-white text-slate-700 hover:bg-slate-50"
            }`}
          >
            <Users className="h-4 w-4" aria-hidden="true" />
            Personel Listesi
          </button>

          {isHrOfficer ? (
            <>
              <button
                type="button"
                role="tab"
                aria-selected={activeTab === "balances"}
                onClick={() => setActiveTab("balances")}
                className={`inline-flex min-h-[44px] items-center gap-2 rounded-md px-4 py-2 text-sm font-medium ${
                  activeTab === "balances"
                    ? "bg-blue-800 text-white"
                    : "border border-slate-300 bg-white text-slate-700 hover:bg-slate-50"
                }`}
              >
                <Wallet className="h-4 w-4" aria-hidden="true" />
                Bakiyeler & Tahakkuk
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={activeTab === "policies"}
                onClick={() => setActiveTab("policies")}
                className={`inline-flex min-h-[44px] items-center gap-2 rounded-md px-4 py-2 text-sm font-medium ${
                  activeTab === "policies"
                    ? "bg-blue-800 text-white"
                    : "border border-slate-300 bg-white text-slate-700 hover:bg-slate-50"
                }`}
              >
                <FileText className="h-4 w-4" aria-hidden="true" />
                İzin Türleri & Politikalar
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={activeTab === "calendars"}
                onClick={() => setActiveTab("calendars")}
                className={`inline-flex min-h-[44px] items-center gap-2 rounded-md px-4 py-2 text-sm font-medium ${
                  activeTab === "calendars"
                    ? "bg-blue-800 text-white"
                    : "border border-slate-300 bg-white text-slate-700 hover:bg-slate-50"
                }`}
              >
                <Calendar className="h-4 w-4" aria-hidden="true" />
                Takvimler & Tatiller
              </button>
            </>
          ) : null}
        </div>
      </section>

      {/* TAB 1: EMPLOYEES DIRECTORY & PROFILE DETAIL */}
      {activeTab === "employees" ? (
        <div className="space-y-5">
          <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-slate-200 bg-white p-4">
            <label className="flex items-center gap-2 text-xs font-medium text-slate-700">
              <span>Çalışma Durumu:</span>
              <select
                aria-label="Çalışma durumu filtresi"
                value={statusFilter}
                onChange={(e) => {
                  setStatusFilter(e.target.value as EmploymentStatus | "");
                  setPageOffset(0);
                }}
                className="min-h-[44px] rounded-md border border-slate-300 bg-white px-3 py-1.5 text-sm text-slate-900"
              >
                <option value="">Tümü</option>
                <option value="ACTIVE">Aktif</option>
                <option value="ON_LEAVE">İzinde</option>
                <option value="SUSPENDED">Askıda</option>
                <option value="TERMINATED">Ayrılmış</option>
              </select>
            </label>

            <div className="flex flex-wrap gap-2">
              <button
                type="button"
                onClick={() => void employeesQuery.refetch()}
                className="inline-flex min-h-[44px] items-center gap-2 rounded-md border border-slate-300 bg-white px-3.5 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50"
              >
                <RefreshCw className="h-4 w-4" aria-hidden="true" />
                Yenile
              </button>
              {isHrOfficer ? (
                <button
                  type="button"
                  onClick={() => {
                    createProfileMutation.reset();
                    setCreateOpen(true);
                  }}
                  className="inline-flex min-h-[44px] items-center gap-2 rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900"
                >
                  <Plus className="h-4 w-4" aria-hidden="true" />
                  Yeni Personel Profili
                </button>
              ) : null}
            </div>
          </div>

          {employeesQuery.isLoading ? (
            <LoadingSkeleton rows={5} label="Personel listesi yükleniyor..." />
          ) : employeesQuery.isError ? (
            <ErrorAlert
              error={employeesQuery.error}
              title="Personel listesi yüklenemedi"
              onRetry={() => void employeesQuery.refetch()}
            />
          ) : (
            <>
              <ResponsiveDataTable
                data={employeesQuery.data ?? []}
                columns={columns}
                searchPlaceholder="Ad, e-posta, sicil no veya ünvan ara..."
                emptyTitle="Listelenecek personel profili bulunmuyor"
                emptyDescription="Yetki kapsamınızda kayıtlı personel profili bulunmamaktadır."
                getRowId={(r) => r.id}
                renderMobileCard={(emp) => (
                  <div className="space-y-2">
                    <div className="flex items-start justify-between gap-2">
                      <div>
                        <p className="text-sm font-semibold text-slate-900">{emp.full_name}</p>
                        <p className="text-xs text-slate-500">{emp.email}</p>
                      </div>
                      <StatusBadge
                        label={EMPLOYMENT_STATUS_LABEL[emp.employment_status]}
                        tone={EMPLOYMENT_STATUS_TONE[emp.employment_status]}
                      />
                    </div>
                    <p className="text-xs text-slate-700">
                      {emp.employee_number} · {emp.job_title} · {formatDeptLabel(emp.department_id)}
                    </p>
                    <button
                      type="button"
                      onClick={() => {
                        setSelectedEmployee(emp);
                        setEditOpen(false);
                      }}
                      className="inline-flex min-h-[44px] w-full items-center justify-center rounded-md border border-slate-200 bg-slate-50 px-3 py-2 text-sm font-medium text-blue-900"
                    >
                      Profil Detayını İncele
                    </button>
                  </div>
                )}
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
                  Kayıt: {pageOffset + 1} – {pageOffset + (employeesQuery.data?.length ?? 0)}
                </span>
                <button
                  type="button"
                  disabled={(employeesQuery.data?.length ?? 0) < pageLimit}
                  onClick={() => setPageOffset((o) => o + pageLimit)}
                  className="inline-flex min-h-[44px] items-center rounded-md border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 disabled:opacity-40"
                >
                  Sonraki Sayfa
                </button>
              </div>
            </>
          )}

          {/* Selected Employee Profile Detail Card */}
          {selectedEmployee ? (
            <section
              aria-label="Seçili çalışan profili"
              className="rounded-lg border border-blue-200 bg-white p-5"
            >
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <div className="flex flex-wrap items-center gap-2">
                    <h3 className="text-base font-semibold text-slate-900">
                      {selectedEmployee.full_name}
                    </h3>
                    <StatusBadge
                      label={EMPLOYMENT_STATUS_LABEL[selectedEmployee.employment_status]}
                      tone={EMPLOYMENT_STATUS_TONE[selectedEmployee.employment_status]}
                    />
                    {selectedEmployee.is_restricted_view ? (
                      <StatusBadge label="Kısıtlı Yönetici Görünümü" tone="warning" />
                    ) : null}
                  </div>
                  <p className="mt-0.5 text-sm text-slate-600">
                    {selectedEmployee.email} · {selectedEmployee.job_title}
                  </p>
                </div>

                <div className="flex items-center gap-2">
                  {isHrOfficer ? (
                    <button
                      type="button"
                      onClick={() => {
                        setProfileConflict(false);
                        editForm.reset({
                          job_title: selectedEmployee.job_title,
                          calendar_code: selectedEmployee.calendar_code,
                          employment_status: selectedEmployee.employment_status,
                          manager_user_id: selectedEmployee.manager_user_id ?? "",
                          reason: "",
                        });
                        setEditOpen((v) => !v);
                      }}
                      className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md border border-blue-300 bg-blue-50 px-3 py-2 text-xs font-semibold text-blue-900"
                    >
                      <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
                      Profili Düzenle
                    </button>
                  ) : null}
                  <button
                    type="button"
                    aria-label="Detayı kapat"
                    onClick={() => setSelectedEmployee(null)}
                    className="flex min-h-[44px] min-w-[44px] items-center justify-center rounded-md text-slate-500 hover:bg-slate-100"
                  >
                    <X className="h-5 w-5" aria-hidden="true" />
                  </button>
                </div>
              </div>

              <dl className="mt-4 grid grid-cols-1 gap-4 border-t border-slate-200 pt-4 text-sm sm:grid-cols-2 lg:grid-cols-4">
                <div>
                  <dt className="text-xs font-medium text-slate-500 uppercase">Sicil No</dt>
                  <dd className="mt-1 font-mono text-slate-900">{selectedEmployee.employee_number}</dd>
                </div>
                <div>
                  <dt className="text-xs font-medium text-slate-500 uppercase">Departman</dt>
                  <dd className="mt-1 text-slate-900">
                    {formatDeptLabel(selectedEmployee.department_id)}
                  </dd>
                </div>
                <div>
                  <dt className="text-xs font-medium text-slate-500 uppercase">İş Takvimi</dt>
                  <dd className="mt-1 font-mono text-slate-900">{selectedEmployee.calendar_code}</dd>
                </div>
                <div>
                  <dt className="text-xs font-medium text-slate-500 uppercase">Rol / Sürüm</dt>
                  <dd className="mt-1 text-slate-900">
                    {formatRoleLabel(selectedEmployee.role)} (v{selectedEmployee.version})
                  </dd>
                </div>
                {!selectedEmployee.is_restricted_view ? (
                  <>
                    <div>
                      <dt className="text-xs font-medium text-slate-500 uppercase">İşe Giriş</dt>
                      <dd className="mt-1 text-slate-900 tabular-nums">
                        {formatDateTr(selectedEmployee.hire_date)}
                      </dd>
                    </div>
                    <div>
                      <dt className="text-xs font-medium text-slate-500 uppercase">İşten Ayrılış</dt>
                      <dd className="mt-1 text-slate-900 tabular-nums">
                        {formatDateTr(selectedEmployee.termination_date)}
                      </dd>
                    </div>
                  </>
                ) : (
                  <div className="sm:col-span-2">
                    <p className="flex items-center gap-1.5 text-xs text-amber-900">
                      <ShieldCheck className="h-4 w-4 shrink-0" aria-hidden="true" />
                      İşe giriş/ayrılış tarihleri gizlilik ilkesi gereği yalnızca İK Uzmanı ve profil
                      sahibine gösterilir.
                    </p>
                  </div>
                )}
              </dl>

              {profileConflict ? (
                <div role="alert" className="mt-4 rounded-lg border border-orange-300 bg-orange-50 p-3 text-xs text-orange-950">
                  <p className="font-semibold">Profil Sürüm Çakışması (409 VERSION_CONFLICT)</p>
                  <button
                    type="button"
                    onClick={() => {
                      setProfileConflict(false);
                      setEditOpen(false);
                      void employeesQuery.refetch();
                    }}
                    className="mt-2 inline-flex min-h-[44px] items-center rounded-md border border-orange-400 bg-white px-3 py-1.5 font-semibold"
                  >
                    Güncel Veriyi Yeniden Yükle
                  </button>
                </div>
              ) : null}

              {updateProfileMutation.isError && !profileConflict ? (
                <div className="mt-4">
                  <ErrorAlert error={updateProfileMutation.error} title="Profil güncellenemedi" />
                </div>
              ) : null}

              {isHrOfficer && editOpen ? (
                <form
                  onSubmit={editForm.handleSubmit((values) => {
                    if (inFlightRef.current || updateProfileMutation.isPending) return;
                    inFlightRef.current = true;
                    updateProfileMutation.mutate({ target: selectedEmployee, values });
                  })}
                  className="mt-4 space-y-3 border-t border-slate-200 pt-4"
                  noValidate
                >
                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                    <div>
                      <label htmlFor="edit-job" className="mb-1 block text-xs font-medium text-slate-700">
                        Ünvan
                      </label>
                      <input
                        id="edit-job"
                        type="text"
                        {...editForm.register("job_title")}
                        className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
                      />
                    </div>
                    <div>
                      <label htmlFor="edit-cal" className="mb-1 block text-xs font-medium text-slate-700">
                        Takvim Kodu
                      </label>
                      <input
                        id="edit-cal"
                        type="text"
                        {...editForm.register("calendar_code")}
                        className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
                      />
                    </div>
                    <div>
                      <label htmlFor="edit-emp-st" className="mb-1 block text-xs font-medium text-slate-700">
                        Çalışma Durumu
                      </label>
                      <select
                        id="edit-emp-st"
                        {...editForm.register("employment_status")}
                        className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm"
                      >
                        <option value="ACTIVE">Aktif</option>
                        <option value="ON_LEAVE">İzinde</option>
                        <option value="SUSPENDED">Askıda</option>
                        <option value="TERMINATED">Ayrılmış</option>
                      </select>
                    </div>
                  </div>
                  <div>
                    <label htmlFor="edit-emp-reason" className="mb-1 block text-xs font-medium text-slate-700">
                      Güncelleme Gerekçesi (En az 3 karakter)
                    </label>
                    <input
                      id="edit-emp-reason"
                      type="text"
                      {...editForm.register("reason")}
                      className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
                    />
                  </div>
                  <button
                    type="submit"
                    disabled={updateProfileMutation.isPending}
                    className="inline-flex min-h-[44px] items-center rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
                  >
                    {updateProfileMutation.isPending ? "Kaydediliyor..." : "Profili Güncelle"}
                  </button>
                </form>
              ) : null}
            </section>
          ) : null}
        </div>
      ) : null}

      {/* HR OFFICER ONLY ADMIN TABS */}
      {isHrOfficer && activeTab === "balances" ? (
        <HrBalancesAdminPanel employees={employeesQuery.data ?? []} />
      ) : null}
      {isHrOfficer && activeTab === "policies" ? <HrPoliciesAdminPanel /> : null}
      {isHrOfficer && activeTab === "calendars" ? <HrCalendarsAdminPanel /> : null}

      {/* Create Employee Profile Modal (hr_officer only) */}
      {isHrOfficer && createOpen ? (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4"
          role="dialog"
          aria-modal="true"
          aria-labelledby="create-emp-title"
        >
          <div className="fixed inset-0" onClick={() => setCreateOpen(false)} aria-hidden="true" />
          <div className="relative z-10 max-h-[90vh] w-full max-w-lg overflow-y-auto rounded-xl border border-slate-200 bg-white p-5 shadow-xl">
            <div className="flex items-center justify-between border-b border-slate-200 pb-3">
              <h3 id="create-emp-title" className="text-base font-semibold text-slate-900">
                Yeni Personel Profili Oluştur
              </h3>
              <button
                type="button"
                aria-label="Kapat"
                onClick={() => setCreateOpen(false)}
                className="flex min-h-[44px] min-w-[44px] items-center justify-center rounded-md text-slate-500 hover:bg-slate-100"
              >
                <X className="h-5 w-5" aria-hidden="true" />
              </button>
            </div>

            {createProfileMutation.isError ? (
              <div className="mt-3">
                <ErrorAlert error={createProfileMutation.error} title="Profil oluşturulamadı" />
              </div>
            ) : null}

            <form
              onSubmit={createForm.handleSubmit((values) => {
                if (inFlightRef.current || createProfileMutation.isPending) return;
                inFlightRef.current = true;
                createProfileMutation.mutate(values);
              })}
              className="mt-4 space-y-3"
              noValidate
            >
              <div>
                <label htmlFor="new-emp-uid" className="mb-1 block text-xs font-medium text-slate-700">
                  Kullanıcı UUID <span className="text-rose-600">*</span>
                </label>
                <input
                  id="new-emp-uid"
                  type="text"
                  {...createForm.register("user_id")}
                  className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 font-mono text-xs"
                />
                {createForm.formState.errors.user_id ? (
                  <p className="mt-1 flex items-center gap-1 text-xs text-rose-700">
                    <AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />
                    {createForm.formState.errors.user_id.message}
                  </p>
                ) : null}
              </div>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div>
                  <label htmlFor="new-emp-no" className="mb-1 block text-xs font-medium text-slate-700">
                    Sicil No
                  </label>
                  <input
                    id="new-emp-no"
                    type="text"
                    {...createForm.register("employee_number")}
                    placeholder="EMP-1001"
                    className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
                  />
                </div>
                <div>
                  <label htmlFor="new-emp-title" className="mb-1 block text-xs font-medium text-slate-700">
                    Ünvan
                  </label>
                  <input
                    id="new-emp-title"
                    type="text"
                    {...createForm.register("job_title")}
                    className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
                  />
                </div>
              </div>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div>
                  <label htmlFor="new-emp-cal" className="mb-1 block text-xs font-medium text-slate-700">
                    İş Takvimi
                  </label>
                  {(calendarsQuery.data?.length ?? 0) > 0 ? (
                    <select
                      id="new-emp-cal"
                      {...createForm.register("calendar_code")}
                      className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm"
                    >
                      {calendarsQuery.data?.map((c) => (
                        <option key={c.code} value={c.code}>
                          {c.name} ({c.code})
                        </option>
                      ))}
                    </select>
                  ) : (
                    <input
                      id="new-emp-cal"
                      type="text"
                      {...createForm.register("calendar_code")}
                      className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
                    />
                  )}
                </div>
                <div>
                  <label htmlFor="new-emp-hire" className="mb-1 block text-xs font-medium text-slate-700">
                    İşe Giriş Tarihi
                  </label>
                  <input
                    id="new-emp-hire"
                    type="date"
                    {...createForm.register("hire_date")}
                    className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
                  />
                </div>
              </div>

              <button
                type="submit"
                disabled={createProfileMutation.isPending}
                className="inline-flex min-h-[44px] w-full items-center justify-center rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
              >
                {createProfileMutation.isPending ? "Oluşturuluyor..." : "Profili Kaydet"}
              </button>
            </form>
          </div>
        </div>
      ) : null}
    </div>
  );
}
