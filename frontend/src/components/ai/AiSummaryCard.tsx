/**
 * Safe plain-text Advisory Request AI Summary viewer card (Paket 3D-3).
 *
 * Security & Contract invariants:
 * - Explicitly marks summary as advisory_only=true, is_binding_decision=false.
 * - Renders summary_text, key_findings, discrepancy_highlights, recommended_human_checks,
 *   and version-pinned policy citations strictly as plain text (NEVER dangerouslySetInnerHTML).
 * - Does NOT invent /policy-documents links (no policy_documents HTTP router exists on backend).
 */

import { BookOpen, CheckSquare, Info, Sparkles } from "lucide-react";
import { StatusBadge } from "../ui/Feedback";
import { formatDateTimeTr, shortUuid } from "../../lib/formatters";
import type { RequestAISummaryView } from "../../types/api";

export function AiSummaryCard({ summary }: { summary: RequestAISummaryView }) {
  return (
    <article className="space-y-4 rounded-lg border border-slate-200 bg-white p-5">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <Sparkles className="h-4 w-4 text-blue-800 shrink-0" aria-hidden="true" />
            <h4 className="text-sm font-semibold text-slate-900">
              Danışma Amaçlı Talep AI Yönetici Özeti (#{summary.summary_seq})
            </h4>
            <StatusBadge label="Danışma Amaçlı — Bağlayıcı Değildir" tone="info" />
          </div>
          <p className="mt-1 text-xs text-slate-500 tabular-nums">
            Talep Sürümü: v{summary.request_version_at_run} · Sağlayıcı: {summary.provider_name} /{" "}
            {summary.model_name} ({summary.prompt_version}) · {formatDateTimeTr(summary.created_at)}
          </p>
        </div>
      </div>

      {/* Non-binding Disclaimer Banner */}
      <div className="flex items-start gap-2 rounded-md border border-blue-200 bg-blue-50/70 px-3.5 py-2.5 text-xs text-blue-950">
        <Info className="mt-0.5 h-4 w-4 shrink-0 text-blue-800" aria-hidden="true" />
        <p>{summary.disclaimer}</p>
      </div>

      {/* Main Summary Text */}
      <div className="rounded-md border border-slate-200 bg-slate-50/70 p-4">
        <p className="whitespace-pre-wrap text-sm leading-relaxed text-slate-800">
          {summary.summary_text}
        </p>
      </div>

      {/* Findings & Highlights Grid */}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        {summary.key_findings.length > 0 ? (
          <div className="rounded-lg border border-slate-200 p-3.5">
            <h5 className="text-xs font-semibold text-slate-700 uppercase">Önemli Bulgular</h5>
            <ul className="mt-2 list-disc space-y-1 pl-4 text-xs text-slate-700">
              {summary.key_findings.map((item, idx) => (
                <li key={`kf-${idx}`}>{item}</li>
              ))}
            </ul>
          </div>
        ) : null}

        {summary.discrepancy_highlights.length > 0 ? (
          <div className="rounded-lg border border-amber-200 bg-amber-50/40 p-3.5">
            <h5 className="text-xs font-semibold text-amber-900 uppercase">
              Uyuşmazlık Vurguları
            </h5>
            <ul className="mt-2 list-disc space-y-1 pl-4 text-xs text-amber-950">
              {summary.discrepancy_highlights.map((item, idx) => (
                <li key={`dh-${idx}`}>{item}</li>
              ))}
            </ul>
          </div>
        ) : null}
      </div>

      {/* Recommended Human Checks */}
      {summary.recommended_human_checks.length > 0 ? (
        <div className="rounded-lg border border-emerald-200 bg-emerald-50/40 p-3.5">
          <h5 className="flex items-center gap-1.5 text-xs font-semibold text-emerald-950 uppercase">
            <CheckSquare className="h-3.5 w-3.5" aria-hidden="true" />
            İnsan Onaycı İçin Önerilen Kontroller
          </h5>
          <ul className="mt-2 list-disc space-y-1 pl-4 text-xs text-emerald-950">
            {summary.recommended_human_checks.map((item, idx) => (
              <li key={`rhc-${idx}`}>{item}</li>
            ))}
          </ul>
        </div>
      ) : null}

      {/* Version-Pinned Policy Citations */}
      {summary.citations.length > 0 ? (
        <div className="space-y-2">
          <h5 className="flex items-center gap-1.5 text-xs font-semibold text-slate-700 uppercase">
            <BookOpen className="h-3.5 w-3.5 text-blue-800" aria-hidden="true" />
            Kaynak Politika Atıfları ({summary.citations.length})
          </h5>
          <ul className="space-y-2">
            {summary.citations.map((cit) => (
              <li
                key={cit.id}
                className="rounded-md border border-slate-200 bg-slate-50/80 p-3 text-xs space-y-1"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-mono font-semibold text-blue-900">
                      {cit.policy_code} v{cit.policy_version}
                    </span>
                    <span className="rounded bg-white px-2 py-0.5 font-mono text-[11px] text-slate-600 ring-1 ring-slate-200">
                      {cit.section_ref}
                    </span>
                    <span className="font-semibold text-slate-900">{cit.heading}</span>
                  </div>
                  <span className="font-mono text-[11px] text-slate-400">
                    SHA: {shortUuid(cit.chunk_sha256)}
                  </span>
                </div>
                <blockquote className="border-l-2 border-blue-300 pl-2.5 italic text-slate-700">
                  “{cit.quoted_excerpt}”
                </blockquote>
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </article>
  );
}
