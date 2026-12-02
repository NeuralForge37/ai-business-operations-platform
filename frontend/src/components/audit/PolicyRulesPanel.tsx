/**
 * Policy Rules Viewer & System Admin Editor (GET / PATCH /api/v1/policy-rules).
 *
 * Security & Contract invariants:
 * - All authenticated roles may read GET /policy-rules.
 * - Editing (PATCH /policy-rules/{rule_code}) is strictly restricted to system_admin.
 * - NO POST /policy-rules creation UI (endpoint does not exist in backend).
 * - Always sends expected_version = rule.version for optimistic locking.
 * - On 409 VERSION_CONFLICT, informs the user and refetches fresh policy rules automatically.
 * - Mandatory reason (5..300 chars).
 * - Special AI_PRECHECK_GATE validation:
 *   * min_base_amount must be a non-negative Decimal string (never JSON float/number).
 *   * required_doc_types must be a non-empty unique array of valid DocumentType values.
 *   * "enabled" key inside config is strictly forbidden (activation uses top-level is_active).
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, Edit3, Info, RefreshCw, Save, ShieldCheck, X } from "lucide-react";
import { useState, type FormEvent } from "react";
import { EmptyState, ErrorAlert, LoadingSkeleton, StatusBadge } from "../ui/Feedback";
import { useToast } from "../ui/Toast";
import { ApiError } from "../../lib/apiClient";
import { fetchPolicyRules, updatePolicyRule } from "../../lib/auditApi";
import {
  DOCUMENT_TYPE_LABEL,
  formatDateTimeTr,
  POLICY_RULE_TYPE_LABEL,
  POLICY_RULE_TYPE_TONE,
  shortUuid,
} from "../../lib/formatters";
import type { DocumentType, PolicyRuleRead, Role } from "../../types/api";

interface PolicyRulesPanelProps {
  role: Role;
}

const VALID_DOC_TYPES: readonly DocumentType[] = [
  "QUOTE",
  "INVOICE",
  "SPEC",
  "CONTRACT",
  "OTHER",
];

const DECIMAL_NON_NEGATIVE_RE = /^\d+(?:\.\d{1,6})?$/;

function isPrecheckGateRule(rule: PolicyRuleRead): boolean {
  return rule.rule_type === "AI_PRECHECK_GATE" || rule.rule_code === "POL-AI-PRECHECK";
}

function validateConfigJson(
  rawJson: string,
  rule: PolicyRuleRead
): { ok: true; parsed: Record<string, unknown> } | { ok: false; error: string } {
  let parsed: unknown;
  try {
    parsed = JSON.parse(rawJson);
  } catch {
    return {
      ok: false,
      error: "Yapılandırma geçerli bir JSON nesnesi olmalıdır. Söz dizimini kontrol edin.",
    };
  }

  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
    return {
      ok: false,
      error: "Yapılandırma üst düzeyde bir JSON nesnesi ({ ... }) olmalıdır.",
    };
  }

  const record = parsed as Record<string, unknown>;

  if (isPrecheckGateRule(rule)) {
    if ("enabled" in record) {
      return {
        ok: false,
        error:
          "AI_PRECHECK_GATE config içinde 'enabled' anahtarına izin verilmez. Açma/kapama yalnızca üst seviyedeki 'Kural Aktif (is_active)' seçeneğiyle yapılır.",
      };
    }

    const allowedKeys = new Set(["min_base_amount", "required_doc_types"]);
    const unknownKeys = Object.keys(record).filter((k) => !allowedKeys.has(k));
    if (unknownKeys.length > 0) {
      return {
        ok: false,
        error: `AI_PRECHECK_GATE config yalnızca 'min_base_amount' ve 'required_doc_types' alanlarını kabul eder (bilinmeyen: ${unknownKeys.join(", ")}).`,
      };
    }

    const minAmount = record.min_base_amount;
    if (typeof minAmount !== "string") {
      return {
        ok: false,
        error:
          "AI_PRECHECK_GATE için 'min_base_amount' JSON sayı/float değil, negatif olmayan Decimal metin (örn. \"0.00\" veya \"25000.00\") olmalıdır.",
      };
    }
    const trimmedAmount = minAmount.trim();
    if (!DECIMAL_NON_NEGATIVE_RE.test(trimmedAmount)) {
      return {
        ok: false,
        error:
          "'min_base_amount' negatif olmayan geçerli bir Decimal metin olmalıdır (örn. \"0.00\").",
      };
    }

    const docTypes = record.required_doc_types;
    if (!Array.isArray(docTypes) || docTypes.length === 0) {
      return {
        ok: false,
        error:
          "'required_doc_types' en az bir belge türü içeren boş olmayan bir dizi olmalıdır.",
      };
    }

    const seen = new Set<string>();
    for (const item of docTypes) {
      if (typeof item !== "string" || !VALID_DOC_TYPES.includes(item as DocumentType)) {
        return {
          ok: false,
          error: `'required_doc_types' yalnızca şu değerleri içerebilir: ${VALID_DOC_TYPES.join(", ")}.`,
        };
      }
      if (seen.has(item)) {
        return {
          ok: false,
          error: `'required_doc_types' benzersiz değerler içermelidir (tekrarlanan: ${item}).`,
        };
      }
      seen.add(item);
    }
  }

  return { ok: true, parsed: record };
}

export function PolicyRulesPanel({ role }: PolicyRulesPanelProps) {
  const isAdmin = role === "system_admin";
  const queryClient = useQueryClient();
  const { pushToast } = useToast();

  const [editingRule, setEditingRule] = useState<PolicyRuleRead | null>(null);
  const [editIsActive, setEditIsActive] = useState<boolean>(true);
  const [editConfigJson, setEditConfigJson] = useState<string>("{}");
  const [editReason, setEditReason] = useState<string>("");
  const [validationError, setValidationError] = useState<string | null>(null);
  const [conflictNotice, setConflictNotice] = useState<string | null>(null);

  // Structured convenience state for AI_PRECHECK_GATE
  const [gateMinAmount, setGateMinAmount] = useState<string>("0.00");
  const [gateDocTypes, setGateDocTypes] = useState<DocumentType[]>(["QUOTE"]);

  const rulesQuery = useQuery({
    queryKey: ["audit", "policy-rules"],
    queryFn: fetchPolicyRules,
  });

  const updateMutation = useMutation({
    mutationFn: async (params: {
      ruleCode: string;
      config: Record<string, unknown>;
      isActive: boolean;
      expectedVersion: number;
      reason: string;
    }) =>
      updatePolicyRule(params.ruleCode, {
        config: params.config,
        is_active: params.isActive,
        expected_version: params.expectedVersion,
        reason: params.reason,
      }),
    onSuccess: async (updated) => {
      setConflictNotice(null);
      setValidationError(null);
      setEditingRule(null);
      pushToast(
        "success",
        `Politika kuralı (${updated.rule_code}) v${updated.version} olarak güncellendi.`
      );
      await queryClient.invalidateQueries({ queryKey: ["audit", "policy-rules"] });
    },
    onError: async (err) => {
      if (err instanceof ApiError && err.status === 409 && err.code === "VERSION_CONFLICT") {
        setConflictNotice(
          "Sürüm çakışması (409 VERSION_CONFLICT): Bu politika kuralı başka bir yönetici tarafından güncellendi. Güncel kural listesi yeniden yüklendi; lütfen son sürümü inceleyip tekrar deneyin."
        );
        setEditingRule(null);
        await queryClient.invalidateQueries({ queryKey: ["audit", "policy-rules"] });
      }
    },
  });

  function openEditor(rule: PolicyRuleRead) {
    setEditingRule(rule);
    setEditIsActive(rule.is_active);
    setEditConfigJson(JSON.stringify(rule.config, null, 2));
    setEditReason("");
    setValidationError(null);
    setConflictNotice(null);
    updateMutation.reset();

    if (isPrecheckGateRule(rule)) {
      const amt =
        typeof rule.config.min_base_amount === "string"
          ? rule.config.min_base_amount
          : "0.00";
      const rawTypes = Array.isArray(rule.config.required_doc_types)
        ? rule.config.required_doc_types.filter(
            (t): t is DocumentType =>
              typeof t === "string" && VALID_DOC_TYPES.includes(t as DocumentType)
          )
        : (["QUOTE"] as DocumentType[]);
      setGateMinAmount(amt);
      setGateDocTypes(rawTypes.length > 0 ? Array.from(new Set(rawTypes)) : ["QUOTE"]);
    }
  }

  function syncGateHelperToJson(nextAmount: string, nextTypes: DocumentType[]) {
    setGateMinAmount(nextAmount);
    setGateDocTypes(nextTypes);
    setEditConfigJson(
      JSON.stringify(
        {
          min_base_amount: nextAmount,
          required_doc_types: nextTypes,
        },
        null,
        2
      )
    );
  }

  function toggleGateDocType(docType: DocumentType) {
    const exists = gateDocTypes.includes(docType);
    const next = exists
      ? gateDocTypes.filter((t) => t !== docType)
      : [...gateDocTypes, docType];
    syncGateHelperToJson(gateMinAmount, next);
  }

  function handleSaveRule(e: FormEvent) {
    e.preventDefault();
    if (!editingRule || !isAdmin || updateMutation.isPending) return;

    setValidationError(null);
    const trimmedReason = editReason.trim();
    if (trimmedReason.length < 5 || trimmedReason.length > 300) {
      setValidationError(
        "Güncelleme gerekçesi (reason) zorunludur ve 5 ile 300 karakter arasında olmalıdır."
      );
      return;
    }

    const configCheck = validateConfigJson(editConfigJson, editingRule);
    if (!configCheck.ok) {
      setValidationError(configCheck.error);
      return;
    }

    updateMutation.mutate({
      ruleCode: editingRule.rule_code,
      config: configCheck.parsed,
      isActive: editIsActive,
      expectedVersion: editingRule.version,
      reason: trimmedReason,
    });
  }

  const rules = rulesQuery.data ?? [];

  return (
    <div className="space-y-4">
      <div className="flex flex-col gap-2 rounded-md border border-slate-200 bg-slate-50/80 px-3.5 py-2.5 text-xs text-slate-700 sm:flex-row sm:items-center sm:justify-between">
        <div className="flex items-start gap-2">
          <Info className="mt-0.5 h-4 w-4 shrink-0 text-slate-600" aria-hidden="true" />
          <p>
            {isAdmin
              ? "Sistem Yöneticisi mevcut politika kurallarını sürüm kilidi (expected_version) ve zorunlu gerekçe ile güncelleyebilir. Yeni kural oluşturma (POST) API'si backend'de bulunmamaktadır."
              : "Politika kuralları rolünüz için salt-okunur görüntülenir. Güncelleme yetkisi yalnızca Sistem Yöneticisine aittir."}
          </p>
        </div>
        <button
          type="button"
          onClick={() => void rulesQuery.refetch()}
          disabled={rulesQuery.isFetching}
          className="inline-flex min-h-[44px] shrink-0 items-center justify-center gap-1.5 rounded-md border border-slate-300 bg-white px-3 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
        >
          <RefreshCw
            className={`h-3.5 w-3.5 ${rulesQuery.isFetching ? "animate-spin" : ""}`}
            aria-hidden="true"
          />
          Listeyi Yenile
        </button>
      </div>

      {conflictNotice ? (
        <div
          role="alert"
          className="flex items-start gap-2.5 rounded-md border border-amber-300 bg-amber-50 p-3.5 text-xs text-amber-950"
        >
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-700" aria-hidden="true" />
          <p>{conflictNotice}</p>
        </div>
      ) : null}

      {updateMutation.isError &&
      !(
        updateMutation.error instanceof ApiError &&
        updateMutation.error.code === "VERSION_CONFLICT"
      ) ? (
        <ErrorAlert
          error={updateMutation.error}
          title="Politika kuralı güncellenemedi"
        />
      ) : null}

      {rulesQuery.isLoading ? (
        <LoadingSkeleton rows={4} label="Politika kuralları yükleniyor..." />
      ) : rulesQuery.isError ? (
        <ErrorAlert
          error={rulesQuery.error}
          title="Politika kuralları alınamadı"
          onRetry={() => void rulesQuery.refetch()}
        />
      ) : rules.length === 0 ? (
        <EmptyState
          title="Tanımlı politika kuralı bulunamadı"
          description="Sistemde kayıtlı politika kuralı bulunmamaktadır."
        />
      ) : (
        <div className="space-y-3">
          {rules.map((rule) => {
            const isGate = isPrecheckGateRule(rule);
            const isEditing = editingRule?.rule_code === rule.rule_code;

            return (
              <article
                key={rule.id}
                className={`rounded-lg border bg-white p-4 space-y-3 ${
                  isEditing ? "border-blue-400 ring-1 ring-blue-200" : "border-slate-200"
                }`}
              >
                <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
                  <div className="min-w-0 space-y-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-mono text-sm font-semibold text-slate-900">
                        {rule.rule_code}
                      </span>
                      <StatusBadge
                        label={POLICY_RULE_TYPE_LABEL[rule.rule_type] ?? rule.rule_type}
                        tone={POLICY_RULE_TYPE_TONE[rule.rule_type] ?? "neutral"}
                      />
                      <StatusBadge
                        label={rule.is_active ? "Aktif" : "Pasif"}
                        tone={rule.is_active ? "success" : "neutral"}
                      />
                      <span className="rounded bg-slate-100 px-2 py-0.5 font-mono text-[11px] font-medium text-slate-700">
                        v{rule.version}
                      </span>
                    </div>
                    <p className="text-sm font-medium text-slate-800">{rule.name}</p>
                    <p className="text-xs text-slate-500">
                      Son güncelleme: {formatDateTimeTr(rule.updated_at)}
                      {rule.updated_by ? ` · Güncelleyen: ${shortUuid(rule.updated_by)}` : ""}
                    </p>
                  </div>

                  {isAdmin ? (
                    <button
                      type="button"
                      onClick={() => (isEditing ? setEditingRule(null) : openEditor(rule))}
                      className="inline-flex min-h-[44px] shrink-0 items-center justify-center gap-1.5 rounded-md border border-slate-300 bg-white px-3.5 py-2 text-xs font-semibold text-slate-800 hover:bg-slate-50"
                    >
                      {isEditing ? (
                        <>
                          <X className="h-3.5 w-3.5" aria-hidden="true" />
                          Düzenlemeyi Kapat
                        </>
                      ) : (
                        <>
                          <Edit3 className="h-3.5 w-3.5" aria-hidden="true" />
                          Kuralı Düzenle
                        </>
                      )}
                    </button>
                  ) : null}
                </div>

                {/* Read-only config view when not editing */}
                {!isEditing ? (
                  <pre className="overflow-x-auto rounded-md border border-slate-200 bg-slate-50 p-3 font-mono text-xs text-slate-800">
                    {JSON.stringify(rule.config, null, 2)}
                  </pre>
                ) : null}

                {/* System Admin Inline Editor */}
                {isAdmin && isEditing ? (
                  <form
                    onSubmit={handleSaveRule}
                    className="space-y-4 border-t border-slate-200 pt-4"
                  >
                    {isGate ? (
                      <div className="rounded-md border border-amber-200 bg-amber-50 p-3.5 text-xs text-amber-950 space-y-2">
                        <p className="flex items-center gap-1.5 font-semibold text-amber-900">
                          <ShieldCheck className="h-4 w-4 shrink-0" aria-hidden="true" />
                          AI Ön Kontrol Kapısı (AI_PRECHECK_GATE) Doğrulama Kuralları
                        </p>
                        <ul className="list-disc pl-5 space-y-1">
                          <li>
                            <code>min_base_amount</code> yalnızca negatif olmayan{" "}
                            <strong>Decimal metin</strong> olmalıdır (örn. <code>"0.00"</code>{" "}
                            veya <code>"25000.00"</code>). JSON float/sayı kabul edilmez.
                          </li>
                          <li>
                            <code>required_doc_types</code> benzersiz ve boş olmayan bir belge
                            türü dizisi olmalıdır (<code>QUOTE</code>, <code>INVOICE</code>,{" "}
                            <code>SPEC</code>, <code>CONTRACT</code>, <code>OTHER</code>).
                          </li>
                          <li>
                            <code>config</code> içinde <code>enabled</code> anahtarına izin
                            verilmez; kapıyı açıp kapatmak yalnızca üst seviyedeki{" "}
                            <strong>Kural Aktif (is_active)</strong> seçeneğiyle yapılır.
                          </li>
                        </ul>

                        <div className="grid grid-cols-1 gap-3 pt-2 sm:grid-cols-2">
                          <div>
                            <label
                              htmlFor="gate-min-amount"
                              className="mb-1 block text-xs font-semibold text-amber-950"
                            >
                              Asgari Temel Tutar (min_base_amount — Decimal metin)
                            </label>
                            <input
                              id="gate-min-amount"
                              type="text"
                              value={gateMinAmount}
                              onChange={(e) =>
                                syncGateHelperToJson(e.target.value, gateDocTypes)
                              }
                              placeholder="0.00"
                              className="min-h-[44px] w-full rounded-md border border-amber-300 bg-white px-3 py-2 font-mono text-sm text-slate-900"
                            />
                          </div>
                          <div>
                            <span className="mb-1 block text-xs font-semibold text-amber-950">
                              Zorunlu Belge Türleri (required_doc_types)
                            </span>
                            <div className="flex flex-wrap gap-2 pt-1">
                              {VALID_DOC_TYPES.map((dt) => {
                                const checked = gateDocTypes.includes(dt);
                                return (
                                  <label
                                    key={dt}
                                    className="inline-flex min-h-[36px] cursor-pointer items-center gap-1.5 rounded border border-amber-300 bg-white px-2.5 py-1 text-xs text-slate-800"
                                  >
                                    <input
                                      type="checkbox"
                                      checked={checked}
                                      onChange={() => toggleGateDocType(dt)}
                                    />
                                    <span>
                                      {DOCUMENT_TYPE_LABEL[dt]} ({dt})
                                    </span>
                                  </label>
                                );
                              })}
                            </div>
                          </div>
                        </div>
                      </div>
                    ) : null}

                    <div className="flex flex-wrap items-center justify-between gap-3">
                      <label className="inline-flex min-h-[44px] cursor-pointer items-center gap-2 text-xs font-semibold text-slate-800">
                        <input
                          type="checkbox"
                          checked={editIsActive}
                          onChange={(e) => setEditIsActive(e.target.checked)}
                          className="h-4 w-4 rounded border-slate-300 text-blue-800"
                        />
                        <span>Kural Aktif (is_active)</span>
                      </label>
                      <span className="font-mono text-xs text-slate-600">
                        Gönderilecek sürüm kilidi: expected_version={rule.version}
                      </span>
                    </div>

                    <div>
                      <label
                        htmlFor={`policy-config-${rule.rule_code}`}
                        className="mb-1 block text-xs font-semibold text-slate-700"
                      >
                        Kural Yapılandırması (JSON config)
                      </label>
                      <textarea
                        id={`policy-config-${rule.rule_code}`}
                        rows={6}
                        value={editConfigJson}
                        onChange={(e) => setEditConfigJson(e.target.value)}
                        className="w-full rounded-md border border-slate-300 bg-white p-3 font-mono text-xs text-slate-900"
                      />
                    </div>

                    <div>
                      <label
                        htmlFor={`policy-reason-${rule.rule_code}`}
                        className="mb-1 block text-xs font-semibold text-slate-700"
                      >
                        Değişiklik Gerekçesi (Zorunlu, 5–300 karakter)
                      </label>
                      <input
                        id={`policy-reason-${rule.rule_code}`}
                        type="text"
                        maxLength={300}
                        value={editReason}
                        onChange={(e) => setEditReason(e.target.value)}
                        placeholder="Örn: 2026 Q2 satın alma eşiği güncellemesi"
                        className="min-h-[44px] w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
                      />
                      <p className="mt-1 text-[11px] text-slate-500">
                        {editReason.trim().length} / 300 karakter (en az 5 karakter)
                      </p>
                    </div>

                    {validationError ? (
                      <div
                        role="alert"
                        className="rounded-md border border-rose-300 bg-rose-50 px-3.5 py-2.5 text-xs text-rose-900"
                      >
                        {validationError}
                      </div>
                    ) : null}

                    <div className="flex flex-wrap items-center justify-end gap-2">
                      <button
                        type="button"
                        onClick={() => setEditingRule(null)}
                        className="min-h-[44px] rounded-md border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
                      >
                        Vazgeç
                      </button>
                      <button
                        type="submit"
                        disabled={updateMutation.isPending}
                        className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md bg-blue-800 px-4 py-2 text-xs font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
                      >
                        <Save className="h-3.5 w-3.5" aria-hidden="true" />
                        {updateMutation.isPending ? "Kaydediliyor..." : "Değişiklikleri Kaydet"}
                      </button>
                    </div>
                  </form>
                ) : null}
              </article>
            );
          })}
        </div>
      )}
    </div>
  );
}
