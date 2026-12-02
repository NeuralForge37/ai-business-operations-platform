/**
 * Central HTTP API client for /api/v1.
 *
 * Security invariants:
 * - Access JWT is held strictly in JS module memory (NEVER localStorage/sessionStorage).
 * - Refresh uses backend HttpOnly cookie + Double-Submit X-CSRF-Token header.
 * - Concurrent 401 responses share a single in-flight refreshPromise (prevents refresh reuse revocation).
 * - Retries at most once per request after a successful refresh (no infinite loops).
 * - Never logs tokens, passwords, or sensitive PII to console or error messages.
 */

import type { ApiErrorEnvelope, TokenResponse } from "../types/api";

export const API_BASE_PATH = "/api/v1";

export type ApiErrorKind =
  | "UNAUTHORIZED"
  | "FORBIDDEN"
  | "NOT_FOUND"
  | "CONFLICT"
  | "VALIDATION"
  | "RATE_LIMITED"
  | "SERVER"
  | "NETWORK";

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly kind: ApiErrorKind;
  readonly correlationId: string | null;
  readonly retryAfterSeconds: number | null;
  readonly userMessage: string;

  constructor(params: {
    status: number;
    code: string;
    message: string;
    correlationId: string | null;
    retryAfterSeconds?: number | null;
  }) {
    super(params.message);
    this.name = "ApiError";
    this.status = params.status;
    this.code = params.code;
    this.correlationId = params.correlationId;
    this.retryAfterSeconds = params.retryAfterSeconds ?? null;
    this.kind = classifyStatus(params.status);
    this.userMessage = formatUserErrorMessage(
      params.status,
      params.code,
      params.retryAfterSeconds ?? null
    );
  }
}

function classifyStatus(status: number): ApiErrorKind {
  if (status === 0) return "NETWORK";
  if (status === 401) return "UNAUTHORIZED";
  if (status === 403) return "FORBIDDEN";
  if (status === 404) return "NOT_FOUND";
  if (status === 409) return "CONFLICT";
  if (status === 413 || status === 415 || status === 422) return "VALIDATION";
  if (status === 429) return "RATE_LIMITED";
  return "SERVER";
}

