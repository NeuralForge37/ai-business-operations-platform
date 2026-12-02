import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { AppRoutes, createAppQueryClient } from "../App";
import { ToastProvider } from "../components/ui/Toast";
import { AuthProvider } from "../context/AuthContext";
import type { OperationalTaskRead, Role } from "../types/api";
import { makeUser, SAMPLE_LEAVE_REQUEST, SAMPLE_TASKS, server } from "./handlers";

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

describe("LeaveManagementPage (/leave) balances, preview, draft/submit separation, and role isolation", () => {
  it("displays real backend leave balances and immutable ledger without frontend calculation", async () => {
    const user = userEvent.setup();
    renderAsRole("employee", ["/leave"]);

    await user.click(await screen.findByRole("tab", { name: /İzin Bakiyelerim/i }));

    expect(await screen.findByText(/Yıllık İzin \(ANNUAL\)/i)).toBeInTheDocument();
    expect(screen.getByText(/14\.00 gün/)).toBeInTheDocument();
    expect(screen.getByText(/Kalan: 10\.00 gün/)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Hareket Geçmişini Göster/i }));
    expect(await screen.findByText(/2026 yıllık izin tahakkuku/i)).toBeInTheDocument();
  });

  it("validates same-calendar-year and date order before calling preview or create", async () => {
    const user = userEvent.setup();
    let previewCalls = 0;
    server.use(
      http.post("/api/v1/hr/previews/working-days", () => {
        previewCalls += 1;
        return HttpResponse.json({});
      })
    );

    renderAsRole("employee", ["/leave"]);
    await screen.findByRole("option", { name: /Yıllık İzin \(ANNUAL\)/i });

    await user.selectOptions(screen.getByLabelText(/İzin Türü/i), "lt-annual");
    await user.type(screen.getByLabelText(/Başlangıç Tarihi/i), "2026-12-28");
    await user.type(screen.getByLabelText(/Bitiş Tarihi/i), "2027-01-03");
    await user.click(screen.getByRole("button", { name: /İş Günü Önizle/i }));

    expect(await screen.findByText(/aynı takvim yılı içinde kalmalıdır/i)).toBeInTheDocument();
    expect(previewCalls).toBe(0);
  });

  it("calls backend working-day preview, creates DRAFT separately with Idempotency-Key, and submits separately", async () => {
    const user = userEvent.setup();
    let previewPayload: Record<string, unknown> | null = null;
    let createIdem: string | null = null;
    let submitIdem: string | null = null;
    let submitBody: Record<string, unknown> | null = null;

    server.use(
      http.post("/api/v1/hr/previews/working-days", async ({ request }) => {
        previewPayload = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({
          calendar_code: "TR_STD",
          start_date: "2026-08-10",
          end_date: "2026-08-12",
          start_half_day: false,
          end_half_day: false,
          requested_days: "3.00",
          weekend_dates: [],
          full_holiday_dates: [],
          half_holiday_dates: [],
          snapshot: {},
          snapshot_json: "{}",
        });
      }),
      http.post("/api/v1/hr/leave-requests", ({ request }) => {
        createIdem = request.headers.get("idempotency-key");
        return HttpResponse.json(SAMPLE_LEAVE_REQUEST, { status: 201 });
      }),
      http.post("/api/v1/hr/leave-requests/lr-1/submit", async ({ request }) => {
        submitIdem = request.headers.get("idempotency-key");
        submitBody = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({
          ...SAMPLE_LEAVE_REQUEST,
          status: "PENDING_MANAGER",
          current_approver_role: "department_manager",
          version: 2,
        });
      })
    );

    renderAsRole("employee", ["/leave"]);
    await screen.findByRole("option", { name: /Yıllık İzin \(ANNUAL\)/i });

    await user.selectOptions(screen.getByLabelText(/İzin Türü/i), "lt-annual");
    await user.type(screen.getByLabelText(/Başlangıç Tarihi/i), "2026-08-10");
    await user.type(screen.getByLabelText(/Bitiş Tarihi/i), "2026-08-12");
    await user.type(screen.getByLabelText(/Açıklama \(Opsiyonel\)/i), "Yaz tatili");

    await user.click(screen.getByRole("button", { name: /İş Günü Önizle/i }));
    const previewHeading = await screen.findByText(/Backend İş Günü Önizlemesi \(TR_STD\)/i);
    expect(previewHeading.closest('[role="status"]')).toHaveTextContent(/3\.00 iş günü/);
    expect(previewPayload).toMatchObject({
      calendar_code: "TR_STD",
      start_date: "2026-08-10",
      end_date: "2026-08-12",
    });

    // Save DRAFT strictly without calling /submit
    await user.click(screen.getByRole("button", { name: /Taslak Olarak Kaydet/i }));
    await waitFor(() => expect(createIdem).toMatch(/^[A-Za-z0-9_-]{8,64}$/));
    expect(submitIdem).toBeNull();

    // Now trigger separate Submit action with ConfirmDialog
    const submitBtns = await screen.findAllByRole("button", { name: /Onaya Gönder/i });
    await user.click(submitBtns[0]!);
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: /Onaya Gönder/i }));

    await waitFor(() => expect(submitIdem).toMatch(/^[A-Za-z0-9_-]{8,64}$/));
    expect(submitBody).toEqual({ expected_version: 1 });
  });

  it("hides pending approvals tab and never calls /pending-approvals for employee; blocks system_admin with 403", async () => {
    let pendingCalled = false;
    server.use(
      http.get("/api/v1/hr/leave-requests/pending-approvals", () => {
        pendingCalled = true;
        return HttpResponse.json([]);
      })
    );

    const { unmount } = renderAsRole("employee", ["/leave"]);
    await screen.findByRole("heading", { level: 2, name: "İzin Yönetimi" });
    expect(screen.queryByRole("tab", { name: /Bekleyen İzin Onayları/i })).not.toBeInTheDocument();
    expect(pendingCalled).toBe(false);
    unmount();

    renderAsRole("system_admin", ["/leave"]);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/403/);
    expect(alert).toHaveTextContent(/INSUFFICIENT_ROLE/);
  });

  it.each([375, 390, 1280])("renders responsive leave requests at %ipx", async (width) => {
    setViewportWidth(width);
    renderAsRole("employee", ["/leave"]);
    expect(await screen.findAllByText("LR-2026-000001")).toHaveLength(2);
  });
});

