import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { AppRoutes, createAppQueryClient } from "../App";
import { NotificationsDrawer } from "../components/NotificationsDrawer";
import { ErrorAlert } from "../components/ui/Feedback";
import { ToastProvider } from "../components/ui/Toast";
import { AuthProvider } from "../context/AuthContext";
import { ApiError, getAccessToken } from "../lib/apiClient";
import type { Role } from "../types/api";
import { makeUser, server } from "./handlers";

function renderApp(options: { initialEntries?: string[]; queryClient?: QueryClient } = {}) {
  const queryClient = options.queryClient ?? createAppQueryClient();
  const initialEntries = options.initialEntries ?? ["/"];

  const utils = render(
    <QueryClientProvider client={queryClient}>
      <ToastProvider>
        <AuthProvider>
          <MemoryRouter initialEntries={initialEntries}>
            <AppRoutes />
          </MemoryRouter>
        </AuthProvider>
      </ToastProvider>
    </QueryClientProvider>
  );

  return { ...utils, queryClient };
}

function setViewportWidth(width: number) {
  Object.defineProperty(window, "innerWidth", {
    writable: true,
    configurable: true,
    value: width,
  });
  window.dispatchEvent(new Event("resize"));
}

describe("Login, logout, and session security flows", () => {
  it("logs in successfully, keeps token strictly in memory, and navigates to Overview", async () => {
    const user = userEvent.setup();
    renderApp({ initialEntries: ["/login"] });

    await user.type(await screen.findByLabelText(/Kurumsal E-posta/i), "employee@company.local");
    await user.type(screen.getByLabelText(/^Parola$/i), "ValidPass123!");
    await user.click(screen.getByRole("button", { name: /Giriş Yap/i }));

    expect(await screen.findByText(/Hoş geldiniz, Test employee/i)).toBeInTheDocument();
    expect(getAccessToken()).toBe("test-access-token-initial");
    expect(localStorage.length).toBe(0);
    expect(sessionStorage.length).toBe(0);
  });

  it("displays corporate Turkish error alert on failed login (401)", async () => {
    const user = userEvent.setup();
    server.use(
      http.post("/api/v1/auth/login", () =>
        HttpResponse.json(
          {
            error: {
              code: "INVALID_CREDENTIALS",
              message: "Invalid credentials",
              correlation_id: "cid-login-401",
            },
          },
          { status: 401 }
        )
      )
    );

    renderApp({ initialEntries: ["/login"] });

    await user.type(await screen.findByLabelText(/Kurumsal E-posta/i), "wrong@company.local");
    await user.type(screen.getByLabelText(/^Parola$/i), "WrongPass!");
    await user.click(screen.getByRole("button", { name: /Giriş Yap/i }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/E-posta adresi veya parola hatalı/i);
    expect(alert).toHaveTextContent(/INVALID_CREDENTIALS/i);
    expect(alert).toHaveTextContent(/cid-login-401/i);
    expect(getAccessToken()).toBeNull();
  });

  it("clears React Query cache and access token on logout-all", async () => {
    const user = userEvent.setup();
    document.cookie = "csrf_token=csrf-logout-test; path=/";
    const queryClient = createAppQueryClient();

    renderApp({ initialEntries: ["/settings"], queryClient });

    await screen.findByText(/Oturum Güvenliği/i);
    expect(queryClient.getQueryCache().getAll().length).toBeGreaterThan(0);

    await user.click(screen.getByRole("button", { name: /Tüm Oturumları Kapat/i }));

    await screen.findByRole("button", { name: /Giriş Yap/i });
    expect(getAccessToken()).toBeNull();
    expect(queryClient.getQueryCache().getAll().length).toBe(0);
  });

  it("clears React Query cache and access token on single-session logout", async () => {
    const user = userEvent.setup();
    document.cookie = "csrf_token=csrf-logout-one; path=/";
    const queryClient = createAppQueryClient();

    renderApp({ initialEntries: ["/settings"], queryClient });

    await screen.findByText(/Oturum Güvenliği/i);
    expect(queryClient.getQueryCache().getAll().length).toBeGreaterThan(0);

    await user.click(screen.getByRole("button", { name: /Bu Oturumdan Çık/i }));

    await screen.findByRole("button", { name: /Giriş Yap/i });
    expect(getAccessToken()).toBeNull();
    expect(queryClient.getQueryCache().getAll().length).toBe(0);
  });
});

describe("6-role navigation visibility matrix and unauthorized route guard", () => {
  const roleExpectations: Array<{
    role: Role;
    visible: string[];
    hidden: string[];
  }> = [
    {
      role: "employee",
      visible: ["Genel Bakış", "Görevlerim", "İzin Yönetimi", "Satın Alma", "Belgeler ve Dosyalar", "AI Analiz Paneli", "Ayarlar"],
      hidden: ["Onay Merkezi", "İnsan Kaynakları", "Raporlar ve Denetim"],
    },
    {
      role: "department_manager",
      visible: ["Genel Bakış", "Onay Merkezi", "Görevlerim", "İzin Yönetimi", "İnsan Kaynakları", "Satın Alma", "Ayarlar"],
      hidden: ["Raporlar ve Denetim"],
    },
    {
      role: "procurement_officer",
      visible: ["Genel Bakış", "Onay Merkezi", "Görevlerim", "İzin Yönetimi", "Satın Alma", "AI Analiz Paneli", "Ayarlar"],
      hidden: ["İnsan Kaynakları", "Raporlar ve Denetim"],
    },
    {
      role: "finance_officer",
      visible: ["Genel Bakış", "Onay Merkezi", "Görevlerim", "İzin Yönetimi", "Satın Alma", "Raporlar ve Denetim", "Ayarlar"],
      hidden: ["İnsan Kaynakları"],
    },
    {
      role: "hr_officer",
      visible: ["Genel Bakış", "Görevlerim", "İzin Yönetimi", "İnsan Kaynakları", "Ayarlar"],
      hidden: ["Onay Merkezi", "Satın Alma", "Belgeler ve Dosyalar", "Raporlar ve Denetim", "AI Analiz Paneli"],
    },
    {
      role: "system_admin",
      visible: ["Genel Bakış", "Raporlar ve Denetim", "Ayarlar"],
      hidden: ["Onay Merkezi", "Görevlerim", "İzin Yönetimi", "İnsan Kaynakları", "Satın Alma", "AI Analiz Paneli"],
    },
  ];

  it.each(roleExpectations)(
    "shows exact allowed navigation items for role $role",
    async ({ role, visible, hidden }) => {
      document.cookie = `csrf_token=csrf-${role}; path=/`;
      server.use(http.get("/api/v1/auth/me", () => HttpResponse.json(makeUser(role))));

      renderApp({ initialEntries: ["/"] });

      await screen.findByText(new RegExp(`Hoş geldiniz, Test ${role}`, "i"));
      const sidebar = screen.getByRole("complementary", { name: /Ana menü/i });

      for (const label of visible) {
        expect(within(sidebar).getByRole("link", { name: new RegExp(label, "i") })).toBeInTheDocument();
      }
      for (const label of hidden) {
        expect(within(sidebar).queryByRole("link", { name: new RegExp(label, "i") })).not.toBeInTheDocument();
      }
    }
  );

  it("renders a clean 403 error alert when system_admin opens /hr directly", async () => {
    document.cookie = "csrf_token=csrf-admin; path=/";
    server.use(http.get("/api/v1/auth/me", () => HttpResponse.json(makeUser("system_admin"))));

    renderApp({ initialEntries: ["/hr"] });

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/403/);
    expect(alert).toHaveTextContent(/INSUFFICIENT_ROLE/);
  });
});

