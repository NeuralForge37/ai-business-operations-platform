/**
 * Cryptographic SHA-256 audit hash-chain verification banner (GET /api/v1/audit/verify).
 *
 * Security invariants:
 * - Never auto-marks the chain as verified; verification is explicitly triggered by the user.
 * - Clearly distinguishes valid vs. broken chain states with first_broken_sequence & reason.
 * - Always displays an honest security disclosure separating tamper-evidence from absolute
 *   immutability (no external WORM/HSM/TSA anchor against privileged DBA rewrite).
 */

import { useMutation } from "@tanstack/react-query";
import { CheckCircle2, Info, ShieldAlert, ShieldCheck } from "lucide-react";
import { ErrorAlert, StatusBadge } from "../ui/Feedback";
import { verifyAuditChain } from "../../lib/auditApi";
import { formatDateTimeTr } from "../../lib/formatters";
import type { AuditVerifyResponse } from "../../types/api";

export const AUDIT_HASH_SECURITY_DISCLOSURE =
  "Hash zinciri, kayıtların normal uygulama akışında değiştirilmesi veya silinmesi gibi müdahaleleri tespit etmeye yardımcı olan kurcalama-belirleyici bir mekanizmadır. Tek başına ayrıcalıklı veritabanı yöneticisinin tüm zinciri yeniden oluşturmasını engellemez. Harici WORM, imzalı checkpoint veya zaman damgası çapası mevcut değildir.";

export function AuditVerifyBanner() {
  const verifyMutation = useMutation<AuditVerifyResponse, unknown, void>({
    mutationFn: () => verifyAuditChain(),
  });

  const result = verifyMutation.data ?? null;

  return (
    <section
      aria-label="Hash zinciri bütünlük doğrulaması"
      className="rounded-lg border border-slate-200 bg-white p-5 space-y-4"
    >
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <ShieldCheck className="h-5 w-5 text-blue-800 shrink-0" aria-hidden="true" />
            <h3 className="text-base font-semibold text-slate-900">
              Denetim Hash Zinciri Doğrulaması
            </h3>
            {result === null ? (
              <StatusBadge label="Henüz Doğrulanmadı" tone="neutral" />
            ) : result.valid ? (
              <StatusBadge label="Zincir Doğrulandı (Geçerli)" tone="success" />
            ) : (
              <StatusBadge label="Bütünlük İhlali Tespit Edildi" tone="danger" />
            )}
          </div>
          <p className="text-xs text-slate-600">
            Tüm denetim kayıtlarının sıra sürekliliği, önceki özet bağı (<code>prev_hash</code>)
            ve SHA-256 kayıt özetleri (<code>entry_hash</code>) isteğiniz üzerine baştan sona
            doğrulanır.
          </p>
        </div>

        <button
          type="button"
          disabled={verifyMutation.isPending}
          onClick={() => verifyMutation.mutate()}
          className="inline-flex min-h-[44px] shrink-0 items-center justify-center gap-2 rounded-md bg-blue-800 px-4 py-2 text-xs font-semibold text-white hover:bg-blue-900 disabled:opacity-50"
        >
          <ShieldCheck className="h-4 w-4" aria-hidden="true" />
          {verifyMutation.isPending
            ? "Zincir Doğrulanıyor..."
            : "Zincir Bütünlüğünü Doğrula"}
        </button>
      </div>

      {verifyMutation.isError ? (
        <ErrorAlert
          error={verifyMutation.error}
          title="Hash zinciri doğrulaması tamamlanamadı"
          onRetry={() => verifyMutation.mutate()}
        />
      ) : null}

      {result ? (
        result.valid ? (
          <div
            role="status"
            className="rounded-md border border-emerald-300 bg-emerald-50 p-4 text-xs text-emerald-950 space-y-2"
          >
            <div className="flex items-center gap-2 font-semibold text-emerald-900">
              <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-700" aria-hidden="true" />
              <span>SHA-256 denetim hash zinciri bütünlük kontrolünden geçti.</span>
            </div>
            <dl className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-4">
              <div>
                <dt className="text-emerald-800">Durum (valid)</dt>
                <dd className="font-semibold">Geçerli (true)</dd>
              </div>
              <div>
                <dt className="text-emerald-800">Doğrulanan Kayıt</dt>
                <dd className="font-mono font-semibold tabular-nums">{result.checked_count}</dd>
              </div>
              <div>
                <dt className="text-emerald-800">Son Sıra No</dt>
                <dd className="font-mono font-semibold tabular-nums">
                  #{result.last_sequence_no}
                </dd>
              </div>
              <div>
                <dt className="text-emerald-800">Doğrulama Zamanı</dt>
                <dd className="font-medium">{formatDateTimeTr(result.verified_at)}</dd>
              </div>
            </dl>
            <p className="text-[11px] text-emerald-900">
              İlk kırılan sıra no:{" "}
              <span className="font-mono">
                {result.first_broken_sequence ?? "Yok"}
              </span>
              {result.reason ? ` · Açıklama: ${result.reason}` : ""}
            </p>
          </div>
        ) : (
          <div
            role="alert"
            className="rounded-md border border-rose-300 bg-rose-50 p-4 text-xs text-rose-950 space-y-2"
          >
            <div className="flex items-center gap-2 font-semibold text-rose-900">
              <ShieldAlert className="h-4 w-4 shrink-0 text-rose-700" aria-hidden="true" />
              <span>Denetim hash zincirinde bütünlük kırılması tespit edildi!</span>
            </div>
            <dl className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-4">
              <div>
                <dt className="text-rose-800">Durum (valid)</dt>
                <dd className="font-semibold">Geçersiz (false)</dd>
              </div>
              <div>
                <dt className="text-rose-800">Kontrol Edilen Kayıt</dt>
                <dd className="font-mono font-semibold tabular-nums">{result.checked_count}</dd>
              </div>
              <div>
                <dt className="text-rose-800">Son Sıra No</dt>
                <dd className="font-mono font-semibold tabular-nums">
                  #{result.last_sequence_no}
                </dd>
              </div>
              <div>
                <dt className="text-rose-800">İlk Kırılan Sıra No</dt>
                <dd className="font-mono font-semibold tabular-nums">
                  {result.first_broken_sequence !== null
                    ? `#${result.first_broken_sequence}`
                    : "Belirsiz"}
                </dd>
              </div>
            </dl>
            <div className="rounded bg-rose-100/80 px-3 py-2 text-rose-950">
              <span className="font-semibold">Neden: </span>
              <span className="font-mono break-all">
                {result.reason ?? "Bütünlük uyuşmazlığı bildirildi."}
              </span>
            </div>
            <p className="text-[11px] text-rose-900">
              Doğrulama zamanı: {formatDateTimeTr(result.verified_at)}
            </p>
          </div>
        )
      ) : (
        <div
          role="status"
          className="rounded-md border border-slate-200 bg-slate-50 px-3.5 py-2.5 text-xs text-slate-700"
        >
          Zincir henüz doğrulanmadı. Tüm denetim defterini kontrol etmek için{" "}
          <strong>&ldquo;Zincir Bütünlüğünü Doğrula&rdquo;</strong> butonuna tıklayın.
        </div>
      )}

      {/* Mandatory Honest Security Scope Disclosure */}
      <div className="flex items-start gap-2 rounded-md border border-slate-200 bg-slate-50/80 px-3.5 py-2.5 text-xs text-slate-700">
        <Info className="mt-0.5 h-4 w-4 shrink-0 text-slate-600" aria-hidden="true" />
        <p>{AUDIT_HASH_SECURITY_DISCLOSURE}</p>
      </div>
    </section>
  );
}
