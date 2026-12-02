/**
 * Operational Tasks inbox (/tasks) connected strictly to GET /api/v1/tasks and POST /api/v1/tasks.
 * Provides filtering, search, mobile card layout, and safe standalone task creation.
 */

import { zodResolver } from "@hookform/resolvers/zod";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { ColumnDef } from "@tanstack/react-table";
import { AlertCircle, ArrowRight, Filter, Plus, RefreshCw, X } from "lucide-react";
import { useMemo, useRef, useState } from "react";
import { useForm } from "react-hook-form";
import { Link } from "react-router-dom";
import { z } from "zod";
import { ResponsiveDataTable } from "../components/ui/DataTable";
import { ErrorAlert, LoadingSkeleton, StatusBadge } from "../components/ui/Feedback";
import { useToast } from "../components/ui/Toast";
import { useAuth } from "../context/AuthContext";
import { generateIdempotencyKey } from "../lib/apiClient";
import {
  formatDateTimeTr,
  formatRoleLabel,
  shortUuid,
  TASK_DOMAIN_LABEL,
  TASK_PRIORITY_LABEL,
  TASK_PRIORITY_TONE,
  TASK_STATUS_LABEL,
  TASK_STATUS_TONE,
  TASK_TYPE_LABEL,
} from "../lib/formatters";
import { createTask, listAccessibleDepartments, listTasks } from "../lib/tasksApi";
import type {
  OperationalTaskRead,
  Role,
  TaskPriority,
  TaskStatus,
  TaskType,
} from "../types/api";

const ASSIGNABLE_ROLES: Array<Exclude<Role, "system_admin">> = [
  "employee",
  "department_manager",
  "procurement_officer",
  "finance_officer",
  "hr_officer",
];

const createTaskSchema = z.object({
  title: z
    .string()
    .trim()
    .min(3, "Görev başlığı en az 3 karakter olmalıdır.")
    .max(200, "Görev başlığı en fazla 200 karakter olabilir."),
  description: z
    .string()
    .max(4000, "Açıklama en fazla 4000 karakter olabilir.")
    .optional(),
  priority: z.enum(["LOW", "NORMAL", "HIGH", "URGENT"]),
  assigned_department_id: z.string().min(1, "Hedef departman zorunludur."),
  assigned_role: z.string().optional(),
  due_at_local: z.string().optional(),
});

type CreateTaskFormValues = z.infer<typeof createTaskSchema>;

