/**
 * Unified Desktop + Mobile AppShell:
 * - Desktop (lg+): Collapsible left navigation (240px / 68px), sticky top bar with breadcrumb,
 *   notification drawer trigger, user/role badge, and secure logout.
 * - Mobile (<lg): Compact top bar, zero horizontal overflow, bottom tab navigation with
 *   safe-area support + >=44px touch targets, and full-height slide-over menu drawer.
 */

import {
  BarChart3,
  Bell,
  Building2,
  CalendarDays,
  CheckCircle2,
  ChevronRight,
  FileText,
  LayoutDashboard,
  ListChecks,
  LogOut,
  Menu,
  PanelLeftClose,
  PanelLeftOpen,
  Settings,
  ShoppingCart,
  Sparkles,
  Users,
  X,
} from "lucide-react";
import { useState, type ComponentType } from "react";
import { NavLink, Outlet, useLocation } from "react-router-dom";
import { useAuth } from "../context/AuthContext";
import {
  getMobileBottomNavForRole,
  getNavigationForRole,
  ROLE_LABELS_TR,
  type ModuleAvailability,
  type NavIconKey,
  type NavItemConfig,
} from "../lib/navigation";
import { NotificationsDrawer, useNotificationsQuery } from "./NotificationsDrawer";

const NAV_ICONS: Record<NavIconKey, ComponentType<{ className?: string }>> = {
  "layout-dashboard": LayoutDashboard,
  "shopping-cart": ShoppingCart,
  "check-circle": CheckCircle2,
  "list-checks": ListChecks,
  users: Users,
  "calendar-days": CalendarDays,
  "file-text": FileText,
  "bar-chart": BarChart3,
  sparkles: Sparkles,
  settings: Settings,
};

function availabilityTag(availability: ModuleAvailability): string | null {
  if (availability === "active") return null;
  if (availability === "future") return "Gelecek";
  return "Yakında";
}

