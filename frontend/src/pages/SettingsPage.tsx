/** Account & session security page using real /auth/me, /auth/logout, and /auth/logout-all. */

import { LogOut, ShieldCheck } from "lucide-react";
import { useState } from "react";
import { StatusBadge } from "../components/ui/Feedback";
import { useToast } from "../components/ui/Toast";
import { useAuth } from "../context/AuthContext";
import { ROLE_LABELS_TR } from "../lib/navigation";

export function SettingsPage() {
  const { user, logout, logoutAll } = useAuth();
  const { pushToast } = useToast();
  const [busy, setBusy] = useState<"one" | "all" | null>(null);

  if (!user) return null;

  async function handleLogoutOne() {
    setBusy("one");
    try {
      await logout();
      pushToast("info", "Oturumunuz güvenli şekilde sonlandırıldı.");
    } finally {
      setBusy(null);
    }
  }

  async function handleLogoutAll() {
    setBusy("all");
    try {
      await logoutAll();
      pushToast("info", "Tüm cihazlardaki oturumlarınız sonlandırıldı.");
    } finally {
      setBusy(null);
    }
  }

  return (
    <div className="space-y-6">
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <h2 className="text-base font-semibold text-slate-900">Hesap Bilgileri</h2>
        <dl className="mt-4 grid grid-cols-1 gap-4 text-sm sm:grid-cols-2">
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Ad Soyad</dt>
            <dd className="mt-1 font-medium text-slate-900">{user.full_name}</dd>
          </div>
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">E-posta</dt>
            <dd className="mt-1 font-medium text-slate-900">{user.email}</dd>
          </div>
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Rol</dt>
            <dd className="mt-1">
              <StatusBadge label={ROLE_LABELS_TR[user.role]} tone="info" />
            </dd>
          </div>
          <div>
            <dt className="text-xs font-medium text-slate-500 uppercase">Hesap Durumu</dt>
            <dd className="mt-1">
              <StatusBadge
                label={user.is_active ? "Aktif" : "Pasif"}
                tone={user.is_active ? "success" : "danger"}
              />
            </dd>
          </div>
        </dl>
      </section>

      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="flex items-start gap-3">
          <ShieldCheck className="mt-0.5 h-5 w-5 shrink-0 text-blue-800" aria-hidden="true" />
          <div className="min-w-0 flex-1">
            <h2 className="text-base font-semibold text-slate-900">Oturum Güvenliği</h2>
            <p className="mt-1 text-sm text-slate-600">
              Erişim belirteci yalnızca tarayıcı belleğinde saklanır; yenileme belirteci
              HttpOnly çerez ve CSRF doğrulaması ile korunur.
            </p>
            <div className="mt-4 flex flex-col gap-2.5 sm:flex-row">
              <button
                type="button"
                disabled={busy !== null}
                onClick={() => void handleLogoutOne()}
                className="inline-flex min-h-[44px] items-center justify-center gap-2 rounded-md border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-800 hover:bg-slate-50 disabled:opacity-50"
              >
                <LogOut className="h-4 w-4" aria-hidden="true" />
                {busy === "one" ? "Çıkış yapılıyor..." : "Bu Oturumdan Çık"}
              </button>
              <button
                type="button"
                disabled={busy !== null}
                onClick={() => void handleLogoutAll()}
                className="inline-flex min-h-[44px] items-center justify-center gap-2 rounded-md bg-rose-700 px-4 py-2 text-sm font-semibold text-white hover:bg-rose-800 disabled:opacity-50"
              >
                <LogOut className="h-4 w-4" aria-hidden="true" />
                {busy === "all" ? "Sonlandırılıyor..." : "Tüm Oturumları Kapat"}
              </button>
            </div>
          </div>
        </div>
      </section>
    </div>
  );
}