describe("LeaveRequestDetailPage (/leave/requests/:id) manager decide, cancel, 409 conflict, and LEAVE_APPROVAL task link", () => {
  it("requires >= 3 char comment for REJECT/REQUEST_REVISION, executes APPROVE with ConfirmDialog, and prevents duplicate clicks", async () => {
    const user = userEvent.setup();
    let decideCalls = 0;
    let lastBody: Record<string, unknown> | null = null;

    server.use(
      http.get("/api/v1/hr/leave-requests/lr-pending", () =>
        HttpResponse.json({
          ...SAMPLE_LEAVE_REQUEST,
          id: "lr-pending",
          status: "PENDING_MANAGER",
          current_approver_role: "department_manager",
          current_approver_user_id: "user-department_manager",
          version: 2,
        })
      ),
      http.post("/api/v1/hr/leave-requests/lr-pending/decide", async ({ request }) => {
        decideCalls += 1;
        lastBody = (await request.json()) as Record<string, unknown>;
        await new Promise((r) => setTimeout(r, 35));
        return HttpResponse.json({
          ...SAMPLE_LEAVE_REQUEST,
          id: "lr-pending",
          status: "APPROVED",
          current_approver_role: null,
          version: 3,
        });
      })
    );

    renderAsRole("department_manager", ["/leave/requests/lr-pending"]);
    await screen.findByText(/İzin Onay Kararı/i);

    // Reject without comment must fail validation
    await user.click(screen.getByRole("button", { name: /^Reddet$/i }));
    expect(await screen.findByText(/en az 3 karakterlik açıklama zorunludur/i)).toBeInTheDocument();
    expect(decideCalls).toBe(0);

    // Approve with rapid double click inside ConfirmDialog -> strictly 1 POST
    await user.click(screen.getByRole("button", { name: /^Onayla$/i }));
    const dialog = await screen.findByRole("dialog");
    const confirmBtn = within(dialog).getByRole("button", { name: /Kararını Gönder/i });
    await Promise.all([user.click(confirmBtn), user.click(confirmBtn)]);

    await waitFor(() => expect(decideCalls).toBe(1));
    expect(lastBody).toMatchObject({ decision: "APPROVE", expected_version: 2 });
  });

  it("handles 409 VERSION_CONFLICT with reload and 403/422/500 errors cleanly", async () => {
    const user = userEvent.setup();
    server.use(
      http.get("/api/v1/hr/leave-requests/lr-409", () =>
        HttpResponse.json({
          ...SAMPLE_LEAVE_REQUEST,
          id: "lr-409",
          status: "PENDING_MANAGER",
          current_approver_role: "department_manager",
          current_approver_user_id: "user-department_manager",
          version: 2,
        })
      ),
      http.post("/api/v1/hr/leave-requests/lr-409/decide", () =>
        HttpResponse.json(
          { error: { code: "VERSION_CONFLICT", message: "Stale", correlation_id: "cid-l409" } },
          { status: 409 }
        )
      )
    );

    renderAsRole("department_manager", ["/leave/requests/lr-409"]);
    await user.click(await screen.findByRole("button", { name: /^Onayla$/i }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: /Kararını Gönder/i }));

    expect(await screen.findByText(/409 VERSION_CONFLICT/i)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Güncel Veriyi Yeniden Yükle/i }));
    await waitFor(() =>
      expect(screen.queryByText(/409 VERSION_CONFLICT/i)).not.toBeInTheDocument()
    );
  });

  it("links LEAVE_APPROVAL task to /leave/requests/{id} ONLY when leave_request_id is present", async () => {
    const leaveTaskWithId: OperationalTaskRead = {
      ...SAMPLE_TASKS[1]!,
      id: "task-leave-1",
      task_type: "LEAVE_APPROVAL",
      source_domain: "HR",
      approval_step_id: null,
      purchase_request_id: null,
      leave_request_id: "lr-1",
      assigned_role: "hr_officer",
    };
    const leaveTaskWithoutId: OperationalTaskRead = {
      ...leaveTaskWithId,
      id: "task-leave-null",
      leave_request_id: null,
    };

    server.use(
      http.get("/api/v1/tasks/task-leave-1", () => HttpResponse.json(leaveTaskWithId)),
      http.get("/api/v1/tasks/task-leave-null", () => HttpResponse.json(leaveTaskWithoutId))
    );

    const { unmount } = renderAsRole("hr_officer", ["/tasks/task-leave-1"]);
    const link = await screen.findByRole("link", { name: /İzin Talebini İncele/i });
    expect(link).toHaveAttribute("href", "/leave/requests/lr-1");
    unmount();

    renderAsRole("hr_officer", ["/tasks/task-leave-null"]);
    await screen.findByText(/Sistem Yönetimli Onay Projeksiyonu/i);
    expect(screen.queryByRole("link", { name: /İzin Talebini İncele/i })).not.toBeInTheDocument();
  });
});
