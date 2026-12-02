import { QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { AppRoutes, createAppQueryClient } from "../App";
import { ToastProvider } from "../components/ui/Toast";
import { AuthProvider } from "../context/AuthContext";
import type { AIJobPublicRead, AIJobStatus, Role } from "../types/api";
import {
  makeUser,
  SAMPLE_AI_JOBS,
  SAMPLE_DOCUMENTS,
  SAMPLE_DOCUMENT_AI_ANALYSIS,
  SAMPLE_DRAFT_PURCHASE_REQUEST,
  SAMPLE_REQUEST_AI_SUMMARY,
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

describe("AiAnalysisPage (/ai) jobs, triggers, results, prompt-injection, citations & stale handling", () => {
  it("renders all 9 AI job statuses, QUEUED worker notice, document analysis evidence/prompt-injection, and non-binding summary citations", async () => {
    const allStatuses: AIJobStatus[] = [
      "QUEUED",
      "EXTRACTING_TEXT",
      "RUNNING_AI",
      "VALIDATING",
      "COMPLETED",
      "STALE",
      "FAILED",
      "CANCELLED",
      "TIMED_OUT",
    ];
    const jobsFixture: AIJobPublicRead[] = allStatuses.map((st, idx) => ({
      ...SAMPLE_AI_JOBS[0]!,
      id: `job-st-${idx}`,
      status: st,
      error_code: st === "FAILED" ? "OCR_TIMEOUT" : null,
      error_detail_safe: st === "FAILED" ? "OCR alt süreci zaman aşımına uğradı." : null,
    }));

    const xssProofAnalysis = {
      ...SAMPLE_DOCUMENT_AI_ANALYSIS,
      extracted_fields: {
        ...SAMPLE_DOCUMENT_AI_ANALYSIS.extracted_fields,
        supplier_name: {
          raw_value: '<script>alert("xss")</script> Anadolu BT',
          normalized_value: "Anadolu BT",
          evidence_quote: "Tedarikçi: Anadolu BT",
          evidence_page: 1,
          evidence_verified_in_source: true,
          is_reliable: true,
        },
      },
    };

    server.use(
      http.get("/api/v1/requests", () => HttpResponse.json([SAMPLE_DRAFT_PURCHASE_REQUEST])),
      http.get("/api/v1/requests/req-draft-1/documents", () => HttpResponse.json(SAMPLE_DOCUMENTS)),
      http.get("/api/v1/requests/req-draft-1/ai-jobs", () => HttpResponse.json(jobsFixture)),
      http.get("/api/v1/requests/req-draft-1/ai-analyses", () =>
        HttpResponse.json([xssProofAnalysis])
      ),
      http.get("/api/v1/requests/req-draft-1/ai-summary", () =>
        HttpResponse.json(SAMPLE_REQUEST_AI_SUMMARY)
      )
    );

    renderAsRole("employee", ["/ai"]);

    expect(await screen.findByText(/AI İş Kuyruğu \(9\)/i)).toBeInTheDocument();
    // Explicit QUEUED worker notice (no infinite spinner / fake completion)
    expect(screen.getByText(/arka plandaki AI işçi süreci/i)).toBeInTheDocument();

    // All 9 statuses labeled cleanly
    for (const label of [
      "Kuyrukta",
      "Metin Çıkarılıyor",
      "AI Çalışıyor",
      "Doğrulanıyor",
      "Tamamlandı",
      "Güncelliğini Yitirdi (Bayat)",
      "Başarısız",
      "İptal Edildi",
      "Zaman Aşımı",
    ]) {
      expect(screen.getAllByText(label).length).toBeGreaterThan(0);
    }
    expect(screen.getByText(/OCR alt süreci zaman aşımına uğradı/i)).toBeInTheDocument();

    // Document analysis card: prompt-injection alert, evidence quote/page, totals, plain-text XSS safety
    expect(screen.getByText(/Prompt-Injection Güvenlik Uyarısı Tespit Edildi/i)).toBeInTheDocument();
    expect(screen.getByText('<script>alert("xss")</script> Anadolu BT')).toBeInTheDocument();
    expect(screen.getAllByText(/Sayfa 2/i).length).toBeGreaterThan(0);
    expect(screen.getAllByText("49500.00").length).toBeGreaterThan(0);
    expect(screen.getByText("AMOUNT_MISMATCH")).toBeInTheDocument();
    expect(screen.getByText(/Henüz insan doğrulamasından geçmemiştir/i)).toBeInTheDocument();

    // Advisory summary card + policy citations (no fake /policy-documents link)
    expect(screen.getByText(/POL-PROC-001 v3/i)).toBeInTheDocument();
    expect(screen.getByText(/Madde 4\.2/i)).toBeInTheDocument();
    expect(screen.getByText(/onay, ret veya butce karari yerine gecmez/i)).toBeInTheDocument();
    expect(document.querySelector('a[href*="policy-documents"]')).toBeNull();
  });

  it("triggers document analysis & request summary with Idempotency-Key, guards against double-clicks, and cancels active job with ConfirmDialog", async () => {
    const user = userEvent.setup();
    let docTriggerCalls = 0;
    let docIdemKey: string | null = null;
    let sumIdemKey: string | null = null;
    let cancelReasonBody: Record<string, unknown> | null = null;
    let refreshedJobId: string | null = null;

    server.use(
      http.get("/api/v1/requests", () => HttpResponse.json([SAMPLE_DRAFT_PURCHASE_REQUEST])),
      http.get("/api/v1/requests/req-draft-1/documents", () => HttpResponse.json(SAMPLE_DOCUMENTS)),
      http.get("/api/v1/requests/req-draft-1/ai-jobs", () => HttpResponse.json(SAMPLE_AI_JOBS)),
      http.post(
        "/api/v1/requests/req-draft-1/documents/doc-1/ai-analysis",
        async ({ request }) => {
          docTriggerCalls += 1;
          docIdemKey = request.headers.get("idempotency-key");
          await new Promise((r) => setTimeout(r, 25));
          return HttpResponse.json(
            {
              job: { ...SAMPLE_AI_JOBS[1]!, id: "job-dedup", job_type: "DOCUMENT_ANALYSIS" },
              created: false,
              deduplicated_by: "ACTIVE_JOB",
            },
            { status: 202 }
          );
        }
      ),
      http.post("/api/v1/requests/req-draft-1/ai-summary", ({ request }) => {
        sumIdemKey = request.headers.get("idempotency-key");
        return HttpResponse.json(
          { job: { ...SAMPLE_AI_JOBS[1]!, id: "job-sum-1" }, created: true, deduplicated_by: "NONE" },
          { status: 202 }
        );
      }),
      http.get("/api/v1/ai/jobs/job-2", () => {
        refreshedJobId = "job-2";
        return HttpResponse.json(SAMPLE_AI_JOBS[1]!);
      }),
      http.post("/api/v1/ai/jobs/job-2/cancel", async ({ request }) => {
        cancelReasonBody = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({
          ...SAMPLE_AI_JOBS[1]!,
          status: "CANCELLED",
          cancel_requested: true,
        });
      })
    );

    renderAsRole("employee", ["/ai"]);
    const docBtn = await screen.findByRole("button", { name: /Belge Analizi Başlat/i });

    // Double-click guard ensures only 1 POST fires
    await user.dblClick(docBtn);
    await waitFor(() => expect(docIdemKey).toMatch(/^[A-Za-z0-9_-]{8,64}$/));
    expect(docTriggerCalls).toBe(1);
    expect(
      await screen.findByText(/Aynı hedef için zaten aktif olan iş döndürüldü/i)
    ).toBeInTheDocument();

    // Trigger summary
    await user.click(screen.getByRole("button", { name: /Talep AI Özeti Oluştur/i }));
    await waitFor(() => expect(sumIdemKey).toMatch(/^[A-Za-z0-9_-]{8,64}$/));

    // Refresh single job
    const refreshBtns = screen.getAllByRole("button", { name: /^Yenile$/i });
    await user.click(refreshBtns[1]!);
    await waitFor(() => expect(refreshedJobId).toBe("job-2"));

    // Cancel active QUEUED job via ConfirmDialog
    await user.click(screen.getByRole("button", { name: /^İptal Et$/i }));
    const dialog = await screen.findByRole("dialog");
    await user.type(within(dialog).getByLabelText(/İptal Gerekçesi/i), "Yeni belge eklenecek");
    await user.click(within(dialog).getByRole("button", { name: /İşi İptal Et/i }));
    await waitFor(() => expect(cancelReasonBody).toEqual({ reason: "Yeni belge eklenecek" }));
  });

  it("handles stale summary (AI_SUMMARY_STALE) and stale document analysis (AI_ANALYSIS_STALE) without showing outdated results", async () => {
    const user = userEvent.setup();

    server.use(
      http.get("/api/v1/requests", () => HttpResponse.json([SAMPLE_DRAFT_PURCHASE_REQUEST])),
      http.get("/api/v1/requests/req-draft-1/documents", () => HttpResponse.json(SAMPLE_DOCUMENTS)),
      http.get("/api/v1/requests/req-draft-1/ai-summary", () =>
        HttpResponse.json(
          {
            error: {
              code: "AI_SUMMARY_STALE",
              message: "Stale summary",
              correlation_id: "cid-sum-stale",
            },
          },
          { status: 404 }
        )
      ),
      http.get("/api/v1/documents/doc-1/ai-analysis", () =>
        HttpResponse.json(
          {
            error: {
              code: "AI_ANALYSIS_STALE",
              message: "Stale doc analysis",
              correlation_id: "cid-ana-stale",
            },
          },
          { status: 404 }
        )
      )
    );

    renderAsRole("employee", ["/ai"]);
    expect(await screen.findByText(/AI_SUMMARY_STALE/i)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Sonucu Kontrol Et/i }));
    expect(await screen.findByText(/AI_ANALYSIS_STALE/i)).toBeInTheDocument();
  });

  it("renders read-only pending human reviews queue without fake decision buttons and blocks GET /departments for employee/manager", async () => {
    const user = userEvent.setup();
    let departmentsCalled = false;
    let receivedDeptParam: string | null = null;

    server.use(
      http.get("/api/v1/departments", () => {
        departmentsCalled = true;
        return HttpResponse.json([
          { id: "dept-ops-1", code: "OPS", name: "Operasyon", cost_center: "CC-100", is_active: true },
        ]);
      }),
      http.get("/api/v1/ai/reviews/pending", ({ request }) => {
        receivedDeptParam = new URL(request.url).searchParams.get("department_id");
        return HttpResponse.json([SAMPLE_DOCUMENT_AI_ANALYSIS]);
      })
    );

    // 1. department_manager: NO GET /departments call, strictly read-only
    const { unmount } = renderAsRole("department_manager", ["/ai"]);
    await user.click(await screen.findByRole("tab", { name: /Bekleyen İnsan İncelemeleri/i }));
    expect(await screen.findByText(/Salt-Okunur İnsan İnceleme Kuyruğu/i)).toBeInTheDocument();
    expect(await screen.findByText(/Prompt-injection güvenlik sinyali tespit edildi/i)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Satın Alma Talebini Aç/i })).toHaveAttribute(
      "href",
      "/procurement/req-draft-1"
    );
    expect(departmentsCalled).toBe(false);
    expect(screen.queryByLabelText(/Departman Filtresi/i)).not.toBeInTheDocument();
    // Strictly ZERO fake human-review decision buttons
    expect(screen.queryByRole("button", { name: /Onayla|Düzelt|Reddet/i })).not.toBeInTheDocument();
    unmount();

    // 2. procurement_officer: department filter enabled
    renderAsRole("procurement_officer", ["/ai"]);
    await user.click(await screen.findByRole("tab", { name: /Bekleyen İnsan İncelemeleri/i }));
    const deptSelect = await screen.findByLabelText(/Departman Filtresi/i);
    await within(deptSelect).findByRole("option", { name: /Operasyon \(OPS\)/i });
    await user.selectOptions(deptSelect, "dept-ops-1");
    await waitFor(() => expect(receivedDeptParam).toBe("dept-ops-1"));
  });

  it("blocks system_admin and hr_officer at /ai with 403 and zero AI API calls", async () => {
    let anyAiCalled = false;

    server.use(
      http.get("/api/v1/requests/:id/ai-jobs", () => {
        anyAiCalled = true;
        return HttpResponse.json([]);
      }),
      http.get("/api/v1/ai/reviews/pending", () => {
        anyAiCalled = true;
        return HttpResponse.json([]);
      })
    );

    for (const blockedRole of ["system_admin", "hr_officer"] as const) {
      const { unmount } = renderAsRole(blockedRole, ["/ai"]);
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(/403/);
      expect(alert).toHaveTextContent(/INSUFFICIENT_ROLE/);
      expect(anyAiCalled).toBe(false);
      unmount();
    }
  });

  it("handles 429 rate-limit, 503 provider disabled, 409 active job conflict, 401 refresh, 403/500 errors, and 375/390/1280px viewports", async () => {
    const user = userEvent.setup();
    let reqAttempts = 0;

    server.use(
      http.get("/api/v1/requests", () => {
        reqAttempts += 1;
        if (reqAttempts === 1) {
          return HttpResponse.json(
            { error: { code: "TOKEN_EXPIRED", message: "Expired", correlation_id: "cid-ai-401" } },
            { status: 401 }
          );
        }
        return HttpResponse.json([SAMPLE_DRAFT_PURCHASE_REQUEST]);
      }),
      http.get("/api/v1/requests/req-draft-1/documents", () => HttpResponse.json(SAMPLE_DOCUMENTS)),
      http.post("/api/v1/requests/req-draft-1/ai-summary", () =>
        HttpResponse.json(
          {
            error: {
              code: "AI_RATE_LIMIT_EXCEEDED",
              message: "Rate limit",
              correlation_id: "cid-429",
            },
          },
          { status: 429, headers: { "Retry-After": "45" } }
        )
      ),
      http.post("/api/v1/requests/req-draft-1/documents/doc-1/ai-analysis", () =>
        HttpResponse.json(
          {
            error: {
              code: "AI_PROVIDER_DISABLED",
              message: "Disabled",
              correlation_id: "cid-503",
            },
          },
          { status: 503 }
        )
      )
    );

    // 401 refresh recovery + 429 + 503 + responsive viewports
    for (const width of [375, 390, 1280]) {
      setViewportWidth(width);
      const { unmount } = renderAsRole("employee", ["/ai"]);
      await screen.findByRole("heading", { level: 2, name: "AI Analiz Paneli" });
      if (width === 1280) {
        await user.click(await screen.findByRole("button", { name: /Talep AI Özeti Oluştur/i }));
        expect(await screen.findByText(/45 saniye sonra tekrar deneyin/i)).toBeInTheDocument();

        await user.click(await screen.findByRole("button", { name: /Belge Analizi Başlat/i }));
        expect(await screen.findByText(/yapılandırması nedeniyle şu an devre dışı/i)).toBeInTheDocument();
      }
      unmount();
    }

    // 409 ACTIVE_JOB_ALREADY_EXISTS + 403/500 on pending reviews
    for (const errCase of [
      { status: 403, code: "SCOPE_FORBIDDEN", text: /yetkiniz bulunmuyor/i },
      { status: 500, code: "INTERNAL_ERROR", text: /beklenmeyen bir hata oluştu/i },
    ]) {
      server.use(
        http.get("/api/v1/ai/reviews/pending", () =>
          HttpResponse.json(
            {
              error: {
                code: errCase.code,
                message: "Error",
                correlation_id: `cid-rev-${errCase.status}`,
              },
            },
            { status: errCase.status }
          )
        )
      );
      const { unmount } = renderAsRole("employee", ["/ai"]);
      await user.click(await screen.findByRole("tab", { name: /Bekleyen İnsan İncelemeleri/i }));
      expect(await screen.findByText(errCase.text)).toBeInTheDocument();
      unmount();
    }

    server.use(
      http.get("/api/v1/requests", () => HttpResponse.json([SAMPLE_DRAFT_PURCHASE_REQUEST])),
      http.post("/api/v1/requests/req-draft-1/ai-summary", () =>
        HttpResponse.json(
          {
            error: {
              code: "ACTIVE_JOB_ALREADY_EXISTS",
              message: "Conflict",
              correlation_id: "cid-409-ai",
            },
          },
          { status: 409 }
        )
      )
    );
    const { unmount } = renderAsRole("employee", ["/ai"]);
    await user.click(await screen.findByRole("button", { name: /Talep AI Özeti Oluştur/i }));
    expect(await screen.findByText(/halihazırda kuyrukta veya çalışan aktif bir AI analiz işi/i)).toBeInTheDocument();
    unmount();
  }, 15_000);
});
