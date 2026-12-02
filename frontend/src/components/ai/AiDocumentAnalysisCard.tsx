/**
 * Safe plain-text Document AI Analysis viewer card (Paket 3D-3).
 *
 * Security invariants:
 * - Strictly plain-text React rendering (NEVER dangerouslySetInnerHTML).
 * - Always displays non-binding advisory disclaimer and human verification status.
 * - Highlights prompt_injection_flagged with an explicit high-priority alert banner.
 * - Preserves exact Decimal strings from backend normalized_totals and extracted_fields.
 * - Strictly read-only: NEVER renders fake human-review approve/reject/correct buttons.
 */

import {
  AlertTriangle,
  CheckCircle2,
  ExternalLink,
  FileSearch,
  Info,
  ShieldAlert,
} from "lucide-react";
import { Link } from "react-router-dom";
import { StatusBadge } from "../ui/Feedback";
import {
  AI_REVIEW_REASON_LABEL,
  DETECTED_LANGUAGE_LABEL,
  DISCREPANCY_SEVERITY_LABEL,
  DISCREPANCY_SEVERITY_TONE,
  DISCREPANCY_SOURCE_LABEL,
  DOC_CLASSIFICATION_LABEL,
  EXTRACTION_REVIEW_STATUS_LABEL,
  EXTRACTION_REVIEW_STATUS_TONE,
  formatConfidencePercentTr,
  formatDateTimeTr,
  shortUuid,
} from "../../lib/formatters";
import type { DocumentAIAnalysisView } from "../../types/api";

interface ParsedReconciledField {
  key: string;
  label: string;
  rawValue: string | null;
  normalizedValue: string | null;
  evidenceQuote: string | null;
  evidencePage: number | null;
  verifiedInSource: boolean;
  isReliable: boolean;
}

const KNOWN_FIELD_LABELS: Array<{ key: string; label: string }> = [
  { key: "supplier_name", label: "Tedarikçi Adı" },
  { key: "supplier_tax_id", label: "Tedarikçi VKN" },
  { key: "document_number", label: "Belge / Fatura No" },
  { key: "document_date", label: "Belge Tarihi" },
  { key: "due_date", label: "Vade / Geçerlilik Tarihi" },
  { key: "currency", label: "Para Birimi" },
  { key: "subtotal", label: "Ara Toplam" },
  { key: "vat_rate", label: "KDV Oranı" },
  { key: "vat_amount", label: "KDV Tutarı" },
  { key: "grand_total", label: "Genel Toplam" },
  { key: "payment_terms", label: "Ödeme Koşulları" },
];

const NORMALIZED_TOTAL_LABELS: Array<{ key: string; label: string }> = [
  { key: "currency", label: "Para Birimi" },
  { key: "supplier_tax_id", label: "Normalize VKN" },
  { key: "document_date", label: "Belge Tarihi" },
  { key: "due_date", label: "Vade Tarihi" },
  { key: "subtotal", label: "Beyan Ara Toplam" },
  { key: "vat_rate", label: "KDV Oranı" },
  { key: "vat_amount", label: "KDV Tutarı" },
  { key: "grand_total", label: "Genel Toplam" },
  { key: "recomputed_subtotal", label: "Yeniden Hesaplanan Ara Toplam" },
  { key: "recomputed_vat_total", label: "Yeniden Hesaplanan KDV" },
  { key: "recomputed_grand_total", label: "Yeniden Hesaplanan Genel Toplam" },
];

