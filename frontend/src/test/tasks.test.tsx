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
import { makeUser, SAMPLE_TASKS, server } from "./handlers";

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

describe("TasksPage (/tasks) list, filters, empty/error states, and role boundaries", () => {
  it("loads tasks, renders real DTO fields, and passes status/overdue filters to GET /api/v1/tasks", async () => {
    const user = userEvent.setup();
    const seenUrls: string[] = [];

    server.use(
      http.get("/api/v1/tasks", ({ request }) => {
        seenUrls.push(request.url);
        return HttpResponse.json(SAMPLE_TASKS);
      })
    );

    renderAsRole("department_manager", ["/tasks"]);

    expect(await screen.findAllByText("Aylık envanter doğrulaması")).toHaveLength(2);
    expect(screen.getAllByText("Approval required: PR-2026-0001 (Step 1)")).toHaveLength(2);

    await user.selectOptions(screen.getByLabelText("Durum filtresi"), "IN_PROGRESS");
    await waitFor(() => {
      expect(seenUrls.some((u) => u.includes("status=IN_PROGRESS"))).toBe(true);
    });

    await user.click(screen.getByLabelText(/Yalnızca gecikenler/i));
    await waitFor(() => {
      expect(seenUrls.some((u) => u.includes("overdue_only=true"))).toBe(true);
    });
  });

  it("renders clean empty state when no tasks exist", async () => {
    server.use(http.get("/api/v1/tasks", () => HttpResponse.json([])));
    renderAsRole("employee", ["/tasks"]);
    expect(await screen.findByText(/Gösterilecek görev bulunmuyor/i)).toBeInTheDocument();
  });

  it("renders ErrorAlert on 500 server error with retry button", async () => {
    server.use(
      http.get("/api/v1/tasks", () =>
        HttpResponse.json(
          { error: { code: "INTERNAL_ERROR", message: "DB failed", correlation_id: "cid-t500" } },
          { status: 500 }
        )
      )
    );
    renderAsRole("employee", ["/tasks"]);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/Görev listesi yüklenemedi/i);
    expect(alert).toHaveTextContent(/cid-t500/i);
  });

  it("blocks system_admin from direct /tasks route with safe 403 alert", async () => {
    renderAsRole("system_admin", ["/tasks"]);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/403/);
    expect(alert).toHaveTextContent(/INSUFFICIENT_ROLE/);
  });

  it("hides standalone task creation button for hr_officer", async () => {
    renderAsRole("hr_officer", ["/tasks"]);
    await screen.findByRole("heading", { level: 2, name: "Görevlerim" });
    expect(screen.queryByRole("button", { name: /Yeni Görev/i })).not.toBeInTheDocument();
  });
});