export function TasksPage() {
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const { pushToast } = useToast();

  const [statusFilter, setStatusFilter] = useState<TaskStatus | "">("");
  const [priorityFilter, setPriorityFilter] = useState<TaskPriority | "">("");
  const [typeFilter, setTypeFilter] = useState<TaskType | "">("");
  const [overdueOnly, setOverdueOnly] = useState(false);
  const [createOpen, setCreateOpen] = useState(false);

  const createInFlightRef = useRef(false);

  const canCreateStandaloneTask =
    user !== null &&
    user.role !== "system_admin" &&
    user.role !== "hr_officer";

  const canListDepartments =
    user !== null &&
    (user.role === "department_manager" ||
      user.role === "procurement_officer" ||
      user.role === "finance_officer");

  const tasksQuery = useQuery({
    queryKey: [
      "tasks",
      {
        status: statusFilter,
        priority: priorityFilter,
        taskType: typeFilter,
        overdueOnly,
      },
    ],
    queryFn: () =>
      listTasks({
        status: statusFilter,
        priority: priorityFilter,
        taskType: typeFilter,
        overdueOnly,
        limit: 100,
      }),
    enabled: Boolean(user),
  });

  const departmentsQuery = useQuery({
    queryKey: ["departments", "accessible"],
    queryFn: listAccessibleDepartments,
    enabled: canListDepartments,
    staleTime: 60_000,
  });

  const deptNameMap = useMemo(() => {
    const map = new Map<string, string>();
    for (const d of departmentsQuery.data ?? []) {
      map.set(d.id, `${d.name} (${d.code})`);
    }
    return map;
  }, [departmentsQuery.data]);

  const form = useForm<CreateTaskFormValues>({
    resolver: zodResolver(createTaskSchema),
    defaultValues: {
      title: "",
      description: "",
      priority: "NORMAL",
      assigned_department_id: user?.department_id ?? "",
      assigned_role: "",
      due_at_local: "",
    },
  });

  const createMutation = useMutation({
    mutationFn: async (values: CreateTaskFormValues) => {
      const idemKey = generateIdempotencyKey("task_create");
      const dueIso = values.due_at_local
        ? new Date(values.due_at_local).toISOString()
        : null;
      return createTask(
        {
          title: values.title.trim(),
          description: values.description?.trim() ?? "",
          priority: values.priority,
          assigned_department_id: values.assigned_department_id,
          assigned_role: values.assigned_role
            ? (values.assigned_role as Exclude<Role, "system_admin">)
            : null,
          due_at: dueIso,
        },
        idemKey
      );
    },
    onSuccess: async () => {
      pushToast("success", "Operasyonel görev oluşturuldu.");
      setCreateOpen(false);
      form.reset({
        title: "",
        description: "",
        priority: "NORMAL",
        assigned_department_id: user?.department_id ?? "",
        assigned_role: "",
        due_at_local: "",
      });
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["tasks"] }),
        queryClient.invalidateQueries({ queryKey: ["overview"] }),
        queryClient.invalidateQueries({ queryKey: ["notifications"] }),
      ]);
    },
    onSettled: () => {
      createInFlightRef.current = false;
    },
  });

  function onSubmitCreate(values: CreateTaskFormValues) {
    if (createInFlightRef.current || createMutation.isPending) return;
    createInFlightRef.current = true;
    createMutation.mutate(values);
  }

  const columns = useMemo<ColumnDef<OperationalTaskRead, unknown>[]>(
    () => [
      {
        accessorKey: "title",
        header: "Görev Başlığı",
        cell: ({ row }) => {
          const t = row.original;
          return (
            <div className="min-w-[200px]">
              <Link
                to={`/tasks/${t.id}`}
                className="font-medium text-blue-900 hover:text-blue-700 hover:underline"
              >
                {t.title}
              </Link>
              <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-xs text-slate-500">
                <span>{TASK_DOMAIN_LABEL[t.source_domain] ?? t.source_domain}</span>
                <span>·</span>
                <span>{TASK_TYPE_LABEL[t.task_type] ?? t.task_type}</span>
                {t.is_system_managed ? (
                  <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-medium text-slate-600">
                    Salt Projeksiyon
                  </span>
                ) : null}
              </div>
            </div>
          );
        },
      },
      {
        accessorKey: "status",
        header: "Durum",
        cell: ({ row }) => {
          const st = row.original.status;
          return (
            <StatusBadge
              label={TASK_STATUS_LABEL[st] ?? st}
              tone={TASK_STATUS_TONE[st] ?? "neutral"}
            />
          );
        },
      },
      {
        accessorKey: "priority",
        header: "Öncelik",
        cell: ({ row }) => {
          const p = row.original.priority;
          return (
            <StatusBadge
              label={TASK_PRIORITY_LABEL[p] ?? p}
              tone={TASK_PRIORITY_TONE[p] ?? "neutral"}
            />
          );
        },
      },
      {
        id: "assignee",
        header: "Atanan Kişi / Rol",
        accessorFn: (row) =>
          row.assigned_user_id ?? row.assigned_role ?? row.assigned_department_id,
        cell: ({ row }) => {
          const t = row.original;
          const deptLabel =
            deptNameMap.get(t.assigned_department_id) ??
            shortUuid(t.assigned_department_id);
          return (
            <div className="text-xs text-slate-700">
              {t.assigned_user_id ? (
                <p className="font-medium text-slate-900">
                  {t.assigned_user_id === user?.id
                    ? `${user.full_name} (Ben)`
                    : `Kullanıcı ${shortUuid(t.assigned_user_id)}`}
                </p>
              ) : t.assigned_role ? (
                <p className="font-medium text-slate-800">
                  Havuz: {formatRoleLabel(t.assigned_role)}
                </p>
              ) : (
                <p className="text-slate-500">Atanmamış</p>
              )}
              <p className="text-[11px] text-slate-500">{deptLabel}</p>
            </div>
          );
        },
      },
      {
        accessorKey: "created_at",
        header: "Oluşturulma",
        cell: ({ row }) => (
          <span className="text-xs text-slate-600 tabular-nums">
            {formatDateTimeTr(row.original.created_at)}
          </span>
        ),
      },
      {
        accessorKey: "due_at",
        header: "Son Tarih",
        cell: ({ row }) => {
          const t = row.original;
          return (
            <div className="flex items-center gap-1.5 text-xs tabular-nums">
              <span className={t.is_overdue ? "font-semibold text-rose-700" : "text-slate-600"}>
                {formatDateTimeTr(t.due_at)}
              </span>
              {t.is_overdue ? (
                <StatusBadge label="Gecikmiş" tone="danger" />
              ) : null}
            </div>
          );
        },
      },
      {
        id: "actions",
        header: "İşlem",
        enableSorting: false,
        cell: ({ row }) => (
          <Link
            to={`/tasks/${row.original.id}`}
            className="inline-flex min-h-[36px] items-center gap-1 rounded-md border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-blue-800 hover:bg-blue-50"
          >
            Detay
            <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
          </Link>
        ),
      },
    ],
    [deptNameMap, user?.full_name, user?.id]
  );

  if (!user) return null;

  const hasActiveFilters =
    statusFilter !== "" || priorityFilter !== "" || typeFilter !== "" || overdueOnly;

  return (
    <div className="space-y-5">
      {/* Header & Controls */}
      <section className="rounded-lg border border-slate-200 bg-white p-4 sm:p-5">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <h2 className="text-lg font-semibold text-slate-900">Görevlerim</h2>
            <p className="mt-0.5 text-sm text-slate-600">
              Yetki kapsamınızdaki operasyonel görevler ve sistem yönetimli onay projeksiyonları.
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => void tasksQuery.refetch()}
              disabled={tasksQuery.isFetching}
              className="inline-flex min-h-[44px] items-center gap-2 rounded-md border border-slate-300 bg-white px-3.5 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
            >
              <RefreshCw
                className={`h-4 w-4 ${tasksQuery.isFetching ? "animate-spin" : ""}`}
                aria-hidden="true"
              />
              Yenile
            </button>
            {canCreateStandaloneTask ? (
              <button
                type="button"
                onClick={() => {
                  createMutation.reset();
                  form.reset({
                    title: "",
                    description: "",
                    priority: "NORMAL",
                    assigned_department_id: user.department_id,
                    assigned_role: "",
                    due_at_local: "",
                  });
                  setCreateOpen(true);
                }}
                className="inline-flex min-h-[44px] items-center gap-2 rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900"
              >
                <Plus className="h-4 w-4" aria-hidden="true" />
                Yeni Görev
              </button>
            ) : null}
          </div>
        </div>

        {/* Server-side Filter Bar */}
        <div className="mt-4 border-t border-slate-200 pt-4">
          <div className="mb-2 flex items-center gap-1.5 text-xs font-semibold tracking-wide text-slate-600 uppercase">
            <Filter className="h-3.5 w-3.5" aria-hidden="true" />
            Filtreler
          </div>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-5">
            <label className="block">
              <span className="mb-1 block text-xs font-medium text-slate-700">Durum</span>
              <select
                aria-label="Durum filtresi"
                value={statusFilter}
                onChange={(e) => setStatusFilter(e.target.value as TaskStatus | "")}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 focus:border-blue-700 focus:outline-none"
              >
                <option value="">Tüm Durumlar</option>
                <option value="OPEN">Açık</option>
                <option value="IN_PROGRESS">İşlemde</option>
                <option value="BLOCKED">Engelli</option>
                <option value="COMPLETED">Tamamlandı</option>
                <option value="CANCELLED">İptal Edildi</option>
              </select>
            </label>

            <label className="block">
              <span className="mb-1 block text-xs font-medium text-slate-700">Görev Türü</span>
              <select
                aria-label="Görev türü filtresi"
                value={typeFilter}
                onChange={(e) => setTypeFilter(e.target.value as TaskType | "")}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 focus:border-blue-700 focus:outline-none"
              >
                <option value="">Tüm Türler</option>
                <option value="OPERATIONAL_TASK">Operasyonel Görev</option>
                <option value="PROCUREMENT_APPROVAL">Satın Alma Onayı</option>
                <option value="LEAVE_APPROVAL">İzin Onayı</option>
              </select>
            </label>

            <label className="block">
              <span className="mb-1 block text-xs font-medium text-slate-700">Öncelik</span>
              <select
                aria-label="Öncelik filtresi"
                value={priorityFilter}
                onChange={(e) => setPriorityFilter(e.target.value as TaskPriority | "")}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 focus:border-blue-700 focus:outline-none"
              >
                <option value="">Tüm Öncelikler</option>
                <option value="LOW">Düşük</option>
                <option value="NORMAL">Normal</option>
                <option value="HIGH">Yüksek</option>
                <option value="URGENT">Acil</option>
              </select>
            </label>

            <div className="flex items-end">
              <label className="flex min-h-[44px] w-full cursor-pointer items-center gap-2 rounded-md border border-slate-300 bg-slate-50 px-3 py-2 text-sm text-slate-800">
                <input
                  type="checkbox"
                  checked={overdueOnly}
                  onChange={(e) => setOverdueOnly(e.target.checked)}
                  className="h-4 w-4 rounded border-slate-300 text-blue-800 focus:ring-blue-700"
                />
                <span>Yalnızca gecikenler</span>
              </label>
            </div>

            <div className="flex items-end">
              <button
                type="button"
                disabled={!hasActiveFilters}
                onClick={() => {
                  setStatusFilter("");
                  setPriorityFilter("");
                  setTypeFilter("");
                  setOverdueOnly(false);
                }}
                className="inline-flex min-h-[44px] w-full items-center justify-center rounded-md border border-slate-300 bg-white px-3 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-40"
              >
                Filtreleri Temizle
              </button>
            </div>
          </div>
        </div>
      </section>

      {/* Main Content */}
      {tasksQuery.isLoading ? (
        <LoadingSkeleton rows={6} label="Görevler yükleniyor..." />
      ) : tasksQuery.isError ? (
        <ErrorAlert
          error={tasksQuery.error}
          title="Görev listesi yüklenemedi"
          onRetry={() => void tasksQuery.refetch()}
        />
      ) : (
        <ResponsiveDataTable
          data={tasksQuery.data ?? []}
          columns={columns}
          searchPlaceholder="Başlık veya açıklamada ara..."
          emptyTitle="Gösterilecek görev bulunmuyor"
          emptyDescription={
            hasActiveFilters
              ? "Seçili filtrelere uyan görev bulunamadı. Filtreleri temizleyerek tekrar deneyin."
              : "Size veya yetkili olduğunuz departman/rol havuzuna atanmış görev bulunmamaktadır."
          }
          getRowId={(row) => row.id}
          renderMobileCard={(task) => (
            <div className="space-y-2.5">
              <div className="flex items-start justify-between gap-2">
                <Link
                  to={`/tasks/${task.id}`}
                  className="text-sm font-semibold text-blue-900 hover:underline"
                >
                  {task.title}
                </Link>
                <StatusBadge
                  label={TASK_STATUS_LABEL[task.status] ?? task.status}
                  tone={TASK_STATUS_TONE[task.status] ?? "neutral"}
                />
              </div>

              <div className="flex flex-wrap items-center gap-1.5">
                <StatusBadge
                  label={TASK_TYPE_LABEL[task.task_type] ?? task.task_type}
                  tone="neutral"
                />
                <StatusBadge
                  label={TASK_PRIORITY_LABEL[task.priority] ?? task.priority}
                  tone={TASK_PRIORITY_TONE[task.priority] ?? "neutral"}
                />
                {task.is_overdue ? (
                  <StatusBadge label="Gecikmiş" tone="danger" />
                ) : null}
              </div>

              <dl className="grid grid-cols-2 gap-2 text-xs text-slate-600">
                <div>
                  <dt className="text-[11px] text-slate-500">Atanan</dt>
                  <dd className="font-medium text-slate-800">
                    {task.assigned_user_id
                      ? task.assigned_user_id === user.id
                        ? "Ben"
                        : shortUuid(task.assigned_user_id)
                      : task.assigned_role
                        ? formatRoleLabel(task.assigned_role)
                        : "Atanmamış"}
                  </dd>
                </div>
                <div>
                  <dt className="text-[11px] text-slate-500">Son Tarih</dt>
                  <dd className="tabular-nums">{formatDateTimeTr(task.due_at)}</dd>
                </div>
              </dl>

              <div className="pt-1">
                <Link
                  to={`/tasks/${task.id}`}
                  className="inline-flex min-h-[44px] w-full items-center justify-center gap-1.5 rounded-md border border-slate-200 bg-slate-50 px-3 py-2 text-sm font-medium text-blue-900 hover:bg-blue-50"
                >
                  Görevi İncele
                  <ArrowRight className="h-4 w-4" aria-hidden="true" />
                </Link>
              </div>
            </div>
          )}
        />
      )}

      {/* Standalone Task Creation Modal */}
      {createOpen ? (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4"
          role="dialog"
          aria-modal="true"
          aria-labelledby="create-task-title"
        >
          <div
            className="fixed inset-0"
            onClick={() => {
              if (!createMutation.isPending) setCreateOpen(false);
            }}
            aria-hidden="true"
          />
          <div className="relative z-10 max-h-[90vh] w-full max-w-lg overflow-y-auto rounded-xl border border-slate-200 bg-white p-5 shadow-xl">
            <div className="flex items-center justify-between border-b border-slate-200 pb-3">
              <h3 id="create-task-title" className="text-base font-semibold text-slate-900">
                Yeni Operasyonel Görev
              </h3>
              <button
                type="button"
                disabled={createMutation.isPending}
                onClick={() => setCreateOpen(false)}
                aria-label="Formu kapat"
                className="flex min-h-[44px] min-w-[44px] items-center justify-center rounded-md text-slate-500 hover:bg-slate-100"
              >
                <X className="h-5 w-5" aria-hidden="true" />
              </button>
            </div>

            {createMutation.isError ? (
              <div className="mt-4">
                <ErrorAlert error={createMutation.error} title="Görev oluşturulamadı" />
              </div>
            ) : null}

            <form
              onSubmit={form.handleSubmit(onSubmitCreate)}
              className="mt-4 space-y-4"
              noValidate
            >
              <div>
                <label
                  htmlFor="new-task-title"
                  className="mb-1 block text-xs font-medium text-slate-700"
                >
                  Başlık <span className="text-rose-600">*</span>
                </label>
                <input
                  id="new-task-title"
                  type="text"
                  {...form.register("title")}
                  className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900 focus:border-blue-700 focus:outline-none"
                  placeholder="Örn: Tedarikçi sözleşme kontrolü"
                />
                {form.formState.errors.title ? (
                  <p className="mt-1 flex items-center gap-1 text-xs text-rose-700">
                    <AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />
                    {form.formState.errors.title.message}
                  </p>
                ) : null}
              </div>

              <div>
                <label
                  htmlFor="new-task-desc"
                  className="mb-1 block text-xs font-medium text-slate-700"
                >
                  Açıklama
                </label>
                <textarea
                  id="new-task-desc"
                  rows={3}
                  {...form.register("description")}
                  className="w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900 focus:border-blue-700 focus:outline-none"
                  placeholder="Görev kapsamı ve beklenen çıktı..."
                />
              </div>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div>
                  <label
                    htmlFor="new-task-priority"
                    className="mb-1 block text-xs font-medium text-slate-700"
                  >
                    Öncelik
                  </label>
                  <select
                    id="new-task-priority"
                    {...form.register("priority")}
                    className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
                  >
                    <option value="LOW">Düşük</option>
                    <option value="NORMAL">Normal</option>
                    <option value="HIGH">Yüksek</option>
                    <option value="URGENT">Acil</option>
                  </select>
                </div>

                <div>
                  <label
                    htmlFor="new-task-role"
                    className="mb-1 block text-xs font-medium text-slate-700"
                  >
                    Hedef Rol Havuzu (Opsiyonel)
                  </label>
                  <select
                    id="new-task-role"
                    {...form.register("assigned_role")}
                    className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
                  >
                    <option value="">Seçilmedi</option>
                    {ASSIGNABLE_ROLES.map((r) => (
                      <option key={r} value={r}>
                        {formatRoleLabel(r)}
                      </option>
                    ))}
                  </select>
                </div>
              </div>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div>
                  <label
                    htmlFor="new-task-dept"
                    className="mb-1 block text-xs font-medium text-slate-700"
                  >
                    Hedef Departman
                  </label>
                  {canListDepartments && (departmentsQuery.data?.length ?? 0) > 0 ? (
                    <select
                      id="new-task-dept"
                      {...form.register("assigned_department_id")}
                      className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
                    >
                      {departmentsQuery.data?.map((d) => (
                        <option key={d.id} value={d.id}>
                          {d.name} ({d.code})
                        </option>
                      ))}
                    </select>
                  ) : (
                    <input
                      id="new-task-dept"
                      type="text"
                      readOnly={user.role === "employee"}
                      {...form.register("assigned_department_id")}
                      className="min-h-[44px] w-full rounded-md border border-slate-300 bg-slate-50 px-3 py-2 font-mono text-xs text-slate-700"
                    />
                  )}
                </div>

                <div>
                  <label
                    htmlFor="new-task-due"
                    className="mb-1 block text-xs font-medium text-slate-700"
                  >
                    Son Tarih (Opsiyonel)
                  </label>
                  <input
                    id="new-task-due"
                    type="datetime-local"
                    {...form.register("due_at_local")}
                    className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900"
                  />
                </div>
              </div>

              <div className="flex flex-col-reverse gap-2 border-t border-slate-200 pt-4 sm:flex-row sm:justify-end">
                <button
                  type="button"
                  disabled={createMutation.isPending}
                  onClick={() => setCreateOpen(false)}
                  className="inline-flex min-h-[44px] items-center justify-center rounded-md border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50"
                >
                  Vazgeç
                </button>
                <button
                  type="submit"
                  disabled={createMutation.isPending}
                  className="inline-flex min-h-[44px] items-center justify-center rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
                >
                  {createMutation.isPending ? "Oluşturuluyor..." : "Görevi Oluştur"}
                </button>
              </div>
            </form>
          </div>
        </div>
      ) : null}
    </div>
  );
}