function formatUserErrorMessage(
  status: number,
  code: string,
  retryAfterSeconds: number | null
): string {
  switch (code) {
    case "INVALID_CREDENTIALS":
      return "E-posta adresi veya parola hatalı.";
    case "ACCOUNT_LOCKED":
      return "Çok fazla hatalı deneme nedeniyle hesabınız geçici olarak kilitlendi. Lütfen daha sonra tekrar deneyin.";
    case "INACTIVE_ACCOUNT":
      return "Hesabınız aktif değil. Sistem yöneticinizle iletişime geçin.";
    case "AUTH_REQUIRED":
    case "TOKEN_REVOKED":
    case "TOKEN_EXPIRED":
    case "REFRESH_TOKEN_EXPIRED":
    case "REFRESH_TOKEN_REUSED":
      return "Oturumunuz sona erdi. Lütfen yeniden giriş yapın.";
    case "CSRF_FAILED":
    case "CSRF_ORIGIN_FORBIDDEN":
      return "Güvenlik doğrulaması (CSRF/Origin) başarısız oldu. Sayfayı yenileyip tekrar deneyin.";
    case "ADMIN_HR_ACCESS_PROHIBITED":
    case "ADMIN_TASK_ACCESS_PROHIBITED":
    case "ADMIN_APPROVAL_PROHIBITED":
      return "Sistem yöneticisi rolü operasyonel HR, görev ve finansal onay içeriklerine erişemez (en az yetki ilkesi).";
    case "SOD_VIOLATION":
    case "SOD_DUPLICATE_APPROVER":
      return "Görevler ayrılığı (SoD) kuralı gereği bu talep veya onay adımı üzerinde işlem yapamazsınız.";
    case "APPROVAL_TASK_SYSTEM_MANAGED":
      return "Onay projeksiyon görevleri sistem tarafından yönetilir; durumları yalnızca ilgili onay iş akışı üzerinden güncellenebilir.";
    case "TASK_ALREADY_CLOSED":
      return "Tamamlanmış veya iptal edilmiş bir görev üzerinde değişiklik yapılamaz.";
    case "INVALID_TASK_TRANSITION":
      return "İstenen görev durum geçişi mevcut durumda geçerli değil.";
    case "SAME_DEPARTMENT_HANDOFF":
      return "Departman devri (handoff) için mevcut departmandan farklı bir hedef departman seçilmelidir.";
    case "STEP_NOT_PENDING":
      return "Bu onay adımı artık bekleyen durumda değil; muhtemelen başka bir kullanıcı tarafından sonuçlandırıldı.";
    case "BUDGET_EXHAUSTED":
    case "BUDGET_EXHAUSTED_ON_APPROVAL":
      return "Departman bütçesi yetersiz olduğu için bu işlem tamamlanamadı.";
    case "BUDGET_NOT_FOUND_ON_APPROVAL":
      return "İlgili departman, mali dönem ve kategori için tanımlı bütçe bulunamadı.";
    case "BUDGET_ALREADY_RESERVED":
      return "Bütçe rezervasyonu bulunan bir talep talep sahibi tarafından doğrudan iptal edilemez.";
    case "NO_ACTIVE_RESERVATION":
      return "Bu onaylı talep için serbest bırakılacak aktif bütçe rezervasyonu bulunamadı.";
    case "REQUEST_NOT_FOUND":
      return "İstenen satın alma talebi bulunamadı.";
    case "VENDOR_NOT_FOUND":
      return "Seçilen tedarikçi kaydı bulunamadı.";
    case "REQUEST_NOT_EDITABLE":
      return "Satın alma talebi mevcut durumunda düzenlenemez veya iptal edilemez.";
    case "REQUEST_NOT_EVALUABLE":
      return "Satın alma talebi mevcut durumunda deterministik kural değerlendirmesine uygun değil.";
    case "REQUEST_TERMINAL":
    case "REQUEST_NOT_SUBMITTABLE":
      return "Satın alma talebi mevcut durumunda onaya gönderilemez.";
    case "REQUEST_NOT_APPROVED":
      return "Bu iptal işlemi yalnızca onaylanmış (APPROVED) satın alma talepleri için uygulanabilir.";
    case "MISSING_FX_CONVERSION":
      return "Seçilen para birimi için geçerli döviz kuru dönüşümü bulunamadı.";
    case "BLOCKING_FINDINGS_PRESENT":
      return "Deterministik kural motorunda engelleyici (BLOCKING) bulgular bulunduğu için talep onaya gönderilemez.";
    case "AI_PRECHECK_GATE_FAILED":
      return "Politika ön kontrol kapısı (POL-AI-PRECHECK) koşulları karşılanmadığı için gönderim engellendi.";
    case "WORKFLOW_STATE_ERROR":
      return "Onay iş akışı durumu bu işlemle uyumlu değil. Verileri yenileyip tekrar deneyin.";
    case "FILE_TOO_LARGE":
      return "Dosya boyutu izin verilen azami sınırı (10 MiB) aşıyor.";
    case "EMPTY_FILE":
      return "Boş dosya yüklenemez.";
    case "UNSUPPORTED_FILE_TYPE":
      return "Yalnızca PDF, PNG ve JPEG dosya türleri desteklenmektedir.";
    case "INVALID_FILE_SIGNATURE":
      return "Dosya içeriği geçerli bir PDF, PNG veya JPEG imzasıyla eşleşmiyor.";
    case "MIME_EXTENSION_MISMATCH":
      return "Dosya uzantısı ile gerçek dosya içeriği birbiriyle uyuşmuyor.";
    case "INVALID_IMAGE_FORMAT":
    case "INVALID_IMAGE":
      return "Görsel dosyası okunamadı veya geçersiz biçimde.";
    case "IMAGE_DIMENSIONS_EXCEEDED":
    case "IMAGE_PIXELS_EXCEEDED":
      return "Görsel boyutları veya piksel sayısı izin verilen güvenlik sınırını aşıyor.";
    case "MAX_DOCUMENTS_EXCEEDED":
      return "Bu satın alma talebi için izin verilen azami aktif belge sınırına (10) ulaşıldı.";
    case "DUPLICATE_DOCUMENT_IN_REQUEST":
      return "Aynı içeriğe (SHA-256) sahip bir belge bu talebe zaten eklenmiş.";
    case "DOCUMENT_NOT_FOUND":
      return "İstenen belge kaydı bulunamadı.";
    case "DOCUMENT_INACTIVE":
      return "Pasifleştirilmiş bir belgenin üst verileri düzenlenemez.";
    case "DOCUMENT_FILE_MISSING":
      return "Belge dosyası depolama alanında bulunamadı.";
    case "INVALID_DOCUMENT_AMOUNT":
      return "Belge tutarı sıfırdan büyük geçerli bir ondalık sayı olmalıdır.";
    case "VENDOR_TAX_ID_EXISTS":
      return "Bu vergi kimlik numarası (VKN) ile kayıtlı bir tedarikçi zaten mevcut.";
    case "BUDGET_ALREADY_EXISTS":
      return "Seçilen departman, mali yıl, çeyrek ve kategori için bütçe kaydı zaten mevcut.";
    case "BUDGET_NOT_FOUND":
      return "İstenen departman bütçesi bulunamadı.";
    case "BUDGET_BELOW_COMMITTED":
      return "Tahsis edilen bütçe tutarı, ayrılmış ve harcanmış tutar toplamının altında olamaz.";
    case "INVALID_BUDGET_CURRENCY":
      return "Departman bütçeleri yalnızca temel para birimi (TRY) cinsinden tanımlanabilir.";
    case "INVALID_FX_PAIR":
      return "Kaynak ve hedef para birimleri birbirinden farklı olmalıdır.";
    case "DEPARTMENT_NOT_FOUND":
      return "Seçilen departman kaydı bulunamadı.";
    case "POLICY_RULE_NOT_FOUND":
      return "İstenen politika kuralı bulunamadı.";
    case "INVALID_PRECHECK_GATE_CONFIG":
      return "AI ön kontrol kapısı (AI_PRECHECK_GATE) yapılandırması geçersiz. Tutar negatif olmayan Decimal metin olmalı, gerekli belge türleri benzersiz ve boş olmamalı, 'enabled' anahtarı kullanılmamalıdır.";
    case "SYMLINK_FORBIDDEN":
      return "Depolama alanında sembolik bağlantı (symlink) tespit edildi ve güvenlik gereği engellendi.";
    case "INVALID_STORAGE_KEY":
      return "Depolama anahtarı geçersiz veya izin verilmeyen dosya yolu içeriyor.";
    case "AI_PROVIDER_DISABLED":
      return "AI analiz sağlayıcısı sistem yapılandırması nedeniyle şu an devre dışı.";
    case "AI_JOB_NOT_FOUND":
      return "İstenen AI analiz işi bulunamadı.";
    case "AI_ANALYSIS_NOT_FOUND":
      return "Bu belge için yayınlanmış güncel bir AI analizi henüz bulunmuyor.";
    case "AI_ANALYSIS_STALE":
      return "Bu belgenin önceki AI analizi belge güncellendiği veya pasifleştirildiği için geçerliliğini yitirdi.";
    case "AI_SUMMARY_NOT_FOUND":
      return "Bu satın alma talebi için yayınlanmış güncel bir AI özeti henüz bulunmuyor.";
    case "AI_SUMMARY_STALE":
      return "Bu talebin önceki AI özeti talep, belge veya değerlendirme değiştiği için geçerliliğini yitirdi.";
    case "ACTIVE_JOB_ALREADY_EXISTS":
      return "Bu hedef için halihazırda kuyrukta veya çalışan aktif bir AI analiz işi bulunuyor.";
    case "JOB_CANCEL_CONFLICT":
      return "AI analiz işinin durumu eşzamanlı olarak değişti; iptal işlemi uygulanamadı.";
    case "INVALID_JOB_STATE_TRANSITION":
      return "Bu AI analiz işi tamamlanmış veya sonlanmış durumda olduğu için bu işlem uygulanamaz.";
    case "EMPLOYEE_PROFILE_NOT_FOUND":
      return "İlgili çalışan için İK personel profili bulunamadı.";
    case "EMPLOYEE_PROFILE_EXISTS":
      return "Bu kullanıcı için zaten bir İK personel profili mevcut.";
    case "EMPLOYEE_NUMBER_EXISTS":
      return "Bu personel numarası başka bir çalışana atanmış.";
    case "ADMIN_HR_PROFILE_PROHIBITED":
      return "Sistem yöneticisi hesapları için operasyonel İK profili oluşturulamaz.";
    case "EMPLOYEE_TERMINATED":
      return "İşten ayrılmış çalışanlar için izin talebi gönderilemez.";
    case "INVALID_MANAGER":
    case "SELF_MANAGER_FORBIDDEN":
    case "MANAGER_HIERARCHY_CYCLE":
    case "MANAGER_HIERARCHY_DEPTH_EXCEEDED":
      return "Seçilen yönetici geçersiz veya döngüsel raporlama hiyerarşisi oluşturuyor.";
    case "INSUFFICIENT_LEAVE_BALANCE":
      return "Kullanılabilir izin bakiyesi bu işlem için yetersiz.";
    case "LEAVE_BALANCE_NOT_FOUND":
      return "Seçilen izin türü ve yıl için tanımlı izin bakiyesi bulunamadı.";
    case "LEAVE_DATE_OVERLAP":
      return "Seçilen tarih aralığı mevcut başka bir aktif veya onaylı izin talebiyle çakışıyor.";
    case "MAX_CONSECUTIVE_DAYS_EXCEEDED":
      return "Talep edilen iş günü sayısı bu izin türü için izin verilen ardışık gün sınırını aşıyor.";
    case "MIN_NOTICE_DAYS_NOT_MET":
      return "Bu izin türü için gereken asgari önceden bildirim süresi karşılanmıyor.";
    case "INVALID_LEAVE_TRANSITION":
      return "İzin talebi mevcut durumunda bu işleme uygun değil.";
    case "APPROVED_LEAVE_STARTED_HR_ONLY":
      return "Başlangıç tarihi gelmiş onaylı izinler yalnızca İnsan Kaynakları Uzmanı tarafından iptal edilebilir.";
    case "INACTIVE_LEAVE_TYPE":
    case "INVALID_WORK_CALENDAR":
    case "LEAVE_POLICY_OVERLAP":
    case "LEAVE_POLICY_CODE_EXISTS":
      return "Seçilen izin türü, takvim veya politika kuralı çakışıyor ya da aktif değil.";
    case "INSUFFICIENT_ROLE":
    case "SCOPE_FORBIDDEN":
      return "Bu işlem veya kayıt için yetkiniz bulunmuyor.";
    case "VERSION_CONFLICT":
      return "Kayıt başka bir işlem tarafından güncellendi. Lütfen sayfayı yenileyip tekrar deneyin.";
    case "IDEMPOTENCY_CONFLICT":
    case "IDEMPOTENCY_KEY_CONFLICT":
      return "Aynı işlem anahtarı farklı verilerle tekrar gönderildi.";
    case "VALIDATION_ERROR":
    case "INVALID_CONTENT_TYPE":
      return "Gönderilen form verileri doğrulama kurallarına uymuyor. Alanları kontrol edin.";
    case "RATE_LIMIT_EXCEEDED":
    case "AI_RATE_LIMIT_EXCEEDED":
      return retryAfterSeconds
        ? `Çok fazla istek gönderildi. Lütfen ${retryAfterSeconds} saniye sonra tekrar deneyin.`
        : "Çok fazla istek gönderildi. Lütfen kısa bir süre sonra tekrar deneyin.";
    default:
      break;
  }

  if (status === 0) {
    return "Sunucuya bağlanılamadı. Ağ bağlantınızı ve servis durumunu kontrol edin.";
  }
  if (status === 401) return "Oturum doğrulaması gerekli. Lütfen giriş yapın.";
  if (status === 403) return "Bu kaynağa erişim yetkiniz bulunmuyor.";
  if (status === 404) return "İstenen kayıt bulunamadı.";
  if (status === 409) return "İşlem çakışması oluştu. Verileri yenileyip tekrar deneyin.";
  if (status === 413) return "Gönderilen dosya boyutu izin verilen sınırı aşıyor.";
  if (status === 415) return "Desteklenmeyen dosya veya içerik türü gönderildi.";
  if (status === 422) return "Girdi doğrulama hatası oluştu. Alanları kontrol edin.";
  if (status === 429) return "İstek sınırı aşıldı. Lütfen biraz bekleyin.";
  if (status === 503) return "Hizmet geçici olarak kullanılamıyor veya yapılandırma nedeniyle devre dışı.";
  return "Sunucu tarafında beklenmeyen bir hata oluştu. Lütfen tekrar deneyin.";
}

