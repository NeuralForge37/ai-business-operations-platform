/**
 * Role-scoped Overview dashboard displaying ONLY real data from verified /api/v1 endpoints.
 * Strictly zero fabricated KPIs, charts, or mock company numbers.
 */

import { useQuery } from "@tanstack/react-query";
import type { ColumnDef } from "@tanstack/react-table";
import {
  Bell,
  Building2,
  CalendarDays,
  CheckCircle2,
  ListChecks,
  ShieldCheck,
  ShoppingCart,
  Users,
} from "lucide-react";
import { useMemo, type ReactNode } from "react";
import { useNotificationsQuery } from "../components/NotificationsDrawer";
import { ResponsiveDataTable } from "../components/ui/DataTable";
import {
  EmptyState,
  ErrorAlert,
  LoadingSkeleton,
  StatusBadge,
  type BadgeTone,
} from "../components/ui/Feedback";
import { useAuth } from "../context/AuthContext";
import {
  fetchAuditLogsSummary,
  fetchBudgets,
  fetchDepartmentsList,
  fetchEmployeeProfiles,
  fetchMyLeaveBalances,
  fetchMyLeaveRequests,
  fetchMyTasks,
  fetchPendingLeaveApprovals,
  fetchPendingProcurementApprovals,
  fetchPurchaseRequests,
  fetchUsersList,
} from "../lib/authApi";
import { ROLE_LABELS_TR } from "../lib/navigation";
import type { OperationalTaskRead, TaskStatus } from "../types/api";

function MetricCard({
  label,
  value,
  sublabel,
  icon,
  loading,
}: {
  label: string;
  value: string | number;
  sublabel: string;
  icon: ReactNode;
  loading?: boolean;
}) {
  return (
    <div className="rounded-lg border border-slate-200 bg-white p-4">
      <div className="flex items-start justify-between gap-2">
        <p className="text-xs font-medium tracking-wide text-slate-600 uppercase">
          {label}
        </p>
        <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md bg-slate-100 text-blue-800">
          {icon}
        </div>
      </div>
      {loading ? (
        <div className="mt-3 h-7 w-16 animate-pulse rounded bg-slate-200" />
      ) : (
        <p className="mt-2 text-2xl font-semibold text-slate-900 tabular-nums">
          {value}
        </p>
      )}
      <p className="mt-1 text-xs text-slate-500">{sublabel}</p>
    </div>
  );
}

const TASK_STATUS_TONE: Record<TaskStatus, BadgeTone> = {
  OPEN: "info",
  IN_PROGRESS: "warning",
  BLOCKED: "danger",
  COMPLETED: "success",
  CANCELLED: "neutral",
};

const TASK_STATUS_LABEL: Record<TaskStatus, string> = {
  OPEN: "Açık",
  IN_PROGRESS: "İşlemde",
  BLOCKED: "Engelli",
  COMPLETED: "Tamamlandı",
  CANCELLED: "İptal",
};

const TASK_TYPE_LABEL: Record<OperationalTaskRead["task_type"], string> = {
  OPERATIONAL_TASK: "Operasyonel Görev",
  PROCUREMENT_APPROVAL: "Satın Alma Onayı",
  LEAVE_APPROVAL: "İzin Onayı",
};

