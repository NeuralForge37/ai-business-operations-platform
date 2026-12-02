import { QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { AppRoutes, createAppQueryClient } from "../App";
import { ToastProvider } from "../components/ui/Toast";
import { AuthProvider } from "../context/AuthContext";
import { ProcurementDetailPage } from "../pages/ProcurementDetailPage";
import type { Role } from "../types/api";
import {
  makeUser,
  SAMPLE_BUDGETS,
  SAMPLE_DOCUMENTS,
  SAMPLE_DRAFT_PURCHASE_REQUEST,
  SAMPLE_FX_RATES,
  SAMPLE_VENDORS,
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

describe("ProcurementDocumentsPanel (3D-2) upload, metadata, deactivate, Blob download & 409", () => {
  it("uploads FormData without JSON Content-Type, updates metadata with expected_request_version, deactivates with ConfirmDialog, and downloads Blob", async () => {
    const user = userEvent.setup();
    let currentVersion = 1;
    let uploadHeaders: Record<string, string> | undefined;
    let uploadedFormData: FormData | null = null;
    let metaPatchBody: Record<string, unknown> | null = null;
    let deactivateBody: Record<string, unknown> | null = null;
    let downloadAuthHeader: string | null = null;

    const createUrlMock = vi.fn(() => "blob:doc-dl");
    const revokeUrlMock = vi.fn();
    const origCreate = URL.createObjectURL;
    const origRevoke = URL.revokeObjectURL;
    Object.defineProperty(URL, "createObjectURL", { configurable: true, writable: true, value: createUrlMock });
    Object.defineProperty(URL, "revokeObjectURL", { configurable: true, writable: true, value: revokeUrlMock });
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});

    const realFetch = globalThis.fetch;
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      if (
        String(input).includes("/api/v1/requests/req-draft-1/documents") &&
        (init?.method ?? "GET").toUpperCase() === "POST"
      ) {
        uploadHeaders = init?.headers as Record<string, string> | undefined;
        uploadedFormData = init?.body instanceof FormData ? init.body : null;
        currentVersion += 1;
        return new Response(
          JSON.stringify({
            ...SAMPLE_DOCUMENTS[0]!,
            id: "doc-new",
            original_filename_sanitized: "yeni_teklif.pdf",
          }),
          { status: 201, headers: { "Content-Type": "application/json" } }
        );
      }
      return realFetch(input, init);
    });

    server.use(
      http.get("/api/v1/requests/req-draft-1", () =>
        HttpResponse.json({ ...SAMPLE_DRAFT_PURCHASE_REQUEST, version: currentVersion })
      ),
      http.get("/api/v1/requests/req-draft-1/documents", () =>
        HttpResponse.json(SAMPLE_DOCUMENTS)
      ),
      http.patch("/api/v1/documents/doc-1/metadata", async ({ request }) => {
        metaPatchBody = (await request.json()) as Record<string, unknown>;
        currentVersion += 1;
        return HttpResponse.json({
          ...SAMPLE_DOCUMENTS[0]!,
          document_number: String(metaPatchBody.document_number ?? ""),
        });
      }),
      http.post("/api/v1/documents/doc-1/deactivate", async ({ request }) => {
        deactivateBody = (await request.json()) as Record<string, unknown>;
        currentVersion += 1;
        return HttpResponse.json({ ...SAMPLE_DOCUMENTS[0]!, is_active: false });
      }),
      http.get("/api/v1/documents/doc-1/download", ({ request }) => {
        downloadAuthHeader = request.headers.get("authorization");
        return new HttpResponse(new Blob(["%PDF-1.7 data"], { type: "application/pdf" }), {
          status: 200,
          headers: {
            "Content-Type": "application/pdf",
            "Content-Disposition": 'attachment; filename="anadolu_teklif_2026.pdf"',
          },
        });
      })
    );

    renderAsRole("employee", ["/procurement/req-draft-1"]);
    expect(await screen.findByText("anadolu_teklif_2026.pdf")).toBeInTheDocument();

    // 1. Authenticated Blob Download
    await user.click(screen.getByRole("button", { name: /^İndir$/i }));
    await waitFor(() => expect(createUrlMock).toHaveBeenCalledTimes(1));
    expect(downloadAuthHeader).toMatch(/^Bearer /);
    expect(revokeUrlMock).toHaveBeenCalledWith("blob:doc-dl");

    // 2. Upload FormData document (bumps request.version 1 -> 2)
    await user.click(screen.getByRole("button", { name: /^Belge Yükle$/i }));
    const file = new File(["%PDF-1.7 test"], "yeni_teklif.pdf", { type: "application/pdf" });
    await user.upload(document.getElementById("doc-upload-file") as HTMLInputElement, file);
    await user.type(screen.getByLabelText(/Belge Tutarı \(Opsiyonel\)/i), "48500,25");
    await user.click(screen.getByRole("button", { name: /Belgeyi Yükle/i }));

    await waitFor(() => expect(uploadedFormData).not.toBeNull());
    expect(uploadHeaders?.["Content-Type"]).toBeUndefined();
    expect(uploadHeaders?.["content-type"]).toBeUndefined();
    expect(uploadedFormData!.get("document_amount")).toBe("48500.25");
    expect(uploadedFormData!.get("doc_type")).toBe("QUOTE");

    // Wait for refreshed request version v2
    await screen.findByText("v2");

    // 3. Edit Metadata using updated request version v2 (bumps 2 -> 3)
    await user.click(screen.getByRole("button", { name: /Üst Veri Düzenle/i }));
    const docNumInput = document.getElementById("doc-edit-number") as HTMLInputElement;
    await user.clear(docNumInput);
    await user.type(docNumInput, "QT-2026-999");
    await user.click(screen.getByRole("button", { name: /Üst Veriyi Kaydet/i }));

    await waitFor(() => expect(metaPatchBody).not.toBeNull());
    expect(metaPatchBody!.expected_request_version).toBe(2);
    expect(typeof metaPatchBody!.document_amount).toBe("string");
    await screen.findByText("v3");

    // 4. Deactivate document with >=5 char reason + ConfirmDialog using v3
    await user.click(screen.getByRole("button", { name: /^Pasifleştir$/i }));
    await user.type(
      screen.getByLabelText(/Pasifleştirme Gerekçesi/i),
      "Güncel teklif eklendi."
    );
    await user.click(screen.getByRole("button", { name: /Pasifleştirmeyi Onayla/i }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: /Belgeyi Pasifleştir/i }));

    await waitFor(() => expect(deactivateBody).not.toBeNull());
    expect(deactivateBody).toEqual({
      expected_request_version: 3,
      reason: "Güncel teklif eklendi.",
    });

    fetchSpy.mockRestore();
    Object.defineProperty(URL, "createObjectURL", { configurable: true, writable: true, value: origCreate });
    Object.defineProperty(URL, "revokeObjectURL", { configurable: true, writable: true, value: origRevoke });
    clickSpy.mockRestore();
  }, 15_000);

  it("handles 409 VERSION_CONFLICT on document metadata update and hides download/write actions for system_admin", async () => {
    const user = userEvent.setup();
    let downloadCalled = false;

    server.use(
      http.get("/api/v1/requests/req-draft-1", () =>
        HttpResponse.json(SAMPLE_DRAFT_PURCHASE_REQUEST)
      ),
      http.get("/api/v1/requests/req-draft-1/documents", () =>
        HttpResponse.json(SAMPLE_DOCUMENTS)
      ),
      http.patch("/api/v1/documents/doc-1/metadata", () =>
        HttpResponse.json(
          { error: { code: "VERSION_CONFLICT", message: "Stale", correlation_id: "cid-doc-409" } },
          { status: 409 }
        )
      ),
      http.get("/api/v1/documents/doc-1/download", () => {
        downloadCalled = true;
        return new HttpResponse(null, { status: 403 });
      })
    );

    const { unmount } = renderAsRole("employee", ["/procurement/req-draft-1"]);
    await screen.findByText("anadolu_teklif_2026.pdf");
    await user.click(screen.getByRole("button", { name: /Üst Veri Düzenle/i }));
    await user.click(screen.getByRole("button", { name: /Üst Veriyi Kaydet/i }));
    expect(await screen.findByText(/409 VERSION_CONFLICT/)).toBeInTheDocument();
    unmount();

    // Direct system_admin render: list is readable, download & write actions strictly hidden
    document.cookie = "csrf_token=csrf-admin; path=/";
    server.use(http.get("/api/v1/auth/me", () => HttpResponse.json(makeUser("system_admin"))));
    const queryClient = createAppQueryClient();
    render(
      <QueryClientProvider client={queryClient}>
        <ToastProvider>
          <AuthProvider>
            <MemoryRouter initialEntries={["/procurement/req-draft-1"]}>
              <Routes>
                <Route path="/procurement/:requestId" element={<ProcurementDetailPage />} />
              </Routes>
            </MemoryRouter>
          </AuthProvider>
        </ToastProvider>
      </QueryClientProvider>
    );

    expect(await screen.findByText("anadolu_teklif_2026.pdf")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^İndir$/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Belge Yükle/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Üst Veri Düzenle/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Pasifleştir/i })).not.toBeInTheDocument();
    expect(downloadCalled).toBe(false);
  });
});