// ---------------------------------------------------------------------------
// Strictly In-Memory Token Store (Zero localStorage / sessionStorage usage)
// ---------------------------------------------------------------------------

let inMemoryAccessToken: string | null = null;
let inFlightRefresh: Promise<TokenResponse> | null = null;
const sessionExpiredListeners = new Set<() => void>();

export function setAccessToken(token: string | null): void {
  inMemoryAccessToken = token;
}

export function getAccessToken(): string | null {
  return inMemoryAccessToken;
}

export function clearAccessToken(): void {
  inMemoryAccessToken = null;
}

export function onSessionExpired(listener: () => void): () => void {
  sessionExpiredListeners.add(listener);
  return () => {
    sessionExpiredListeners.delete(listener);
  };
}

function notifySessionExpired(): void {
  clearAccessToken();
  for (const listener of sessionExpiredListeners) {
    listener();
  }
}

export function readCsrfCookie(): string | null {
  if (typeof document === "undefined" || !document.cookie) {
    return null;
  }
  const parts = document.cookie.split(";");
  for (const part of parts) {
    const idx = part.indexOf("=");
    if (idx === -1) continue;
    const key = part.slice(0, idx).trim();
    if (key === "csrf_token") {
      const raw = part.slice(idx + 1).trim();
      return raw ? decodeURIComponent(raw) : null;
    }
  }
  return null;
}

