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
import { makeUser, SAMPLE_PENDING_APPROVALS, server } from "./handlers";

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

describe("ApprovalsPage (/approvals) queue listing, role access, and viewports", () => {
  it("lists pending procurement approvals with real amount, department, requester, and step info", async () => {
    renderAsRole("department_manager", ["/approvals"]);

    expect(await screen.findAllByText("PR-2026-0001")).toHaveLength(2);
    expect(screen.getAllByText("Sunucu yenileme alımı")).toHaveLength(2);
    expect(screen.getAllByText(/85\.000,00/)).toHaveLength(2);
    expect(screen.getAllByText(/Operasyon \(OPS\)/)).toHaveLength(2);
    expect(screen.getAllByText(/Ayşe Çalışan/)).toHaveLength(2);
  });

  it("renders clean empty state when approval queue is empty", async () => {
    server.use(http.get("/api/v1/approvals/pending", () => HttpResponse.json([])));
    renderAsRole("finance_officer", ["/approvals"]);
    expect(await screen.findByText(/Bekleyen onay adımı bulunmuyor/i)).toBeInTheDocument();
  });

  it.each<Role>(["employee", "hr_officer", "system_admin"])(
    "blocks unauthorized direct /approvals access for role %s with safe 403 alert",
    async (role) => {
      renderAsRole(role, ["/approvals"]);
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(/403/);
      expect(alert).toHaveTextContent(/INSUFFICIENT_ROLE/);
    }
  );

  it.each([375, 390, 1280])(
    "renders responsive approval queue (mobile card + desktop table) at %ipx",
    async (width) => {
      setViewportWidth(width);
      renderAsRole("procurement_officer", ["/approvals"]);
      expect(await screen.findAllByText("PR-2026-0001")).toHaveLength(2);
    }
  );
});