describe("ErrorAlert state separation (403 / 409 / 422 / 500)", () => {
  it("renders distinct titles, codes, and tracking IDs for 403, 409, 422 and 500", () => {
    const errors = [
      {
        err: new ApiError({
          status: 403,
          code: "SCOPE_FORBIDDEN",
          message: "Forbidden",
          correlationId: "cid-403",
        }),
        expectedTitle: /Erişim Yetkisi Yok \(403\)/i,
      },
      {
        err: new ApiError({
          status: 409,
          code: "VERSION_CONFLICT",
          message: "Conflict",
          correlationId: "cid-409",
        }),
        expectedTitle: /İşlem Çakışması \(409\)/i,
      },
      {
        err: new ApiError({
          status: 422,
          code: "VALIDATION_ERROR",
          message: "Validation",
          correlationId: "cid-422",
        }),
        expectedTitle: /Doğrulama Hatası \(422\)/i,
      },
      {
        err: new ApiError({
          status: 500,
          code: "INTERNAL_ERROR",
          message: "Server error",
          correlationId: "cid-500",
        }),
        expectedTitle: /İşlem Tamamlanamadı/i,
      },
    ];

    for (const item of errors) {
      const { unmount } = render(<ErrorAlert error={item.err} />);
      const alert = screen.getByRole("alert");
      expect(alert).toHaveTextContent(item.expectedTitle);
      expect(alert).toHaveTextContent(item.err.code);
      expect(alert).toHaveTextContent(item.err.correlationId!);
      unmount();
    }
  });
});