function extractReconciledFields(
  extracted: Record<string, unknown>
): ParsedReconciledField[] {
  const rows: ParsedReconciledField[] = [];
  for (const { key, label } of KNOWN_FIELD_LABELS) {
    const raw = extracted[key];
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) continue;
    const obj = raw as Record<string, unknown>;
    const rawVal =
      obj.raw_value !== undefined && obj.raw_value !== null ? String(obj.raw_value) : null;
    const normVal =
      obj.normalized_value !== undefined && obj.normalized_value !== null
        ? String(obj.normalized_value)
        : obj.normalized_decimal !== undefined && obj.normalized_decimal !== null
          ? String(obj.normalized_decimal)
          : obj.normalized_date !== undefined && obj.normalized_date !== null
            ? String(obj.normalized_date)
            : null;
    const evidenceQuote =
      obj.evidence_quote !== undefined && obj.evidence_quote !== null
        ? String(obj.evidence_quote)
        : null;
    const evidencePage =
      typeof obj.evidence_page === "number" && Number.isFinite(obj.evidence_page)
        ? obj.evidence_page
        : null;
    if (!rawVal && !normVal && !evidenceQuote) continue;
    rows.push({
      key,
      label,
      rawValue: rawVal,
      normalizedValue: normVal,
      evidenceQuote,
      evidencePage,
      verifiedInSource: Boolean(obj.evidence_verified_in_source),
      isReliable: Boolean(obj.is_reliable),
    });
  }
  return rows;
}

export interface AiDocumentAnalysisCardProps {
  analysis: DocumentAIAnalysisView;
  documentName?: string;
  showRequestLink?: boolean;
}