export function AppShell() {
  const { user, logout } = useAuth();
  const location = useLocation();
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  const [notificationsOpen, setNotificationsOpen] = useState(false);
  const [loggingOut, setLoggingOut] = useState(false);

  const notificationsQuery = useNotificationsQuery(Boolean(user));
  const unreadCount =
    notificationsQuery.data?.filter((item) => !item.is_read).length ?? 0;

  if (!user) return null;

  const navItems = getNavigationForRole(user.role);
  const mobileBottomItems = getMobileBottomNavForRole(user.role);
  const currentItem: NavItemConfig | undefined = navItems.find((item) =>
    item.path === "/"
      ? location.pathname === "/"
      : location.pathname === item.path ||
        location.pathname.startsWith(`${item.path}/`)
  );
  const pageTitle = currentItem?.label ?? "Genel Bakış";

  async function handleLogout() {
    setLoggingOut(true);
    try {
      await logout();
    } finally {
      setLoggingOut(false);
    }
  }

  return (
    <div className="min-h-screen w-full max-w-full overflow-x-clip bg-slate-50 text-slate-900">
      {/* Desktop Left Sidebar */}
      <aside
        aria-label="Ana menü"
        className={`fixed inset-y-0 left-0 z-30 hidden flex-col border-r border-slate-200 bg-white transition-[width] duration-150 lg:flex ${
          sidebarCollapsed ? "w-[68px]" : "w-60"
        }`}
      >
        <div className="flex h-14 items-center justify-between border-b border-slate-200 px-3">
          <div className="flex min-w-0 items-center gap-2.5">
            <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md bg-blue-800 text-white">
              <Building2 className="h-4 w-4" aria-hidden="true" />
            </div>
            {!sidebarCollapsed ? (
              <div className="min-w-0">
                <p className="truncate text-sm font-semibold text-slate-900">
                  AI Operations
                </p>
                <p className="truncate text-[11px] text-slate-500">
                  Kurumsal Platform
                </p>
              </div>
            ) : null}
          </div>
          <button
            type="button"
            onClick={() => setSidebarCollapsed((v) => !v)}
            aria-label={sidebarCollapsed ? "Menüyü genişlet" : "Menüyü daralt"}
            className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md text-slate-500 hover:bg-slate-100 hover:text-slate-900"
          >
            {sidebarCollapsed ? (
              <PanelLeftOpen className="h-4 w-4" aria-hidden="true" />
            ) : (
              <PanelLeftClose className="h-4 w-4" aria-hidden="true" />
            )}
          </button>
        </div>

        <nav className="flex-1 space-y-1 overflow-y-auto p-2.5">
          {navItems.map((item) => {
            const Icon = NAV_ICONS[item.icon];
            const tag = availabilityTag(item.availability);
            return (
              <NavLink
                key={item.id}
                to={item.path}
                end={item.path === "/"}
                title={sidebarCollapsed ? item.label : undefined}
                className={({ isActive }) =>
                  `flex min-h-[40px] items-center gap-3 rounded-md px-2.5 py-2 text-sm font-medium transition-colors ${
                    isActive
                      ? "bg-blue-50 text-blue-900"
                      : "text-slate-700 hover:bg-slate-100 hover:text-slate-900"
                  }`
                }
              >
                <Icon className="h-4 w-4 shrink-0" aria-hidden="true" />
                {!sidebarCollapsed ? (
                  <>
                    <span className="min-w-0 flex-1 truncate">{item.label}</span>
                    {tag ? (
                      <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-medium text-slate-500">
                        {tag}
                      </span>
                    ) : null}
                  </>
                ) : null}
              </NavLink>
            );
          })}
        </nav>

        <div className="border-t border-slate-200 p-2.5">
          {!sidebarCollapsed ? (
            <div className="mb-2 rounded-md bg-slate-50 px-2.5 py-2">
              <p className="truncate text-xs font-semibold text-slate-900">
                {user.full_name}
              </p>
              <p className="truncate text-[11px] text-slate-600">
                {ROLE_LABELS_TR[user.role]}
              </p>
            </div>
          ) : null}
          <button
            type="button"
            disabled={loggingOut}
            onClick={() => void handleLogout()}
            className="flex min-h-[40px] w-full items-center justify-center gap-2 rounded-md border border-slate-200 bg-white px-2.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-100 disabled:opacity-50"
          >
            <LogOut className="h-4 w-4 shrink-0" aria-hidden="true" />
            {!sidebarCollapsed ? <span>Güvenli Çıkış</span> : null}
          </button>
        </div>
      </aside>

      {/* Main Content Wrapper */}
      <div
        className={`flex min-h-screen flex-col transition-[padding] duration-150 ${
          sidebarCollapsed ? "lg:pl-[68px]" : "lg:pl-60"
        }`}
      >
        {/* Top Control Bar */}
        <header className="sticky top-0 z-20 flex h-14 items-center justify-between gap-2 border-b border-slate-200 bg-white px-3 sm:px-6">
          <div className="flex min-w-0 items-center gap-2">
            <button
              type="button"
              onClick={() => setMobileMenuOpen(true)}
              aria-label="Navigasyon menüsünü aç"
              className="flex min-h-[44px] min-w-[44px] items-center justify-center rounded-md text-slate-600 hover:bg-slate-100 lg:hidden"
            >
              <Menu className="h-5 w-5" aria-hidden="true" />
            </button>

            <div className="min-w-0">
              <div className="hidden items-center gap-1 text-xs text-slate-500 sm:flex">
                <span>AI Business Operations</span>
                <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />
                <span className="truncate font-medium text-slate-700">{pageTitle}</span>
              </div>
              <h1 className="truncate text-base font-semibold text-slate-900 sm:text-sm">
                {pageTitle}
              </h1>
            </div>
          </div>

          <div className="flex items-center gap-1.5 sm:gap-3">
            <button
              type="button"
              onClick={() => setNotificationsOpen(true)}
              aria-label={`Bildirimler${unreadCount > 0 ? ` (${unreadCount} okunmamış)` : ""}`}
              className="relative flex min-h-[44px] min-w-[44px] items-center justify-center rounded-md text-slate-600 hover:bg-slate-100 hover:text-slate-900"
            >
              <Bell className="h-5 w-5" aria-hidden="true" />
              {unreadCount > 0 ? (
                <span
                  data-testid="unread-notifications-badge"
                  className="absolute top-1.5 right-1.5 flex h-4 min-w-[16px] items-center justify-center rounded-full bg-blue-800 px-1 text-[10px] font-semibold text-white tabular-nums"
                >
                  {unreadCount > 99 ? "99+" : unreadCount}
                </span>
              ) : null}
            </button>

            <div className="hidden items-center gap-2 border-l border-slate-200 pl-3 md:flex">
              <div className="text-right">
                <p className="text-xs font-semibold text-slate-900">{user.full_name}</p>
                <p className="text-[11px] text-slate-500">
                  {ROLE_LABELS_TR[user.role]}
                </p>
              </div>
            </div>
          </div>
        </header>

        {/* Page Body (extra bottom padding on mobile for fixed bottom nav) */}
        <main className="mx-auto w-full max-w-7xl flex-1 px-3 py-4 pb-24 sm:px-6 sm:py-6 lg:pb-8">
          <Outlet />
        </main>
      </div>

      {/* Mobile Bottom Navigation Bar */}
      <nav
        aria-label="Mobil alt navigasyon"
        className="safe-pb fixed inset-x-0 bottom-0 z-30 border-t border-slate-200 bg-white lg:hidden"
      >
        <div
          className="grid"
          style={{
            gridTemplateColumns: `repeat(${mobileBottomItems.length + 1}, minmax(0, 1fr))`,
          }}
        >
          {mobileBottomItems.map((item) => {
            const Icon = NAV_ICONS[item.icon];
            return (
              <NavLink
                key={item.id}
                to={item.path}
                end={item.path === "/"}
                className={({ isActive }) =>
                  `flex min-h-[52px] flex-col items-center justify-center gap-0.5 px-1 py-1.5 text-[11px] font-medium ${
                    isActive ? "text-blue-800" : "text-slate-600"
                  }`
                }
              >
                <Icon className="h-5 w-5" aria-hidden="true" />
                <span className="max-w-full truncate">{item.shortLabel}</span>
              </NavLink>
            );
          })}
          <button
            type="button"
            onClick={() => setMobileMenuOpen(true)}
            className="flex min-h-[52px] flex-col items-center justify-center gap-0.5 px-1 py-1.5 text-[11px] font-medium text-slate-600"
          >
            <Menu className="h-5 w-5" aria-hidden="true" />
            <span>Menü</span>
          </button>
        </div>
      </nav>

      {/* Mobile Slide-Over Menu Drawer */}
      {mobileMenuOpen ? (
        <div
          className="fixed inset-0 z-50 flex lg:hidden"
          role="dialog"
          aria-modal="true"
          aria-label="Mobil navigasyon menüsü"
        >
          <div
            className="fixed inset-0 bg-slate-900/40"
            onClick={() => setMobileMenuOpen(false)}
            aria-hidden="true"
          />
          <aside className="relative z-10 flex h-full w-72 max-w-[85vw] flex-col bg-white shadow-xl">
            <div className="flex h-14 items-center justify-between border-b border-slate-200 px-4">
              <div className="flex items-center gap-2">
                <div className="flex h-8 w-8 items-center justify-center rounded-md bg-blue-800 text-white">
                  <Building2 className="h-4 w-4" aria-hidden="true" />
                </div>
                <span className="text-sm font-semibold text-slate-900">
                  AI Operations
                </span>
              </div>
              <button
                type="button"
                onClick={() => setMobileMenuOpen(false)}
                aria-label="Menüyü kapat"
                className="flex min-h-[44px] min-w-[44px] items-center justify-center rounded-md text-slate-600 hover:bg-slate-100"
              >
                <X className="h-5 w-5" aria-hidden="true" />
              </button>
            </div>

            <div className="border-b border-slate-200 bg-slate-50 px-4 py-3">
              <p className="truncate text-sm font-semibold text-slate-900">
                {user.full_name}
              </p>
              <p className="truncate text-xs text-slate-600">
                {ROLE_LABELS_TR[user.role]}
              </p>
            </div>

            <nav className="flex-1 space-y-1 overflow-y-auto p-3">
              {navItems.map((item) => {
                const Icon = NAV_ICONS[item.icon];
                const tag = availabilityTag(item.availability);
                return (
                  <NavLink
                    key={item.id}
                    to={item.path}
                    end={item.path === "/"}
                    onClick={() => setMobileMenuOpen(false)}
                    className={({ isActive }) =>
                      `flex min-h-[44px] items-center gap-3 rounded-md px-3 py-2 text-sm font-medium ${
                        isActive
                          ? "bg-blue-50 text-blue-900"
                          : "text-slate-700 hover:bg-slate-100"
                      }`
                    }
                  >
                    <Icon className="h-4 w-4 shrink-0" aria-hidden="true" />
                    <span className="min-w-0 flex-1 truncate">{item.label}</span>
                    {tag ? (
                      <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-500">
                        {tag}
                      </span>
                    ) : null}
                  </NavLink>
                );
              })}
            </nav>

            <div className="safe-pb border-t border-slate-200 p-3">
              <button
                type="button"
                disabled={loggingOut}
                onClick={() => void handleLogout()}
                className="flex min-h-[44px] w-full items-center justify-center gap-2 rounded-md border border-slate-300 bg-white px-3 py-2 text-sm font-medium text-slate-800 hover:bg-slate-50 disabled:opacity-50"
              >
                <LogOut className="h-4 w-4" aria-hidden="true" />
                Güvenli Çıkış
              </button>
            </div>
          </aside>
        </div>
      ) : null}

      <NotificationsDrawer
        open={notificationsOpen}
        onClose={() => setNotificationsOpen(false)}
      />
    </div>
  );
}
