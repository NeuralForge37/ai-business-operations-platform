/**
 * Read-Only Storage Reconciliation Diagnostic Panel (GET /api/v1/documents/reconcile).
 *
 * Security & Scope invariants:
 * - Strictly restricted to system_admin (never rendered or called for any other role).
 * - Strictly READ-ONLY diagnostic: ZERO delete buttons, ZERO auto-repair actions, ZERO mutations.
 * - Enforces stale_temp_seconds bounds: integer 0..86400 (default 300).
 */

import { useMutation } from "@tanstack/react-query";
import {
  AlertTriangle,
  CheckCircle2,
  HardDrive,
  Info,
  SearchCheck,
} from "lucide-react";
import { useState, type FormEvent } from "react";
import { ErrorAlert, StatusBadge } from "../ui/Feedback";
import { reconcileDocumentStorage } from "../../lib/auditApi";
import { formatDateTimeTr } from "../../lib/formatters";
import type { Role, StorageReconciliationReport } from "../../types/api";

interface StorageReconcilePanelProps {
  role: Role;
}

const MIN_STALE_SECONDS = 0;
const MAX_STALE_SECONDS = 86400;

function FindingListCard({
  title,
  subtitle,
  items,
  emptyLabel,
  severityTone,
}: {
  title: string;
  subtitle: string;
  items: string[];
  emptyLabel: string;
  severityTone: "warning" | "danger";
}) {
  const hasItems = items.length > 0;
  return (
    <div className="rounded-lg border border-slate-200 bg-white p-4 space-y-2.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h4 className="text-sm font-semibold text-slate-900">{title}</h4>
          <p className="text-xs text-slate-500">{subtitle}</p>
        </div>
        <StatusBadge
          label={hasItems ? `${items.length} bulgu` : "Temiz (0)"}
          tone={hasItems ? severityTone : "success"}
        />
      </div>

      {hasItems ? (
        <ul className="max-h-56 divide-y divide-slate-200 overflow-auto rounded-md border border-slate-200 bg-slate-50 font-mono text-xs text-slate-800">
          {items.map((entry) => (
            <li key={entry} className="px-3 py-2 break-all">
              {entry}
            </li>
          ))}
        </ul>
      ) : (
        <p className="rounded-md border border-slate-200 bg-slate-50 px-3 py-2 text-xs text-slate-600">
          {emptyLabel}
        </p>
      )}
    </div>
  );
}

