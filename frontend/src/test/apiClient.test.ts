import { http, HttpResponse } from "msw";
import { describe, expect, it, vi } from "vitest";
import {
  apiDownloadBlob,
  ApiError,
  apiRequest,
  generateIdempotencyKey,
  getAccessToken,
  onSessionExpired,
  parseContentDispositionFilename,
  setAccessToken,
  triggerBrowserBlobDownload,
} from "../lib/apiClient";
import { loginWithPassword } from "../lib/authApi";
import { server } from "./handlers";

describe("apiClient security and concurrency behavior", () => {
  it("stores access token strictly in memory and never writes to localStorage or sessionStorage", async () => {
    await loginWithPassword({ email: "emp@company.local", password: "SecretPassword1!" });

    expect(getAccessToken()).toBe("test-access-token-initial");
    expect(localStorage.length).toBe(0);
    expect(sessionStorage.length).toBe(0);
  });

  it("generates backend-compliant Idempotency-Key values", () => {
    const key = generateIdempotencyKey("leave-req");
    expect(key).toMatch(/^[A-Za-z0-9_-]{8,64}$/);
  });

  it("executes strictly one /auth/refresh for parallel 401 responses and retries each request once", async () => {
    setAccessToken("expired-token");
    document.cookie = "csrf_token=csrf-parallel-123; path=/";

    let refreshCount = 0;
    let receivedCsrfHeader: string | null = null;
    const seenAuthHeaders: string[] = [];

    server.use(
      http.post("/api/v1/auth/refresh", async ({ request }) => {
        refreshCount += 1;
        receivedCsrfHeader = request.headers.get("x-csrf-token");
        await new Promise((r) => setTimeout(r, 25));
        return HttpResponse.json({
          access_token: "fresh-token-after-lock",
          token_type: "bearer",
          expires_in: 900,
        });
      }),
      http.get("/api/v1/tasks", ({ request }) => {
        const auth = request.headers.get("authorization") ?? "";
        seenAuthHeaders.push(auth);
        if (auth !== "Bearer fresh-token-after-lock") {
          return HttpResponse.json(
            {
              error: {
                code: "TOKEN_EXPIRED",
                message: "Token expired",
                correlation_id: "cid-expired",
              },
            },
            { status: 401 }
          );
        }
        return HttpResponse.json([{ id: "ok" }]);
      })
    );

    const results = await Promise.all([
      apiRequest<Array<{ id: string }>>("/tasks"),
      apiRequest<Array<{ id: string }>>("/tasks"),
      apiRequest<Array<{ id: string }>>("/tasks"),
      apiRequest<Array<{ id: string }>>("/tasks"),
    ]);

    expect(refreshCount).toBe(1);
    expect(receivedCsrfHeader).toBe("csrf-parallel-123");
    expect(getAccessToken()).toBe("fresh-token-after-lock");
    expect(results).toHaveLength(4);
    expect(results.every((r) => r[0]?.id === "ok")).toBe(true);
    // 4 initial 401 calls + 4 retried calls with fresh token
    expect(seenAuthHeaders).toHaveLength(8);
  });

  it("clears session and prevents infinite retry loop when refresh fails", async () => {
    setAccessToken("stale-token");
    document.cookie = "csrf_token=csrf-fail; path=/";

    const expiredListener = vi.fn();
    const unsub = onSessionExpired(expiredListener);

    let refreshCalls = 0;
    let targetCalls = 0;

    server.use(
      http.post("/api/v1/auth/refresh", () => {
        refreshCalls += 1;
        return HttpResponse.json(
          {
            error: {
              code: "REFRESH_TOKEN_REUSED",
              message: "Refresh token reuse detected.",
              correlation_id: "cid-reuse",
            },
          },
          { status: 401 }
        );
      }),
      http.get("/api/v1/tasks", () => {
        targetCalls += 1;
        return HttpResponse.json(
          {
            error: {
              code: "TOKEN_EXPIRED",
              message: "Expired",
              correlation_id: "cid-t1",
            },
          },
          { status: 401 }
        );
      })
    );

    await expect(apiRequest("/tasks")).rejects.toMatchObject({
      status: 401,
      code: "REFRESH_TOKEN_REUSED",
      kind: "UNAUTHORIZED",
    });

    expect(refreshCalls).toBe(1);
    expect(targetCalls).toBe(1);
    expect(getAccessToken()).toBeNull();
    expect(expiredListener).toHaveBeenCalledTimes(1);
    unsub();
  });

  it("stops after one retry even if backend continues returning 401 after refresh", async () => {
    setAccessToken("token-a");
    let refreshCalls = 0;
    let targetCalls = 0;

    server.use(
      http.post("/api/v1/auth/refresh", () => {
        refreshCalls += 1;
        return HttpResponse.json({
          access_token: "token-b",
          token_type: "bearer",
          expires_in: 900,
        });
      }),
      http.get("/api/v1/tasks", () => {
        targetCalls += 1;
        return HttpResponse.json(
          {
            error: {
              code: "AUTH_REQUIRED",
              message: "Still unauthorized",
              correlation_id: "cid-still-401",
            },
          },
          { status: 401 }
        );
      })
    );

    await expect(apiRequest("/tasks")).rejects.toBeInstanceOf(ApiError);
    expect(refreshCalls).toBe(1);
    expect(targetCalls).toBe(2);
  });

  it("classifies 403, 409, 422, 429 and 500 API errors distinctly", async () => {
    setAccessToken("valid-token");
    const cases: Array<{
      status: number;
      code: string;
      expectedKind: ApiError["kind"];
      extraHeaders?: Record<string, string>;
    }> = [
      { status: 403, code: "ADMIN_HR_ACCESS_PROHIBITED", expectedKind: "FORBIDDEN" },
      { status: 409, code: "VERSION_CONFLICT", expectedKind: "CONFLICT" },
      { status: 422, code: "VALIDATION_ERROR", expectedKind: "VALIDATION" },
      {
        status: 429,
        code: "RATE_LIMIT_EXCEEDED",
        expectedKind: "RATE_LIMITED",
        extraHeaders: { "Retry-After": "30" },
      },
      { status: 500, code: "INTERNAL_ERROR", expectedKind: "SERVER" },
    ];

    for (const c of cases) {
      server.use(
        http.get("/api/v1/tasks", () =>
          HttpResponse.json(
            {
              error: {
                code: c.code,
                message: "Backend error",
                correlation_id: `cid-${c.status}`,
              },
            },
            { status: c.status, headers: c.extraHeaders }
          )
        )
      );

      try {
        await apiRequest("/tasks");
        expect.unreachable(`Expected status ${c.status} to throw`);
      } catch (err) {
        expect(err).toBeInstanceOf(ApiError);
        const apiErr = err as ApiError;
        expect(apiErr.status).toBe(c.status);
        expect(apiErr.code).toBe(c.code);
        expect(apiErr.kind).toBe(c.expectedKind);
        expect(apiErr.correlationId).toBe(`cid-${c.status}`);
        expect(apiErr.userMessage.length).toBeGreaterThan(10);
        if (c.status === 429) {
          expect(apiErr.retryAfterSeconds).toBe(30);
        }
      }
    }
  });

  it("sends FormData without forcing Content-Type: application/json", async () => {
    setAccessToken("valid-token");
    let capturedHeaders: Record<string, string> | undefined;
    let capturedBody: unknown;

    const realFetch = globalThis.fetch;
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      if (String(input).includes("/requests/req-1/documents")) {
        capturedHeaders = init?.headers as Record<string, string> | undefined;
        capturedBody = init?.body;
        return new Response(JSON.stringify({ id: "doc-ok" }), {
          status: 201,
          headers: { "Content-Type": "application/json" },
        });
      }
      return realFetch(input, init);
    });

    try {
      const fd = new FormData();
      fd.append("file", new File(["%PDF-1.7"], "quote.pdf", { type: "application/pdf" }));
      fd.append("doc_type", "QUOTE");

      const res = await apiRequest<{ id: string }>("/requests/req-1/documents", {
        method: "POST",
        body: fd,
      });

      expect(res.id).toBe("doc-ok");
      expect(capturedBody).toBeInstanceOf(FormData);
      expect((capturedBody as FormData).get("doc_type")).toBe("QUOTE");
      expect(capturedHeaders?.["Content-Type"]).toBeUndefined();
      expect(capturedHeaders?.["content-type"]).toBeUndefined();
      expect(capturedHeaders?.Authorization).toBe("Bearer valid-token");
    } finally {
      fetchSpy.mockRestore();
    }
  });

  it("classifies 413 and 415 upload errors as VALIDATION with Turkish messages", async () => {
    setAccessToken("valid-token");
    for (const c of [
      { status: 413, code: "FILE_TOO_LARGE", match: /10 MiB/i },
      { status: 415, code: "UNSUPPORTED_FILE_TYPE", match: /PDF, PNG ve JPEG/i },
    ]) {
      server.use(
        http.post("/api/v1/requests/req-1/documents", () =>
          HttpResponse.json(
            { error: { code: c.code, message: "Upload error", correlation_id: `cid-${c.status}` } },
            { status: c.status }
          )
        )
      );

      await expect(
        apiRequest("/requests/req-1/documents", { method: "POST", body: new FormData() })
      ).rejects.toMatchObject({
        status: c.status,
        code: c.code,
        kind: "VALIDATION",
        userMessage: expect.stringMatching(c.match),
      });
    }
  });

  it("downloads Blob with Bearer token, performs single 401 refresh retry, parses Content-Disposition or fallback, and revokes Object URL", async () => {
    setAccessToken("expired-dl-token");
    document.cookie = "csrf_token=csrf-dl; path=/";
    let refreshCount = 0;
    const seenAuths: string[] = [];

    server.use(
      http.post("/api/v1/auth/refresh", () => {
        refreshCount += 1;
        return HttpResponse.json({
          access_token: "fresh-dl-token",
          token_type: "bearer",
          expires_in: 900,
        });
      }),
      http.get("/api/v1/documents/doc-1/download", ({ request }) => {
        const auth = request.headers.get("authorization") ?? "";
        seenAuths.push(auth);
        if (auth !== "Bearer fresh-dl-token") {
          return HttpResponse.json(
            { error: { code: "TOKEN_EXPIRED", message: "Expired", correlation_id: "cid-dl-401" } },
            { status: 401 }
          );
        }
        return new HttpResponse(new Blob(["%PDF-1.7 ok"], { type: "application/pdf" }), {
          status: 200,
          headers: {
            "Content-Type": "application/pdf",
            "Content-Disposition": 'attachment; filename="guvenli_fatura.pdf"',
          },
        });
      }),
      http.get("/api/v1/documents/doc-2/download", () =>
        new HttpResponse(new Blob(["png-bytes"], { type: "image/png" }), {
          status: 200,
          headers: { "Content-Type": "image/png" },
        })
      )
    );

    const dl1 = await apiDownloadBlob("/documents/doc-1/download", {
      fallbackFilename: "fallback.pdf",
    });
    expect(refreshCount).toBe(1);
    expect(seenAuths).toEqual(["Bearer expired-dl-token", "Bearer fresh-dl-token"]);
    expect(dl1.filename).toBe("guvenli_fatura.pdf");
    expect(dl1.blob.size).toBeGreaterThan(0);

    // Without Content-Disposition header -> safe fallback from DTO
    const dl2 = await apiDownloadBlob("/documents/doc-2/download", {
      fallbackFilename: "../evil/receipt_01.png",
    });
    expect(dl2.filename).toBe("receipt_01.png");

    // Path traversal stripping in Content-Disposition
    expect(parseContentDispositionFilename('attachment; filename="../../secret.pdf"')).toBe(
      "secret.pdf"
    );

    // triggerBrowserBlobDownload revokes object URL
    const createUrlMock = vi.fn(() => "blob:test-url");
    const revokeUrlMock = vi.fn();
    const origCreate = URL.createObjectURL;
    const origRevoke = URL.revokeObjectURL;
    Object.defineProperty(URL, "createObjectURL", { configurable: true, writable: true, value: createUrlMock });
    Object.defineProperty(URL, "revokeObjectURL", { configurable: true, writable: true, value: revokeUrlMock });
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});

    triggerBrowserBlobDownload(dl1.blob, dl1.filename);
    expect(createUrlMock).toHaveBeenCalledTimes(1);
    expect(clickSpy).toHaveBeenCalledTimes(1);
    expect(revokeUrlMock).toHaveBeenCalledWith("blob:test-url");

    Object.defineProperty(URL, "createObjectURL", { configurable: true, writable: true, value: origCreate });
    Object.defineProperty(URL, "revokeObjectURL", { configurable: true, writable: true, value: origRevoke });
    clickSpy.mockRestore();
  });
});
