/**
 * Operational Task Detail (/tasks/:taskId):
 * - Displays real OperationalTaskRead fields + immutable OperationalTaskEventRead timeline.
 * - Strictly blocks mutation controls on system-managed approval projections and closed tasks.
 * - Supports status transitions, self-claim, intra-department assignment, and cross-department handoff
 *   using expected_version + Idempotency-Key + explicit confirmation dialogs + 409 conflict reload.
 */

import { zodResolver } from "@hookform/resolvers/zod";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertCircle,
  ArrowLeft,
  ArrowRight,
  Building2,
  Clock,
  RefreshCw,
  ShieldAlert,
  UserCheck,
  Users,
} from "lucide-react";
import { useMemo, useRef, useState } from "react";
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
  formatRoleLabel,
  shortUuid,
  TASK_DOMAIN_LABEL,
  TASK_EVENT_LABEL,
  TASK_PRIORITY_LABEL,
  TASK_PRIORITY_TONE,
  TASK_RESOLUTION_LABEL,
  TASK_STATUS_LABEL,
  TASK_STATUS_TONE,
  TASK_TYPE_LABEL,
} from "../lib/formatters";
import {
  getTaskById,
  listAccessibleDepartments,
  listAccessibleUsers,
  listTaskEvents,
  updateTaskAssignment,
  updateTaskStatus,
} from "../lib/tasksApi";
import type {
  OperationalTaskAssignmentUpdatePayload,
  OperationalTaskStatusUpdatePayload,
  Role,
  TaskStatus,
} from "../types/api";

const ASSIGNABLE_ROLES: Array<Exclude<Role, "system_admin">> = [
  "employee",
  "department_manager",
  "procurement_officer",
  "finance_officer",
  "hr_officer",
];

const ALL_STATUSES: TaskStatus[] = [
  "OPEN",
  "IN_PROGRESS",
  "BLOCKED",
  "COMPLETED",
  "CANCELLED",
];

const statusFormSchema = z.object({
  status: z.enum(["OPEN", "IN_PROGRESS", "BLOCKED", "COMPLETED", "CANCELLED"]),
  note: z.string().max(1000, "Not en fazla 1000 karakter olabilir.").optional(),
});

const assignFormSchema = z.object({
  assigned_user_id: z.string().optional(),
  assigned_role: z.string().optional(),
  note: z.string().max(1000, "Not en fazla 1000 karakter olabilir.").optional(),
});

const handoffFormSchema = z.object({
  target_department_id: z
    .string()
    .trim()
    .min(1, "Hedef departman zorunludur."),
  assigned_user_id: z.string().optional(),
  assigned_role: z.string().optional(),
  reason: z
    .string()
    .trim()
    .min(3, "Departman devir gerekçesi en az 3 karakter olmalıdır.")
    .max(1000, "Gerekçe en fazla 1000 karakter olabilir."),
});

type StatusFormValues = z.infer<typeof statusFormSchema>;
type AssignFormValues = z.infer<typeof assignFormSchema>;
type HandoffFormValues = z.infer<typeof handoffFormSchema>;

type PendingConfirmAction =
  | {
      kind: "status";
      payload: OperationalTaskStatusUpdatePayload;
      title: string;
      description: string;
      confirmLabel: string;
      tone: "primary" | "warning" | "danger";
    }
  | {
      kind: "assignment";
      payload: OperationalTaskAssignmentUpdatePayload;
      successMessage: string;
      title: string;
      description: string;
      confirmLabel: string;
      tone: "primary" | "warning" | "danger";
    };