describe("ApprovalDetailPage (/approvals/:stepId) APPROVE, REQUEST_REVISION, REJECT, locking, and errors", () => {
  it("validates mandatory reason (>= 5 chars) before opening confirmation dialog", async () => {
    const user = userEvent.setup();
    let decideCalls = 0;
    server.use(
      http.post("/api/v1/approvals/steps/step-1/decide", () => {
        decideCalls += 1;
        return HttpResponse.json({});
      })
    );

    renderAsRole("department_manager", ["/approvals/step-1"]);
    await screen.findByText(/Üretim kümesi için 2 adet raf tipi sunucu/i);

    await user.type(screen.getByLabelText(/Karar Gerekçesi/i), "kısa");
    await user.click(screen.getByRole("button", { name: /^Reddet$/i }));

    expect(
      await screen.findByText(/Karar gerekçesi en az 5 karakter olmalıdır/i)
    ).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(decideCalls).toBe(0);
  });

  it.each<Array<string>>([
    ["APPROVE", "Onayla", "Bütçe ve teknik gereksinimlere uygundur, onaylandı."],
    ["REQUEST_REVISION", "Revizyon İste", "İkinci teklif belgesi eklenmesi gerekiyor."],
    ["REJECT", "Reddet", "Bu çeyrekte bütçe önceliği bulunmuyor."],
  ])(
    "executes %s decision with ConfirmDialog, expected_request_version, Idempotency-Key, and refreshes cache",
    async (expectedDecision, buttonLabel, reasonText) => {
      const user = userEvent.setup();
      let capturedBody: Record<string, unknown> | null = null;
      let capturedIdem: string | null = null;
      let pendingCalls = 0;

      server.use(
        http.get("/api/v1/approvals/pending", () => {
          pendingCalls += 1;
          // After decision completes, pending list refreshes without step-1
          return HttpResponse.json(pendingCalls === 1 ? SAMPLE_PENDING_APPROVALS : []);
        }),
        http.post("/api/v1/approvals/steps/step-1/decide", async ({ request }) => {
          capturedBody = (await request.json()) as Record<string, unknown>;
          capturedIdem = request.headers.get("idempotency-key");
          return HttpResponse.json({
            request_id: "req-1",
            request_number: "PR-2026-0001",
            request_status:
              expectedDecision === "APPROVE"
                ? "IN_REVIEW"
                : expectedDecision === "REJECT"
                  ? "REJECTED"
                  : "NEEDS_REVISION",
            previous_request_version: 3,
            new_request_version: 4,
            workflow_id: "wf-1",
            workflow_status:
              expectedDecision === "APPROVE"
                ? "ACTIVE"
                : expectedDecision === "REJECT"
                  ? "REJECTED"
                  : "REVISION_REQUESTED",
            workflow_current_request_version: 4,
            reservation_status: "NONE",
            reserved_amount: null,
            decision: {
              id: "dec-1",
              step_id: "step-1",
              evaluation_id: "eval-1",
              decided_by: "user-department_manager",
              actor_role_at_decision: "department_manager",
              decision: expectedDecision,
              reason: reasonText,
              summary_only: false,
              request_version: 3,
              budget_reserved_amount: null,
              decided_at: "2026-06-02T10:00:00Z",
            },
          });
        })
      );

      renderAsRole("department_manager", ["/approvals/step-1"]);
      await screen.findByText(/Üretim kümesi için 2 adet raf tipi sunucu/i);

      await user.type(screen.getByLabelText(/Karar Gerekçesi/i), reasonText);
      await user.click(screen.getByRole("button", { name: new RegExp(`^${buttonLabel}$`, "i") }));

      const dialog = await screen.findByRole("dialog");
      expect(dialog).toHaveTextContent("PR-2026-0001");
      expect(dialog).toHaveTextContent("v3");

      await user.click(within(dialog).getByRole("button", { name: /Kararını Gönder/i }));

      expect(await screen.findByText(/Karar Başarıyla Kaydedildi/i)).toBeInTheDocument();
      expect(capturedBody).toEqual({
        decision: expectedDecision,
        reason: reasonText,
        expected_request_version: 3,
      });
      expect(capturedIdem).toMatch(/^[A-Za-z0-9_-]{8,64}$/);
      // Pending approvals cache was invalidated and refetched
      await waitFor(() => expect(pendingCalls).toBeGreaterThanOrEqual(2));
    }
  );

  it("handles 409 VERSION_CONFLICT by notifying user and reloading fresh version, while blocking double-click duplicates", async () => {
    const user = userEvent.setup();
    let decideCalls = 0;
    let requestFetches = 0;

    server.use(
      http.get("/api/v1/requests/req-1", () => {
        requestFetches += 1;
        return HttpResponse.json({
          id: "req-1",
          request_number: "PR-2026-0001",
          requester_id: "user-employee",
          department_id: "dept-ops-1",
          vendor_id: null,
          vendor_name_input: "Anadolu BT",
          title: "Sunucu yenileme alımı",
          description: "Güncel açıklama",
          category: "IT_HARDWARE",
          currency: "TRY",
          declared_amount: "85000.00",
          computed_subtotal: "70833.33",
          computed_tax_total: "14166.67",
          computed_total: "85000.00",
          base_currency: "TRY",
          fx_rate_used: null,
          fx_rate_date: null,
          base_currency_amount: "85000.00",
          fiscal_year: 2026,
          fiscal_quarter: 2,
          needed_by_date: "2026-07-01",
          status: "IN_REVIEW",
          risk_level: "MEDIUM",
          risk_score: 42,
          version: requestFetches === 1 ? 3 : 4,
          submitted_at: "2026-06-02T08:55:00Z",
          finalized_at: null,
          created_at: "2026-06-01T14:00:00Z",
          updated_at: "2026-06-02T08:55:00Z",
          items: [],
        });
      }),
      http.post("/api/v1/approvals/steps/step-1/decide", async () => {
        decideCalls += 1;
        await new Promise((r) => setTimeout(r, 40));
        return HttpResponse.json(
          {
            error: {
              code: "VERSION_CONFLICT",
              message: "Stale request version",
              correlation_id: "cid-a409",
            },
          },
          { status: 409 }
        );
      })
    );

    renderAsRole("department_manager", ["/approvals/step-1"]);
    await screen.findByText(/Güncel açıklama/i);

    await user.type(screen.getByLabelText(/Karar Gerekçesi/i), "Onay kararı gerekçesi");
    await user.click(screen.getByRole("button", { name: /^Onayla$/i }));

    const dialog = await screen.findByRole("dialog");
    const confirmBtn = within(dialog).getByRole("button", { name: /Kararını Gönder/i });
    // Rapid double click should dispatch strictly ONE POST /decide
    await Promise.all([user.click(confirmBtn), user.click(confirmBtn)]);

    const conflictAlert = await screen.findByRole("alert");
    expect(conflictAlert).toHaveTextContent(/409 VERSION_CONFLICT/i);
    expect(decideCalls).toBe(1);

    await user.click(screen.getByRole("button", { name: /Güncel Veriyi Yeniden Yükle/i }));
    await waitFor(() => expect(requestFetches).toBeGreaterThanOrEqual(2));
    expect(await screen.findByText("v4")).toBeInTheDocument();
  });

  it("displays safe error messages for 403 SOD_VIOLATION, 422 VALIDATION_ERROR, and 500 server error", async () => {
    const user = userEvent.setup();
    const scenarios = [
      { status: 403, code: "SOD_VIOLATION", expected: /Görevler ayrılığı/i },
      { status: 422, code: "VALIDATION_ERROR", expected: /doğrulama kurallarına uymuyor/i },
      { status: 500, code: "INTERNAL_ERROR", expected: /beklenmeyen bir hata/i },
    ];

    for (const sc of scenarios) {
      server.use(
        http.post("/api/v1/approvals/steps/step-1/decide", () =>
          HttpResponse.json(
            {
              error: {
                code: sc.code,
                message: "Error",
                correlation_id: `cid-${sc.status}`,
              },
            },
            { status: sc.status }
          )
        )
      );

      const { unmount } = renderAsRole("department_manager", ["/approvals/step-1"]);
      await screen.findByText(/Üretim kümesi için 2 adet raf tipi sunucu/i);
      await user.type(screen.getByLabelText(/Karar Gerekçesi/i), "Detaylı inceleme gerekçesi");
      await user.click(screen.getByRole("button", { name: /^Onayla$/i }));
      const dialog = await screen.findByRole("dialog");
      await user.click(within(dialog).getByRole("button", { name: /Kararını Gönder/i }));

      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(sc.expected);
      expect(alert).toHaveTextContent(sc.code);
      expect(alert).toHaveTextContent(`cid-${sc.status}`);
      unmount();
    }
  });
});
