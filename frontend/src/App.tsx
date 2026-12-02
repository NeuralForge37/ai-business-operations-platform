/** Root router with React.lazy page code-splitting and role-guarded routes. */

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { lazy, Suspense, type ReactNode } from "react";
import {
  BrowserRouter,
  Navigate,
  Route,
  Routes,
} from "react-router-dom";
import { AppShell } from "./components/AppShell";
import { ErrorAlert, LoadingSkeleton } from "./components/ui/Feedback";
import { ToastProvider } from "./components/ui/Toast";
import { AuthProvider, useAuth } from "./context/AuthContext";
import { ApiError } from "./lib/apiClient";
import { NAVIGATION_ITEMS, type NavItemConfig } from "./lib/navigation";

const LoginPage = lazy(() =>
  import("./pages/LoginPage").then((m) => ({ default: m.LoginPage }))
);
const OverviewPage = lazy(() =>
  import("./pages/OverviewPage").then((m) => ({ default: m.OverviewPage }))
);
const SettingsPage = lazy(() =>
  import("./pages/SettingsPage").then((m) => ({ default: m.SettingsPage }))
);
const TasksPage = lazy(() =>
  import("./pages/TasksPage").then((m) => ({ default: m.TasksPage }))
);
const TaskDetailPage = lazy(() =>
  import("./pages/TaskDetailPage").then((m) => ({ default: m.TaskDetailPage }))
);
const ApprovalsPage = lazy(() =>
  import("./pages/ApprovalsPage").then((m) => ({ default: m.ApprovalsPage }))
);
const ApprovalDetailPage = lazy(() =>
  import("./pages/ApprovalDetailPage").then((m) => ({
    default: m.ApprovalDetailPage,
  }))
);
const LeaveManagementPage = lazy(() =>
  import("./pages/LeaveManagementPage").then((m) => ({
    default: m.LeaveManagementPage,
  }))
);
const LeaveRequestDetailPage = lazy(() =>
  import("./pages/LeaveRequestDetailPage").then((m) => ({
    default: m.LeaveRequestDetailPage,
  }))
);
const HrManagementPage = lazy(() =>
  import("./pages/HrManagementPage").then((m) => ({
    default: m.HrManagementPage,
  }))
);
const ProcurementPage = lazy(() =>
  import("./pages/ProcurementPage").then((m) => ({
    default: m.ProcurementPage,
  }))
);
const ProcurementDetailPage = lazy(() =>
  import("./pages/ProcurementDetailPage").then((m) => ({
    default: m.ProcurementDetailPage,
  }))
);
const AiAnalysisPage = lazy(() =>
  import("./pages/AiAnalysisPage").then((m) => ({
    default: m.AiAnalysisPage,
  }))
);
const AuditReportsPage = lazy(() =>
  import("./pages/AuditReportsPage").then((m) => ({
    default: m.AuditReportsPage,
  }))
);
const ModuleScopePage = lazy(() =>
  import("./pages/ModuleScopePage").then((m) => ({ default: m.ModuleScopePage }))
);

export function createAppQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
        refetchOnWindowFocus: false,
      },
      mutations: {
        retry: false,
      },
    },
  });
}

function PageFallback() {
  return (
    <div className="py-6">
      <LoadingSkeleton rows={5} label="Sayfa yükleniyor..." />
    </div>
  );
}

function RequireAuth({ children }: { children: ReactNode }) {
  const { status } = useAuth();
  if (status === "initializing") {
    return (
      <div className="mx-auto max-w-lg px-4 py-16">
        <LoadingSkeleton rows={4} label="Oturum doğrulanıyor..." />
      </div>
    );
  }
  if (status !== "authenticated") {
    return <Navigate to="/login" replace />;
  }
  return <>{children}</>;
}

function RequireRole({
  item,
  children,
}: {
  item: NavItemConfig;
  children: ReactNode;
}) {
  const { user } = useAuth();
  if (!user) return <Navigate to="/login" replace />;
  if (!item.roles.includes(user.role)) {
    const forbiddenErr = new ApiError({
      status: 403,
      code: "INSUFFICIENT_ROLE",
      message: "Insufficient role for requested route.",
      correlationId: null,
    });
    return (
      <ErrorAlert
        error={forbiddenErr}
        title="Bu modüle erişim yetkiniz bulunmuyor (403)"
      />
    );
  }
  return <>{children}</>;
}