export function TaskDetailPage() {
  const { taskId = "" } = useParams<{ taskId: string }>();
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const { pushToast } = useToast();

  const [pendingConfirm, setPendingConfirm] = useState<PendingConfirmAction | null>(null);
  const [conflictDetected, setConflictDetected] = useState(false);
  const actionInFlightRef = useRef(false);

  const taskQuery = useQuery({
    queryKey: ["task", taskId],
    queryFn: () => getTaskById(taskId),
    enabled: Boolean(user && taskId),
  });

  const eventsQuery = useQuery({
    queryKey: ["task-events", taskId],
    queryFn: () => listTaskEvents(taskId),
    enabled: Boolean(user && taskId && taskQuery.isSuccess),
  });

  const canManageAssignmentRole =
    user !== null &&
    (user.role === "department_manager" ||
      user.role === "procurement_officer" ||
      user.role === "finance_officer");

  const departmentsQuery = useQuery({
    queryKey: ["departments", "accessible"],
    queryFn: listAccessibleDepartments,
    enabled: canManageAssignmentRole,
    staleTime: 60_000,
  });

  const usersQuery = useQuery({
    queryKey: ["users", "accessible", taskQuery.data?.assigned_department_id],
    queryFn: () => listAccessibleUsers(taskQuery.data?.assigned_department_id),
    enabled: canManageAssignmentRole && Boolean(taskQuery.data?.assigned_department_id),
    staleTime: 60_000,
  });

  const deptNameMap = useMemo(() => {
    const map = new Map<string, string>();
    for (const d of departmentsQuery.data ?? []) {
      map.set(d.id, `${d.name} (${d.code})`);
    }
    return map;
  }, [departmentsQuery.data]);

  const userNameMap = useMemo(() => {
    const map = new Map<string, string>();
    for (const u of usersQuery.data ?? []) {
      map.set(u.id, `${u.full_name} (${formatRoleLabel(u.role)})`);
    }
    return map;
  }, [usersQuery.data]);

  const statusForm = useForm<StatusFormValues>({
    resolver: zodResolver(statusFormSchema),
    defaultValues: { status: "IN_PROGRESS", note: "" },
  });

  const assignForm = useForm<AssignFormValues>({
    resolver: zodResolver(assignFormSchema),
    defaultValues: { assigned_user_id: "", assigned_role: "", note: "" },
  });

  const handoffForm = useForm<HandoffFormValues>({
    resolver: zodResolver(handoffFormSchema),
    defaultValues: {
      target_department_id: "",
      assigned_user_id: "",
      assigned_role: "",
      reason: "",
    },
  });

  async function refreshTaskCaches() {
    setConflictDetected(false);
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ["task", taskId] }),
      queryClient.invalidateQueries({ queryKey: ["task-events", taskId] }),
      queryClient.invalidateQueries({ queryKey: ["tasks"] }),
      queryClient.invalidateQueries({ queryKey: ["overview"] }),
      queryClient.invalidateQueries({ queryKey: ["notifications"] }),
    ]);
  }

  const statusMutation = useMutation({
    mutationFn: async (payload: OperationalTaskStatusUpdatePayload) => {
      const idemKey = generateIdempotencyKey("task_status");
      return updateTaskStatus(taskId, payload, idemKey);
    },
    onSuccess: async (updated) => {
      setPendingConfirm(null);
      setConflictDetected(false);
      queryClient.setQueryData(["task", taskId], updated);
      statusForm.reset({ status: updated.status, note: "" });
      pushToast("success", `Görev durumu "${TASK_STATUS_LABEL[updated.status]}" olarak güncellendi.`);
      await refreshTaskCaches();
    },
    onError: (err) => {
      setPendingConfirm(null);
      if (err instanceof ApiError && err.status === 409 && err.code === "VERSION_CONFLICT") {
        setConflictDetected(true);
      }
    },
    onSettled: () => {
      actionInFlightRef.current = false;
    },
  });

  const assignmentMutation = useMutation({
    mutationFn: async (args: {
      payload: OperationalTaskAssignmentUpdatePayload;
      successMessage: string;
    }) => {
      const idemKey = generateIdempotencyKey("task_assign");
      const updated = await updateTaskAssignment(taskId, args.payload, idemKey);
      return { updated, successMessage: args.successMessage };
    },
    onSuccess: async ({ updated, successMessage }) => {
      setPendingConfirm(null);
      setConflictDetected(false);
      queryClient.setQueryData(["task", taskId], updated);
      assignForm.reset({ assigned_user_id: "", assigned_role: "", note: "" });
      handoffForm.reset({
        target_department_id: "",
        assigned_user_id: "",
        assigned_role: "",
        reason: "",
      });
      pushToast("success", successMessage);
      await refreshTaskCaches();
    },
    onError: (err) => {
      setPendingConfirm(null);
      if (err instanceof ApiError && err.status === 409 && err.code === "VERSION_CONFLICT") {
        setConflictDetected(true);
      }
    },
    onSettled: () => {
      actionInFlightRef.current = false;
    },
  });

  const isAnyMutationPending = statusMutation.isPending || assignmentMutation.isPending;

  function executeConfirmedAction() {
    if (!pendingConfirm || actionInFlightRef.current || isAnyMutationPending) return;
    actionInFlightRef.current = true;
    if (pendingConfirm.kind === "status") {
      statusMutation.mutate(pendingConfirm.payload);
    } else {
      assignmentMutation.mutate({
        payload: pendingConfirm.payload,
        successMessage: pendingConfirm.successMessage,
      });
    }
  }

  if (!user) return null;

  if (taskQuery.isLoading) {
    return <LoadingSkeleton rows={6} label="Görev detayı yükleniyor..." />;
  }

  if (taskQuery.isError || !taskQuery.data) {
    return (
      <div className="space-y-4">
        <Link
          to="/tasks"
          className="inline-flex min-h-[44px] items-center gap-1.5 text-sm font-medium text-blue-800 hover:underline"
        >
          <ArrowLeft className="h-4 w-4" aria-hidden="true" />
          Görevlerime Dön
        </Link>
        <ErrorAlert
          error={taskQuery.error}
          title="Görev detayı alınamadı"
          onRetry={() => void taskQuery.refetch()}
        />
      </div>
    );
  }

  const task = taskQuery.data;
  const isClosed = task.status === "COMPLETED" || task.status === "CANCELLED";
  const isSystemManaged = task.is_system_managed;
  const canMutateStandalone = !isClosed && !isSystemManaged;

  const canUpdateStatusUx =
    canMutateStandalone &&
    (user.role === "department_manager" ||
      user.role === "procurement_officer" ||
      user.role === "finance_officer" ||
      (user.role === "employee" &&
        (task.assigned_user_id === user.id ||
          (task.created_by_user_id === user.id && task.assigned_user_id === null))));

  const canAssignOrHandoffUx =
    canMutateStandalone &&
    canManageAssignmentRole &&
    (user.role === "department_manager"
      ? task.assigned_department_id === user.department_id
      : task.assigned_department_id === user.department_id ||
        task.assigned_role === user.role);

  const availableTargetStatuses = ALL_STATUSES.filter((s) => {
    if (s === task.status) return false;
    if (
      user.role === "employee" &&
      task.assigned_user_id !== user.id &&
      task.created_by_user_id === user.id
    ) {
      return s === "CANCELLED";
    }
    return true;
  });

  const canClaimSelf =
    canAssignOrHandoffUx &&
    task.assigned_user_id !== user.id &&
    task.assigned_department_id === user.department_id;

  const otherDepartments = (departmentsQuery.data ?? []).filter(
    (d) => d.id !== task.assigned_department_id
  );

  const canOpenProcurementApproval =
    task.task_type === "PROCUREMENT_APPROVAL" &&
    Boolean(task.approval_step_id) &&
    !isClosed &&
    (user.role === "department_manager" ||
      user.role === "procurement_officer" ||
      user.role === "finance_officer");

  const canOpenLeaveApproval =
    task.task_type === "LEAVE_APPROVAL" &&
    Boolean(task.leave_request_id) &&
    !isClosed &&
    (user.role === "department_manager" || user.role === "hr_officer");

  function handleStatusFormSubmit(values: StatusFormValues) {
    if (actionInFlightRef.current || isAnyMutationPending) return;
    const payload: OperationalTaskStatusUpdatePayload = {
      status: values.status,
      expected_version: task.version,
      note: values.note?.trim() || null,
    };

    if (values.status === "COMPLETED" || values.status === "CANCELLED") {
      setPendingConfirm({
        kind: "status",
        payload,
        title:
          values.status === "COMPLETED"
            ? "Görevi tamamlamak istediğinize emin misiniz?"
            : "Görevi iptal etmek istediğinize emin misiniz?",
        description:
          "Bu işlem kalıcıdır; kapatılan görevler üzerinde sonradan durum veya atama değişikliği yapılamaz.",
        confirmLabel:
          values.status === "COMPLETED" ? "Görevi Tamamla" : "Görevi İptal Et",
        tone: values.status === "CANCELLED" ? "danger" : "primary",
      });
      return;
    }

    actionInFlightRef.current = true;
    statusMutation.mutate(payload);
  }

  function handleClaimSelf() {
    if (!user || actionInFlightRef.current || isAnyMutationPending) return;
    const targetRole =
      user.role !== "system_admin" ? (user.role as Exclude<Role, "system_admin">) : null;
    setPendingConfirm({
      kind: "assignment",
      payload: {
        assigned_user_id: user.id,
        assigned_role: targetRole,
        expected_version: task.version,
        note: "Görev kullanıcı tarafından devralındı.",
      },
      successMessage: "Görev üzerinize devralındı.",
      title: "Görevi üzerinize devralın",
      description: `"${task.title}" görevini kendi üzerinize almak üzeresiniz (Sürüm v${task.version}).`,
      confirmLabel: "Üzerime Devral",
      tone: "primary",
    });
  }

  function handleAssignFormSubmit(values: AssignFormValues) {
    if (actionInFlightRef.current || isAnyMutationPending) return;
    actionInFlightRef.current = true;
    assignmentMutation.mutate({
      payload: {
        assigned_user_id: values.assigned_user_id?.trim() || null,
        assigned_role: values.assigned_role
          ? (values.assigned_role as Exclude<Role, "system_admin">)
          : null,
        expected_version: task.version,
        note: values.note?.trim() || null,
      },
      successMessage: "Görev ataması güncellendi.",
    });
  }

  function handleHandoffFormSubmit(values: HandoffFormValues) {
    if (actionInFlightRef.current || isAnyMutationPending) return;
    const isDeptManager = user?.role === "department_manager";
    setPendingConfirm({
      kind: "assignment",
      payload: {
        target_department_id: values.target_department_id.trim(),
        assigned_user_id: isDeptManager
          ? null
          : values.assigned_user_id?.trim() || null,
        assigned_role: values.assigned_role
          ? (values.assigned_role as Exclude<Role, "system_admin">)
          : null,
        expected_version: task.version,
        reason: values.reason.trim(),
      },
      successMessage: "Görev hedef departmana devredildi.",
      title: "Departmanlar arası görev devri (Handoff)",
      description:
        "Görev seçilen hedef departman kuyruğuna aktarılacak ve denetim izine kaydedilecektir.",
      confirmLabel: "Departmana Devret",
      tone: "warning",
    });
  }

  const mutationError = statusMutation.error ?? assignmentMutation.error;

  return (
    <div className="space-y-5">
      {/* Top Breadcrumb & Actions */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <Link
          to="/tasks"
          className="inline-flex min-h-[44px] items-center gap-1.5 text-sm font-medium text-blue-800 hover:underline"
        >
          <ArrowLeft className="h-4 w-4" aria-hidden="true" />
          Görevlerime Dön
        </Link>
        <button
          type="button"
          onClick={() => void refreshTaskCaches()}
          disabled={taskQuery.isFetching}
          className="inline-flex min-h-[44px] items-center gap-2 rounded-md border border-slate-300 bg-white px-3.5 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
        >
          <RefreshCw
            className={`h-4 w-4 ${taskQuery.isFetching ? "animate-spin" : ""}`}
            aria-hidden="true"
          />
          Yenile
        </button>
      </div>

      {/* Explicit 409 VERSION_CONFLICT Banner */}
      {conflictDetected ? (
        <div
          role="alert"
          className="rounded-lg border border-orange-300 bg-orange-50 p-4 text-sm text-orange-950"
        >
          <p className="font-semibold">Sürüm Çakışması Algılandı (409 VERSION_CONFLICT)</p>
          <p className="mt-1">
            Bu görev başka bir kullanıcı tarafından güncellendi. İşleme devam etmeden önce en
            güncel görev verisini yeniden yükleyin.
          </p>
          <button
            type="button"
            onClick={() => void refreshTaskCaches()}
            className="mt-3 inline-flex min-h-[44px] items-center gap-2 rounded-md border border-orange-400 bg-white px-3.5 py-2 text-xs font-semibold text-orange-900 hover:bg-orange-100"
          >
            <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
            Güncel Veriyi Yeniden Yükle
          </button>
        </div>
      ) : null}

      {mutationError && !conflictDetected ? (
        <ErrorAlert error={mutationError} title="Görev işlemi tamamlanamadı" />
      ) : null}

      {/* Task Header Summary */}
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <StatusBadge
                label={TASK_STATUS_LABEL[task.status] ?? task.status}
                tone={TASK_STATUS_TONE[task.status] ?? "neutral"}
              />
              <StatusBadge
                label={TASK_TYPE_LABEL[task.task_type] ?? task.task_type}
                tone="neutral"
              />
              <StatusBadge
                label={TASK_PRIORITY_LABEL[task.priority] ?? task.priority}
                tone={TASK_PRIORITY_TONE[task.priority] ?? "neutral"}
              />
              {task.is_overdue ? <StatusBadge label="Gecikmiş" tone="danger" /> : null}
              <span className="rounded bg-slate-100 px-2 py-0.5 font-mono text-xs text-slate-600">
                v{task.version}
              </span>
            </div>
            <h2 className="mt-2.5 text-lg font-semibold text-slate-900">{task.title}</h2>
            <p className="mt-1 whitespace-pre-wrap text-sm text-slate-600">
              {task.description || "Açıklama girilmemiş."}
            </p>
          </div>

          {canOpenProcurementApproval ? (
            <Link
              to={`/approvals/${task.approval_step_id}`}
              className="inline-flex min-h-[44px] shrink-0 items-center justify-center gap-2 rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900"
            >
              Onay Merkezinde İncele
              <ArrowRight className="h-4 w-4" aria-hidden="true" />
            </Link>
          ) : canOpenLeaveApproval ? (
            <Link
              to={`/leave/requests/${task.leave_request_id}`}
              className="inline-flex min-h-[44px] shrink-0 items-center justify-center gap-2 rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900"
            >
              İzin Talebini İncele
              <ArrowRight className="h-4 w-4" aria-hidden="true" />
            </Link>
          ) : null}
        </div>

        <dl className="mt-5 grid grid-cols-1 gap-4 border-t border-slate-200 pt-4 text-sm sm:grid-cols-2 lg:grid-cols-4">
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Kaynak Alanı</dt>
            <dd className="mt-1 font-medium text-slate-900">
              {TASK_DOMAIN_LABEL[task.source_domain] ?? task.source_domain}
            </dd>
          </div>
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Atanan Departman</dt>
            <dd className="mt-1 font-medium text-slate-900">
              {deptNameMap.get(task.assigned_department_id) ?? shortUuid(task.assigned_department_id)}
            </dd>
          </div>
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Atanan Kişi / Rol</dt>
            <dd className="mt-1 font-medium text-slate-900">
              {task.assigned_user_id
                ? task.assigned_user_id === user.id
                  ? `${user.full_name} (Ben)`
                  : userNameMap.get(task.assigned_user_id) ?? shortUuid(task.assigned_user_id)
                : task.assigned_role
                  ? `Rol Havuzu: ${formatRoleLabel(task.assigned_role)}`
                  : "Atanmamış"}
            </dd>
          </div>
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Son Tarih</dt>
            <dd
              className={`mt-1 font-medium tabular-nums ${
                task.is_overdue ? "text-rose-700" : "text-slate-900"
              }`}
            >
              {formatDateTimeTr(task.due_at)}
            </dd>
          </div>
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Oluşturulma</dt>
            <dd className="mt-1 text-slate-700 tabular-nums">
              {formatDateTimeTr(task.created_at)}
            </dd>
          </div>
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Son Güncelleme</dt>
            <dd className="mt-1 text-slate-700 tabular-nums">
              {formatDateTimeTr(task.updated_at)}
            </dd>
          </div>
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Kapanış Durumu</dt>
            <dd className="mt-1 text-slate-700">
              {task.resolution_code
                ? TASK_RESOLUTION_LABEL[task.resolution_code] ?? task.resolution_code
                : "Açık / Devam Ediyor"}
            </dd>
          </div>
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Kapanış Zamanı</dt>
            <dd className="mt-1 text-slate-700 tabular-nums">
              {formatDateTimeTr(task.completed_at)}
            </dd>
          </div>
        </dl>
      </section>

      {/* System-Managed Projection Notice */}
      {isSystemManaged ? (
        <section
          aria-label="Sistem yönetimli görev bilgisi"
          className="rounded-lg border border-blue-200 bg-blue-50/70 p-4 text-sm text-blue-950"
        >
          <div className="flex items-start gap-3">
            <ShieldAlert className="mt-0.5 h-5 w-5 shrink-0 text-blue-800" aria-hidden="true" />
            <div>
              <p className="font-semibold">Sistem Yönetimli Onay Projeksiyonu (Salt Okunur)</p>
              <p className="mt-1 text-blue-900">
                Bu görev bir onay adımının atomik projeksiyonudur; bağımsız olarak durumu
                değiştirilemez, atanamaz veya başka departmana devredilemez.
                {task.task_type === "PROCUREMENT_APPROVAL"
                  ? " Karar yalnızca Onay Merkezi üzerinden verilebilir."
                  : " Karar yalnızca İK İzin Onay iş akışı üzerinden verilebilir."}
              </p>
            </div>
          </div>
        </section>
      ) : isClosed ? (
        <section
          aria-label="Kapalı görev bilgisi"
          className="rounded-lg border border-slate-200 bg-slate-100 p-4 text-sm text-slate-700"
        >
          Bu görev <strong>{TASK_STATUS_LABEL[task.status]}</strong> durumundadır. Kapatılmış
          görevler üzerinde durum değişikliği, atama veya devir işlemi yapılamaz.
        </section>
      ) : (
        <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
          {/* Status Transition Form */}
          {canUpdateStatusUx ? (
            <section className="rounded-lg border border-slate-200 bg-white p-5">
              <h3 className="text-base font-semibold text-slate-900">Durum Güncelle</h3>
              <p className="mt-0.5 text-xs text-slate-500">
                İyimser kilitleme (v{task.version}) ve idempotency koruması ile uygulanır.
              </p>

              <form
                onSubmit={statusForm.handleSubmit(handleStatusFormSubmit)}
                className="mt-4 space-y-3"
                noValidate
              >
                <div>
                  <label
                    htmlFor="task-target-status"
                    className="mb-1 block text-xs font-medium text-slate-700"
                  >
                    Yeni Durum
                  </label>
                  <select
                    id="task-target-status"
                    {...statusForm.register("status")}
                    className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
                  >
                    {availableTargetStatuses.map((s) => (
                      <option key={s} value={s}>
                        {TASK_STATUS_LABEL[s]}
                      </option>
                    ))}
                  </select>
                </div>

                <div>
                  <label
                    htmlFor="task-status-note"
                    className="mb-1 block text-xs font-medium text-slate-700"
                  >
                    İşlem Notu (Opsiyonel)
                  </label>
                  <textarea
                    id="task-status-note"
                    rows={2}
                    {...statusForm.register("note")}
                    placeholder="Durum değişikliği açıklaması..."
                    className="w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900"
                  />
                </div>

                <button
                  type="submit"
                  disabled={isAnyMutationPending}
                  className="inline-flex min-h-[44px] w-full items-center justify-center rounded-md bg-blue-800 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
                >
                  {statusMutation.isPending ? "Güncelleniyor..." : "Durumu Güncelle"}
                </button>
              </form>
            </section>
          ) : null}

          {/* Claim, Assign & Cross-Department Handoff */}
          {canAssignOrHandoffUx ? (
            <section className="space-y-5 rounded-lg border border-slate-200 bg-white p-5">
              <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                <div>
                  <h3 className="text-base font-semibold text-slate-900">
                    Devralma, Atama ve Departman Devri
                  </h3>
                  <p className="mt-0.5 text-xs text-slate-500">
                    Departman içi atama veya başka departman kuyruğuna kontrollü devir (handoff).
                  </p>
                </div>
                {canClaimSelf ? (
                  <button
                    type="button"
                    disabled={isAnyMutationPending}
                    onClick={handleClaimSelf}
                    className="inline-flex min-h-[44px] shrink-0 items-center justify-center gap-1.5 rounded-md border border-blue-200 bg-blue-50 px-3.5 py-2 text-xs font-semibold text-blue-900 hover:bg-blue-100 disabled:opacity-50"
                  >
                    <UserCheck className="h-4 w-4" aria-hidden="true" />
                    Üzerime Devral
                  </button>
                ) : null}
              </div>

              {/* Intra-Department Assignment */}
              <form
                onSubmit={assignForm.handleSubmit(handleAssignFormSubmit)}
                className="space-y-3 border-t border-slate-200 pt-4"
                noValidate
              >
                <div className="flex items-center gap-1.5 text-xs font-semibold text-slate-700 uppercase">
                  <Users className="h-3.5 w-3.5" aria-hidden="true" />
                  Departman İçi Atama
                </div>

                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <div>
                    <label
                      htmlFor="assign-user-select"
                      className="mb-1 block text-xs font-medium text-slate-700"
                    >
                      Hedef Kullanıcı (Opsiyonel)
                    </label>
                    <select
                      id="assign-user-select"
                      {...assignForm.register("assigned_user_id")}
                      className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
                    >
                      <option value="">Kişi Seçilmedi (Havuzda Bırak)</option>
                      {(usersQuery.data ?? [])
                        .filter((u) => u.is_active && u.role !== "system_admin")
                        .map((u) => (
                          <option key={u.id} value={u.id}>
                            {u.full_name} ({formatRoleLabel(u.role)})
                          </option>
                        ))}
                    </select>
                  </div>

                  <div>
                    <label
                      htmlFor="assign-role-select"
                      className="mb-1 block text-xs font-medium text-slate-700"
                    >
                      Hedef Rol Havuzu (Opsiyonel)
                    </label>
                    <select
                      id="assign-role-select"
                      {...assignForm.register("assigned_role")}
                      className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
                    >
                      <option value="">Rol Havuzu Yok</option>
                      {ASSIGNABLE_ROLES.map((r) => (
                        <option key={r} value={r}>
                          {formatRoleLabel(r)}
                        </option>
                      ))}
                    </select>
                  </div>
                </div>

                <div>
                  <label
                    htmlFor="assign-note"
                    className="mb-1 block text-xs font-medium text-slate-700"
                  >
                    Atama Notu (Opsiyonel)
                  </label>
                  <input
                    id="assign-note"
                    type="text"
                    {...assignForm.register("note")}
                    placeholder="Atama açıklaması..."
                    className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900"
                  />
                </div>

                <button
                  type="submit"
                  disabled={isAnyMutationPending}
                  className="inline-flex min-h-[44px] w-full items-center justify-center rounded-md border border-slate-300 bg-white px-4 py-2 text-sm font-semibold text-slate-900 hover:bg-slate-50 disabled:opacity-50"
                >
                  {assignmentMutation.isPending ? "Kaydediliyor..." : "Atamayı Kaydet"}
                </button>
              </form>

              {/* Cross-Department Handoff */}
              <form
                onSubmit={handoffForm.handleSubmit(handleHandoffFormSubmit)}
                className="space-y-3 border-t border-slate-200 pt-4"
                noValidate
              >
                <div className="flex items-center gap-1.5 text-xs font-semibold text-slate-700 uppercase">
                  <Building2 className="h-3.5 w-3.5" aria-hidden="true" />
                  Departmanlar Arası Devir (Handoff)
                </div>

                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <div>
                    <label
                      htmlFor="handoff-dept"
                      className="mb-1 block text-xs font-medium text-slate-700"
                    >
                      Hedef Departman <span className="text-rose-600">*</span>
                    </label>
                    {otherDepartments.length > 0 ? (
                      <select
                        id="handoff-dept"
                        {...handoffForm.register("target_department_id")}
                        className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
                      >
                        <option value="">Departman seçin...</option>
                        {otherDepartments.map((d) => (
                          <option key={d.id} value={d.id}>
                            {d.name} ({d.code})
                          </option>
                        ))}
                      </select>
                    ) : (
                      <input
                        id="handoff-dept"
                        type="text"
                        {...handoffForm.register("target_department_id")}
                        placeholder="Hedef departman UUID"
                        className="min-h-[44px] w-full rounded-md border border-slate-300 px-3 py-2 font-mono text-xs text-slate-900"
                      />
                    )}
                    {handoffForm.formState.errors.target_department_id ? (
                      <p className="mt-1 flex items-center gap-1 text-xs text-rose-700">
                        <AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />
                        {handoffForm.formState.errors.target_department_id.message}
                      </p>
                    ) : null}
                  </div>

                  <div>
                    <label
                      htmlFor="handoff-role"
                      className="mb-1 block text-xs font-medium text-slate-700"
                    >
                      Hedef Rol Havuzu (Opsiyonel)
                    </label>
                    <select
                      id="handoff-role"
                      {...handoffForm.register("assigned_role")}
                      className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
                    >
                      <option value="">Departman Kuyruğu</option>
                      {ASSIGNABLE_ROLES.map((r) => (
                        <option key={r} value={r}>
                          {formatRoleLabel(r)}
                        </option>
                      ))}
                    </select>
                  </div>
                </div>

                <div>
                  <label
                    htmlFor="handoff-reason"
                    className="mb-1 block text-xs font-medium text-slate-700"
                  >
                    Devir Gerekçesi (En az 3 karakter) <span className="text-rose-600">*</span>
                  </label>
                  <textarea
                    id="handoff-reason"
                    rows={2}
                    {...handoffForm.register("reason")}
                    placeholder="Görevin neden hedef departmana devredildiğini açıklayın..."
                    className="w-full rounded-md border border-slate-300 px-3 py-2 text-sm text-slate-900"
                  />
                  {handoffForm.formState.errors.reason ? (
                    <p className="mt-1 flex items-center gap-1 text-xs text-rose-700">
                      <AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />
                      {handoffForm.formState.errors.reason.message}
                    </p>
                  ) : null}
                </div>

                <button
                  type="submit"
                  disabled={isAnyMutationPending}
                  className="inline-flex min-h-[44px] w-full items-center justify-center rounded-md bg-amber-700 px-4 py-2 text-sm font-semibold text-white hover:bg-amber-800 disabled:opacity-50"
                >
                  Departmana Devret (Handoff)
                </button>
              </form>
            </section>
          ) : null}
        </div>
      )}

      {/* Immutable Task Event Timeline */}
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="flex items-center gap-2">
          <Clock className="h-4 w-4 text-blue-800" aria-hidden="true" />
          <h3 className="text-base font-semibold text-slate-900">
            Görev Olay Geçmişi (Değiştirilemez Denetim İzi)
          </h3>
        </div>

        <div className="mt-4">
          {eventsQuery.isLoading ? (
            <LoadingSkeleton rows={3} label="Olay geçmişi yükleniyor..." />
          ) : eventsQuery.isError ? (
            <ErrorAlert
              error={eventsQuery.error}
              title="Olay geçmişi yüklenemedi"
              onRetry={() => void eventsQuery.refetch()}
            />
          ) : (eventsQuery.data?.length ?? 0) === 0 ? (
            <EmptyState
              title="Henüz olay kaydı bulunmuyor"
              description="Görev üzerinde yapılan tüm durum, atama ve devir hareketleri burada listelenir."
            />
          ) : (
            <ol className="divide-y divide-slate-200">
              {eventsQuery.data?.map((ev) => (
                <li key={ev.id} className="py-3 text-sm">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <StatusBadge
                        label={TASK_EVENT_LABEL[ev.event_type] ?? ev.event_type}
                        tone="info"
                      />
                      {ev.from_status ? (
                        <span className="text-xs text-slate-600">
                          {TASK_STATUS_LABEL[ev.from_status]} → {TASK_STATUS_LABEL[ev.to_status]}
                        </span>
                      ) : (
                        <span className="text-xs text-slate-600">
                          {TASK_STATUS_LABEL[ev.to_status]}
                        </span>
                      )}
                    </div>
                    <time className="text-xs text-slate-500 tabular-nums">
                      {formatDateTimeTr(ev.created_at)}
                    </time>
                  </div>
                  {ev.note_safe ? (
                    <p className="mt-1.5 text-sm text-slate-700">{ev.note_safe}</p>
                  ) : null}
                  <div className="mt-1 flex flex-wrap gap-x-4 gap-y-1 text-xs text-slate-500">
                    {ev.actor_role ? (
                      <span>Rol: {formatRoleLabel(ev.actor_role)}</span>
                    ) : null}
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
        title={pendingConfirm?.title ?? ""}
        description={pendingConfirm?.description ?? ""}
        confirmLabel={pendingConfirm?.confirmLabel ?? "Onayla"}
        tone={pendingConfirm?.tone ?? "primary"}
        busy={isAnyMutationPending}
        onConfirm={executeConfirmedAction}
        onCancel={() => {
          if (!isAnyMutationPending) setPendingConfirm(null);
        }}
      />
    </div>
  );
}
