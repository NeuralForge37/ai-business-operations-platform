/**
 * Role-based navigation matrix strictly aligned with backend authorization.py rules.
 *
 * NOTE: Hiding menu items is strictly a UX affordance; authoritative access control
 * is always enforced on the backend PDP (403 handling in UI remains mandatory).
 */

import type { Role } from "../types/api";

export type NavIconKey =
  | "layout-dashboard"
  | "shopping-cart"
  | "check-circle"
  | "list-checks"
  | "users"
  | "calendar-days"
  | "file-text"
  | "bar-chart"
  | "sparkles"
  | "settings";

export type ModuleAvailability = "active" | "planned_3b" | "planned_3c" | "planned_3d" | "future";

export interface NavItemConfig {
  id: string;
  label: string;
  shortLabel: string;
  path: string;
  icon: NavIconKey;
  roles: readonly Role[];
  availability: ModuleAvailability;
  mobilePrimary?: boolean;
  description: string;
}

export const ROLE_LABELS_TR: Record<Role, string> = {
  employee: "Çalışan",
  department_manager: "Departman Yöneticisi",
  procurement_officer: "Satın Alma Uzmanı",
  finance_officer: "Finans Uzmanı",
  hr_officer: "İnsan Kaynakları Uzmanı",
  system_admin: "Sistem Yöneticisi",
};

const ALL_ROLES: readonly Role[] = [
  "employee",
  "department_manager",
  "procurement_officer",
  "finance_officer",
  "hr_officer",
  "system_admin",
];

const OPERATIONAL_NON_ADMIN_ROLES: readonly Role[] = [
  "employee",
  "department_manager",
  "procurement_officer",
  "finance_officer",
  "hr_officer",
];

const PROCUREMENT_ROLES: readonly Role[] = [
  "employee",
  "department_manager",
  "procurement_officer",
  "finance_officer",
];

const APPROVAL_CENTER_ROLES: readonly Role[] = [
  "department_manager",
  "procurement_officer",
  "finance_officer",
];

const HR_DIRECTORY_ROLES: readonly Role[] = ["department_manager", "hr_officer"];

const ADMIN_OR_FINANCE_ROLES: readonly Role[] = ["finance_officer", "system_admin"];

export const NAVIGATION_ITEMS: readonly NavItemConfig[] = [
  {
    id: "overview",
    label: "Genel Bakış",
    shortLabel: "Özet",
    path: "/",
    icon: "layout-dashboard",
    roles: ALL_ROLES,
    availability: "active",
    mobilePrimary: true,
    description: "Rolünüze göre gerçek zamanlı görev, onay, bakiye ve sistem özetleri.",
  },
  {
    id: "approvals",
    label: "Onay Merkezi",
    shortLabel: "Onaylar",
    path: "/approvals",
    icon: "check-circle",
    roles: APPROVAL_CENTER_ROLES,
    availability: "active",
    mobilePrimary: true,
    description: "Bekleyen satın alma onay kuyruğu, detay inceleme ve insan onayı kararları.",
  },
  {
    id: "tasks",
    label: "Görevlerim",
    shortLabel: "Görevler",
    path: "/tasks",
    icon: "list-checks",
    roles: OPERATIONAL_NON_ADMIN_ROLES,
    availability: "active",
    mobilePrimary: true,
    description: "Merkezi operasyonel görevler, durum geçişleri, devralma/atama/devir ve onay projeksiyonları.",
  },
  {
    id: "leave",
    label: "İzin Yönetimi",
    shortLabel: "İzinler",
    path: "/leave",
    icon: "calendar-days",
    roles: OPERATIONAL_NON_ADMIN_ROLES,
    availability: "active",
    mobilePrimary: true,
    description: "İzin bakiyeleri, hareket defteri, izin talepleri ve onay süreçleri.",
  },
  {
    id: "hr",
    label: "İnsan Kaynakları",
    shortLabel: "İK",
    path: "/hr",
    icon: "users",
    roles: HR_DIRECTORY_ROLES,
    availability: "active",
    mobilePrimary: true,
    description: "Personel profilleri, iş takvimleri, sürümlü izin politikaları ve bakiye yönetimi.",
  },
  {
    id: "procurement",
    label: "Satın Alma",
    shortLabel: "Satın Alma",
    path: "/procurement",
    icon: "shopping-cart",
    roles: PROCUREMENT_ROLES,
    availability: "active",
    mobilePrimary: true,
    description: "Satın alma talepleri yaşam döngüsü, kural değerlendirmesi, gönderim ve iptal işlemleri.",
  },
  {
    id: "documents",
    label: "Belgeler ve Dosyalar",
    shortLabel: "Belgeler",
    path: "/documents",
    icon: "file-text",
    roles: PROCUREMENT_ROLES,
    availability: "future",
    description: "Bağımsız belge çalışma alanı (Gelecek Kapsam — şu an yalnızca satın alma ekleri mevcuttur).",
  },
  {
    id: "reports",
    label: "Raporlar ve Denetim",
    shortLabel: "Denetim",
    path: "/reports",
    icon: "bar-chart",
    roles: ADMIN_OR_FINANCE_ROLES,
    availability: "active",
    description: "SHA-256 hash zincirli denetim kayıtları, bütünlük doğrulama, politika kuralları ve depolama tutarlılığı.",
  },
  {
    id: "ai",
    label: "AI Analiz Paneli",
    shortLabel: "AI",
    path: "/ai",
    icon: "sparkles",
    roles: PROCUREMENT_ROLES,
    availability: "active",
    description: "Danışma amaçlı satın alma belge analizi, kaynaklı talep özeti ve salt-okunur insan inceleme kuyruğu.",
  },
  {
    id: "settings",
    label: "Ayarlar",
    shortLabel: "Ayarlar",
    path: "/settings",
    icon: "settings",
    roles: ALL_ROLES,
    availability: "active",
    mobilePrimary: false,
    description: "Oturum güvenliği, hesap bilgisi ve rol bazlı sistem yönetimi.",
  },
];

export function getNavigationForRole(role: Role): NavItemConfig[] {
  return NAVIGATION_ITEMS.filter((item) => item.roles.includes(role));
}

export function getMobileBottomNavForRole(role: Role): NavItemConfig[] {
  return getNavigationForRole(role)
    .filter((item) => item.mobilePrimary)
    .slice(0, 4);
}
