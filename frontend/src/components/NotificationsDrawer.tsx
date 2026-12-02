/**
 * In-app notifications drawer wired to real GET /api/v1/notifications and
 * POST /api/v1/notifications/{id}/read endpoints.
 *
 * Intentionally omits any bulk "mark all read" control because the backend does not provide one.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Bell, Check, X } from "lucide-react";
import { useEffect } from "react";
import { fetchNotifications, markNotificationAsRead } from "../lib/authApi";
import type { NotificationRead, NotificationSourceDomain } from "../types/api";
import { EmptyState, ErrorAlert, LoadingSkeleton, StatusBadge } from "./ui/Feedback";
import { useToast } from "./ui/Toast";

export const NOTIFICATIONS_QUERY_KEY = ["notifications"] as const;

const DOMAIN_LABEL: Record<NotificationSourceDomain, string> = {
  PROCUREMENT_APPROVAL: "Satın Alma Onayı",
  OPERATIONAL_TASK: "Operasyonel Görev",
  HR_LEAVE: "İK & İzin",
};

function formatDateTr(iso: string): string {
  try {
    return new Intl.DateTimeFormat("tr-TR", {
      dateStyle: "short",
      timeStyle: "short",
    }).format(new Date(iso));
  } catch {
    return iso;
  }
}

export function useNotificationsQuery(enabled: boolean) {
  return useQuery({
    queryKey: NOTIFICATIONS_QUERY_KEY,
    queryFn: () => fetchNotifications({ unreadOnly: false, limit: 50 }),
    enabled,
    staleTime: 30_000,
  });
}

export function NotificationsDrawer({
  open,
  onClose,
}: {
  open: boolean;
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const { pushToast } = useToast();
  const query = useNotificationsQuery(open);

  const markReadMutation = useMutation({
    mutationFn: (id: string) => markNotificationAsRead(id),
    onSuccess: (updated: NotificationRead) => {
      queryClient.setQueryData<NotificationRead[]>(
        NOTIFICATIONS_QUERY_KEY,
        (prev) =>
          prev?.map((item) => (item.id === updated.id ? updated : item)) ?? []
      );
      pushToast("success", "Bildirim okundu olarak işaretlendi.");
    },
    onError: () => {
      pushToast("error", "Bildirim güncellenemedi. Lütfen tekrar deneyin.");
    },
  });

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

  if (!open) return null;

  const items = query.data ?? [];
  const unreadCount = items.filter((n) => !n.is_read).length;

  return (
    <div
      className="fixed inset-0 z-50 flex justify-end bg-slate-900/40"
      role="dialog"
      aria-modal="true"
      aria-labelledby="notifications-drawer-title"
    >
      <div
        className="fixed inset-0"
        onClick={onClose}
        aria-hidden="true"
      />
      <aside className="relative z-10 flex h-full w-full max-w-md flex-col border-l border-slate-200 bg-slate-50 shadow-xl">
        <div className="flex items-center justify-between border-b border-slate-200 bg-white px-4 py-3">
          <div className="flex items-center gap-2">
            <Bell className="h-5 w-5 text-blue-800" aria-hidden="true" />
            <div>
              <h2
                id="notifications-drawer-title"
                className="text-base font-semibold text-slate-900"
              >
                Bildirimler
              </h2>
              <p className="text-xs text-slate-500 tabular-nums">
                Okunmamış: {unreadCount}
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Bildirim çekmecesini kapat"
            className="flex min-h-[44px] min-w-[44px] items-center justify-center rounded-md text-slate-600 hover:bg-slate-100 hover:text-slate-900"
          >
            <X className="h-5 w-5" aria-hidden="true" />
          </button>
        </div>

        <div className="flex-1 space-y-3 overflow-y-auto p-4">
          {query.isLoading ? (
            <LoadingSkeleton rows={4} label="Bildirimler yükleniyor..." />
          ) : query.isError ? (
            <ErrorAlert
              error={query.error}
              title="Bildirimler alınamadı"
              onRetry={() => void query.refetch()}
            />
          ) : items.length === 0 ? (
            <EmptyState
              title="Bildiriminiz bulunmuyor"
              description="Yeni onay, görev veya izin güncellemeleri oluştuğunda burada listelenecektir."
              icon={<Bell className="h-5 w-5" aria-hidden="true" />}
            />
          ) : (
            items.map((item) => (
              <article
                key={item.id}
                className={`rounded-lg border p-3.5 transition-colors ${
                  item.is_read
                    ? "border-slate-200 bg-white"
                    : "border-blue-200 bg-blue-50/50"
                }`}
              >
                <div className="flex items-start justify-between gap-2">
                  <StatusBadge
                    label={DOMAIN_LABEL[item.source_domain] ?? item.source_domain}
                    tone={item.is_read ? "neutral" : "info"}
                  />
                  <time className="text-xs text-slate-500 tabular-nums">
                    {formatDateTr(item.created_at)}
                  </time>
                </div>
                <h3 className="mt-2 text-sm font-semibold text-slate-900">
                  {item.title}
                </h3>
                <p className="mt-1 text-sm text-slate-600">{item.body_safe}</p>
                <div className="mt-3 flex items-center justify-between">
                  <span className="text-xs text-slate-500">
                    {item.is_read ? "Okundu" : "Yeni"}
                  </span>
                  {!item.is_read ? (
                    <button
                      type="button"
                      disabled={
                        markReadMutation.isPending &&
                        markReadMutation.variables === item.id
                      }
                      onClick={() => markReadMutation.mutate(item.id)}
                      className="inline-flex min-h-[44px] items-center gap-1.5 rounded-md border border-blue-200 bg-white px-3 py-2 text-xs font-medium text-blue-800 hover:bg-blue-50 disabled:opacity-50"
                    >
                      <Check className="h-3.5 w-3.5" aria-hidden="true" />
                      Okundu İşaretle
                    </button>
                  ) : null}
                </div>
              </article>
            ))
          )}
        </div>
      </aside>
    </div>
  );
}
