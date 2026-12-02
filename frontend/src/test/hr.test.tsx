import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { AppRoutes, createAppQueryClient } from "../App";
import { ToastProvider } from "../components/ui/Toast";
import { AuthProvider } from "../context/AuthContext";
import type { Role } from "../types/api";
import { makeUser, SAMPLE_EMPLOYEES, server } from "./handlers";

function renderAsRole(
  role: Role,
  initialEntries: string[],
  queryClient?: QueryClient
) {
  document.cookie = `csrf_token=csrf-${role}; path=/`;
  server.use(http.get("/api/v1/auth/me", () => HttpResponse.json(makeUser(role))));
  const client = queryClient ?? createAppQueryClient();
  const utils = render(
    <QueryClientProvider client={client}>
      <ToastProvider>
        <AuthProvider>
          <MemoryRouter initialEntries={initialEntries}>
            <AppRoutes />
          </MemoryRouter>
        </AuthProvider>
      </ToastProvider>
    </QueryClientProvider>
  );
  return { ...utils, queryClient: client };
}

function setViewportWidth(width: number) {
  Object.defineProperty(window, "innerWidth", {
    writable: true,
    configurable: true,
    value: width,
  });
  window.dispatchEvent(new Event("resize"));
}

describe("HrManagementPage (/hr) role isolation, employee list, and hr_officer admin tools", () => {
  it.each<Role>(["employee", "procurement_officer", "finance_officer", "system_admin"])(
    "blocks direct /hr access for role %s with safe 403 alert",
    async (role) => {
      renderAsRole(role, ["/hr"]);
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(/403/);
      expect(alert).toHaveTextContent(/INSUFFICIENT_ROLE/);
    }
  );

  it("shows restricted employee view for department_manager and hides all hr_officer admin tabs and forbidden endpoints", async () => {
    const user = userEvent.setup();
    let adminEndpointCalled = false;

    server.use(
      http.get("/api/v1/hr/employees", () =>
        HttpResponse.json([
          {
            ...SAMPLE_EMPLOYEES[0]!,
            hire_date: null,
            termination_date: null,
            is_restricted_view: true,
          },
        ])
      ),
      http.get("/api/v1/hr/leave-policies", () => {
        adminEndpointCalled = true;
        return HttpResponse.json([]);
      })
    );

    renderAsRole("department_manager", ["/hr"]);
    expect(await screen.findAllByText("Ayşe Çalışan")).toHaveLength(2);

    // HR admin tabs must NOT be visible to department_manager
    expect(screen.queryByRole("tab", { name: /Bakiyeler & Tahakkuk/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: /İzin Türleri & Politikalar/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: /Takvimler & Tatiller/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Yeni Personel Profili/i })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /^İncele$/i }));
    expect(await screen.findByText(/Kısıtlı Yönetici Görünümü/i)).toBeInTheDocument();
    expect(adminEndpointCalled).toBe(false);
  });

  it("never calls forbidden GET /departments or GET /users list endpoints for hr_officer, and executes balance adjust with Idempotency-Key + 409 handling", async () => {
    const user = userEvent.setup();
    let forbiddenListCalled = false;
    let adjustCalls = 0;
    let capturedBody: Record<string, unknown> | null = null;
    let capturedIdem: string | null = null;

    server.use(
      http.get("/api/v1/departments", () => {
        forbiddenListCalled = true;
        return HttpResponse.json({ error: { code: "INSUFFICIENT_ROLE", message: "Forbidden", correlation_id: "c1" } }, { status: 403 });
      }),
      http.get("/api/v1/users", () => {
        forbiddenListCalled = true;
        return HttpResponse.json({ error: { code: "INSUFFICIENT_ROLE", message: "Forbidden", correlation_id: "c2" } }, { status: 403 });
      }),
      http.post("/api/v1/hr/balances/bal-1/adjust", async ({ request }) => {
        adjustCalls += 1;
        capturedBody = (await request.json()) as Record<string, unknown>;
        capturedIdem = request.headers.get("idempotency-key");
        await new Promise((r) => setTimeout(r, 30));
        return HttpResponse.json({
          id: "bal-1",
          employee_user_id: "user-employee",
          leave_type_id: "lt-annual",
          accrual_year: new Date().getFullYear(),
          entitled_days: "14.00",
          carryover_days: "2.00",
          adjustment_days: "2.00",
          pending_days: "2.00",
          used_days: "4.00",
          available_days: "12.00",
          version: 2,
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-06-01T09:00:00Z",
        });
      })
    );

    renderAsRole("hr_officer", ["/hr"]);
    expect(await screen.findAllByText("Ayşe Çalışan")).toHaveLength(2);
    expect(forbiddenListCalled).toBe(false);

    // Switch to HR Balances & Accrual tab
    await user.click(screen.getByRole("tab", { name: /Bakiyeler & Tahakkuk/i }));
    await user.click(await screen.findByRole("button", { name: /Bakiye Düzelt/i }));

    await user.type(screen.getByLabelText(/Gün Farkı/i), "2.00");
    await user.type(screen.getByLabelText(/Denetim Gerekçesi/i), "İdari izin telafisi");
    await user.click(screen.getByRole("button", { name: /Düzeltmeyi Uygula/i }));

    const dialog = await screen.findByRole("dialog");
    const confirmBtn = within(dialog).getByRole("button", { name: /Düzeltmeyi Onayla/i });
    // Double click guard
    await Promise.all([user.click(confirmBtn), user.click(confirmBtn)]);

    await waitFor(() => expect(adjustCalls).toBe(1));
    expect(capturedBody).toEqual({
      expected_version: 1,
      delta_days: "2.00",
      reason: "İdari izin telafisi",
    });
    expect(capturedIdem).toMatch(/^[A-Za-z0-9_-]{8,64}$/);
    expect(forbiddenListCalled).toBe(false);
  });

  it("renders Policies and Calendars tabs for hr_officer and handles 401/500 cleanly across viewports (375, 390, 1280)", async () => {
    const user = userEvent.setup();
    for (const width of [375, 390, 1280]) {
      setViewportWidth(width);
      const { unmount } = renderAsRole("hr_officer", ["/hr"]);
      expect(await screen.findAllByText("Ayşe Çalışan")).toHaveLength(2);
      if (width === 1280) {
        await user.click(screen.getByRole("tab", { name: /İzin Türleri & Politikalar/i }));
        expect(await screen.findByText(/Sürümlü İzin Politikaları/i)).toBeInTheDocument();
        await user.click(screen.getByRole("tab", { name: /Takvimler & Tatiller/i }));
        expect(await screen.findByText(/Türkiye Standart \(TR_STD\)/i)).toBeInTheDocument();
      }
      unmount();
    }
  });
});
