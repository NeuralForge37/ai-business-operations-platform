/** Reusable accessible enterprise feedback components: Skeleton, EmptyState, ErrorAlert, StatusBadge. */

import { AlertCircle, AlertTriangle, Inbox, RefreshCw, ShieldAlert } from "lucide-react";
import type { ReactNode } from "react";
import { ApiError } from "../../lib/apiClient";

export function LoadingSkeleton({
  rows = 3,
  label = "Veriler yükleniyor...",
}: {
  rows?: number;
  label?: string;
}) {
  return (
    <div
      role="status"
      aria-live="polite"
      aria-label={label}
      className="space-y-3 rounded-lg border border-slate-200 bg-white p-4"
    >
      <span className="sr-only">{label}</span>
      {Array.from({ length: rows }).map((_, idx) => (
        <div
          key={idx}
          className="h-4 w-full animate-pulse rounded bg-slate-200/80"
          style={{ width: idx === rows - 1 ? "68%" : "100%" }}
        />
      ))}
    </div>
  );
}

export function EmptyState({
  title,
  description,
  icon,
  action,
}: {
  title: string;
  description: string;
  icon?: ReactNode;
  action?: ReactNode;
}) {
  return (
    <div className="flex flex-col items-center justify-center rounded-lg border border-dashed border-slate-300 bg-white px-6 py-10 text-center">
      <div className="mb-3 flex h-11 w-11 items-center justify-center rounded-full bg-slate-100 text-slate-500">
        {icon ?? <Inbox className="h-5 w-5" aria-hidden="true" />}
      </div>
      <h3 className="text-sm font-semibold text-slate-900">{title}</h3>
      <p className="mt-1 max-w-md text-sm text-slate-600">{description}</p>
      {action ? <div className="mt-4">{action}</div> : null}
    </div>
  );
}

export function ErrorAlert({
  error,
  title,
  onRetry,
}: {
  error: unknown;
  title?: string;
  onRetry?: () => void;
}) {
  const apiErr = error instanceof ApiError ? error : null;
  const status = apiErr?.status ?? 500;
  const code = apiErr?.code ?? "UNEXPECTED_ERROR";
  const message =
    apiErr?.userMessage ??
    "İşlem sırasında beklenmeyen bir hata oluştu. Lütfen tekrar deneyin.";
  const correlationId = apiErr?.correlationId ?? null;

  const isForbidden = status === 403;
  const isConflict = status === 409;
  const isValidation = status === 422;

  const resolvedTitle =
    title ??
    (isForbidden
      ? "Erişim Yetkisi Yok (403)"
      : isConflict
        ? "İşlem Çakışması (409)"
        : isValidation
          ? "Doğrulama Hatası (422)"
          : "İşlem Tamamlanamadı");

  const containerStyle = isForbidden
    ? "border-amber-300 bg-amber-50 text-amber-950"
    : isConflict || isValidation
      ? "border-orange-300 bg-orange-50 text-orange-950"
      : "border-rose-300 bg-rose-50 text-rose-950";

  const Icon = isForbidden
    ? ShieldAlert
    : isConflict || isValidation
      ? AlertTriangle
      : AlertCircle;

  return (
    <div
      role="alert"
      className={`rounded-lg border p-4 text-sm ${containerStyle}`}
    >
      <div className="flex items-start gap-3">
        <Icon className="mt-0.5 h-5 w-5 shrink-0" aria-hidden="true" />
        <div className="min-w-0 flex-1">
          <p className="font-semibold">{resolvedTitle}</p>
          <p className="mt-1">{message}</p>
          <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs opacity-80">
            <span className="font-mono">Kod: {code}</span>
            {correlationId ? (
              <span className="font-mono">Takip No: {correlationId}</span>
            ) : null}
          </div>
          {onRetry ? (
            <button
              type="button"
              onClick={onRetry}
              className="mt-3 inline-flex min-h-[44px] items-center gap-2 rounded-md border border-current/25 bg-white/80 px-3 py-2 text-xs font-medium hover:bg-white"
            >
              <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
              Yenile ve Tekrar Dene
            </button>
          ) : null}
        </div>
      </div>
    </div>
  );
}

export type BadgeTone = "neutral" | "info" | "success" | "warning" | "danger";

const TONE_CLASSES: Record<BadgeTone, string> = {
  neutral: "bg-slate-100 text-slate-700 border-slate-200",
  info: "bg-blue-50 text-blue-800 border-blue-200",
  success: "bg-emerald-50 text-emerald-800 border-emerald-200",
  warning: "bg-amber-50 text-amber-900 border-amber-200",
  danger: "bg-rose-50 text-rose-800 border-rose-200",
};

export function StatusBadge({
  label,
  tone = "neutral",
}: {
  label: string;
  tone?: BadgeTone;
}) {
  return (
    <span
      className={`inline-flex items-center rounded-md border px-2 py-0.5 text-xs font-medium ${TONE_CLASSES[tone]}`}
    >
      {label}
    </span>
  );
}
