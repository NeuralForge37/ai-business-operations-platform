/** Transparent scope screen for planned 3B/3C/3D or future-scope modules (no fake features). */

import { Clock } from "lucide-react";
import { EmptyState, StatusBadge } from "../components/ui/Feedback";
import type { NavItemConfig } from "../lib/navigation";

const PACKAGE_LABEL: Record<NavItemConfig["availability"], string> = {
  active: "Aktif",
  planned_3b: "Planlanan: Paket 3B (Görevler ve Onay Merkezi)",
  planned_3c: "Planlanan: Paket 3C (İK ve İzin Yönetimi)",
  planned_3d: "Planlanan: Paket 3D (Satın Alma ve AI Analiz Paneli)",
  future: "Gelecek Kapsam (Backend Modülü Planlanmadı)",
};

export function ModuleScopePage({ item }: { item: NavItemConfig }) {
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 bg-white px-5 py-4">
        <div>
          <h2 className="text-base font-semibold text-slate-900">{item.label}</h2>
          <p className="mt-0.5 text-sm text-slate-600">{item.description}</p>
        </div>
        <StatusBadge
          label={PACKAGE_LABEL[item.availability]}
          tone={item.availability === "future" ? "neutral" : "info"}
        />
      </div>

      <EmptyState
        title={`${item.label} bu pakette henüz açılmadı`}
        description="Paket 3A yalnızca temel uygulama kabuğu, güvenli kimlik doğrulama, bildirim çekmecesi ve rol bazlı Genel Bakış ekranını kapsar. Sahte veri veya çalışmayan arayüz gösterilmemektedir."
        icon={<Clock className="h-5 w-5" aria-hidden="true" />}
      />
    </div>
  );
}
