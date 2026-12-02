/**
 * Audit, Policy Rules, and Storage Diagnostics Page (/reports) — Paket 3D-4.
 *
 * Security & Scope invariants:
 * - Strictly restricted to finance_officer and system_admin (RequireRole + component guard).
 * - Other 4 roles (employee, department_manager, procurement_officer, hr_officer) NEVER trigger
 *   any audit, reconciliation, or policy-rule API requests.
 * - finance_officer: sees Audit Logs & Integrity (without AUTH_SECURITY filter, IP hidden) and
 *   read-only Policy Rules. Storage Reconciliation tab is completely omitted.
 * - system_admin: sees all 3 audit categories (BUSINESS_OPERATIONS masked summary note),
 *   editable Policy Rules, and read-only Storage Reconciliation diagnostics.
 * - No fabricated /reports analytics, charts, CSV/PDF exports, or auto-repair actions.
 */

import { ShieldCheck } from "lucide-react";
import { useState } from "react";
import { AuditLogsPanel } from "../components/audit/AuditLogsPanel";
import { AuditVerifyBanner } from "../components/audit/AuditVerifyBanner";
import { PolicyRulesPanel } from "../components/audit/PolicyRulesPanel";
import { StorageReconcilePanel } from "../components/audit/StorageReconcilePanel";
import { StatusBadge } from "../components/ui/Feedback";
import { useAuth } from "../context/AuthContext";
import { ROLE_LABELS_TR } from "../lib/navigation";

type AuditTabKey = "audit_logs" | "policy_rules" | "storage_reconcile";

export function AuditReportsPage() {
  const { user } = useAuth();
  const [activeTab, setActiveTab] = useState<AuditTabKey>("audit_logs");

  if (!user) return null;

  const role = user.role;
  const isFinance = role === "finance_officer";
  const isAdmin = role === "system_admin";

  // Hard guard: never mount child queries for unauthorized roles
  if (!isFinance && !isAdmin) {
    return null;
  }

  // Ensure non-admin can never land on storage_reconcile tab
  const effectiveTab: AuditTabKey =
    !isAdmin && activeTab === "storage_reconcile" ? "audit_logs" : activeTab;

  return (
    <div className="space-y-6">
      {/* Page Header & Tab Navigation */}
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <ShieldCheck className="h-5 w-5 text-blue-800 shrink-0" aria-hidden="true" />
              <h2 className="text-lg font-semibold text-slate-900">
                Denetim Kayıtları ve Sistem Kontrolleri
              </h2>
              <StatusBadge label={ROLE_LABELS_TR[role]} tone="info" />
            </div>
            <p className="mt-1 text-sm text-slate-600">
              SHA-256 hash zincirli denetim defterini inceleyin, zincir bütünlüğünü doğrulayın,
              politika kurallarını yönetin
              {isAdmin ? " ve depolama tutarlılığı teşhisini çalıştırın." : "."}
            </p>
            <p className="mt-1 text-xs text-slate-500">
              Not: Analitik/özet raporlama (<code>/reports/*</code>) veya CSV/PDF dışa aktarım
              uç noktaları mevcut backend kapsamında yer almamaktadır; yalnızca gerçek denetim ve
              politika servisleri sunulmaktadır.
            </p>
          </div>
        </div>

        <div
          role="tablist"
          aria-label="Denetim ve sistem kontrol sekmeleri"
          className="mt-4 flex flex-wrap gap-2 border-t border-slate-200 pt-3"
        >
          <button
            type="button"
            role="tab"
            aria-selected={effectiveTab === "audit_logs"}
            onClick={() => setActiveTab("audit_logs")}
            className={`min-h-[44px] rounded-md px-3.5 py-2 text-xs font-semibold transition-colors ${
              effectiveTab === "audit_logs"
                ? "bg-blue-800 text-white"
                : "border border-slate-300 bg-white text-slate-700 hover:bg-slate-50"
            }`}
          >
            Denetim Kayıtları ve Bütünlük
          </button>

          <button
            type="button"
            role="tab"
            aria-selected={effectiveTab === "policy_rules"}
            onClick={() => setActiveTab("policy_rules")}
            className={`min-h-[44px] rounded-md px-3.5 py-2 text-xs font-semibold transition-colors ${
              effectiveTab === "policy_rules"
                ? "bg-blue-800 text-white"
                : "border border-slate-300 bg-white text-slate-700 hover:bg-slate-50"
            }`}
          >
            Politika Kuralları
          </button>

          {isAdmin ? (
            <button
              type="button"
              role="tab"
              aria-selected={effectiveTab === "storage_reconcile"}
              onClick={() => setActiveTab("storage_reconcile")}
              className={`min-h-[44px] rounded-md px-3.5 py-2 text-xs font-semibold transition-colors ${
                effectiveTab === "storage_reconcile"
                  ? "bg-blue-800 text-white"
                  : "border border-slate-300 bg-white text-slate-700 hover:bg-slate-50"
              }`}
            >
              Depolama Tutarlılığı
            </button>
          ) : null}
        </div>
      </section>

      {/* Active Tab Content */}
      {effectiveTab === "audit_logs" ? (
        <div role="tabpanel" aria-label="Denetim Kayıtları ve Bütünlük" className="space-y-5">
          <AuditVerifyBanner />
          <AuditLogsPanel role={role} />
        </div>
      ) : null}

      {effectiveTab === "policy_rules" ? (
        <div role="tabpanel" aria-label="Politika Kuralları">
          <PolicyRulesPanel role={role} />
        </div>
      ) : null}

      {isAdmin && effectiveTab === "storage_reconcile" ? (
        <div role="tabpanel" aria-label="Depolama Tutarlılığı">
          <StorageReconcilePanel role={role} />
        </div>
      ) : null}
    </div>
  );
}
