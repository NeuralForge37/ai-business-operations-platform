/**
 * Approval Center Queue (/approvals) wired strictly to GET /api/v1/approvals/pending.
 * Displays real purchase request amounts, departments, requesters, approval step progress, and risk levels.
 */

import { useQuery } from "@tanstack/react-query";
import type { ColumnDef } from "@tanstack/react-table";
import { ArrowRight, Filter, RefreshCw } from "lucide-react";
import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { ResponsiveDataTable } from "../components/ui/DataTable";
import { ErrorAlert, LoadingSkeleton, StatusBadge } from "../components/ui/Feedback";
import { useAuth } from "../context/AuthContext";
import { listPendingApprovals } from "../lib/approvalsApi";
import {
  formatDateTimeTr,
  formatMoneyTr,
  formatRoleLabel,
  RISK_LEVEL_LABEL,
  RISK_LEVEL_TONE,
  shortUuid,
} from "../lib/formatters";
import { listAccessibleDepartments, listAccessibleUsers } from "../lib/tasksApi";
import type { PendingApprovalItemRead, RiskLevel } from "../types/api";

export function ApprovalsPage() {
  const { user } = useAuth();
  const [riskFilter, setRiskFilter] = useState<RiskLevel | "">("");
  const [finalStepOnly, setFinalStepOnly] = useState(false);

  const pendingQuery = useQuery({
    queryKey: ["approvals", "pending"],
    queryFn: () => listPendingApprovals(100, 0),
    enabled: Boolean(user),
  });

  const canReadDirectory =
    user !== null &&
    (user.role === "department_manager" ||
      user.role === "procurement_officer" ||
      user.role === "finance_officer");

  const departmentsQuery = useQuery({
    queryKey: ["departments", "accessible"],
    queryFn: listAccessibleDepartments,
    enabled: canReadDirectory,
    staleTime: 60_000,
  });

  const usersQuery = useQuery({
    queryKey: ["users", "accessible", "all"],
    queryFn: () => listAccessibleUsers(),
    enabled: canReadDirectory,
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
      map.set(u.id, u.full_name);
    }
    return map;
  }, [usersQuery.data]);

  const filteredData = useMemo(() => {
    return (pendingQuery.data ?? []).filter((item) => {
      if (riskFilter && item.risk_level !== riskFilter) return false;
      if (finalStepOnly && !item.is_final_step) return false;
      return true;
    });
  }, [pendingQuery.data, riskFilter, finalStepOnly]);

  const columns = useMemo<ColumnDef<PendingApprovalItemRead, unknown>[]>(
    () => [
      {
        accessorKey: "request_number",
        header: "Talep",
        cell: ({ row }) => {
          const item = row.original;
          return (
            <div className="min-w-[200px]">
              <Link
                to={`/approvals/${item.step_id}`}
                className="font-semibold text-blue-900 hover:text-blue-700 hover:underline"
              >
                {item.request_number}
              </Link>
              <p className="mt-0.5 text-sm text-slate-800">{item.title}</p>
              <p className="text-xs text-slate-500">Kategori: {item.category}</p>
            </div>
          );
        },
      },
      {
        accessorKey: "declared_amount",
        header: "Tutar",
        cell: ({ row }) => {
          const item = row.original;
          return (
            <div className="tabular-nums">
              <p className="font-semibold text-slate-900">
                {formatMoneyTr(item.declared_amount, item.currency)}
              </p>
              {item.base_currency_amount && item.currency !== "TRY" ? (
                <p className="text-xs text-slate-500">
                  ≈ {formatMoneyTr(item.base_currency_amount, "TRY")}
                </p>
              ) : null}
            </div>
          );
        },
      },
      {
        id: "department_and_requester",
        header: "Departman & Talep Sahibi",
        accessorFn: (row) => `${row.department_id} ${row.requester_id}`,
        cell: ({ row }) => {
          const item = row.original;
          return (
            <div className="text-xs">
              <p className="font-medium text-slate-900">
                {deptNameMap.get(item.department_id) ?? shortUuid(item.department_id)}
              </p>
              <p className="text-slate-600">
                Talep Sahibi: {userNameMap.get(item.requester_id) ?? shortUuid(item.requester_id)}
              </p>
            </div>
          );
        },
      },
      {
        id: "step_progress",
        header: "Onay Aşaması",
        accessorFn: (row) => row.step_order,
        cell: ({ row }) => {
          const item = row.original;
          return (
            <div className="space-y-1 text-xs">
              <div className="flex flex-wrap items-center gap-1.5">
                <StatusBadge
                  label={`Adım ${item.step_order} / ${item.total_steps}`}
                  tone="warning"
                />
                {item.is_final_step ? (
                  <StatusBadge label="Son Onay" tone="info" />
                ) : null}
              </div>
              <p className="text-slate-600">{formatRoleLabel(item.required_role)}</p>
            </div>
          );
        },
      },
      {
        accessorKey: "risk_level",
        header: "Risk",
        cell: ({ row }) => {
          const r = row.original.risk_level;
          if (!r) return <span className="text-xs text-slate-400">—</span>;
          return (
            <div className="flex items-center gap-1.5">
              <StatusBadge
                label={RISK_LEVEL_LABEL[r] ?? r}
                tone={RISK_LEVEL_TONE[r] ?? "neutral"}
              />
              {row.original.risk_score !== null ? (
                <span className="font-mono text-xs text-slate-500 tabular-nums">
                  {row.original.risk_score}
                </span>
              ) : null}
            </div>
          );
        },
      },
      {
        accessorKey: "activated_at",
        header: "Bekleme Başlangıcı",
        cell: ({ row }) => (
          <div className="text-xs text-slate-600 tabular-nums">
            <p>{formatDateTimeTr(row.original.activated_at)}</p>
            <p className="font-mono text-[11px] text-slate-400">
              v{row.original.current_request_version}
            </p>
          </div>
        ),
      },
      {
        id: "actions",
        header: "Karar",
        enableSorting: false,
        cell: ({ row }) => (
          <Link
            to={`/approvals/${row.original.step_id}`}
            className="inline-flex min-h-[36px] items-center gap-1 rounded-md bg-blue-800 px-3 py-1.5 text-xs font-semibold text-white hover:bg-blue-900"
          >
            İncele
            <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
          </Link>
        ),
      },
    ],
    [deptNameMap, userNameMap]
  );

  if (!user) return null;

  const hasFilters = riskFilter !== "" || finalStepOnly;

  return (
    <div className="space-y-5">
      {/* Header & Filter Bar */}
      <section className="rounded-lg border border-slate-200 bg-white p-4 sm:p-5">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <h2 className="text-lg font-semibold text-slate-900">Onay Merkezi</h2>
            <p className="mt-0.5 text-sm text-slate-600">
              Rolünüz ve görevler ayrılığı (SoD) kapsamındaki bekleyen satın alma onay adımları.
            </p>
          </div>
          <button
            type="button"
            onClick={() => void pendingQuery.refetch()}
            disabled={pendingQuery.isFetching}
            className="inline-flex min-h-[44px] items-center justify-center gap-2 rounded-md border border-slate-300 bg-white px-3.5 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
          >
            <RefreshCw
              className={`h-4 w-4 ${pendingQuery.isFetching ? "animate-spin" : ""}`}
              aria-hidden="true"
            />
            Kuyruğu Yenile
          </button>
        </div>

        <div className="mt-4 border-t border-slate-200 pt-4">
          <div className="mb-2 flex items-center gap-1.5 text-xs font-semibold tracking-wide text-slate-600 uppercase">
            <Filter className="h-3.5 w-3.5" aria-hidden="true" />
            Filtreler
          </div>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
            <label className="block">
              <span className="mb-1 block text-xs font-medium text-slate-700">Risk Seviyesi</span>
              <select
                aria-label="Risk seviyesi filtresi"
                value={riskFilter}
                onChange={(e) => setRiskFilter(e.target.value as RiskLevel | "")}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              >
                <option value="">Tüm Risk Seviyeleri</option>
                <option value="LOW">Düşük Risk</option>
                <option value="MEDIUM">Orta Risk</option>
                <option value="HIGH">Yüksek Risk</option>
                <option value="CRITICAL">Kritik Risk</option>
              </select>
            </label>

            <div className="flex items-end">
              <label className="flex min-h-[44px] w-full cursor-pointer items-center gap-2 rounded-md border border-slate-300 bg-slate-50 px-3 py-2 text-sm text-slate-800">
                <input
                  type="checkbox"
                  checked={finalStepOnly}
                  onChange={(e) => setFinalStepOnly(e.target.checked)}
                  className="h-4 w-4 rounded border-slate-300 text-blue-800"
                />
                <span>Yalnızca son onay adımları</span>
              </label>
            </div>

            <div className="flex items-end">
              <button
                type="button"
                disabled={!hasFilters}
                onClick={() => {
                  setRiskFilter("");
                  setFinalStepOnly(false);
                }}
                className="inline-flex min-h-[44px] w-full items-center justify-center rounded-md border border-slate-300 bg-white px-3 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-40"
              >
                Filtreleri Temizle
              </button>
            </div>
          </div>
        </div>
      </section>

      {/* Queue List */}
      {pendingQuery.isLoading ? (
        <LoadingSkeleton rows={5} label="Bekleyen onaylar yükleniyor..." />
      ) : pendingQuery.isError ? (
        <ErrorAlert
          error={pendingQuery.error}
          title="Bekleyen onaylar alınamadı"
          onRetry={() => void pendingQuery.refetch()}
        />
      ) : (
        <ResponsiveDataTable
          data={filteredData}
          columns={columns}
          searchPlaceholder="Talep numarası, başlık veya kategoride ara..."
          emptyTitle="Bekleyen onay adımı bulunmuyor"
          emptyDescription={
            hasFilters
              ? "Seçili filtrelere uyan bekleyen onay adımı bulunamadı."
              : "Rolünüz için karar bekleyen satın alma talebi bulunmamaktadır."
          }
          getRowId={(row) => row.step_id}
          renderMobileCard={(item) => (
            <div className="space-y-2.5">
              <div className="flex items-start justify-between gap-2">
                <div>
                  <Link
                    to={`/approvals/${item.step_id}`}
                    className="text-sm font-semibold text-blue-900 hover:underline"
                  >
                    {item.request_number}
                  </Link>
                  <p className="text-sm font-medium text-slate-900">{item.title}</p>
                </div>
                <StatusBadge
                  label={`Adım ${item.step_order}/${item.total_steps}`}
                  tone="warning"
                />
              </div>

              <div className="flex flex-wrap items-center gap-1.5">
                {item.is_final_step ? <StatusBadge label="Son Onay" tone="info" /> : null}
                {item.risk_level ? (
                  <StatusBadge
                    label={RISK_LEVEL_LABEL[item.risk_level] ?? item.risk_level}
                    tone={RISK_LEVEL_TONE[item.risk_level] ?? "neutral"}
                  />
                ) : null}
                <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-600">
                  v{item.current_request_version}
                </span>
              </div>

              <dl className="grid grid-cols-2 gap-2 text-xs text-slate-600">
                <div>
                  <dt className="text-[11px] text-slate-500">Tutar</dt>
                  <dd className="font-semibold text-slate-900 tabular-nums">
                    {formatMoneyTr(item.declared_amount, item.currency)}
                  </dd>
                </div>
                <div>
                  <dt className="text-[11px] text-slate-500">Departman</dt>
                  <dd className="font-medium text-slate-800">
                    {deptNameMap.get(item.department_id) ?? shortUuid(item.department_id)}
                  </dd>
                </div>
                <div>
                  <dt className="text-[11px] text-slate-500">Talep Sahibi</dt>
                  <dd>{userNameMap.get(item.requester_id) ?? shortUuid(item.requester_id)}</dd>
                </div>
                <div>
                  <dt className="text-[11px] text-slate-500">Kategori</dt>
                  <dd>{item.category}</dd>
                </div>
              </dl>

              <Link
                to={`/approvals/${item.step_id}`}
                className="inline-flex min-h-[44px] w-full items-center justify-center gap-1.5 rounded-md bg-blue-800 px-3 py-2 text-sm font-semibold text-white hover:bg-blue-900"
              >
                Detayı İncele ve Karar Ver
                <ArrowRight className="h-4 w-4" aria-hidden="true" />
              </Link>
            </div>
          )}
        />
      )}
    </div>
  );
}
