/**
 * Audit Logs Viewer Panel (GET /api/v1/audit/logs) — Paket 3D-4.
 *
 * Strictly aligned with backend query parameters:
 * - event_category, event_type, correlation_id, limit (1..200), offset (>=0)
 * - NO fabricated date-range, actor, entity, or free-text search filters.
 *
 * Role-based projection alignment:
 * - finance_officer: AUTH_SECURITY is omitted from category selector (avoids 403 SCOPE_FORBIDDEN),
 *   and ip_address is clearly labeled as hidden by role scope.
 * - system_admin: all 3 categories available; BUSINESS_OPERATIONS payloads masked as
 *   { summary_only: true, field_count: N } are explicitly explained as intentional least-privilege
 *   summaries rather than corrupted data.
 * - All payload content is rendered strictly as plain JSON text inside <pre> (never innerHTML).
 */

import { useQuery } from "@tanstack/react-query";
import {
  ChevronLeft,
  ChevronRight,
  Eye,
  Filter,
  Info,
  Lock,
  RefreshCw,
  X,
} from "lucide-react";
import { useState, type FormEvent } from "react";
import { EmptyState, ErrorAlert, LoadingSkeleton, StatusBadge } from "../ui/Feedback";
import { fetchAuditLogs } from "../../lib/auditApi";
import {
  AUDIT_ACTOR_TYPE_LABEL,
  AUDIT_CATEGORY_LABEL,
  AUDIT_CATEGORY_TONE,
  formatDateTimeTr,
  formatRoleLabel,
  shortUuid,
  truncateHash,
} from "../../lib/formatters";
import type { AuditEventCategory, AuditLogRead, Role } from "../../types/api";

interface AuditLogsPanelProps {
  role: Role;
}

const ADMIN_CATEGORIES: readonly AuditEventCategory[] = [
  "AUTH_SECURITY",
  "IDENTITY_ADMIN",
  "BUSINESS_OPERATIONS",
];

const FINANCE_CATEGORIES: readonly AuditEventCategory[] = [
  "BUSINESS_OPERATIONS",
  "IDENTITY_ADMIN",
];

function isMaskedBusinessSummary(row: AuditLogRead): boolean {
  return (
    row.event_category === "BUSINESS_OPERATIONS" &&
    row.payload !== null &&
    typeof row.payload === "object" &&
    row.payload.summary_only === true
  );
}