describe("Procurement Reference Tabs (3D-2): Vendors, Budgets, FX Rates & Role Isolation", () => {
  it("enforces vendor write access strictly for procurement_officer with reason validation and handles VENDOR_TAX_ID_EXISTS", async () => {
    const user = userEvent.setup();
    let vendorCreateBody: Record<string, unknown> | null = null;
    let vendorStatusBody: Record<string, unknown> | null = null;

    server.use(
      http.get("/api/v1/vendors", () => HttpResponse.json(SAMPLE_VENDORS)),
      http.post("/api/v1/vendors", async ({ request }) => {
        vendorCreateBody = (await request.json()) as Record<string, unknown>;
        if (vendorCreateBody.tax_id === "1234567890") {
          return HttpResponse.json(
            {
              error: {
                code: "VENDOR_TAX_ID_EXISTS",
                message: "Duplicate tax_id",
                correlation_id: "cid-v-dup",
              },
            },
            { status: 409 }
          );
        }
        return HttpResponse.json(
          { ...SAMPLE_VENDORS[0]!, id: "vend-3", name: String(vendorCreateBody.name) },
          { status: 201 }
        );
      }),
      http.patch("/api/v1/vendors/vend-2/status", async ({ request }) => {
        vendorStatusBody = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({ ...SAMPLE_VENDORS[1]!, status: "APPROVED" });
      })
    );

    // 1. Employee sees vendors read-only
    const { unmount } = renderAsRole("employee", ["/procurement"]);
    await screen.findByRole("tab", { name: /Tedarikçiler/i });
    await user.click(screen.getByRole("tab", { name: /Tedarikçiler/i }));
    expect(await screen.findAllByText("Anadolu BT Tedarik A.Ş.")).not.toHaveLength(0);
    expect(screen.queryByRole("button", { name: /Yeni Tedarikçi/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Durum Güncelle/i })).not.toBeInTheDocument();
    unmount();

    // 2. procurement_officer sees duplicate VKN error and updates status with >=5 char reason
    renderAsRole("procurement_officer", ["/procurement"]);
    await user.click(await screen.findByRole("tab", { name: /Tedarikçiler/i }));
    await user.click(await screen.findByRole("button", { name: /Yeni Tedarikçi/i }));
    await user.type(screen.getByLabelText(/Tedarikçi Ünvanı/i), "Kopya Tedarik A.Ş.");
    await user.type(screen.getByLabelText(/Vergi Kimlik No/i), "1234567890");
    await user.click(screen.getByRole("button", { name: /Tedarikçi Oluştur/i }));
    expect(await screen.findByText(/vergi kimlik numarası \(VKN\) ile kayıtlı/i)).toBeInTheDocument();

    const updateBtns = screen.getAllByRole("button", { name: /Durum Güncelle/i });
    await user.click(updateBtns[1]!);
    await user.selectOptions(screen.getByLabelText(/Yeni Durum/i), "APPROVED");
    await user.type(
      screen.getByLabelText(/Değişiklik Gerekçesi/i),
      "Uyum ve vergi doğrulaması tamamlandı."
    );
    await user.click(screen.getByRole("button", { name: /^Durumu Güncelle$/i }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: /Durum Değişikliğini Kaydet/i }));

    await waitFor(() => expect(vendorStatusBody).not.toBeNull());
    expect(vendorStatusBody).toMatchObject({
      status: "APPROVED",
      reason: "Uyum ve vergi doğrulaması tamamlandı.",
    });
  });

  it("hides Budgets tab and never calls GET /budgets for employee, never calls GET /departments for department_manager, and allows finance_officer Decimal+version management", async () => {
    const user = userEvent.setup();
    let budgetsCalled = false;
    let departmentsCalled = false;
    let budgetCreateBody: Record<string, unknown> | null = null;
    let budgetPatchBody: Record<string, unknown> | null = null;

    server.use(
      http.get("/api/v1/budgets", () => {
        budgetsCalled = true;
        return HttpResponse.json(SAMPLE_BUDGETS);
      }),
      http.get("/api/v1/departments", () => {
        departmentsCalled = true;
        return HttpResponse.json([
          { id: "dept-ops-1", code: "OPS", name: "Operasyon", cost_center: "CC-100", is_active: true },
        ]);
      }),
      http.post("/api/v1/budgets", async ({ request }) => {
        budgetCreateBody = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json(
          { ...SAMPLE_BUDGETS[0]!, id: "bgt-new", category: String(budgetCreateBody.category) },
          { status: 201 }
        );
      }),
      http.patch("/api/v1/budgets/bgt-1", async ({ request }) => {
        budgetPatchBody = (await request.json()) as Record<string, unknown>;
        if (budgetPatchBody.allocated_amount === "100.00") {
          return HttpResponse.json(
            {
              error: {
                code: "BUDGET_BELOW_COMMITTED",
                message: "Below committed",
                correlation_id: "cid-bgt-low",
              },
            },
            { status: 422 }
          );
        }
        return HttpResponse.json({
          ...SAMPLE_BUDGETS[0]!,
          allocated_amount: String(budgetPatchBody.allocated_amount),
          version: 3,
        });
      })
    );

    // 1. Employee: no Budgets tab, zero GET /budgets calls
    const { unmount: u1 } = renderAsRole("employee", ["/procurement"]);
    await screen.findByRole("tab", { name: /Talepler/i });
    expect(screen.queryByRole("tab", { name: /Bütçeler/i })).not.toBeInTheDocument();
    expect(budgetsCalled).toBe(false);
    u1();

    // 2. department_manager: Budgets tab read-only, zero GET /departments calls
    const { unmount: u2 } = renderAsRole("department_manager", ["/procurement"]);
    await user.click(await screen.findByRole("tab", { name: /Bütçeler/i }));
    expect(await screen.findAllByText("IT_HARDWARE")).not.toHaveLength(0);
    expect(departmentsCalled).toBe(false);
    expect(screen.queryByRole("button", { name: /Yeni Bütçe/i })).not.toBeInTheDocument();
    u2();

    // 3. finance_officer: create TRY budget with Decimal string + update with expected_version + reason + BUDGET_BELOW_COMMITTED
    renderAsRole("finance_officer", ["/procurement"]);
    await user.click(await screen.findByRole("tab", { name: /Bütçeler/i }));
    await user.click(await screen.findByRole("button", { name: /Yeni Bütçe/i }));
    const deptSelect = screen.getByLabelText(/^Departman/i);
    await within(deptSelect).findByRole("option", { name: /Operasyon \(OPS\)/i });
    await user.selectOptions(deptSelect, "dept-ops-1");
    await user.type(document.getElementById("bgt-cat")!, "software");
    await user.type(screen.getByLabelText(/Tahsis Tutarı \(TRY\)/i), "150000,50");
    await user.click(screen.getByRole("button", { name: /Bütçe Oluştur/i }));

    await waitFor(() => expect(budgetCreateBody).not.toBeNull());
    expect(budgetCreateBody).toMatchObject({
      department_id: "dept-ops-1",
      category: "SOFTWARE",
      currency: "TRY",
      allocated_amount: "150000.50",
    });
    expect(typeof budgetCreateBody!.allocated_amount).toBe("string");

    // Update budget -> trigger BUDGET_BELOW_COMMITTED first
    const editBtns = await screen.findAllByRole("button", { name: /^Güncelle$/i });
    await user.click(editBtns[0]!);
    const allocInput = screen.getByLabelText(/Yeni Tahsis Tutarı/i);
    await user.clear(allocInput);
    await user.type(allocInput, "100.00");
    await user.type(screen.getByLabelText(/Güncelleme Gerekçesi/i), "Revizyon kontrolü");
    await user.click(screen.getByRole("button", { name: /Tahsis Güncelle/i }));
    const dlg = await screen.findByRole("dialog");
    await user.click(within(dlg).getByRole("button", { name: /Bütçeyi Güncelle/i }));

    await waitFor(() => expect(budgetPatchBody).not.toBeNull());
    expect(budgetPatchBody).toEqual({
      allocated_amount: "100.00",
      expected_version: 2,
      reason: "Revizyon kontrolü",
    });
    expect(await screen.findByText(/ayrılmış ve harcanmış tutar toplamının altında/i)).toBeInTheDocument();
  });

  it("enforces FX upsert strictly for finance_officer with 6-decimal string validation and renders across 375/390/1280px viewports", async () => {
    const user = userEvent.setup();
    let fxUpsertBody: Record<string, unknown> | null = null;

    server.use(
      http.get("/api/v1/fx-rates", () => HttpResponse.json(SAMPLE_FX_RATES)),
      http.post("/api/v1/fx-rates", async ({ request }) => {
        fxUpsertBody = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json(
          { ...SAMPLE_FX_RATES[0]!, rate: String(fxUpsertBody.rate) },
          { status: 201 }
        );
      })
    );

    // 1. procurement_officer sees FX rates read-only
    const { unmount } = renderAsRole("procurement_officer", ["/procurement"]);
    await user.click(await screen.findByRole("tab", { name: /Döviz Kurları/i }));
    expect(await screen.findAllByText("38.450000")).not.toHaveLength(0);
    expect(
      screen.queryByRole("button", { name: /Kuru Kaydet \/ Güncelle/i })
    ).not.toBeInTheDocument();
    unmount();

    // 2. finance_officer upserts EUR/TRY with 6-decimal string across viewports
    for (const width of [375, 390, 1280]) {
      setViewportWidth(width);
      const { unmount: u } = renderAsRole("finance_officer", ["/procurement"]);
      await user.click(await screen.findByRole("tab", { name: /Döviz Kurları/i }));
      expect(await screen.findAllByText("38.450000")).not.toHaveLength(0);
      if (width === 1280) {
        await user.selectOptions(screen.getByLabelText(/Kaynak Para Birimi/i), "EUR");
        await user.type(screen.getByLabelText(/Kur \(Maks\. 6 Ondalık\)/i), "41,825450");
        await user.click(screen.getByRole("button", { name: /Kuru Kaydet \/ Güncelle/i }));
        await waitFor(() => expect(fxUpsertBody).not.toBeNull());
        expect(fxUpsertBody).toMatchObject({
          from_currency: "EUR",
          to_currency: "TRY",
          rate: "41.825450",
          source: "TCMB",
        });
        expect(typeof fxUpsertBody!.rate).toBe("string");
      }
      u();
    }
  });
});