function PublicOnly({ children }: { children: ReactNode }) {
  const { status } = useAuth();
  if (status === "authenticated") {
    return <Navigate to="/" replace />;
  }
  return <>{children}</>;
}

export function AppRoutes() {
  const tasksNavItem = NAVIGATION_ITEMS.find((i) => i.id === "tasks")!;
  const approvalsNavItem = NAVIGATION_ITEMS.find((i) => i.id === "approvals")!;
  const leaveNavItem = NAVIGATION_ITEMS.find((i) => i.id === "leave")!;
  const hrNavItem = NAVIGATION_ITEMS.find((i) => i.id === "hr")!;
  const procurementNavItem = NAVIGATION_ITEMS.find((i) => i.id === "procurement")!;
  const aiNavItem = NAVIGATION_ITEMS.find((i) => i.id === "ai")!;
  const reportsNavItem = NAVIGATION_ITEMS.find((i) => i.id === "reports")!;
  const scopeItems = NAVIGATION_ITEMS.filter(
    (item) =>
      item.id !== "overview" &&
      item.id !== "settings" &&
      item.id !== "tasks" &&
      item.id !== "approvals" &&
      item.id !== "leave" &&
      item.id !== "hr" &&
      item.id !== "procurement" &&
      item.id !== "ai" &&
      item.id !== "reports"
  );

  return (
    <Suspense fallback={<PageFallback />}>
      <Routes>
        <Route
          path="/login"
          element={
            <PublicOnly>
              <LoginPage />
            </PublicOnly>
          }
        />
        <Route
          element={
            <RequireAuth>
              <AppShell />
            </RequireAuth>
          }
        >
          <Route path="/" element={<OverviewPage />} />
          <Route path="/settings" element={<SettingsPage />} />
          <Route
            path="/tasks"
            element={
              <RequireRole item={tasksNavItem}>
                <TasksPage />
              </RequireRole>
            }
          />
          <Route
            path="/tasks/:taskId"
            element={
              <RequireRole item={tasksNavItem}>
                <TaskDetailPage />
              </RequireRole>
            }
          />
          <Route
            path="/approvals"
            element={
              <RequireRole item={approvalsNavItem}>
                <ApprovalsPage />
              </RequireRole>
            }
          />
          <Route
            path="/approvals/:stepId"
            element={
              <RequireRole item={approvalsNavItem}>
                <ApprovalDetailPage />
              </RequireRole>
            }
          />
          <Route
            path="/leave"
            element={
              <RequireRole item={leaveNavItem}>
                <LeaveManagementPage />
              </RequireRole>
            }
          />
          <Route
            path="/leave/requests/:requestId"
            element={
              <RequireRole item={leaveNavItem}>
                <LeaveRequestDetailPage />
              </RequireRole>
            }
          />
          <Route
            path="/hr"
            element={
              <RequireRole item={hrNavItem}>
                <HrManagementPage />
              </RequireRole>
            }
          />
          <Route
            path="/procurement"
            element={
              <RequireRole item={procurementNavItem}>
                <ProcurementPage />
              </RequireRole>
            }
          />
          <Route
            path="/procurement/:requestId"
            element={
              <RequireRole item={procurementNavItem}>
                <ProcurementDetailPage />
              </RequireRole>
            }
          />
          <Route
            path="/ai"
            element={
              <RequireRole item={aiNavItem}>
                <AiAnalysisPage />
              </RequireRole>
            }
          />
          <Route
            path="/reports"
            element={
              <RequireRole item={reportsNavItem}>
                <AuditReportsPage />
              </RequireRole>
            }
          />
          {scopeItems.map((item) => (
            <Route
              key={item.id}
              path={item.path}
              element={
                <RequireRole item={item}>
                  <ModuleScopePage item={item} />
                </RequireRole>
              }
            />
          ))}
          <Route path="*" element={<Navigate to="/" replace />} />
        </Route>
      </Routes>
    </Suspense>
  );
}

export function App({
  queryClient,
}: {
  queryClient?: QueryClient;
}) {
  const client = queryClient ?? createAppQueryClient();
  return (
    <QueryClientProvider client={client}>
      <ToastProvider>
        <AuthProvider>
          <BrowserRouter>
            <AppRoutes />
          </BrowserRouter>
        </AuthProvider>
      </ToastProvider>
    </QueryClientProvider>
  );
}