export function AuditLogsPanel({ role }: AuditLogsPanelProps) {
  const isFinance = role === "finance_officer";
  const isAdmin = role === "system_admin";
  const allowedCategories = isAdmin ? ADMIN_CATEGORIES : FINANCE_CATEGORIES;

  // Draft filter inputs
  const [draftCategory, setDraftCategory] = useState<AuditEventCategory | "">("");
  const [draftEventType, setDraftEventType] = useState("");
  const [draftCorrelationId, setDraftCorrelationId] = useState("");

  // Applied query params
  const [appliedCategory, setAppliedCategory] = useState<AuditEventCategory | "">("");
  const [appliedEventType, setAppliedEventType] = useState("");
  const [appliedCorrelationId, setAppliedCorrelationId] = useState("");
  const [limit, setLimit] = useState<number>(50);
  const [offset, setOffset] = useState<number>(0);

  const [selectedLog, setSelectedLog] = useState<AuditLogRead | null>(null);

  const logsQuery = useQuery({
    queryKey: [
      "audit",
      "logs",
      role,
      appliedCategory,
      appliedEventType,
      appliedCorrelationId,
      limit,
      offset,
    ],
    queryFn: () =>
      fetchAuditLogs({
        event_category: appliedCategory,
        event_type: appliedEventType,
        correlation_id: appliedCorrelationId,
        limit,
        offset,
      }),
    enabled: isFinance || isAdmin,
  });

  function handleApplyFilters(e: FormEvent) {
    e.preventDefault();
    setAppliedCategory(draftCategory);
    setAppliedEventType(draftEventType.trim());
    setAppliedCorrelationId(draftCorrelationId.trim());
    setOffset(0);
    setSelectedLog(null);
  }

  function handleResetFilters() {
    setDraftCategory("");
    setDraftEventType("");
    setDraftCorrelationId("");
    setAppliedCategory("");
    setAppliedEventType("");
    setAppliedCorrelationId("");
    setOffset(0);
    setSelectedLog(null);
  }

  function handleLimitChange(nextLimit: number) {
    setLimit(nextLimit);
    setOffset(0);
    setSelectedLog(null);
  }

  const items = logsQuery.data?.items ?? [];
  const total = logsQuery.data?.total ?? 0;
  const pageStart = total === 0 ? 0 : offset + 1;
  const pageEnd = Math.min(offset + items.length, total);
  const hasPrev = offset > 0;
  const hasNext = offset + limit < total;

  return (
    <div className="space-y-4">
      {/* Role Projection Explanation */}
      <div className="flex items-start gap-2 rounded-md border border-blue-200 bg-blue-50/70 px-3.5 py-2.5 text-xs text-blue-950">
        <Info className="mt-0.5 h-4 w-4 shrink-0 text-blue-800" aria-hidden="true" />
        {isFinance ? (
          <p>
            <strong>Finans Uzmanı Denetim Kapsamı:</strong> Yalnızca{" "}
            <em>İş Operasyonları</em> ve <em>Kimlik ve Sistem Yönetimi</em> kategorileri
            görüntülenir. <code>AUTH_SECURITY</code> kayıtları kapsam dışıdır ve IP adresleri
            yetki projeksiyonu gereği gizlenir.
          </p>
        ) : (
          <p>
            <strong>Sistem Yöneticisi Denetim Kapsamı:</strong> Üç denetim kategorisi ve IP
            adresleri görüntülenir. En az yetki ilkesi gereği <em>İş Operasyonları</em>{" "}
            kayıtlarının payload içeriği <code>summary_only</code> ve{" "}
            <code>field_count</code> olarak maskelenmiş özet biçiminde döndürülür.
          </p>
        )}
      </div>

      {/* Real Backend Filters ONLY */}
      <section
        aria-label="Denetim kayıtları filtreleri"
        className="rounded-lg border border-slate-200 bg-white p-4"
      >
        <form onSubmit={handleApplyFilters} className="space-y-3">
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
            <div>
              <label
                htmlFor="audit-filter-category"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Olay Kategorisi
              </label>
              <select
                id="audit-filter-category"
                value={draftCategory}
                onChange={(e) => setDraftCategory(e.target.value as AuditEventCategory | "")}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              >
                <option value="">
                  {isFinance ? "Tüm İzinli Kategoriler" : "Tüm Kategoriler"}
                </option>
                {allowedCategories.map((cat) => (
                  <option key={cat} value={cat}>
                    {AUDIT_CATEGORY_LABEL[cat]} ({cat})
                  </option>
                ))}
              </select>
            </div>

            <div>
              <label
                htmlFor="audit-filter-event-type"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Olay Türü (Tam Eşleşme)
              </label>
              <input
                id="audit-filter-event-type"
                type="text"
                maxLength={64}
                value={draftEventType}
                onChange={(e) => setDraftEventType(e.target.value)}
                placeholder="Örn: POLICY_RULE_UPDATED"
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 placeholder:text-slate-400"
              />
            </div>

            <div>
              <label
                htmlFor="audit-filter-correlation"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Correlation ID (Tam Eşleşme)
              </label>
              <input
                id="audit-filter-correlation"
                type="text"
                maxLength={64}
                value={draftCorrelationId}
                onChange={(e) => setDraftCorrelationId(e.target.value)}
                placeholder="Örn: corr-2026-001"
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 font-mono text-sm text-slate-900 placeholder:font-sans placeholder:text-slate-400"
              />
            </div>

            <div>
              <label
                htmlFor="audit-filter-limit"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Sayfa Boyutu (limit)
              </label>
              <select
                id="audit-filter-limit"
                value={limit}
                onChange={(e) => handleLimitChange(Number(e.target.value))}
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
              >
                <option value={20}>20 kayıt</option>
                <option value={50}>50 kayıt</option>
                <option value={100}>100 kayıt</option>
                <option value={200}>200 kayıt</option>
              </select>
            </div>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
            <p className="text-[11px] text-slate-500">
              Sıralama sabittir: <code>sequence_no DESC</code>. Backend yalnızca kategori,
              olay türü, correlation ID ve sayfalama filtrelerini destekler.
            </p>
            <div className="flex flex-wrap items-center gap-2">
              <button
                type="button"
                onClick={handleResetFilters}
                className="min-h-[44px] rounded-md border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
              >
                Temizle
              </button>
              <button
                type="button"
                onClick={() => void logsQuery.refetch()}
                disabled={logsQuery.isFetching}
                className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
              >
                <RefreshCw
                  className={`h-3.5 w-3.5 ${logsQuery.isFetching ? "animate-spin" : ""}`}
                  aria-hidden="true"
                />
                Yenile
              </button>
              <button
                type="submit"
                className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md bg-blue-800 px-4 py-2 text-xs font-semibold text-white hover:bg-blue-900"
              >
                <Filter className="h-3.5 w-3.5" aria-hidden="true" />
                Filtrele
              </button>
            </div>
          </div>
        </form>
      </section>

      {/* Audit Table / Mobile Cards */}
      <section aria-label="Denetim kayıtları listesi" className="space-y-3">
        {logsQuery.isLoading ? (
          <LoadingSkeleton rows={5} label="Denetim kayıtları yükleniyor..." />
        ) : logsQuery.isError ? (
          <ErrorAlert
            error={logsQuery.error}
            title="Denetim kayıtları alınamadı"
            onRetry={() => void logsQuery.refetch()}
          />
        ) : items.length === 0 ? (
          <EmptyState
            title="Eşleşen denetim kaydı bulunamadı"
            description="Seçilen filtre ölçütlerine uyan kayıt yok. Filtreleri temizleyip tekrar deneyebilirsiniz."
          />
        ) : (
          <>
            {/* Desktop Table */}
            <div className="hidden overflow-x-auto rounded-lg border border-slate-200 bg-white md:block">
              <table className="min-w-full divide-y divide-slate-200 text-left text-xs">
                <thead className="bg-slate-50 text-[11px] font-semibold tracking-wide text-slate-600 uppercase">
                  <tr>
                    <th className="px-3 py-2.5">Sıra</th>
                    <th className="px-3 py-2.5">Tarih</th>
                    <th className="px-3 py-2.5">Kategori</th>
                    <th className="px-3 py-2.5">Olay Türü</th>
                    <th className="px-3 py-2.5">Aktör</th>
                    <th className="px-3 py-2.5">Varlık</th>
                    <th className="px-3 py-2.5">Correlation ID</th>
                    <th className="px-3 py-2.5">IP Adresi</th>
                    <th className="px-3 py-2.5 text-right">Detay</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-200 bg-white">
                  {items.map((row) => {
                    const isSelected = selectedLog?.id === row.id;
                    return (
                      <tr
                        key={row.id}
                        className={
                          isSelected ? "bg-blue-50/70" : "hover:bg-slate-50/80"
                        }
                      >
                        <td className="px-3 py-2.5 font-mono font-semibold text-slate-900 tabular-nums whitespace-nowrap">
                          #{row.sequence_no}
                        </td>
                        <td className="px-3 py-2.5 text-slate-700 whitespace-nowrap">
                          {formatDateTimeTr(row.created_at)}
                        </td>
                        <td className="px-3 py-2.5 whitespace-nowrap">
                          <StatusBadge
                            label={AUDIT_CATEGORY_LABEL[row.event_category] ?? row.event_category}
                            tone={AUDIT_CATEGORY_TONE[row.event_category] ?? "neutral"}
                          />
                        </td>
                        <td className="px-3 py-2.5 font-mono font-medium text-slate-900">
                          {row.event_type}
                        </td>
                        <td className="px-3 py-2.5 text-slate-700">
                          <div className="font-medium text-slate-900">
                            {AUDIT_ACTOR_TYPE_LABEL[row.actor_type] ?? row.actor_type}
                            {row.actor_role ? ` · ${formatRoleLabel(row.actor_role)}` : ""}
                          </div>
                          {row.actor_id ? (
                            <div className="font-mono text-[11px] text-slate-500">
                              {shortUuid(row.actor_id)}
                            </div>
                          ) : null}
                        </td>
                        <td className="px-3 py-2.5 text-slate-700">
                          <div className="font-medium text-slate-900">{row.entity_type}</div>
                          <div className="font-mono text-[11px] text-slate-500">
                            {shortUuid(row.entity_id)}
                          </div>
                        </td>
                        <td className="px-3 py-2.5 font-mono text-[11px] text-slate-600">
                          {shortUuid(row.correlation_id)}
                        </td>
                        <td className="px-3 py-2.5 whitespace-nowrap">
                          {isFinance ? (
                            <span className="inline-flex items-center gap-1 text-[11px] text-slate-500">
                              <Lock className="h-3 w-3" aria-hidden="true" />
                              Yetki gereği gizli
                            </span>
                          ) : (
                            <span className="font-mono text-slate-700">
                              {row.ip_address ?? "—"}
                            </span>
                          )}
                        </td>
                        <td className="px-3 py-2.5 text-right whitespace-nowrap">
                          <button
                            type="button"
                            onClick={() =>
                              setSelectedLog(isSelected ? null : row)
                            }
                            aria-label={`Kayıt #${row.sequence_no} detayını incele`}
                            className="inline-flex min-h-[36px] items-center gap-1 rounded-md border border-slate-300 bg-white px-2.5 py-1 text-xs font-medium text-slate-800 hover:bg-slate-50"
                          >
                            <Eye className="h-3.5 w-3.5" aria-hidden="true" />
                            {isSelected ? "Kapat" : "Detay"}
                          </button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>

            {/* Mobile Card List (375px / 390px) */}
            <div className="space-y-3 md:hidden">
              {items.map((row) => {
                const isSelected = selectedLog?.id === row.id;
                return (
                  <article
                    key={row.id}
                    className={`rounded-lg border p-4 text-xs space-y-2 ${
                      isSelected
                        ? "border-blue-400 bg-blue-50/40"
                        : "border-slate-200 bg-white"
                    }`}
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="font-mono text-sm font-semibold text-slate-900">
                        #{row.sequence_no}
                      </span>
                      <StatusBadge
                        label={AUDIT_CATEGORY_LABEL[row.event_category] ?? row.event_category}
                        tone={AUDIT_CATEGORY_TONE[row.event_category] ?? "neutral"}
                      />
                    </div>
                    <p className="font-mono font-semibold text-slate-900 break-all">
                      {row.event_type}
                    </p>
                    <dl className="grid grid-cols-1 gap-1 text-slate-600">
                      <div>
                        <span className="font-medium text-slate-700">Tarih: </span>
                        {formatDateTimeTr(row.created_at)}
                      </div>
                      <div>
                        <span className="font-medium text-slate-700">Aktör: </span>
                        {AUDIT_ACTOR_TYPE_LABEL[row.actor_type] ?? row.actor_type}
                        {row.actor_role ? ` · ${formatRoleLabel(row.actor_role)}` : ""}
                      </div>
                      <div>
                        <span className="font-medium text-slate-700">Varlık: </span>
                        {row.entity_type} ({shortUuid(row.entity_id)})
                      </div>
                      <div>
                        <span className="font-medium text-slate-700">Correlation ID: </span>
                        <span className="font-mono">{row.correlation_id}</span>
                      </div>
                      <div>
                        <span className="font-medium text-slate-700">IP Adresi: </span>
                        {isFinance ? (
                          <span className="text-slate-500">Yetki gereği gizli</span>
                        ) : (
                          <span className="font-mono">{row.ip_address ?? "—"}</span>
                        )}
                      </div>
                    </dl>
                    <button
                      type="button"
                      onClick={() => setSelectedLog(isSelected ? null : row)}
                      className="inline-flex min-h-[44px] w-full items-center justify-center gap-1.5 rounded-md border border-slate-300 bg-white px-3 py-2 text-xs font-semibold text-slate-800 hover:bg-slate-50"
                    >
                      <Eye className="h-3.5 w-3.5" aria-hidden="true" />
                      {isSelected ? "Detayı Gizle" : "Hash ve Payload Detayını Göster"}
                    </button>
                  </article>
                );
              })}
            </div>

            {/* Pagination Footer */}
            <div className="flex flex-col gap-2 rounded-lg border border-slate-200 bg-white px-4 py-3 text-xs text-slate-700 sm:flex-row sm:items-center sm:justify-between">
              <p className="tabular-nums">
                Gösterilen: <strong>{pageStart}–{pageEnd}</strong> / Toplam{" "}
                <strong>{total}</strong> kayıt (limit={limit}, offset={offset})
              </p>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  disabled={!hasPrev || logsQuery.isFetching}
                  onClick={() => {
                    setOffset(Math.max(0, offset - limit));
                    setSelectedLog(null);
                  }}
                  className="inline-flex min-h-[44px] items-center gap-1 rounded-md border border-slate-300 bg-white px-3 py-2 text-xs font-medium text-slate-800 hover:bg-slate-50 disabled:opacity-40"
                >
                  <ChevronLeft className="h-4 w-4" aria-hidden="true" />
                  Önceki
                </button>
                <button
                  type="button"
                  disabled={!hasNext || logsQuery.isFetching}
                  onClick={() => {
                    setOffset(offset + limit);
                    setSelectedLog(null);
                  }}
                  className="inline-flex min-h-[44px] items-center gap-1 rounded-md border border-slate-300 bg-white px-3 py-2 text-xs font-medium text-slate-800 hover:bg-slate-50 disabled:opacity-40"
                >
                  Sonraki
                  <ChevronRight className="h-4 w-4" aria-hidden="true" />
                </button>
              </div>
            </div>
          </>
        )}
      </section>

      {/* Selected Audit Record Detail Drawer/Panel */}
      {selectedLog ? (
        <section
          aria-label={`Denetim kaydı #${selectedLog.sequence_no} detayı`}
          className="rounded-lg border border-blue-200 bg-white p-5 space-y-4"
        >
          <div className="flex items-start justify-between gap-3">
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2">
                <h4 className="text-sm font-semibold text-slate-900">
                  Kayıt #{selectedLog.sequence_no} —{" "}
                  <span className="font-mono">{selectedLog.event_type}</span>
                </h4>
                <StatusBadge
                  label={
                    AUDIT_CATEGORY_LABEL[selectedLog.event_category] ??
                    selectedLog.event_category
                  }
                  tone={AUDIT_CATEGORY_TONE[selectedLog.event_category] ?? "neutral"}
                />
              </div>
              <p className="mt-0.5 text-xs text-slate-500">
                {formatDateTimeTr(selectedLog.created_at)} · Kayıt ID:{" "}
                <span className="font-mono">{selectedLog.id}</span>
              </p>
            </div>
            <button
              type="button"
              onClick={() => setSelectedLog(null)}
              aria-label="Detay panelini kapat"
              className="inline-flex min-h-[44px] min-w-[44px] items-center justify-center rounded-md border border-slate-300 bg-white text-slate-700 hover:bg-slate-50"
            >
              <X className="h-4 w-4" aria-hidden="true" />
            </button>
          </div>

          <dl className="grid grid-cols-1 gap-3 text-xs sm:grid-cols-2 lg:grid-cols-3">
            <div className="rounded-md border border-slate-200 bg-slate-50/70 p-3">
              <dt className="font-medium text-slate-600">Aktör Bilgisi</dt>
              <dd className="mt-1 space-y-0.5 text-slate-900">
                <div>
                  Tür: <strong>{AUDIT_ACTOR_TYPE_LABEL[selectedLog.actor_type]}</strong>
                </div>
                <div>Rol: {formatRoleLabel(selectedLog.actor_role)}</div>
                <div className="font-mono text-[11px] break-all text-slate-600">
                  ID: {selectedLog.actor_id ?? "—"}
                </div>
              </dd>
            </div>

            <div className="rounded-md border border-slate-200 bg-slate-50/70 p-3">
              <dt className="font-medium text-slate-600">Varlık ve İzleme</dt>
              <dd className="mt-1 space-y-0.5 text-slate-900">
                <div>
                  Varlık Türü: <strong>{selectedLog.entity_type}</strong>
                </div>
                <div className="font-mono text-[11px] break-all text-slate-600">
                  Varlık ID: {selectedLog.entity_id}
                </div>
                <div className="font-mono text-[11px] break-all text-slate-600">
                  Correlation ID: {selectedLog.correlation_id}
                </div>
              </dd>
            </div>

            <div className="rounded-md border border-slate-200 bg-slate-50/70 p-3">
              <dt className="font-medium text-slate-600">Ağ / IP Bilgisi</dt>
              <dd className="mt-1 text-slate-900">
                {isFinance ? (
                  <span className="inline-flex items-center gap-1.5 text-slate-600">
                    <Lock className="h-3.5 w-3.5" aria-hidden="true" />
                    Yetki kapsamı gereği gizli (Finans Uzmanı projeksiyonu)
                  </span>
                ) : (
                  <span className="font-mono">{selectedLog.ip_address ?? "—"}</span>
                )}
              </dd>
            </div>
          </dl>

          {/* SHA-256 Hash Linkage */}
          <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
            <div className="rounded-md border border-slate-200 bg-slate-50 p-3 text-xs">
              <p className="font-semibold text-slate-700">
                Önceki Özet (<code>prev_hash</code>) ·{" "}
                <span className="font-mono font-normal text-slate-500">
                  {truncateHash(selectedLog.prev_hash)}
                </span>
              </p>
              <p className="mt-1 font-mono text-[11px] break-all text-slate-800">
                {selectedLog.prev_hash}
              </p>
            </div>
            <div className="rounded-md border border-slate-200 bg-slate-50 p-3 text-xs">
              <p className="font-semibold text-slate-700">
                Kayıt Özeti (<code>entry_hash</code>) ·{" "}
                <span className="font-mono font-normal text-slate-500">
                  {truncateHash(selectedLog.entry_hash)}
                </span>
              </p>
              <p className="mt-1 font-mono text-[11px] break-all text-slate-800">
                {selectedLog.entry_hash}
              </p>
            </div>
          </div>

          {/* Safe Plain-Text JSON Payload Viewer */}
          <div className="space-y-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h5 className="text-xs font-semibold text-slate-800">Olay Yükü (Payload)</h5>
              {isAdmin && isMaskedBusinessSummary(selectedLog) ? (
                <StatusBadge label="Maskelenmiş Özet (En Az Yetki)" tone="info" />
              ) : null}
            </div>

            {isAdmin && isMaskedBusinessSummary(selectedLog) ? (
              <div
                role="status"
                className="rounded-md border border-blue-200 bg-blue-50 px-3.5 py-2.5 text-xs text-blue-950"
              >
                Sistem Yöneticisi için <strong>İş Operasyonları</strong> kayıtlarının ayrıntılı
                iş içeriği en az yetki ilkesi gereği gizlenir; yalnızca maskelenmiş özet döndürülür
                (<code>summary_only: true</code>, alan sayısı:{" "}
                <strong className="font-mono">
                  {String(selectedLog.payload.field_count ?? 0)}
                </strong>
                ). Bu bir veri hatası değildir.
              </div>
            ) : null}

            <pre
              data-testid="audit-payload-pre"
              className="max-h-72 overflow-auto rounded-md border border-slate-200 bg-slate-950 p-3.5 font-mono text-xs text-slate-100 whitespace-pre-wrap break-words"
            >
              {JSON.stringify(selectedLog.payload, null, 2)}
            </pre>
          </div>
        </section>
      ) : null}
    </div>
  );
}