describe("NotificationsDrawer real contract states", () => {
  it("lists notifications, marks an item as read via POST /notifications/{id}/read, and omits fake bulk mark-all-read", async () => {
    const user = userEvent.setup();
    const queryClient = createAppQueryClient();

    render(
      <QueryClientProvider client={queryClient}>
        <ToastProvider>
          <NotificationsDrawer open={true} onClose={() => {}} />
        </ToastProvider>
      </QueryClientProvider>
    );

    expect(await screen.findByText("Yeni Görev Atandı")).toBeInTheDocument();
    expect(screen.getByText(/Okunmamış: 1/i)).toBeInTheDocument();
    // Explicitly no fake bulk mark-all-read button
    expect(screen.queryByRole("button", { name: /tümünü okundu/i })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Okundu İşaretle/i }));

    await waitFor(() => {
      expect(screen.getByText(/Okunmamış: 0/i)).toBeInTheDocument();
    });
  });

  it("renders clean empty state when no notifications exist", async () => {
    server.use(http.get("/api/v1/notifications", () => HttpResponse.json([])));
    const queryClient = createAppQueryClient();

    render(
      <QueryClientProvider client={queryClient}>
        <ToastProvider>
          <NotificationsDrawer open={true} onClose={() => {}} />
        </ToastProvider>
      </QueryClientProvider>
    );

    expect(await screen.findByText(/Bildiriminiz bulunmuyor/i)).toBeInTheDocument();
  });

  it("renders error alert with retry when notifications endpoint fails", async () => {
    server.use(
      http.get("/api/v1/notifications", () =>
        HttpResponse.json(
          { error: { code: "INTERNAL_ERROR", message: "DB unavailable", correlation_id: "cid-n500" } },
          { status: 500 }
        )
      )
    );
    const queryClient = createAppQueryClient();

    render(
      <QueryClientProvider client={queryClient}>
        <ToastProvider>
          <NotificationsDrawer open={true} onClose={() => {}} />
        </ToastProvider>
      </QueryClientProvider>
    );

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/Bildirimler alınamadı/i);
    expect(screen.getByRole("button", { name: /Yenile ve Tekrar Dene/i })).toBeInTheDocument();
  });
});

describe("Responsive viewport checks (375px, 390px, 1280px)", () => {
  it.each([375, 390, 1280])(
    "renders AppShell with overflow-x-clip, >=44px mobile controls, and dual table/card layout at %ipx",
    async (width) => {
      setViewportWidth(width);
      document.cookie = "csrf_token=csrf-vp; path=/";
      const user = userEvent.setup();

      const { container } = renderApp({ initialEntries: ["/"] });
      await screen.findByText(/Hoş geldiniz, Test employee/i);

      // Root container enforces overflow-x-clip to guarantee zero horizontal page overflow
      const rootDiv = container.firstElementChild as HTMLElement;
      expect(rootDiv.className).toContain("overflow-x-clip");

      // Mobile bottom nav has <= 4 primary links + 1 menu trigger, all >=44px tall (min-h-[52px])
      const mobileNav = screen.getByRole("navigation", { name: /Mobil alt navigasyon/i });
      const mobileLinks = within(mobileNav).getAllByRole("link");
      expect(mobileLinks.length).toBeGreaterThanOrEqual(1);
      expect(mobileLinks.length).toBeLessThanOrEqual(4);
      for (const link of mobileLinks) {
        expect(link.className).toContain("min-h-[52px]");
      }

      // Opening mobile slide-over menu works cleanly
      await user.click(screen.getByRole("button", { name: /Navigasyon menüsünü aç/i }));
      const mobileDialog = await screen.findByRole("dialog", { name: /Mobil navigasyon menüsü/i });
      expect(mobileDialog).toBeInTheDocument();
      await user.click(within(mobileDialog).getByRole("button", { name: /Menüyü kapat/i }));
      expect(screen.queryByRole("dialog", { name: /Mobil navigasyon menüsü/i })).not.toBeInTheDocument();

      // Overview table renders mobile card list AND desktop table
      expect(await screen.findAllByText("Aylık envanter doğrulaması")).toHaveLength(2);
    }
  );
});