export function AiDocumentAnalysisCard({
  analysis,
  documentName,
  showRequestLink = false,
}: AiDocumentAnalysisCardProps) {
  const fieldRows = extractReconciledFields(analysis.extracted_fields ?? {});
  const totalRows = NORMALIZED_TOTAL_LABELS.filter(({ key }) => {
    const val = analysis.normalized_totals?.[key];
    return val !== undefined && val !== null && String(val).trim() !== "";
  });

  return (
    <article className="space-y-4 rounded-lg border border-slate-200 bg-white p-5">
      {/* Header */}
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0 space-y-1.5">
          <div className="flex flex-wrap items-center gap-2">
            <FileSearch className="h-4 w-4 text-blue-800 shrink-0" aria-hidden="true" />
            <h4 className="text-sm font-semibold text-slate-900">
              {documentName ?? `Belge ${shortUuid(analysis.document_id)}`}
            </h4>
            <StatusBadge
              label={
                DOC_CLASSIFICATION_LABEL[analysis.document_classification] ??
                analysis.document_classification
              }
              tone="info"
            />
            <StatusBadge
              label={
                EXTRACTION_REVIEW_STATUS_LABEL[analysis.human_review_status] ??
                analysis.human_review_status
              }
              tone={EXTRACTION_REVIEW_STATUS_TONE[analysis.human_review_status] ?? "neutral"}
            />
            <StatusBadge
              label={`Güven: ${formatConfidencePercentTr(analysis.overall_confidence)}`}
              tone={Number(analysis.overall_confidence) >= 0.8 ? "success" : "warning"}
            />
          </div>
          <p className="text-xs text-slate-500 tabular-nums">
            Analiz #{analysis.analysis_seq} · Dil:{" "}
            {DETECTED_LANGUAGE_LABEL[analysis.detected_language] ?? analysis.detected_language} ·
            Sağlayıcı: {analysis.provider_name} / {analysis.model_name} ({analysis.prompt_version}) ·{" "}
            {formatDateTimeTr(analysis.created_at)}
          </p>
        </div>

        {showRequestLink ? (
          <Link
            to={`/procurement/${analysis.request_id}`}
            className="inline-flex min-h-[44px] shrink-0 items-center gap-1.5 rounded-md border border-blue-300 bg-blue-50 px-3 py-2 text-xs font-semibold text-blue-900 hover:bg-blue-100"
          >
            <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
            Satın Alma Talebini Aç
          </Link>
        ) : null}
      </div>

      {/* Mandatory Non-Binding Advisory Banner */}
      <div className="flex items-start gap-2 rounded-md border border-blue-200 bg-blue-50/70 px-3.5 py-2.5 text-xs text-blue-950">
        <Info className="mt-0.5 h-4 w-4 shrink-0 text-blue-800" aria-hidden="true" />
        <div>
          <p className="font-semibold">
            Yalnızca Danışma Amaçlıdır —{" "}
            {analysis.human_verified
              ? "İnsan doğrulamasından geçmiş destekleyici çıkarım"
              : "Henüz insan doğrulamasından geçmemiştir (bağlayıcı karar değildir)"}
          </p>
          <p className="mt-0.5 text-blue-900">{analysis.advisory_disclaimer}</p>
        </div>
      </div>

      {/* High-Priority Prompt Injection Alert */}
      {analysis.prompt_injection_flagged ? (
        <div
          role="alert"
          className="flex items-start gap-2.5 rounded-md border border-rose-300 bg-rose-50 px-3.5 py-3 text-xs text-rose-950"
        >
          <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-rose-700" aria-hidden="true" />
          <div>
            <p className="font-semibold">
              Prompt-Injection Güvenlik Uyarısı Tespit Edildi
            </p>
            <p className="mt-0.5">
              Belge içeriğinde yapay zekâ yönlendirme (prompt-injection) sinyali saptandı.
              Çıkarılan tüm alanlar yalnızca ham belge üzerinden manuel olarak doğrulanmalıdır.
            </p>
          </div>
        </div>
      ) : null}

      {/* Review Reasons */}
      {analysis.review_reasons.length > 0 ? (
        <div className="rounded-md border border-amber-200 bg-amber-50/60 px-3.5 py-2.5 text-xs text-amber-950">
          <p className="font-semibold">İnceleme Gerektiren Nedenler:</p>
          <ul className="mt-1 list-disc space-y-0.5 pl-4">
            {analysis.review_reasons.map((code) => (
              <li key={code}>{AI_REVIEW_REASON_LABEL[code] ?? code}</li>
            ))}
          </ul>
        </div>
      ) : null}

      {/* Normalized Financial Totals (Exact Backend Decimal Strings) */}
      {totalRows.length > 0 ? (
        <div>
          <h5 className="mb-2 text-xs font-semibold text-slate-600 uppercase">
            Normalize Edilmiş Finansal ve Belge Toplamları
          </h5>
          <dl className="grid grid-cols-2 gap-2.5 rounded-lg border border-slate-200 bg-slate-50 p-3 text-xs sm:grid-cols-3 lg:grid-cols-4">
            {totalRows.map(({ key, label }) => (
              <div key={key}>
                <dt className="text-[11px] text-slate-500">{label}</dt>
                <dd className="mt-0.5 font-mono font-semibold text-slate-900 tabular-nums">
                  {String(analysis.normalized_totals[key])}
                </dd>
              </div>
            ))}
          </dl>
        </div>
      ) : null}

      {/* Extracted Fields with Raw, Normalized, Evidence Quote & Page */}
      {fieldRows.length > 0 ? (
        <div>
          <h5 className="mb-2 text-xs font-semibold text-slate-600 uppercase">
            Çıkarılan Alanlar ve Belge Kanıtları ({fieldRows.length})
          </h5>
          {/* Desktop Table */}
          <div className="hidden overflow-x-auto rounded-lg border border-slate-200 md:block">
            <table className="w-full border-collapse text-left text-xs">
              <thead className="border-b border-slate-200 bg-slate-50 text-slate-600 uppercase">
                <tr>
                  <th className="px-3 py-2 font-semibold">Alan</th>
                  <th className="px-3 py-2 font-semibold">Ham Değer</th>
                  <th className="px-3 py-2 font-semibold">Normalize Değer</th>
                  <th className="px-3 py-2 font-semibold">Kanıt Alıntısı ve Sayfa</th>
                  <th className="px-3 py-2 font-semibold">Durum</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200">
                {fieldRows.map((row) => (
                  <tr key={row.key}>
                    <td className="px-3 py-2 font-medium text-slate-900">{row.label}</td>
                    <td className="px-3 py-2 text-slate-700 break-words">
                      {row.rawValue ?? "—"}
                    </td>
                    <td className="px-3 py-2 font-mono text-slate-900 tabular-nums">
                      {row.normalizedValue ?? "—"}
                    </td>
                    <td className="px-3 py-2 text-slate-600">
                      {row.evidenceQuote ? (
                        <div>
                          <p className="italic text-slate-700">“{row.evidenceQuote}”</p>
                          {row.evidencePage !== null ? (
                            <span className="text-[11px] font-medium text-slate-500">
                              Sayfa {row.evidencePage}
                            </span>
                          ) : null}
                        </div>
                      ) : (
                        "—"
                      )}
                    </td>
                    <td className="px-3 py-2">
                      {row.verifiedInSource ? (
                        <span className="inline-flex items-center gap-1 text-emerald-800">
                          <CheckCircle2 className="h-3.5 w-3.5" aria-hidden="true" />
                          Kanıt Doğrulandı
                        </span>
                      ) : (
                        <span className="text-amber-800">Manuel Kontrol</span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          {/* Mobile Cards */}
          <div className="space-y-2 md:hidden">
            {fieldRows.map((row) => (
              <div
                key={row.key}
                className="rounded-md border border-slate-200 bg-slate-50 p-3 text-xs space-y-1"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="font-semibold text-slate-900">{row.label}</span>
                  <span className="font-mono font-medium text-slate-800">
                    {row.normalizedValue ?? row.rawValue ?? "—"}
                  </span>
                </div>
                {row.rawValue && row.normalizedValue && row.rawValue !== row.normalizedValue ? (
                  <p className="text-slate-600">Ham: {row.rawValue}</p>
                ) : null}
                {row.evidenceQuote ? (
                  <p className="italic text-slate-600">
                    “{row.evidenceQuote}”
                    {row.evidencePage !== null ? ` (Sayfa ${row.evidencePage})` : ""}
                  </p>
                ) : null}
              </div>
            ))}
          </div>
        </div>
      ) : null}

      {/* Discrepancies */}
      {analysis.discrepancies.length > 0 ? (
        <div>
          <h5 className="mb-2 flex items-center gap-1.5 text-xs font-semibold text-slate-600 uppercase">
            <AlertTriangle className="h-3.5 w-3.5 text-amber-700" aria-hidden="true" />
            Tespit Edilen Uyuşmazlıklar ({analysis.discrepancies.length})
          </h5>
          <ul className="space-y-2">
            {analysis.discrepancies.map((disc) => (
              <li
                key={disc.id}
                className="rounded-md border border-slate-200 bg-slate-50/80 p-3 text-xs space-y-1"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-mono font-semibold text-slate-900">
                      {disc.discrepancy_code}
                    </span>
                    <StatusBadge
                      label={DISCREPANCY_SEVERITY_LABEL[disc.severity] ?? disc.severity}
                      tone={DISCREPANCY_SEVERITY_TONE[disc.severity] ?? "neutral"}
                    />
                    <span className="rounded bg-white px-2 py-0.5 text-[11px] text-slate-600 ring-1 ring-slate-200">
                      {DISCREPANCY_SOURCE_LABEL[disc.data_source] ?? disc.data_source}
                    </span>
                  </div>
                  <span className="font-mono text-[11px] text-slate-500">{disc.field_path}</span>
                </div>
                <p className="text-slate-800">{disc.detail}</p>
                {disc.user_declared_value !== null || disc.ai_extracted_value !== null ? (
                  <div className="flex flex-wrap gap-4 text-[11px] text-slate-600">
                    <span>
                      Kullanıcı Beyanı:{" "}
                      <strong className="font-mono text-slate-900">
                        {disc.user_declared_value ?? "—"}
                      </strong>
                    </span>
                    <span>
                      AI Çıkarımı:{" "}
                      <strong className="font-mono text-slate-900">
                        {disc.ai_extracted_value ?? "—"}
                      </strong>
                    </span>
                  </div>
                ) : null}
                {disc.evidence_quote ? (
                  <p className="italic text-slate-600">
                    Kanıt: “{disc.evidence_quote}”
                    {disc.evidence_page !== null ? ` (Sayfa ${disc.evidence_page})` : ""}
                  </p>
                ) : null}
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </article>
  );
}
