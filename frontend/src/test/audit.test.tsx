import { QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { AppRoutes, createAppQueryClient } from "../App";
import { AUDIT_HASH_SECURITY_DISCLOSURE } from "../components/audit/AuditVerifyBanner";
import { ToastProvider } from "../components/ui/Toast";
import { AuthProvider } from "../context/AuthContext";
import type { AuditLogRead, PolicyRuleRead, Role } from "../types/api";
import {
  makeUser,
  SAMPLE_AUDIT_LOGS_ADMIN,
  SAMPLE_AUDIT_LOGS_FINANCE,
  SAMPLE_AUDIT_VERIFY_BROKEN,
  SAMPLE_AUDIT_VERIFY_VALID,
  SAMPLE_POLICY_RULES,
  SAMPLE_RECONCILE_CLEAN,
  SAMPLE_RECONCILE_WITH_FINDINGS,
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

describe("AuditReportsPage (/reports) — 6-role access matrix and zero unauthorized calls", () => {
  const blockedRoles: Role[] = [
    "employee",
    "department_manager",
    "procurement_officer",
    "hr_officer",
  ];

  it.each(blockedRoles)(
    "blocks %s on /reports via RequireRole and triggers ZERO audit, reconcile, or policy API calls",
    async (role) => {
      let calledAudit = 0;
      let calledVerify = 0;
      let calledReconcile = 0;
      let calledPolicies = 0;

      server.use(
        http.get("/api/v1/audit/logs", () => {
          calledAudit += 1;
          return HttpResponse.json({ items: [], total: 0, limit: 50, offset: 0 });
        }),
        http.get("/api/v1/audit/verify", () => {
          calledVerify += 1;
          return HttpResponse.json(SAMPLE_AUDIT_VERIFY_VALID);
        }),
        http.get("/api/v1/documents/reconcile", () => {
          calledReconcile += 1;
          return HttpResponse.json(SAMPLE_RECONCILE_CLEAN);
        }),
        http.get("/api/v1/policy-rules", () => {
          calledPolicies += 1;
          return HttpResponse.json(SAMPLE_POLICY_RULES);
        })
      );

      renderAsRole(role, ["/reports"]);

      expect(
        await screen.findByText(/Bu modüle erişim yetkiniz bulunmuyor \(403\)/i)
      ).toBeInTheDocument();

      expect(calledAudit).toBe(0);
      expect(calledVerify).toBe(0);
      expect(calledReconcile).toBe(0);
      expect(calledPolicies).toBe(0);
    }
  );

  it("enforces finance_officer scope: hides AUTH_SECURITY, hides Reconciliation tab/calls, hides IP, and keeps Policy Rules read-only", async () => {
    const user = userEvent.setup();
    const auditCategoryQueries: Array<string | null> = [];
    let calledReconcile = 0;

    server.use(
      http.get("/api/v1/audit/logs", ({ request }) => {
        const url = new URL(request.url);
        auditCategoryQueries.push(url.searchParams.get("event_category"));
        return HttpResponse.json({
          items: SAMPLE_AUDIT_LOGS_FINANCE,
          total: SAMPLE_AUDIT_LOGS_FINANCE.length,
          limit: 50,
          offset: 0,
        });
      }),
      http.get("/api/v1/documents/reconcile", () => {
        calledReconcile += 1;
        return HttpResponse.json(SAMPLE_RECONCILE_CLEAN);
      }),
      http.get("/api/v1/policy-rules", () => HttpResponse.json(SAMPLE_POLICY_RULES))
    );

    renderAsRole("finance_officer", ["/reports"]);

    expect(
      await screen.findByText(/Denetim Kayıtları ve Sistem Kontrolleri/i)
    ).toBeInTheDocument();

    // Reconciliation tab MUST NOT exist for finance_officer
    expect(
      screen.queryByRole("tab", { name: /Depolama Tutarlılığı/i })
    ).not.toBeInTheDocument();

    // AUTH_SECURITY option MUST NOT be offered in category dropdown
    const categorySelect = screen.getByLabelText(/Olay Kategorisi/i);
    const options = within(categorySelect)
      .getAllByRole("option")
      .map((opt) => (opt as HTMLOptionElement).value);
    expect(options).toEqual(["", "BUSINESS_OPERATIONS", "IDENTITY_ADMIN"]);
    expect(options).not.toContain("AUTH_SECURITY");

    // IP address explicitly marked hidden
    expect((await screen.findAllByText(/Yetki gereği gizli/i)).length).toBeGreaterThan(0);

    // Switch to Policy Rules tab: read-only, no edit or create buttons
    await user.click(screen.getByRole("tab", { name: /Politika Kuralları/i }));
    expect(await screen.findByText("QUOTE_THRESHOLDS")).toBeInTheDocument();
    expect(screen.getByText(/salt-okunur görüntülenir/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Kuralı Düzenle/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Yeni Kural/i })).not.toBeInTheDocument();

    expect(calledReconcile).toBe(0);
    expect(auditCategoryQueries).not.toContain("AUTH_SECURITY");
  });

  it("enforces system_admin scope: all 3 categories, IP visibility, masked BUSINESS_OPERATIONS summary explanation, reconciliation tab, and editable policy rules", async () => {
    const user = userEvent.setup();
    server.use(
      http.get("/api/v1/audit/logs", () =>
        HttpResponse.json({
          items: SAMPLE_AUDIT_LOGS_ADMIN,
          total: SAMPLE_AUDIT_LOGS_ADMIN.length,
          limit: 50,
          offset: 0,
        })
      )
    );

    renderAsRole("system_admin", ["/reports"]);

    expect(
      await screen.findByText(/Denetim Kayıtları ve Sistem Kontrolleri/i)
    ).toBeInTheDocument();

    // All 3 categories offered
    const categorySelect = screen.getByLabelText(/Olay Kategorisi/i);
    const options = within(categorySelect)
      .getAllByRole("option")
      .map((opt) => (opt as HTMLOptionElement).value);
    expect(options).toEqual([
      "",
      "AUTH_SECURITY",
      "IDENTITY_ADMIN",
      "BUSINESS_OPERATIONS",
    ]);

    // IP address visible for admin
    expect((await screen.findAllByText("10.0.10.22")).length).toBeGreaterThan(0);

    // Inspect BUSINESS_OPERATIONS row (#3) -> masked summary explanation shown
    await user.click(
      screen.getByRole("button", { name: /Kayıt #3 detayını incele/i })
    );
    expect(
      await screen.findByText(/Maskelenmiş Özet \(En Az Yetki\)/i)
    ).toBeInTheDocument();
    expect(screen.getByText(/Bu bir veri hatası değildir/i)).toBeInTheDocument();
    expect(screen.getByTestId("audit-payload-pre")).toHaveTextContent('"summary_only": true');
    expect(screen.getByTestId("audit-payload-pre")).toHaveTextContent('"field_count": 6');

    // Reconciliation tab exists
    expect(
      screen.getByRole("tab", { name: /Depolama Tutarlılığı/i })
    ).toBeInTheDocument();
  });
});

describe("AuditLogsPanel — real filters, limit/offset pagination, detail hashes, and XSS safety", () => {
  it("sends exact backend query params (event_category, event_type, correlation_id, limit, offset) and paginates properly", async () => {
    const user = userEvent.setup();
    const recordedQueries: Array<Record<string, string | null>> = [];

    server.use(
      http.get("/api/v1/audit/logs", ({ request }) => {
        const url = new URL(request.url);
        recordedQueries.push({
          event_category: url.searchParams.get("event_category"),
          event_type: url.searchParams.get("event_type"),
          correlation_id: url.searchParams.get("correlation_id"),
          limit: url.searchParams.get("limit"),
          offset: url.searchParams.get("offset"),
        });
        const offsetNum = Number(url.searchParams.get("offset") ?? "0");
        return HttpResponse.json({
          items: offsetNum === 0 ? SAMPLE_AUDIT_LOGS_ADMIN : [SAMPLE_AUDIT_LOGS_ADMIN[2]!],
          total: 25,
          limit: Number(url.searchParams.get("limit") ?? "50"),
          offset: offsetNum,
        });
      })
    );

    renderAsRole("system_admin", ["/reports"]);

    await screen.findAllByText("PURCHASE_REQUEST_APPROVED");

    // Set limit to 20 (triggers offset=0 with limit=20)
    await user.selectOptions(screen.getByLabelText(/Sayfa Boyutu/i), "20");
    await waitFor(() => {
      expect(recordedQueries.some((q) => q.limit === "20" && q.offset === "0")).toBe(true);
    });

    // Apply exact backend filters
    await user.selectOptions(screen.getByLabelText(/Olay Kategorisi/i), "IDENTITY_ADMIN");
    await user.type(
      screen.getByLabelText(/Olay Türü/i),
      "POLICY_RULE_UPDATED"
    );
    await user.type(
      screen.getByLabelText(/Correlation ID/i),
      "corr-adm-002"
    );
    await user.click(screen.getByRole("button", { name: /^Filtrele$/i }));

    await waitFor(() => {
      expect(
        recordedQueries.some(
          (q) =>
            q.event_category === "IDENTITY_ADMIN" &&
            q.event_type === "POLICY_RULE_UPDATED" &&
            q.correlation_id === "corr-adm-002" &&
            q.limit === "20" &&
            q.offset === "0"
        )
      ).toBe(true);
    });

    // Click next page -> offset=20
    await user.click(screen.getByRole("button", { name: /Sonraki/i }));
    await waitFor(() => {
      expect(recordedQueries.some((q) => q.limit === "20" && q.offset === "20")).toBe(true);
    });

    // Click previous page -> offset=0
    await user.click(screen.getByRole("button", { name: /Önceki/i }));
    await waitFor(() => {
      const last = recordedQueries[recordedQueries.length - 1];
      expect(last?.offset).toBe("0");
    });
  });

  it("displays prev_hash, entry_hash, and renders hostile HTML/XSS payload strictly as inert plain text", async () => {
    const user = userEvent.setup();
    const xssLog: AuditLogRead = {
      ...SAMPLE_AUDIT_LOGS_FINANCE[0]!,
      id: "audit-xss-1",
      sequence_no: 99,
      payload: {
        note: '<script>window.__xssFired = true;</script><img src=x onerror="alert(1)" />',
        amount: "12500.00",
      },
    };

    server.use(
      http.get("/api/v1/audit/logs", () =>
        HttpResponse.json({
          items: [xssLog],
          total: 1,
          limit: 50,
          offset: 0,
        })
      )
    );

    renderAsRole("finance_officer", ["/reports"]);

    await user.click(
      await screen.findByRole("button", { name: /Kayıt #99 detayını incele/i })
    );

    // Full hashes displayed
    expect(screen.getByText(xssLog.prev_hash)).toBeInTheDocument();
    expect(screen.getByText(xssLog.entry_hash)).toBeInTheDocument();

    // Payload rendered as inert text inside <pre>, zero live <script> or <img> nodes created
    const pre = screen.getByTestId("audit-payload-pre");
    expect(pre.textContent).toContain("<script>window.__xssFired = true;</script>");
    expect(pre.querySelector("script")).toBeNull();
    expect(pre.querySelector("img")).toBeNull();
  });
});

describe("AuditVerifyBanner — manual trigger, valid & broken states, and honest security disclosure", () => {
  it("never marks chain as verified before trigger, shows security disclosure, and renders valid & broken verification outcomes", async () => {
    const user = userEvent.setup();
    let verifyCount = 0;

    server.use(
      http.get("/api/v1/audit/verify", () => {
        verifyCount += 1;
        return HttpResponse.json(
          verifyCount === 1 ? SAMPLE_AUDIT_VERIFY_VALID : SAMPLE_AUDIT_VERIFY_BROKEN
        );
      })
    );

    renderAsRole("finance_officer", ["/reports"]);

    // Initial state: NOT verified yet, zero automatic /audit/verify call
    expect((await screen.findAllByText(/Henüz Doğrulanmadı/i)).length).toBeGreaterThan(0);
    expect(screen.getByText(AUDIT_HASH_SECURITY_DISCLOSURE)).toBeInTheDocument();
    expect(verifyCount).toBe(0);

    // 1st click -> Valid chain
    await user.click(
      screen.getByRole("button", { name: /Zincir Bütünlüğünü Doğrula/i })
    );
    expect(await screen.findByText(/Zincir Doğrulandı \(Geçerli\)/i)).toBeInTheDocument();
    expect(screen.getByText(/Geçerli \(true\)/i)).toBeInTheDocument();
    expect(verifyCount).toBe(1);

    // 2nd click -> Broken chain
    await user.click(
      screen.getByRole("button", { name: /Zincir Bütünlüğünü Doğrula/i })
    );
    expect(
      await screen.findByText(/Bütünlük İhlali Tespit Edildi/i)
    ).toBeInTheDocument();
    expect(screen.getByText(/Geçersiz \(false\)/i)).toBeInTheDocument();
    expect(
      screen.getByText(/Entry hash tampering detected at sequence 2\./i)
    ).toBeInTheDocument();
    expect(verifyCount).toBe(2);
  });
});

describe("StorageReconcilePanel — system_admin read-only diagnostics & stale_temp_seconds bounds", () => {
  it("validates stale_temp_seconds bounds (0..86400), displays clean and finding states, and has NO delete or repair buttons", async () => {
    const user = userEvent.setup();
    const sentSeconds: Array<string | null> = [];
    let callCount = 0;

    server.use(
      http.get("/api/v1/documents/reconcile", ({ request }) => {
        callCount += 1;
        const url = new URL(request.url);
        sentSeconds.push(url.searchParams.get("stale_temp_seconds"));
        return HttpResponse.json(
          callCount === 1 ? SAMPLE_RECONCILE_CLEAN : SAMPLE_RECONCILE_WITH_FINDINGS
        );
      })
    );

    renderAsRole("system_admin", ["/reports"]);

    await user.click(
      await screen.findByRole("tab", { name: /Depolama Tutarlılığı/i })
    );

    const secondsInput = await screen.findByLabelText(/stale_temp_seconds/i);
    expect((secondsInput as HTMLInputElement).value).toBe("300");

    // Out-of-range > 86400 -> client validation blocks call
    await user.clear(secondsInput);
    await user.type(secondsInput, "86401");
    await user.click(
      screen.getByRole("button", { name: /Depolama Tutarlılığını Tara/i })
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(/0 ile 86400/i);
    expect(callCount).toBe(0);

    // Negative -> client validation blocks call
    await user.clear(secondsInput);
    await user.type(secondsInput, "-5");
    await user.click(
      screen.getByRole("button", { name: /Depolama Tutarlılığını Tara/i })
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(/0 ile 86400/i);
    expect(callCount).toBe(0);

    // Valid boundary 0 -> Clean result
    await user.clear(secondsInput);
    await user.type(secondsInput, "0");
    await user.click(
      screen.getByRole("button", { name: /Depolama Tutarlılığını Tara/i })
    );
    expect(
      await screen.findByText(/tamamen tutarlı \(0 bulgu\)/i)
    ).toBeInTheDocument();
    expect(sentSeconds).toEqual(["0"]);

    // Valid boundary 86400 -> Findings result
    await user.clear(secondsInput);
    await user.type(secondsInput, "86400");
    await user.click(
      screen.getByRole("button", { name: /Depolama Tutarlılığını Tara/i })
    );
    expect(
      await screen.findByText(/toplam 3 bulgu tespit edildi/i)
    ).toBeInTheDocument();
    expect(screen.getByText(".tmp/upload-abandoned-1.part")).toBeInTheDocument();
    expect(screen.getByText("2026/06/orphan-file-99.pdf")).toBeInTheDocument();
    expect(screen.getByText("2026/06/missing-invoice-42.pdf")).toBeInTheDocument();
    expect(sentSeconds).toEqual(["0", "86400"]);

    // Strictly read-only: NO delete / auto-repair buttons
    expect(screen.queryByRole("button", { name: /sil|onar|temizle/i })).not.toBeInTheDocument();
  });
});

describe("PolicyRulesPanel — expected_version, reason, 409 conflict, AI_PRECHECK_GATE & 422 errors", () => {
  it("sends expected_version & reason on PATCH, refreshes list, and handles 409 VERSION_CONFLICT by reloading rules", async () => {
    const user = userEvent.setup();
    let rulesState: PolicyRuleRead[] = structuredClone(SAMPLE_POLICY_RULES);
    let getCount = 0;
    let lastPatchBody: Record<string, unknown> | null = null;
    let triggerConflict = false;

    server.use(
      http.get("/api/v1/policy-rules", () => {
        getCount += 1;
        return HttpResponse.json(rulesState);
      }),
      http.patch("/api/v1/policy-rules/:ruleCode", async ({ params, request }) => {
        lastPatchBody = (await request.json()) as Record<string, unknown>;
        if (triggerConflict) {
          rulesState = rulesState.map((r) =>
            r.rule_code === params.ruleCode ? { ...r, version: r.version + 1 } : r
          );
          return HttpResponse.json(
            {
              error: {
                code: "VERSION_CONFLICT",
                message: "Policy rule version mismatch.",
                correlation_id: "corr-409",
              },
            },
            { status: 409 }
          );
        }
        rulesState = rulesState.map((r) =>
          r.rule_code === params.ruleCode
            ? {
                ...r,
                config: lastPatchBody!.config as Record<string, unknown>,
                is_active: Boolean(lastPatchBody!.is_active),
                version: r.version + 1,
              }
            : r
        );
        return HttpResponse.json(
          rulesState.find((r) => r.rule_code === params.ruleCode)!
        );
      })
    );

    renderAsRole("system_admin", ["/reports"]);

    await user.click(await screen.findByRole("tab", { name: /Politika Kuralları/i }));
    expect(await screen.findByText("QUOTE_THRESHOLDS")).toBeInTheDocument();

    // Open editor for QUOTE_THRESHOLDS (version 2)
    const editButtons = screen.getAllByRole("button", { name: /Kuralı Düzenle/i });
    await user.click(editButtons[0]!);

    // Reason too short (<5 chars) -> blocked client-side
    const reasonInput = screen.getByLabelText(/Değişiklik Gerekçesi/i);
    await user.type(reasonInput, "kisa");
    await user.click(screen.getByRole("button", { name: /Değişiklikleri Kaydet/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/5 ile 300 karakter/i);
    expect(lastPatchBody).toBeNull();

    // Valid reason -> PATCH sends expected_version=2
    await user.clear(reasonInput);
    await user.type(reasonInput, "2026 Q2 teklif esigi guncellemesi");
    await user.click(screen.getByRole("button", { name: /Değişiklikleri Kaydet/i }));

    await waitFor(() => {
      expect(lastPatchBody).toMatchObject({
        expected_version: 2,
        is_active: true,
        reason: "2026 Q2 teklif esigi guncellemesi",
      });
    });
    expect(await screen.findByText("v3")).toBeInTheDocument();

    // Now simulate 409 VERSION_CONFLICT -> notifies user and reloads list to v4
    triggerConflict = true;
    const countBeforeConflict = getCount;
    const nextEditButtons = screen.getAllByRole("button", { name: /Kuralı Düzenle/i });
    await user.click(nextEditButtons[0]!);
    await user.type(
      screen.getByLabelText(/Değişiklik Gerekçesi/i),
      "Es zamanli guncelleme testi"
    );
    await user.click(screen.getByRole("button", { name: /Değişiklikleri Kaydet/i }));

    expect(
      await screen.findByText(/Sürüm çakışması \(409 VERSION_CONFLICT\)/i)
    ).toBeInTheDocument();
    await waitFor(() => {
      expect(getCount).toBeGreaterThan(countBeforeConflict);
    });
    expect(await screen.findByText("v4")).toBeInTheDocument();
  });

  it("validates AI_PRECHECK_GATE Decimal string / float / enabled / doc_types rules and renders 422 INVALID_PRECHECK_GATE_CONFIG", async () => {
    const user = userEvent.setup();
    let patchCalls = 0;

    server.use(
      http.get("/api/v1/policy-rules", () => HttpResponse.json(SAMPLE_POLICY_RULES)),
      http.patch("/api/v1/policy-rules/POL-AI-PRECHECK", () => {
        patchCalls += 1;
        return HttpResponse.json(
          {
            error: {
              code: "INVALID_PRECHECK_GATE_CONFIG",
              message: "Invalid precheck gate config.",
              correlation_id: "corr-422",
            },
          },
          { status: 422 }
        );
      })
    );

    renderAsRole("system_admin", ["/reports"]);

    await user.click(await screen.findByRole("tab", { name: /Politika Kuralları/i }));
    expect(await screen.findByText("POL-AI-PRECHECK")).toBeInTheDocument();

    const editButtons = screen.getAllByRole("button", { name: /Kuralı Düzenle/i });
    await user.click(editButtons[1]!);

    const configTextarea = screen.getByLabelText(/Kural Yapılandırması \(JSON config\)/i);
    const reasonInput = screen.getByLabelText(/Değişiklik Gerekçesi/i);
    await user.type(reasonInput, "AI on kontrol kapisi guncelleme");

    // 1. JSON float in min_base_amount -> rejected client-side
    fireEvent.change(configTextarea, {
      target: {
        value: JSON.stringify({ min_base_amount: 100.5, required_doc_types: ["QUOTE"] }),
      },
    });
    await user.click(screen.getByRole("button", { name: /Değişiklikleri Kaydet/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/JSON sayı\/float değil/i);
    expect(patchCalls).toBe(0);

    // 2. "enabled" key inside config -> rejected client-side
    fireEvent.change(configTextarea, {
      target: {
        value: JSON.stringify({
          enabled: true,
          min_base_amount: "100.00",
          required_doc_types: ["QUOTE"],
        }),
      },
    });
    await user.click(screen.getByRole("button", { name: /Değişiklikleri Kaydet/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/'enabled' anahtarına izin verilmez/i);
    expect(patchCalls).toBe(0);

    // 3. Duplicate / empty required_doc_types -> rejected client-side
    fireEvent.change(configTextarea, {
      target: {
        value: JSON.stringify({
          min_base_amount: "100.00",
          required_doc_types: ["QUOTE", "QUOTE"],
        }),
      },
    });
    await user.click(screen.getByRole("button", { name: /Değişiklikleri Kaydet/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/benzersiz değerler/i);
    expect(patchCalls).toBe(0);

    // 4. Valid client JSON -> hits backend -> 422 INVALID_PRECHECK_GATE_CONFIG renders Turkish error
    fireEvent.change(configTextarea, {
      target: {
        value: JSON.stringify({
          min_base_amount: "25000.00",
          required_doc_types: ["QUOTE", "INVOICE"],
        }),
      },
    });
    await user.click(screen.getByRole("button", { name: /Değişiklikleri Kaydet/i }));

    expect(
      await screen.findByText(/AI ön kontrol kapısı \(AI_PRECHECK_GATE\) yapılandırması geçersiz/i)
    ).toBeInTheDocument();
    expect(patchCalls).toBe(1);
  });
});

describe("AuditReportsPage responsive layout (375px, 390px, 1280px) & OverviewPage regression", () => {
  it.each([375, 390, 1280])(
    "renders AuditReportsPage cleanly at %ipx viewport",
    async (width) => {
      setViewportWidth(width);
      renderAsRole("system_admin", ["/reports"]);

      expect(
        await screen.findByText(/Denetim Kayıtları ve Sistem Kontrolleri/i)
      ).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: /Zincir Bütünlüğünü Doğrula/i })
      ).toBeInTheDocument();
      expect(await screen.findAllByText("PURCHASE_REQUEST_APPROVED")).not.toHaveLength(0);
    }
  );

  it("preserves OverviewPage audit KPI and recent 10 events for system_admin", async () => {
    setViewportWidth(1280);
    renderAsRole("system_admin", ["/"]) ;

    expect(
      await screen.findByText(/Son Denetim Olayları \(Sistem Yöneticisi Görünümü\)/i)
    ).toBeInTheDocument();
    expect(screen.getAllByText(/Denetim Kayıtları/i).length).toBeGreaterThan(0);
    expect(await screen.findByText("PURCHASE_REQUEST_APPROVED")).toBeInTheDocument();
  });
});
