import { QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { AppRoutes, createAppQueryClient } from "../App";
import { ToastProvider } from "../components/ui/Toast";
import { AuthProvider } from "../context/AuthContext";
import { ProcurementDetailPage } from "../pages/ProcurementDetailPage";
import type { Role } from "../types/api";
import {
  makeUser,
  SAMPLE_APPROVAL_HISTORY,
  SAMPLE_DRAFT_PURCHASE_REQUEST,
  SAMPLE_PURCHASE_REQUEST,
  SAMPLE_RULE_EVALUATION,
  server,
} from "./handlers";

function setViewportWidth(width: number) {
  Object.defineProperty(window, "innerWidth", {
    writable: true,
    configurable: true,
    value: width,
  });
  window.dispatchEvent(new Event("resize"));
}

function renderAsRole(role: Role, initialEntries: string[]) {
  document.cookie = `csrf_token=csrf-${role}; path=/`;
  server.use(http.get("/api/v1/auth/me", () => HttpResponse.json(makeUser(role))));
  const queryClient = createAppQueryClient();
  return render(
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
}

describe("ProcurementPage (/procurement) list, filters, multi-item draft creation & Decimal strings", () => {
  it("lists purchase requests with real API contract and passes status/department filters for procurement_officer", async () => {
    const user = userEvent.setup();
    const receivedQueries: Array<{ status: string | null; dept: string | null }> = [];

    server.use(
      http.get("/api/v1/requests", ({ request }) => {
        const url = new URL(request.url);
        receivedQueries.push({
          status: url.searchParams.get("status"),
          dept: url.searchParams.get("department_id"),
        });
        return HttpResponse.json([SAMPLE_DRAFT_PURCHASE_REQUEST, SAMPLE_PURCHASE_REQUEST]);
      })
    );

    renderAsRole("procurement_officer", ["/procurement"]);

    expect(await screen.findAllByText("PR-2026-000012", undefined, { timeout: 4000 })).not.toHaveLength(0);
    expect(screen.getAllByText("PR-2026-0001")).not.toHaveLength(0);

    await user.selectOptions(screen.getByLabelText(/Durum Filtresi/i), "DRAFT");
    await screen.findByRole("option", { name: /Operasyon \(OPS\)/i });
    await user.selectOptions(screen.getByLabelText(/Departman Filtresi/i), "dept-ops-1");

    await waitFor(() => {
      expect(receivedQueries.some((q) => q.status === "DRAFT" && q.dept === "dept-ops-1")).toBe(
        true
      );
    });
  });

  it("creates a multi-item DRAFT request sending all financial fields strictly as Decimal strings and never calling /submit", async () => {
    const user = userEvent.setup();
    let createBody: Record<string, unknown> | null = null;
    let submitCalled = false;

    server.use(
      http.get("/api/v1/requests", () => HttpResponse.json([])),
      http.post("/api/v1/requests", async ({ request }) => {
        createBody = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json(SAMPLE_DRAFT_PURCHASE_REQUEST, { status: 201 });
      }),
      http.post("/api/v1/requests/:id/submit", () => {
        submitCalled = true;
        return HttpResponse.json({}, { status: 200 });
      })
    );

    renderAsRole("employee", ["/procurement"]);
    await screen.findByRole("heading", { level: 2, name: "Satın Alma Talepleri" });

    await user.click(screen.getByRole("button", { name: /Yeni Talep \(Taslak\)/i }));
    await screen.findByRole("option", { name: /Anadolu BT Tedarik A\.Ş\./i });

    await user.type(screen.getByLabelText(/Talep Başlığı/i), "Çok kalemli donanım alımı");
    await user.type(
      screen.getByLabelText(/Talep Açıklaması ve Gerekçe/i),
      "Mühendislik ekibi için monitör ve klavye tedariği."
    );
    await user.type(screen.getByLabelText(/Beyan Edilen Toplam Tutar/i), "25500,50");
    await user.selectOptions(screen.getByLabelText(/Kayıtlı Tedarikçi/i), "vend-1");

    // Item 1
    await user.type(document.getElementById("pr-item-desc-create-0")!, "27 inç Monitör");
    const qty0 = document.getElementById("pr-item-qty-create-0") as HTMLInputElement;
    await user.clear(qty0);
    await user.type(qty0, "2.5");
    await user.type(document.getElementById("pr-item-price-create-0")!, "8000,20");

    // Add Item 2
    await user.click(screen.getByRole("button", { name: /Kalem Ekle/i }));
    await user.type(document.getElementById("pr-item-desc-create-1")!, "Mekanik Klavye");
    const qty1 = document.getElementById("pr-item-qty-create-1") as HTMLInputElement;
    await user.clear(qty1);
    await user.type(qty1, "5");
    await user.type(document.getElementById("pr-item-price-create-1")!, "1100.00");

    await user.click(screen.getByRole("button", { name: /Taslak Olarak Kaydet/i }));

    await waitFor(() => expect(createBody).not.toBeNull());
    expect(submitCalled).toBe(false);

    // Strictly Decimal strings (NEVER JS number/float)
    expect(typeof createBody!.declared_amount).toBe("string");
    expect(createBody!.declared_amount).toBe("25500.50");
    expect(createBody!.vendor_id).toBe("vend-1");

    const items = createBody!.items as Array<Record<string, unknown>>;
    expect(items).toHaveLength(2);
    expect(typeof items[0]!.quantity).toBe("string");
    expect(items[0]!.quantity).toBe("2.5");
    expect(typeof items[0]!.unit_price).toBe("string");
    expect(items[0]!.unit_price).toBe("8000.20");
    expect(typeof items[0]!.tax_rate).toBe("string");
    expect(items[0]!.tax_rate).toBe("0.20");
    expect(items[1]!.description).toBe("Mekanik Klavye");
  });

  it("blocks hr_officer and system_admin at /procurement with 403 and prevents employee from calling GET /departments list", async () => {
    let requestsCalled = false;
    let departmentsListCalled = false;

    server.use(
      http.get("/api/v1/requests", () => {
        requestsCalled = true;
        return HttpResponse.json([]);
      }),
      http.get("/api/v1/departments", () => {
        departmentsListCalled = true;
        return HttpResponse.json([]);
      })
    );

    const { unmount: u1 } = renderAsRole("hr_officer", ["/procurement"]);
    const alert1 = await screen.findByRole("alert");
    expect(alert1).toHaveTextContent(/403/);
    expect(alert1).toHaveTextContent(/INSUFFICIENT_ROLE/);
    expect(requestsCalled).toBe(false);
    u1();

    const { unmount: u2 } = renderAsRole("system_admin", ["/procurement"]);
    const alert2 = await screen.findByRole("alert");
    expect(alert2).toHaveTextContent(/403/);
    expect(requestsCalled).toBe(false);
    u2();

    // Employee can access /procurement, MUST NOT call forbidden GET /departments list
    renderAsRole("employee", ["/procurement"]);
    await screen.findByRole("heading", { level: 2, name: "Satın Alma Talepleri" });
    expect(requestsCalled).toBe(true);
    expect(departmentsListCalled).toBe(false);
    expect(screen.queryByLabelText(/Departman Filtresi/i)).not.toBeInTheDocument();
  });
});

describe("ProcurementDetailPage (/procurement/:requestId) edit, evaluation, R007, submit, cancel & 409", () => {
  it("edits a DRAFT request for owner with expected_version and hides edit for non-owner", async () => {
    const user = userEvent.setup();
    let patchBody: Record<string, unknown> | null = null;

    server.use(
      http.get("/api/v1/requests/req-draft-1", () =>
        HttpResponse.json(SAMPLE_DRAFT_PURCHASE_REQUEST)
      ),
      http.patch("/api/v1/requests/req-draft-1", async ({ request }) => {
        patchBody = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({
          ...SAMPLE_DRAFT_PURCHASE_REQUEST,
          title: String(patchBody.title),
          version: 2,
        });
      })
    );

    const { unmount } = renderAsRole("employee", ["/procurement/req-draft-1"]);
    await screen.findByText("PR-2026-000012");

    await user.click(screen.getByRole("button", { name: /Taslağı Düzenle/i }));
    const titleInput = screen.getByLabelText(/Talep Başlığı/i);
    await user.clear(titleInput);
    await user.type(titleInput, "Güncellenmiş monitör tedariği");
    await user.click(screen.getByRole("button", { name: /Değişiklikleri Kaydet/i }));

    await waitFor(() => expect(patchBody).not.toBeNull());
    expect(patchBody!.expected_version).toBe(1);
    expect(typeof patchBody!.declared_amount).toBe("string");
    unmount();

    // Non-owner (department_manager) sees detail read-only without edit/submit buttons
    renderAsRole("department_manager", ["/procurement/req-draft-1"]);
    await screen.findByText("PR-2026-000012");
    expect(screen.queryByRole("button", { name: /Taslağı Düzenle/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Onaya Gönder/i })).not.toBeInTheDocument();
  });

  it("runs deterministic rule evaluation, displays history, and strictly masks R007_DUPLICATE restricted details", async () => {
    const user = userEvent.setup();
    let evalPayload: Record<string, unknown> | null = null;

    const r007Evaluation = {
      ...SAMPLE_RULE_EVALUATION,
      id: "eval-r007",
      risk_score: 75,
      risk_level: "HIGH" as const,
      has_blocking_findings: true,
      findings: [
        ...SAMPLE_RULE_EVALUATION.findings,
        {
          id: "find-r007",
          rule_code: "R007_DUPLICATE",
          passed: false,
          severity: "BLOCKING" as const,
          data_source: "SYSTEM_RECORD" as const,
          title: "Olası mükerrer belge veya fatura tespit edildi",
          detail:
            "Potential duplicate document or invoice detected; cross-scope match details are restricted for your role.",
          policy_ref: "POL-PROC-007",
          field_path: "documents",
          evidence: {
            match_found: true,
            match_types: ["DOCUMENT_SHA256"],
            details_restricted: true,
            visible_matched_request_numbers: ["PR-2026-000005"],
          },
          created_at: "2026-06-02T09:20:00Z",
        },
      ],
    };

    server.use(
      http.get("/api/v1/requests/req-draft-1", () =>
        HttpResponse.json(SAMPLE_DRAFT_PURCHASE_REQUEST)
      ),
      http.get("/api/v1/requests/req-draft-1/evaluations", () =>
        HttpResponse.json([r007Evaluation, SAMPLE_RULE_EVALUATION])
      ),
      http.post("/api/v1/requests/req-draft-1/evaluate", async ({ request }) => {
        evalPayload = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json(r007Evaluation);
      })
    );

    renderAsRole("employee", ["/procurement/req-draft-1"]);
    await screen.findByText(/Deterministik Kural Değerlendirmesi/i);

    await user.click(screen.getByRole("button", { name: /Kural Değerlendirmesi Çalıştır/i }));
    await waitFor(() => expect(evalPayload).toEqual({ expected_version: 1 }));

    expect(await screen.findByText("R007_DUPLICATE")).toBeInTheDocument();
    expect(
      screen.getByText(/Kapsam dışı eşleşme ayrıntıları rolünüz için gizlenmiştir/i)
    ).toBeInTheDocument();
    expect(screen.getByText("PR-2026-000005")).toBeInTheDocument();
    expect(screen.getByText(/Var \(Gönderim Engelli\)/i)).toBeInTheDocument();
  });

  it("submits DRAFT separately with ConfirmDialog, expected_version, and Idempotency-Key", async () => {
    const user = userEvent.setup();
    let submitIdem: string | null = null;
    let submitBody: Record<string, unknown> | null = null;

    server.use(
      http.get("/api/v1/requests/req-draft-1", () =>
        HttpResponse.json(SAMPLE_DRAFT_PURCHASE_REQUEST)
      ),
      http.post("/api/v1/requests/req-draft-1/submit", async ({ request }) => {
        submitIdem = request.headers.get("idempotency-key");
        submitBody = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({
          request_id: "req-draft-1",
          request_number: "PR-2026-000012",
          status: "IN_REVIEW",
          version: 2,
          workflow: SAMPLE_APPROVAL_HISTORY.workflows[0]!,
        });
      })
    );

    renderAsRole("employee", ["/procurement/req-draft-1"]);
    await screen.findByText("PR-2026-000012");

    await user.click(screen.getByRole("button", { name: /^Onaya Gönder$/i }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: /Onaya Gönder/i }));

    await waitFor(() => expect(submitIdem).toMatch(/^[A-Za-z0-9_-]{8,64}$/));
    expect(submitBody).toEqual({ expected_version: 1 });
  });

  it("executes normal owner cancel and finance_officer cancel-approved with Idempotency-Key and expected_version", async () => {
    const user = userEvent.setup();
    let cancelIdem: string | null = null;
    let cancelBody: Record<string, unknown> | null = null;
    let approvedCancelIdem: string | null = null;
    let approvedCancelBody: Record<string, unknown> | null = null;

    server.use(
      http.get("/api/v1/requests/req-draft-1", () =>
        HttpResponse.json(SAMPLE_DRAFT_PURCHASE_REQUEST)
      ),
      http.post("/api/v1/requests/req-draft-1/cancel", async ({ request }) => {
        cancelIdem = request.headers.get("idempotency-key");
        cancelBody = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({
          ...SAMPLE_DRAFT_PURCHASE_REQUEST,
          status: "CANCELLED",
          version: 2,
        });
      }),
      http.get("/api/v1/requests/req-approved-1", () =>
        HttpResponse.json({
          ...SAMPLE_PURCHASE_REQUEST,
          id: "req-approved-1",
          status: "APPROVED",
          version: 4,
        })
      ),
      http.post("/api/v1/requests/req-approved-1/cancel-approved", async ({ request }) => {
        approvedCancelIdem = request.headers.get("idempotency-key");
        approvedCancelBody = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({
          ...SAMPLE_PURCHASE_REQUEST,
          id: "req-approved-1",
          status: "CANCELLED",
          version: 5,
        });
      })
    );

    // 1. Owner normal cancel on DRAFT
    const { unmount } = renderAsRole("employee", ["/procurement/req-draft-1"]);
    await screen.findByText("PR-2026-000012");
    await user.type(screen.getByLabelText(/İptal Gerekçesi/i), "İhtiyaç ertelendi.");
    await user.click(screen.getByRole("button", { name: /^Talebi İptal Et$/i }));
    const dialog1 = await screen.findByRole("dialog");
    await user.click(within(dialog1).getByRole("button", { name: /İptali Onayla/i }));

    await waitFor(() => expect(cancelIdem).toMatch(/^[A-Za-z0-9_-]{8,64}$/));
    expect(cancelBody).toEqual({ expected_version: 1, reason: "İhtiyaç ertelendi." });
    unmount();

    // 2. Non-finance role cannot see approved cancel on APPROVED request
    const { unmount: unmountEmp } = renderAsRole("employee", ["/procurement/req-approved-1"]);
    await screen.findByText("PR-2026-0001");
    expect(
      screen.queryByRole("button", { name: /Onaylı Talebi İptal Et/i })
    ).not.toBeInTheDocument();
    unmountEmp();

    // 3. finance_officer executes POST /cancel-approved
    renderAsRole("finance_officer", ["/procurement/req-approved-1"]);
    await screen.findByText("PR-2026-0001");
    await user.type(screen.getByLabelText(/İptal Gerekçesi/i), "Tedarikçi sözleşmesi feshedildi.");
    await user.click(screen.getByRole("button", { name: /^Onaylı Talebi İptal Et$/i }));
    const dialog2 = await screen.findByRole("dialog");
    await user.click(within(dialog2).getByRole("button", { name: /Onaylı İptali Onayla/i }));

    await waitFor(() => expect(approvedCancelIdem).toMatch(/^[A-Za-z0-9_-]{8,64}$/));
    expect(approvedCancelBody).toEqual({
      expected_version: 4,
      reason: "Tedarikçi sözleşmesi feshedildi.",
    });
  });

  it("handles 409 VERSION_CONFLICT with reload recovery and blocks duplicate clicks", async () => {
    const user = userEvent.setup();
    let submitCalls = 0;

    server.use(
      http.get("/api/v1/requests/req-draft-1", () =>
        HttpResponse.json(SAMPLE_DRAFT_PURCHASE_REQUEST)
      ),
      http.post("/api/v1/requests/req-draft-1/submit", () => {
        submitCalls += 1;
        return HttpResponse.json(
          {
            error: {
              code: "VERSION_CONFLICT",
              message: "Version conflict.",
              correlation_id: "cid-pr-409",
            },
          },
          { status: 409 }
        );
      })
    );

    renderAsRole("employee", ["/procurement/req-draft-1"]);
    await screen.findByText("PR-2026-000012");

    await user.click(screen.getByRole("button", { name: /^Onaya Gönder$/i }));
    const dialog = await screen.findByRole("dialog");
    const confirmBtn = within(dialog).getByRole("button", { name: /Onaya Gönder/i });
    await user.dblClick(confirmBtn);

    expect(await screen.findByText(/409 VERSION_CONFLICT/)).toBeInTheDocument();
    expect(submitCalls).toBe(1);
    expect(
      screen.getByRole("button", { name: /Güncel Sürümü Yeniden Yükle/i })
    ).toBeInTheDocument();
  });

  it("keeps system_admin strictly read-only on ProcurementDetailPage and displays summary_only decision safely", async () => {
    let evaluateCalled = false;
    document.cookie = "csrf_token=csrf-admin; path=/";
    server.use(
      http.get("/api/v1/auth/me", () => HttpResponse.json(makeUser("system_admin"))),
      http.get("/api/v1/requests/req-1", () => HttpResponse.json(SAMPLE_PURCHASE_REQUEST)),
      http.get("/api/v1/requests/req-1/approvals", () =>
        HttpResponse.json({
          ...SAMPLE_APPROVAL_HISTORY,
          workflows: [
            {
              ...SAMPLE_APPROVAL_HISTORY.workflows[0]!,
              decisions: [
                {
                  id: "dec-admin-view",
                  step_id: "step-1",
                  evaluation_id: "eval-1",
                  decided_by: "user-department_manager",
                  actor_role_at_decision: "department_manager",
                  decision: "APPROVE",
                  reason: null,
                  summary_only: true,
                  request_version: 3,
                  budget_reserved_amount: null,
                  decided_at: "2026-06-02T10:00:00Z",
                },
              ],
            },
          ],
        })
      ),
      http.post("/api/v1/requests/req-1/evaluate", () => {
        evaluateCalled = true;
        return HttpResponse.json(SAMPLE_RULE_EVALUATION);
      })
    );

    const queryClient = createAppQueryClient();
    render(
      <QueryClientProvider client={queryClient}>
        <ToastProvider>
          <AuthProvider>
            <MemoryRouter initialEntries={["/procurement/req-1"]}>
              <Routes>
                <Route path="/procurement/:requestId" element={<ProcurementDetailPage />} />
              </Routes>
            </MemoryRouter>
          </AuthProvider>
        </ToastProvider>
      </QueryClientProvider>
    );

    expect(await screen.findByText(/Sistem yöneticisi salt-okunur görünümündesiniz/i)).toBeInTheDocument();
    expect(await screen.findByText(/Gerekçe rol kapsamı nedeniyle gizli/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Kural Değerlendirmesi Çalıştır/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Taslağı Düzenle/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Onaya Gönder/i })).not.toBeInTheDocument();
    expect(evaluateCalled).toBe(false);
  });

  it("recovers from 401 via refresh, displays 403/422/500 errors cleanly, and renders across 375/390/1280px viewports", async () => {
    let attempts = 0;
    server.use(
      http.get("/api/v1/requests", () => {
        attempts += 1;
        if (attempts === 1) {
          return HttpResponse.json(
            { error: { code: "TOKEN_EXPIRED", message: "Expired", correlation_id: "cid-401" } },
            { status: 401 }
          );
        }
        return HttpResponse.json([SAMPLE_DRAFT_PURCHASE_REQUEST]);
      })
    );

    for (const width of [375, 390, 1280]) {
      setViewportWidth(width);
      const { unmount } = renderAsRole("employee", ["/procurement"]);
      expect(await screen.findAllByText("PR-2026-000012", undefined, { timeout: 4000 })).not.toHaveLength(0);
      unmount();
    }

    // 403 / 422 / 500 error rendering
    for (const errCase of [
      { status: 403, code: "SCOPE_FORBIDDEN", expected: /yetkiniz bulunmuyor/i },
      { status: 422, code: "VALIDATION_ERROR", expected: /doğrulama kurallarına uymuyor/i },
      { status: 500, code: "INTERNAL_ERROR", expected: /beklenmeyen bir hata oluştu/i },
    ]) {
      server.use(
        http.get("/api/v1/requests/req-err", () =>
          HttpResponse.json(
            {
              error: {
                code: errCase.code,
                message: "Error",
                correlation_id: `cid-${errCase.status}`,
              },
            },
            { status: errCase.status }
          )
        )
      );
      const { unmount } = renderAsRole("employee", ["/procurement/req-err"]);
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(errCase.expected);
      expect(alert).toHaveTextContent(errCase.code);
      unmount();
    }
  });
});