export function generateCorrelationId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `cid-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

/** Generate a backend-compliant Idempotency-Key (`^[A-Za-z0-9_-]{8,64}$`). */
export function generateIdempotencyKey(prefix = "ui"): string {
  const safePrefix = prefix.replace(/[^A-Za-z0-9_-]/g, "").slice(0, 16) || "ui";
  const rand =
    typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
      ? crypto.randomUUID().replace(/-/g, "")
      : `${Date.now()}${Math.random().toString(36).slice(2, 14)}`;
  return `${safePrefix}_${rand}`.slice(0, 64);
}

async function parseErrorResponse(
  response: Response,
  fallbackCorrelationId: string
): Promise<ApiError> {
  const headerCorr = response.headers.get("X-Correlation-ID") ?? fallbackCorrelationId;
  const retryRaw = response.headers.get("Retry-After");
  const retryAfter = retryRaw ? Number.parseInt(retryRaw, 10) : null;

  let code = `HTTP_${response.status}`;
  let message = response.statusText || "Request failed";
  let correlationId: string | null = headerCorr;

  try {
    const contentType = response.headers.get("content-type") ?? "";
    if (contentType.includes("application/json")) {
      const body = (await response.json()) as Partial<ApiErrorEnvelope>;
      if (body && typeof body === "object" && body.error) {
        if (typeof body.error.code === "string" && body.error.code) {
          code = body.error.code;
        }
        if (typeof body.error.message === "string" && body.error.message) {
          message = body.error.message;
        }
        if (typeof body.error.correlation_id === "string" && body.error.correlation_id) {
          correlationId = body.error.correlation_id;
        }
      }
    }
  } catch {
    // Ignore non-JSON error bodies safely without leaking raw content
  }

  return new ApiError({
    status: response.status,
    code,
    message,
    correlationId,
    retryAfterSeconds: Number.isFinite(retryAfter) ? retryAfter : null,
  });
}

/**
 * Execute a single-flight session refresh via HttpOnly refresh cookie + X-CSRF-Token.
 * Multiple simultaneous callers await the same in-flight promise to avoid refresh reuse revocation.
 */
export function refreshAccessToken(): Promise<TokenResponse> {
  if (inFlightRefresh !== null) {
    return inFlightRefresh;
  }

  const refreshTask = (async (): Promise<TokenResponse> => {
    const correlationId = generateCorrelationId();
    const csrfToken = readCsrfCookie();
    const headers: Record<string, string> = {
      Accept: "application/json",
      "X-Correlation-ID": correlationId,
    };
    if (csrfToken) {
      headers["X-CSRF-Token"] = csrfToken;
    }

    let response: Response;
    try {
      response = await fetch(`${API_BASE_PATH}/auth/refresh`, {
        method: "POST",
        credentials: "include",
        headers,
      });
    } catch {
      notifySessionExpired();
      throw new ApiError({
        status: 0,
        code: "NETWORK_ERROR",
        message: "Network error during token refresh.",
        correlationId,
      });
    }

    if (!response.ok) {
      const err = await parseErrorResponse(response, correlationId);
      notifySessionExpired();
      throw err;
    }

    const tokenData = (await response.json()) as TokenResponse;
    setAccessToken(tokenData.access_token);
    return tokenData;
  })();

  inFlightRefresh = refreshTask.finally(() => {
    inFlightRefresh = null;
  });

  return inFlightRefresh;
}

export interface ApiRequestOptions {
  method?: "GET" | "POST" | "PATCH" | "PUT" | "DELETE";
  body?: unknown;
  query?: Record<string, string | number | boolean | null | undefined>;
  /** Include HttpOnly cookies and X-CSRF-Token (used for /auth/* cookie endpoints). */
  includeCredentials?: boolean;
  /** Attach X-CSRF-Token read from csrf_token cookie. */
  includeCsrf?: boolean;
  /** Optional Idempotency-Key header for idempotent backend mutations. */
  idempotencyKey?: string;
  /** Disable automatic single 401->refresh->retry flow (e.g. for /auth/login). */
  skipAuthRefresh?: boolean;
  /** Skip Authorization header (e.g. for /auth/login). */
  skipAuthHeader?: boolean;
  signal?: AbortSignal;
}

function buildUrl(
  path: string,
  query?: Record<string, string | number | boolean | null | undefined>
): string {
  const cleanPath = path.startsWith("/") ? path : `/${path}`;
  const full = `${API_BASE_PATH}${cleanPath}`;
  if (!query) return full;
  const params = new URLSearchParams();
  for (const [k, v] of Object.entries(query)) {
    if (v !== undefined && v !== null && v !== "") {
      params.set(k, String(v));
    }
  }
  const qs = params.toString();
  return qs ? `${full}?${qs}` : full;
}

export async function apiRequest<T>(
  path: string,
  options: ApiRequestOptions = {},
  _isRetry = false
): Promise<T> {
  const method = options.method ?? "GET";
  const correlationId = generateCorrelationId();
  const isFormData = typeof FormData !== "undefined" && options.body instanceof FormData;
  const headers: Record<string, string> = {
    Accept: "application/json",
    "X-Correlation-ID": correlationId,
  };

  // Never set Content-Type manually for FormData; browser must generate multipart boundary.
  if (options.body !== undefined && !isFormData) {
    headers["Content-Type"] = "application/json";
  }

  if (!options.skipAuthHeader) {
    const token = getAccessToken();
    if (token) {
      headers.Authorization = `Bearer ${token}`;
    }
  }

  if (options.includeCsrf) {
    const csrf = readCsrfCookie();
    if (csrf) {
      headers["X-CSRF-Token"] = csrf;
    }
  }

  if (options.idempotencyKey) {
    headers["Idempotency-Key"] = options.idempotencyKey;
  }

  let response: Response;
  try {
    response = await fetch(buildUrl(path, options.query), {
      method,
      headers,
      credentials: options.includeCredentials ? "include" : "same-origin",
      body:
        options.body === undefined
          ? undefined
          : isFormData
            ? (options.body as FormData)
            : JSON.stringify(options.body),
      signal: options.signal,
    });
  } catch {
    throw new ApiError({
      status: 0,
      code: "NETWORK_ERROR",
      message: "Network request failed.",
      correlationId,
    });
  }

  if (response.status === 401 && !options.skipAuthRefresh && !_isRetry) {
    // Single-flight refresh, then strictly ONE retry with the new in-memory access token
    await refreshAccessToken();
    return apiRequest<T>(path, options, true);
  }

  if (!response.ok) {
    throw await parseErrorResponse(response, correlationId);
  }

  if (response.status === 204) {
    return undefined as T;
  }

  return (await response.json()) as T;
}

export function sanitizeDownloadFilename(raw: string | null | undefined): string | null {
  if (!raw) return null;
  const cleaned = raw
    .replace(/\\/g, "/")
    .split("/")
    .pop()
    ?.replace(/[\r\n\t\0"<>|:*?]/g, "")
    .trim();
  if (!cleaned || cleaned === "." || cleaned === "..") {
    return null;
  }
  return cleaned.slice(0, 200);
}

export function parseContentDispositionFilename(header: string | null): string | null {
  if (!header) return null;
  // RFC 5987: filename*=UTF-8''encoded-name.pdf
  const utf8Match = /filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;]+)/i.exec(header);
  if (utf8Match?.[1]) {
    try {
      const decoded = decodeURIComponent(utf8Match[1].trim().replace(/^"(.*)"$/, "$1"));
      const safe = sanitizeDownloadFilename(decoded);
      if (safe) return safe;
    } catch {
      // Fall through to standard filename parameter
    }
  }
  const quotedMatch = /filename\s*=\s*"([^"]+)"/i.exec(header);
  if (quotedMatch?.[1]) {
    const safe = sanitizeDownloadFilename(quotedMatch[1]);
    if (safe) return safe;
  }
  const plainMatch = /filename\s*=\s*([^;\s]+)/i.exec(header);
  if (plainMatch?.[1]) {
    const safe = sanitizeDownloadFilename(plainMatch[1]);
    if (safe) return safe;
  }
  return null;
}

export interface DownloadedBlobResult {
  blob: Blob;
  filename: string;
  contentType: string;
}

export interface ApiDownloadOptions {
  fallbackFilename?: string;
  query?: Record<string, string | number | boolean | null | undefined>;
  signal?: AbortSignal;
}

/**
 * Download an authenticated binary file using in-memory Bearer token and single-flight
 * 401 refresh retry. Safely extracts filename from Content-Disposition or fallback DTO name.
 */
export async function apiDownloadBlob(
  path: string,
  options: ApiDownloadOptions = {},
  _isRetry = false
): Promise<DownloadedBlobResult> {
  const correlationId = generateCorrelationId();
  const headers: Record<string, string> = {
    "X-Correlation-ID": correlationId,
  };
  const token = getAccessToken();
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }

  let response: Response;
  try {
    response = await fetch(buildUrl(path, options.query), {
      method: "GET",
      headers,
      credentials: "same-origin",
      signal: options.signal,
    });
  } catch {
    throw new ApiError({
      status: 0,
      code: "NETWORK_ERROR",
      message: "Network request failed during download.",
      correlationId,
    });
  }

  if (response.status === 401 && !_isRetry) {
    await refreshAccessToken();
    return apiDownloadBlob(path, options, true);
  }

  if (!response.ok) {
    throw await parseErrorResponse(response, correlationId);
  }

  const blob = await response.blob();
  const headerName = parseContentDispositionFilename(response.headers.get("content-disposition"));
  const fallbackName = sanitizeDownloadFilename(options.fallbackFilename);
  const filename = headerName ?? fallbackName ?? "document";
  const contentType = response.headers.get("content-type") ?? blob.type ?? "application/octet-stream";

  return { blob, filename, contentType };
}

/** Trigger browser download for a Blob and guarantee URL.revokeObjectURL cleanup. */
export function triggerBrowserBlobDownload(blob: Blob, filename: string): void {
  const safeFilename = sanitizeDownloadFilename(filename) ?? "document";
  const objectUrl = URL.createObjectURL(blob);
  const link = document.createElement("a");
  try {
    link.href = objectUrl;
    link.download = safeFilename;
    link.rel = "noopener noreferrer";
    link.style.display = "none";
    document.body.appendChild(link);
    link.click();
  } finally {
    if (link.parentNode) {
      link.parentNode.removeChild(link);
    }
    URL.revokeObjectURL(objectUrl);
  }
}