export function OverviewPage() {
  const { user } = useAuth();
  if (!user) return null;

  const role = user.role;
  const isAdmin = role === "system_admin";
  const isHr = role === "hr_officer";
  const canSeeTasks = !isAdmin;
  const canSeeProcurementApprovals =
    role === "department_manager" ||
    role === "procurement_officer" ||
    role === "finance_officer";
  const canSeeLeaveApprovals =
    role === "department_manager" || role === "hr_officer";
  const canSeeOwnLeave = !isAdmin;
  const canSeePurchaseRequests = !isAdmin && !isHr;
  const canSeeBudgets =
    role === "department_manager" ||
    role === "procurement_officer" ||
    role === "finance_officer" ||
    role === "system_admin";
  const canSeeAudit = role === "finance_officer" || role === "system_admin";

  const notificationsQ = useNotificationsQuery(true);
  const tasksQ = useQuery({
    queryKey: ["overview", "tasks"],
    queryFn: () => fetchMyTasks(50),
    enabled: canSeeTasks,
  });
  const procApprovalsQ = useQuery({
    queryKey: ["overview", "approvals-procurement"],
    queryFn: () => fetchPendingProcurementApprovals(50),
    enabled: canSeeProcurementApprovals,
  });
  const leaveApprovalsQ = useQuery({
    queryKey: ["overview", "approvals-leave"],
    queryFn: () => fetchPendingLeaveApprovals(50),
    enabled: canSeeLeaveApprovals,
  });
  const balancesQ = useQuery({
    queryKey: ["overview", "leave-balances-me"],
    queryFn: fetchMyLeaveBalances,
    enabled: canSeeOwnLeave,
  });
  const myLeavesQ = useQuery({
    queryKey: ["overview", "leave-requests-me"],
    queryFn: () => fetchMyLeaveRequests(20),
    enabled: canSeeOwnLeave,
  });
  const hrEmployeesQ = useQuery({
    queryKey: ["overview", "hr-employees"],
    queryFn: () => fetchEmployeeProfiles(50),
    enabled: isHr,
  });
  const requestsQ = useQuery({
    queryKey: ["overview", "purchase-requests"],
    queryFn: fetchPurchaseRequests,
    enabled: canSeePurchaseRequests,
  });
  const budgetsQ = useQuery({
    queryKey: ["overview", "budgets"],
    queryFn: fetchBudgets,
    enabled: canSeeBudgets,
  });
  const auditQ = useQuery({
    queryKey: ["overview", "audit-logs"],
    queryFn: () => fetchAuditLogsSummary(10),
    enabled: canSeeAudit,
  });
  const usersQ = useQuery({
    queryKey: ["overview", "users"],
    queryFn: fetchUsersList,
    enabled: isAdmin,
  });
  const deptsQ = useQuery({
    queryKey: ["overview", "departments"],
    queryFn: fetchDepartmentsList,
    enabled: isAdmin,
  });

  const unreadNotifications =
    notificationsQ.data?.filter((n) => !n.is_read).length ?? 0;
  const openTasks =
    tasksQ.data?.filter(
      (t) =>
        t.status === "OPEN" ||
        t.status === "IN_PROGRESS" ||
        t.status === "BLOCKED"
    ) ?? [];
  const totalPendingApprovals =
    (procApprovalsQ.data?.length ?? 0) + (leaveApprovalsQ.data?.length ?? 0);

  const currentYear = new Date().getFullYear();
  const totalAvailableLeaveDays = useMemo(() => {
    const rows = balancesQ.data ?? [];
    const filtered = rows.filter((b) => b.accrual_year === currentYear);
    const list = filtered.length > 0 ? filtered : rows;
    if (list.length === 0) return null;
    const cents = list.reduce((acc, row) => {
      const parsed = Math.round(Number(row.available_days) * 100);
      return Number.isFinite(parsed) ? acc + parsed : acc;
    }, 0);
    return (cents / 100).toFixed(2);
  }, [balancesQ.data, currentYear]);

  const taskColumns = useMemo<ColumnDef<OperationalTaskRead, unknown>[]>(
    () => [
      {
        accessorKey: "title",
        header: "Görev Başlığı",
        cell: (info) => (
          <span className="font-medium text-slate-900">
            {String(info.getValue())}
          </span>
        ),
      },
      {
        accessorKey: "task_type",
        header: "Tür",
        cell: (info) => {
          const val = info.getValue() as OperationalTaskRead["task_type"];
          return <StatusBadge label={TASK_TYPE_LABEL[val] ?? val} tone="neutral" />;
        },
      },
      {
        accessorKey: "status",
        header: "Durum",
        cell: (info) => {
          const val = info.getValue() as TaskStatus;
          return (
            <StatusBadge
              label={TASK_STATUS_LABEL[val] ?? val}
              tone={TASK_STATUS_TONE[val] ?? "neutral"}
            />
          );
        },
      },
      {
        accessorKey: "priority",
        header: "Öncelik",
        cell: (info) => (
          <span className="text-xs font-medium text-slate-700">
            {String(info.getValue())}
          </span>
        ),
      },
    ],
    []
  );

  const firstVisibleError =
    tasksQ.error ??
    procApprovalsQ.error ??
    leaveApprovalsQ.error ??
    balancesQ.error ??
    myLeavesQ.error ??
    hrEmployeesQ.error ??
    requestsQ.error ??
    budgetsQ.error ??
    auditQ.error ??
    usersQ.error ??
    deptsQ.error ??
    notificationsQ.error ??
    null;

  return (
    <div className="space-y-6">
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <h2 className="text-lg font-semibold text-slate-900">
              Hoş geldiniz, {user.full_name}
            </h2>
            <p className="mt-0.5 text-sm text-slate-600">
              Rolünüz: <strong className="text-slate-800">{ROLE_LABELS_TR[role]}</strong> —
              yalnızca yetkili olduğunuz gerçek veriler gösterilmektedir.
            </p>
          </div>
          <StatusBadge label={ROLE_LABELS_TR[role]} tone="info" />
        </div>
      </section>

      {firstVisibleError ? (
        <ErrorAlert
          error={firstVisibleError}
          title="Bazı özet verileri alınamadı"
        />
      ) : null}

      {/* Real Role-Scoped KPI Cards */}
      <section aria-label="Özet göstergeler">
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
          <MetricCard
            label="Okunmamış Bildirim"
            value={unreadNotifications}
            sublabel="Gerçek zamanlı gelen kutusu"
            icon={<Bell className="h-4 w-4" aria-hidden="true" />}
            loading={notificationsQ.isLoading}
          />

          {canSeeTasks ? (
            <MetricCard
              label="Aktif Görevlerim"
              value={openTasks.length}
              sublabel={`Toplam listelenen: ${tasksQ.data?.length ?? 0}`}
              icon={<ListChecks className="h-4 w-4" aria-hidden="true" />}
              loading={tasksQ.isLoading}
            />
          ) : null}

          {canSeeProcurementApprovals || canSeeLeaveApprovals ? (
            <MetricCard
              label="Bekleyen Onaylar"
              value={totalPendingApprovals}
              sublabel={
                canSeeProcurementApprovals && canSeeLeaveApprovals
                  ? `Satın alma: ${procApprovalsQ.data?.length ?? 0} · İzin: ${leaveApprovalsQ.data?.length ?? 0}`
                  : canSeeLeaveApprovals
                    ? "Bekleyen İK izin onayları"
                    : "Bekleyen satın alma onayları"
              }
              icon={<CheckCircle2 className="h-4 w-4" aria-hidden="true" />}
              loading={procApprovalsQ.isLoading || leaveApprovalsQ.isLoading}
            />
          ) : null}

          {canSeeOwnLeave ? (
            <MetricCard
              label="Kullanılabilir İzin"
              value={totalAvailableLeaveDays !== null ? `${totalAvailableLeaveDays} gün` : "Tanımsız"}
              sublabel={`Kendi izin taleplerim: ${myLeavesQ.data?.length ?? 0}`}
              icon={<CalendarDays className="h-4 w-4" aria-hidden="true" />}
              loading={balancesQ.isLoading || myLeavesQ.isLoading}
            />
          ) : null}

          {isHr ? (
            <MetricCard
              label="Kayıtlı Personel Profili"
              value={hrEmployeesQ.data?.length ?? 0}
              sublabel="HR kapsamında listelenen profiller"
              icon={<Users className="h-4 w-4" aria-hidden="true" />}
              loading={hrEmployeesQ.isLoading}
            />
          ) : null}

          {canSeePurchaseRequests ? (
            <MetricCard
              label="Satın Alma Talepleri"
              value={requestsQ.data?.length ?? 0}
              sublabel="Yetki kapsamındaki toplam talep"
              icon={<ShoppingCart className="h-4 w-4" aria-hidden="true" />}
              loading={requestsQ.isLoading}
            />
          ) : null}

          {canSeeBudgets ? (
            <MetricCard
              label="Departman Bütçeleri"
              value={budgetsQ.data?.length ?? 0}
              sublabel="Erişilebilir bütçe dönemi kaydı"
              icon={<Building2 className="h-4 w-4" aria-hidden="true" />}
              loading={budgetsQ.isLoading}
            />
          ) : null}

          {isAdmin ? (
            <>
              <MetricCard
                label="Kayıtlı Kullanıcılar"
                value={usersQ.data?.length ?? 0}
                sublabel={`Aktif: ${usersQ.data?.filter((u) => u.is_active).length ?? 0}`}
                icon={<Users className="h-4 w-4" aria-hidden="true" />}
                loading={usersQ.isLoading}
              />
              <MetricCard
                label="Departmanlar"
                value={deptsQ.data?.length ?? 0}
                sublabel="Aktif organizasyon birimleri"
                icon={<Building2 className="h-4 w-4" aria-hidden="true" />}
                loading={deptsQ.isLoading}
              />
            </>
          ) : null}

          {canSeeAudit ? (
            <MetricCard
              label="Denetim Kayıtları"
              value={auditQ.data?.total ?? 0}
              sublabel="SHA-256 hash zinciri toplamı"
              icon={<ShieldCheck className="h-4 w-4" aria-hidden="true" />}
              loading={auditQ.isLoading}
            />
          ) : null}
        </div>
      </section>

      {/* Role-appropriate primary live table */}
      {canSeeTasks ? (
        <section className="space-y-3" aria-label="Aktif görev özeti">
          <div className="flex items-center justify-between">
            <h3 className="text-sm font-semibold text-slate-900">
              Son Görevler ve Onay Projeksiyonları
            </h3>
          </div>
          {tasksQ.isLoading ? (
            <LoadingSkeleton rows={4} label="Görevler yükleniyor..." />
          ) : tasksQ.isError ? (
            <ErrorAlert
              error={tasksQ.error}
              title="Görev listesi yüklenemedi"
              onRetry={() => void tasksQ.refetch()}
            />
          ) : (
            <ResponsiveDataTable
              data={tasksQ.data ?? []}
              columns={taskColumns}
              searchPlaceholder="Görevlerde ara..."
              emptyTitle="Aktif görev bulunmuyor"
              emptyDescription="Size veya ekibinize atanmış operasyonel görev ya da onay adımı oluştuğunda burada listelenecektir."
              getRowId={(row) => row.id}
              renderMobileCard={(task) => (
                <div className="space-y-2">
                  <div className="flex items-start justify-between gap-2">
                    <p className="text-sm font-semibold text-slate-900">{task.title}</p>
                    <StatusBadge
                      label={TASK_STATUS_LABEL[task.status] ?? task.status}
                      tone={TASK_STATUS_TONE[task.status] ?? "neutral"}
                    />
                  </div>
                  <div className="flex flex-wrap items-center gap-2 text-xs text-slate-600">
                    <StatusBadge
                      label={TASK_TYPE_LABEL[task.task_type] ?? task.task_type}
                      tone="neutral"
                    />
                    <span>Öncelik: {task.priority}</span>
                  </div>
                </div>
              )}
            />
          )}
        </section>
      ) : (
        <section className="space-y-3" aria-label="Son denetim kayıtları">
          <h3 className="text-sm font-semibold text-slate-900">
            Son Denetim Olayları (Sistem Yöneticisi Görünümü)
          </h3>
          {auditQ.isLoading ? (
            <LoadingSkeleton rows={4} label="Denetim kayıtları yükleniyor..." />
          ) : auditQ.isError ? (
            <ErrorAlert
              error={auditQ.error}
              title="Denetim kayıtları alınamadı"
              onRetry={() => void auditQ.refetch()}
            />
          ) : !auditQ.data || auditQ.data.items.length === 0 ? (
            <EmptyState
              title="Denetim kaydı bulunamadı"
              description="Sistem olayları kaydedildikçe burada özetlenecektir."
            />
          ) : (
            <div className="overflow-hidden rounded-lg border border-slate-200 bg-white">
              <ul className="divide-y divide-slate-200">
                {auditQ.data.items.map((item) => (
                  <li
                    key={item.id}
                    className="flex flex-col gap-1 px-4 py-3 text-sm sm:flex-row sm:items-center sm:justify-between"
                  >
                    <div className="min-w-0">
                      <span className="font-mono text-xs text-slate-500">
                        #{item.sequence_no}
                      </span>{" "}
                      <span className="font-medium text-slate-900">
                        {item.event_type}
                      </span>
                      <span className="ml-2 text-xs text-slate-500">
                        ({item.entity_type})
                      </span>
                    </div>
                    <StatusBadge label={item.event_category} tone="neutral" />
                  </li>
                ))}
              </ul>
            </div>
          )}
        </section>
      )}
    </div>
  );
}