export function StorageReconcilePanel({ role }: StorageReconcilePanelProps) {
  const [staleSecondsInput, setStaleSecondsInput] = useState<string>("300");
  const [validationError, setValidationError] = useState<string | null>(null);

  const reconcileMutation = useMutation<StorageReconciliationReport, unknown, number>({
    mutationFn: (seconds) => reconcileDocumentStorage(seconds),
  });

  // Hard security guard: never render or expose reconciliation outside system_admin
  if (role !== "system_admin") {
    return null;
  }

  function handleRunReconcile(e: FormEvent) {
    e.preventDefault();
    setValidationError(null);

    const trimmed = staleSecondsInput.trim();
    if (!/^\d+$/.test(trimmed)) {
      setValidationError(
        `Bayat geçici dosya eşiği (stale_temp_seconds) ${MIN_STALE_SECONDS} ile ${MAX_STALE_SECONDS} arasında bir tam sayı olmalıdır.`
      );
      return;
    }

    const parsed = Number.parseInt(trimmed, 10);
    if (
      !Number.isSafeInteger(parsed) ||
      parsed < MIN_STALE_SECONDS ||
      parsed > MAX_STALE_SECONDS
    ) {
      setValidationError(
        `Bayat geçici dosya eşiği (stale_temp_seconds) ${MIN_STALE_SECONDS} ile ${MAX_STALE_SECONDS} saniye aralığında olmalıdır.`
      );
      return;
    }

    reconcileMutation.mutate(parsed);
  }

  const report = reconcileMutation.data ?? null;
  const totalFindings = report
    ? report.stale_temp_files.length +
      report.orphan_files.length +
      report.missing_files.length
    : 0;

  return (
    <div className="space-y-4">
      {/* Strict Read-Only Diagnostic Notice */}
      <div className="flex items-start gap-2 rounded-md border border-blue-200 bg-blue-50/70 px-3.5 py-2.5 text-xs text-blue-950">
        <Info className="mt-0.5 h-4 w-4 shrink-0 text-blue-800" aria-hidden="true" />
        <p>
          <strong>Salt-Okunur Teşhis Taraması:</strong> Depolama tutarlılığı kontrolü diskteki
          belge dosyaları ile veritabanındaki <code>documents.storage_key</code> kayıtlarını
          karşılaştırır. Hiçbir dosyayı silmez, otomatik onarım yapmaz ve veritabanını
          değiştirmez.
        </p>
      </div>

      {/* Scan Parameters Form */}
      <section
        aria-label="Depolama tutarlılığı tarama parametreleri"
        className="rounded-lg border border-slate-200 bg-white p-5 space-y-4"
      >
        <div className="flex items-center gap-2">
          <HardDrive className="h-5 w-5 text-blue-800" aria-hidden="true" />
          <h3 className="text-base font-semibold text-slate-900">
            Belge Depolama Tutarlılığı (Reconciliation)
          </h3>
        </div>

        <form onSubmit={handleRunReconcile} className="space-y-3">
          <div className="flex flex-col gap-3 sm:flex-row sm:items-end">
            <div className="flex-1 max-w-sm">
              <label
                htmlFor="reconcile-stale-seconds"
                className="mb-1 block text-xs font-medium text-slate-700"
              >
                Bayat Geçici Dosya Eşiği — stale_temp_seconds (0–86400 sn)
              </label>
              <input
                id="reconcile-stale-seconds"
                type="text"
                inputMode="numeric"
                value={staleSecondsInput}
                onChange={(e) => setStaleSecondsInput(e.target.value)}
                placeholder="300"
                className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 font-mono text-sm text-slate-900"
              />
            </div>

            <button
              type="submit"
              disabled={reconcileMutation.isPending}
              className="inline-flex min-h-[44px] items-center justify-center gap-2 rounded-md bg-blue-800 px-4 py-2 text-xs font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
            >
              <SearchCheck className="h-4 w-4" aria-hidden="true" />
              {reconcileMutation.isPending
                ? "Depolama Taranıyor..."
                : "Depolama Tutarlılığını Tara"}
            </button>
          </div>

          {validationError ? (
            <div
              role="alert"
              className="rounded-md border border-rose-300 bg-rose-50 px-3.5 py-2.5 text-xs text-rose-900"
            >
              {validationError}
            </div>
          ) : null}
        </form>
      </section>

      {reconcileMutation.isError ? (
        <ErrorAlert
          error={reconcileMutation.error}
          title="Depolama tutarlılığı taraması başarısız oldu"
        />
      ) : null}

      {report ? (
        <div className="space-y-4">
          {totalFindings === 0 ? (
            <div
              role="status"
              className="flex flex-col gap-1 rounded-lg border border-emerald-300 bg-emerald-50 p-4 text-xs text-emerald-950 sm:flex-row sm:items-center sm:justify-between"
            >
              <div className="flex items-center gap-2 font-semibold text-emerald-900">
                <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-700" aria-hidden="true" />
                <span>Depolama alanı ve veritabanı kayıtları tamamen tutarlı (0 bulgu).</span>
              </div>
              <span className="text-[11px] text-emerald-800">
                Kontrol zamanı: {formatDateTimeTr(report.checked_at)}
              </span>
            </div>
          ) : (
            <div
              role="alert"
              className="flex flex-col gap-1 rounded-lg border border-amber-300 bg-amber-50 p-4 text-xs text-amber-950 sm:flex-row sm:items-center sm:justify-between"
            >
              <div className="flex items-center gap-2 font-semibold text-amber-900">
                <AlertTriangle className="h-4 w-4 shrink-0 text-amber-700" aria-hidden="true" />
                <span>
                  Depolama tutarlılığı taramasında toplam {totalFindings} bulgu tespit edildi.
                  İnceleme ve manuel müdahale için sistem operasyon prosedürünü izleyin.
                </span>
              </div>
              <span className="text-[11px] text-amber-900">
                Kontrol zamanı: {formatDateTimeTr(report.checked_at)}
              </span>
            </div>
          )}

          <div className="grid grid-cols-1 gap-4 lg:grid-cols-3">
            <FindingListCard
              title="Bayat Geçici Dosyalar (stale_temp_files)"
              subtitle="Belirlenen süreden eski yarıda kalmış .tmp/*.part dosyaları"
              items={report.stale_temp_files}
              emptyLabel="Bayat geçici dosya tespit edilmedi."
              severityTone="warning"
            />
            <FindingListCard
              title="Yetim Disk Dosyaları (orphan_files)"
              subtitle="Diskte bulunan ancak veritabanında karşılığı olmayan dosyalar"
              items={report.orphan_files}
              emptyLabel="Yetim disk dosyası tespit edilmedi."
              severityTone="warning"
            />
            <FindingListCard
              title="Eksik Disk Dosyaları (missing_files)"
              subtitle="Veritabanında kayıtlı ancak diskte bulunmayan dosyalar"
              items={report.missing_files}
              emptyLabel="Eksik disk dosyası tespit edilmedi."
              severityTone="danger"
            />
          </div>
        </div>
      ) : null}
    </div>
  );
}