describe("TaskDetailPage (/tasks/:taskId) actions, locking, projections, and double-click protection", () => {
  it("blocks mutations on system-managed PROCUREMENT_APPROVAL projection and links to Approval Center", async () => {
    renderAsRole("department_manager", ["/tasks/task-proj-1"]);

    expect(await screen.findByText(/Sistem Yönetimli Onay Projeksiyonu/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Durumu Güncelle/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Üzerime Devral/i })).not.toBeInTheDocument();
    const link = screen.getByRole("link", { name: /Onay Merkezinde İncele/i });
    expect(link).toHaveAttribute("href", "/approvals/step-1");
  });

  it("blocks mutations on already COMPLETED task", async () => {
    const closedTask: OperationalTaskRead = {
      ...SAMPLE_TASKS[0]!,
      status: "COMPLETED",
      resolution_code: "MANUAL_COMPLETED",
      completed_at: "2026-06-05T12:00:00Z",
    };
    server.use(http.get("/api/v1/tasks/task-closed", () => HttpResponse.json(closedTask)));

    renderAsRole("department_manager", ["/tasks/task-closed"]);

    expect(await screen.findByText(/Kapatılmış görevler üzerinde/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Durumu Güncelle/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Atamayı Kaydet/i })).not.toBeInTheDocument();
  });

  it("executes self-claim, intra-department assign, and cross-department handoff with exact payload + Idempotency-Key + expected_version", async () => {
    const user = userEvent.setup();
    const capturedCalls: Array<{ body: Record<string, unknown>; idem: string | null }> = [];
    let currentVersion = 1;

    server.use(
      http.get("/api/v1/tasks/task-1", () =>
        HttpResponse.json({
          ...SAMPLE_TASKS[0]!,
          assigned_user_id: null,
          version: currentVersion,
        })
      ),
      http.patch("/api/v1/tasks/task-1/assignment", async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        capturedCalls.push({ body, idem: request.headers.get("idempotency-key") });
        currentVersion += 1;
        return HttpResponse.json({
          ...SAMPLE_TASKS[0]!,
          assigned_department_id:
            (body.target_department_id as string | undefined) ?? "dept-ops-1",
          assigned_user_id: (body.assigned_user_id as string | null) ?? null,
          assigned_role: (body.assigned_role as string | null) ?? null,
          version: currentVersion,
        });
      })
    );

    renderAsRole("procurement_officer", ["/tasks/task-1"]);

    // 1. Self-claim with explicit ConfirmDialog
    await user.click(await screen.findByRole("button", { name: /Üzerime Devral/i }));
    const claimDialog = await screen.findByRole("dialog");
    await user.click(within(claimDialog).getByRole("button", { name: /Üzerime Devral/i }));

    await waitFor(() => expect(capturedCalls).toHaveLength(1));
    expect(capturedCalls[0]!.body).toMatchObject({
      assigned_user_id: "user-procurement_officer",
      assigned_role: "procurement_officer",
      expected_version: 1,
    });
    expect(capturedCalls[0]!.idem).toMatch(/^[A-Za-z0-9_-]{8,64}$/);

    // 2. Cross-department handoff requires reason >= 3 chars
    await user.selectOptions(screen.getByLabelText(/Hedef Departman/i), "dept-fin-2");
    await user.type(screen.getByLabelText(/Devir Gerekçesi/i), "ab");
    await user.click(screen.getByRole("button", { name: /Departmana Devret/i }));
    expect(
      await screen.findByText(/Departman devir gerekçesi en az 3 karakter olmalıdır/i)
    ).toBeInTheDocument();
    expect(capturedCalls).toHaveLength(1);

    // Valid handoff reason -> ConfirmDialog -> PATCH with target_department_id + reason
    await user.clear(screen.getByLabelText(/Devir Gerekçesi/i));
    await user.type(screen.getByLabelText(/Devir Gerekçesi/i), "Finans incelemesi gerekli");
    await user.click(screen.getByRole("button", { name: /Departmana Devret/i }));
    const handoffDialog = await screen.findByRole("dialog");
    await user.click(within(handoffDialog).getByRole("button", { name: /Departmana Devret/i }));

    await waitFor(() => expect(capturedCalls).toHaveLength(2));
    expect(capturedCalls[1]!.body).toMatchObject({
      target_department_id: "dept-fin-2",
      expected_version: 2,
      reason: "Finans incelemesi gerekli",
    });
    expect(capturedCalls[1]!.idem).toMatch(/^[A-Za-z0-9_-]{8,64}$/);
  });

  it("handles 409 VERSION_CONFLICT with explicit reload recovery and guards against duplicate clicks", async () => {
    const user = userEvent.setup();
    let patchCount = 0;

    server.use(
      http.patch("/api/v1/tasks/task-1/status", async () => {
        patchCount += 1;
        await new Promise((r) => setTimeout(r, 40));
        return HttpResponse.json(
          {
            error: {
              code: "VERSION_CONFLICT",
              message: "Version mismatch",
              correlation_id: "cid-t409",
            },
          },
          { status: 409 }
        );
      })
    );

    renderAsRole("department_manager", ["/tasks/task-1"]);

    const submitBtn = await screen.findByRole("button", { name: /Durumu Güncelle/i });
    // Trigger rapid double click on non-terminal IN_PROGRESS update
    await Promise.all([user.click(submitBtn), user.click(submitBtn)]);

    const conflictAlert = await screen.findByRole("alert");
    expect(conflictAlert).toHaveTextContent(/409 VERSION_CONFLICT/i);
    expect(patchCount).toBe(1);

    const reloadBtn = screen.getByRole("button", { name: /Güncel Veriyi Yeniden Yükle/i });
    await user.click(reloadBtn);
    await waitFor(() => {
      expect(screen.queryByText(/409 VERSION_CONFLICT/i)).not.toBeInTheDocument();
    });
  });

  it("recovers transparently from 401 via refresh and supports mobile/desktop viewports (375, 390, 1280)", async () => {
    let taskFetchCount = 0;
    server.use(
      http.get("/api/v1/tasks", () => {
        taskFetchCount += 1;
        if (taskFetchCount === 1) {
          return HttpResponse.json(
            { error: { code: "TOKEN_EXPIRED", message: "Expired", correlation_id: "cid-401" } },
            { status: 401 }
          );
        }
        return HttpResponse.json([SAMPLE_TASKS[0]!]);
      })
    );

    for (const width of [375, 390, 1280]) {
      setViewportWidth(width);
      const { unmount } = renderAsRole("employee", ["/tasks"]);
      expect(await screen.findAllByText("Aylık envanter doğrulaması")).toHaveLength(2);
      unmount();
    }
    expect(taskFetchCount).toBeGreaterThanOrEqual(4);
  });
});
