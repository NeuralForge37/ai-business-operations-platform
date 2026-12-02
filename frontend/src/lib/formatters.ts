/** Shared Turkish corporate display formatters for dates, currency amounts, roles, and statuses. */

import type { BadgeTone } from "../components/ui/Feedback";
import type {
  AccrualMode,
  AIJobDeduplicatedBy,
  AIJobStatus,
  AIJobType,
  ApprovalDecisionType,
  ApprovalStepStatus,
  AuditActorType,
  AuditEventCategory,
  BudgetReservationStatus,
  DetectedLanguage,
  DiscrepancyDataSource,
  DiscrepancySeverity,
  DocumentClassification,
  DocumentMetadataSource,
  DocumentType,
  EmploymentStatus,
  ExtractionReviewStatus,
  FindingDataSource,
  FindingSeverity,
  LeaveApprovalEventType,
  LeaveBalanceLedgerEntryType,
  LeaveDecisionAction,
  LeaveRequestStatus,
  PolicyRuleType,
  PurchaseRequestStatus,
  RiskLevel,
  Role,
  TaskEventType,
  TaskPriority,
  TaskResolutionCode,
  TaskSourceDomain,
  TaskStatus,
  TaskType,
  VendorStatus,
} from "../types/api";
import { ROLE_LABELS_TR } from "./navigation";

export function formatDateTimeTr(iso: string | null | undefined): string {
  if (!iso) return "—";
  try {
    return new Intl.DateTimeFormat("tr-TR", {
      dateStyle: "short",
      timeStyle: "short",
    }).format(new Date(iso));
  } catch {
    return iso;
  }
}

export function formatDateTr(iso: string | null | undefined): string {
  if (!iso) return "—";
  try {
    return new Intl.DateTimeFormat("tr-TR", {
      dateStyle: "medium",
    }).format(new Date(iso));
  } catch {
    return iso;
  }
}

export function formatMoneyTr(amount: string | null | undefined, currency = "TRY"): string {
  if (amount === null || amount === undefined || amount === "") return "—";
  const num = Number(amount);
  if (!Number.isFinite(num)) return `${amount} ${currency}`;
  try {
    return new Intl.NumberFormat("tr-TR", {
      style: "currency",
      currency,
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    }).format(num);
  } catch {
    return `${num.toLocaleString("tr-TR", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ${currency}`;
  }
}

export function shortUuid(id: string | null | undefined): string {
  if (!id) return "—";
  return id.length > 12 ? `${id.slice(0, 8)}…` : id;
}

export function formatRoleLabel(role: string | null | undefined): string {
  if (!role) return "—";
  return ROLE_LABELS_TR[role as Role] ?? role;
}

export const TASK_STATUS_LABEL: Record<TaskStatus, string> = {
  OPEN: "Açık",
  IN_PROGRESS: "İşlemde",
  BLOCKED: "Engelli",
  COMPLETED: "Tamamlandı",
  CANCELLED: "İptal Edildi",
};

export const TASK_STATUS_TONE: Record<TaskStatus, BadgeTone> = {
  OPEN: "info",
  IN_PROGRESS: "warning",
  BLOCKED: "danger",
  COMPLETED: "success",
  CANCELLED: "neutral",
};

export const TASK_PRIORITY_LABEL: Record<TaskPriority, string> = {
  LOW: "Düşük",
  NORMAL: "Normal",
  HIGH: "Yüksek",
  URGENT: "Acil",
};

export const TASK_PRIORITY_TONE: Record<TaskPriority, BadgeTone> = {
  LOW: "neutral",
  NORMAL: "info",
  HIGH: "warning",
  URGENT: "danger",
};

export const TASK_TYPE_LABEL: Record<TaskType, string> = {
  OPERATIONAL_TASK: "Operasyonel Görev",
  PROCUREMENT_APPROVAL: "Satın Alma Onayı",
  LEAVE_APPROVAL: "İzin Onayı",
};

export const TASK_DOMAIN_LABEL: Record<TaskSourceDomain, string> = {
  OPERATIONS: "Operasyon",
  PROCUREMENT: "Satın Alma",
  HR: "İnsan Kaynakları",
};

export const TASK_RESOLUTION_LABEL: Record<TaskResolutionCode, string> = {
  APPROVED: "Onaylandı",
  REJECTED: "Reddedildi",
  REVISION_REQUESTED: "Revizyon İstendi",
  CANCELLED_BY_REQUESTER: "Talep Sahibi İptal Etti",
  INVALIDATED: "Geçersiz Kılındı",
  MANUAL_COMPLETED: "Manuel Tamamlandı",
  MANUAL_CANCELLED: "Manuel İptal Edildi",
};

export const TASK_EVENT_LABEL: Record<TaskEventType, string> = {
  TASK_CREATED: "Görev Oluşturuldu",
  STATUS_CHANGED: "Durum Güncellendi",
  ASSIGNED: "Atama Güncellendi",
  HANDED_OFF: "Departmana Devredildi",
  PRIORITY_CHANGED: "Öncelik Değiştirildi",
  DUE_DATE_CHANGED: "Son Tarih Değiştirildi",
  SYNCED_FROM_APPROVAL: "Onay Akışından Senkronize Edildi",
  COMPLETED: "Tamamlandı",
  CANCELLED: "İptal Edildi",
};

export const RISK_LEVEL_LABEL: Record<RiskLevel, string> = {
  LOW: "Düşük Risk",
  MEDIUM: "Orta Risk",
  HIGH: "Yüksek Risk",
  CRITICAL: "Kritik Risk",
};

export const RISK_LEVEL_TONE: Record<RiskLevel, BadgeTone> = {
  LOW: "success",
  MEDIUM: "info",
  HIGH: "warning",
  CRITICAL: "danger",
};

export const APPROVAL_DECISION_LABEL: Record<ApprovalDecisionType, string> = {
  APPROVE: "Onayla",
  REJECT: "Reddet",
  REQUEST_REVISION: "Revizyon İste",
};

export const APPROVAL_STEP_STATUS_LABEL: Record<ApprovalStepStatus, string> = {
  WAITING: "Sırada",
  PENDING: "Onay Bekliyor",
  APPROVED: "Onaylandı",
  REJECTED: "Reddedildi",
  REVISION_REQUESTED: "Revizyon İstendi",
  INVALIDATED: "Geçersiz",
  CANCELLED: "İptal Edildi",
};

export const APPROVAL_STEP_STATUS_TONE: Record<ApprovalStepStatus, BadgeTone> = {
  WAITING: "neutral",
  PENDING: "warning",
  APPROVED: "success",
  REJECTED: "danger",
  REVISION_REQUESTED: "warning",
  INVALIDATED: "neutral",
  CANCELLED: "neutral",
};

export const BUDGET_RESERVATION_LABEL: Record<BudgetReservationStatus, string> = {
  NONE: "Rezervasyon Yok",
  COMMITTED: "Bütçe Ayrıldı",
  RELEASED: "Serbest Bırakıldı",
};

export const EMPLOYMENT_STATUS_LABEL: Record<EmploymentStatus, string> = {
  ACTIVE: "Aktif",
  ON_LEAVE: "İzinde",
  SUSPENDED: "Askıda",
  TERMINATED: "Ayrılmış",
};

export const EMPLOYMENT_STATUS_TONE: Record<EmploymentStatus, BadgeTone> = {
  ACTIVE: "success",
  ON_LEAVE: "info",
  SUSPENDED: "warning",
  TERMINATED: "danger",
};

export const LEAVE_STATUS_LABEL: Record<LeaveRequestStatus, string> = {
  DRAFT: "Taslak",
  PENDING_MANAGER: "Yönetici Onayında",
  PENDING_HR: "İK Onayında",
  NEEDS_REVISION: "Revizyon Gerekli",
  APPROVED: "Onaylandı",
  REJECTED: "Reddedildi",
  CANCELLED: "İptal Edildi",
};

export const LEAVE_STATUS_TONE: Record<LeaveRequestStatus, BadgeTone> = {
  DRAFT: "neutral",
  PENDING_MANAGER: "warning",
  PENDING_HR: "info",
  NEEDS_REVISION: "warning",
  APPROVED: "success",
  REJECTED: "danger",
  CANCELLED: "neutral",
};

export const LEAVE_EVENT_LABEL: Record<LeaveApprovalEventType, string> = {
  CREATED: "Taslak Oluşturuldu",
  SUBMITTED: "Onaya Gönderildi",
  MANAGER_APPROVED: "Yönetici Onayladı",
  HR_APPROVED: "İK Onayladı",
  REVISION_REQUESTED: "Revizyon İstendi",
  REJECTED: "Reddedildi",
  CANCELLED: "İptal Edildi",
};

export const LEAVE_LEDGER_LABEL: Record<LeaveBalanceLedgerEntryType, string> = {
  ACCRUAL_GRANT: "Dönem Tahakkuku",
  CARRYOVER_IN: "Devir Girişi",
  HR_ADJUSTMENT: "İK Düzeltmesi",
  RESERVE_PENDING: "Bekleyen Rezervasyon",
  COMMIT_USED: "Kullanıma Dönüşüm",
  RELEASE_PENDING: "Rezervasyon İadesi",
  REFUND_USED: "Kullanım İadesi",
};

export const LEAVE_DECISION_LABEL: Record<LeaveDecisionAction, string> = {
  APPROVE: "Onayla",
  REJECT: "Reddet",
  REQUEST_REVISION: "Revizyon İste",
};

export const ACCRUAL_MODE_LABEL: Record<AccrualMode, string> = {
  ANNUAL_GRANT: "Yıllık Toplu Hak Ediş",
  MONTHLY_PRORATA: "Aylık Oransal (Prorata)",
};

export const WEEKDAY_LABEL_TR: Record<number, string> = {
  0: "Pzt",
  1: "Sal",
  2: "Çar",
  3: "Per",
  4: "Cum",
  5: "Cmt",
  6: "Paz",
};

export function formatWeekendDaysTr(days: number[]): string {
  if (!days.length) return "Yok";
  return days.map((d) => WEEKDAY_LABEL_TR[d] ?? String(d)).join(", ");
}

export const PURCHASE_STATUS_LABEL: Record<PurchaseRequestStatus, string> = {
  DRAFT: "Taslak",
  SUBMITTED: "Gönderildi",
  ANALYZING: "Analiz Ediliyor",
  IN_REVIEW: "Onay Sürecinde",
  NEEDS_REVISION: "Revizyon Gerekli",
  APPROVED: "Onaylandı",
  REJECTED: "Reddedildi",
  CANCELLED: "İptal Edildi",
};

export const PURCHASE_STATUS_TONE: Record<PurchaseRequestStatus, BadgeTone> = {
  DRAFT: "neutral",
  SUBMITTED: "info",
  ANALYZING: "info",
  IN_REVIEW: "warning",
  NEEDS_REVISION: "warning",
  APPROVED: "success",
  REJECTED: "danger",
  CANCELLED: "neutral",
};

export const VENDOR_STATUS_LABEL: Record<VendorStatus, string> = {
  APPROVED: "Onaylı",
  UNVERIFIED: "Doğrulanmamış",
  BLOCKED: "Engelli",
};

export const VENDOR_STATUS_TONE: Record<VendorStatus, BadgeTone> = {
  APPROVED: "success",
  UNVERIFIED: "warning",
  BLOCKED: "danger",
};

export const DOCUMENT_TYPE_LABEL: Record<DocumentType, string> = {
  QUOTE: "Teklif",
  INVOICE: "Fatura",
  SPEC: "Teknik Şartname",
  CONTRACT: "Sözleşme",
  OTHER: "Diğer",
};

export const DOCUMENT_METADATA_SOURCE_LABEL: Record<DocumentMetadataSource, string> = {
  USER_DECLARED: "Kullanıcı Beyanı",
  AI_EXTRACTED: "AI Çıkarımı",
  HUMAN_VERIFIED: "İnsan Doğrulamalı",
};

export function formatFileSizeTr(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return "—";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export const FINDING_SEVERITY_LABEL: Record<FindingSeverity, string> = {
  INFO: "Bilgi",
  WARNING: "Uyarı",
  HIGH: "Yüksek",
  BLOCKING: "Engelleyici",
};

export const FINDING_SEVERITY_TONE: Record<FindingSeverity, BadgeTone> = {
  INFO: "info",
  WARNING: "warning",
  HIGH: "warning",
  BLOCKING: "danger",
};

export const FINDING_DATA_SOURCE_LABEL: Record<FindingDataSource, string> = {
  SYSTEM_RECORD: "Sistem Kaydı",
  COMPUTED: "Hesaplanan",
  USER_DECLARED: "Kullanıcı Beyanı",
};

export const AI_JOB_TYPE_LABEL: Record<AIJobType, string> = {
  DOCUMENT_ANALYSIS: "Belge AI Analizi",
  REQUEST_SUMMARY: "Talep AI Yönetici Özeti",
};

export const AI_JOB_STATUS_LABEL: Record<AIJobStatus, string> = {
  QUEUED: "Kuyrukta",
  EXTRACTING_TEXT: "Metin Çıkarılıyor",
  RUNNING_AI: "AI Çalışıyor",
  VALIDATING: "Doğrulanıyor",
  COMPLETED: "Tamamlandı",
  STALE: "Güncelliğini Yitirdi (Bayat)",
  FAILED: "Başarısız",
  CANCELLED: "İptal Edildi",
  TIMED_OUT: "Zaman Aşımı",
};

export const AI_JOB_STATUS_TONE: Record<AIJobStatus, BadgeTone> = {
  QUEUED: "info",
  EXTRACTING_TEXT: "warning",
  RUNNING_AI: "warning",
  VALIDATING: "warning",
  COMPLETED: "success",
  STALE: "neutral",
  FAILED: "danger",
  CANCELLED: "neutral",
  TIMED_OUT: "danger",
};

export function isAiJobActive(status: AIJobStatus): boolean {
  return (
    status === "QUEUED" ||
    status === "EXTRACTING_TEXT" ||
    status === "RUNNING_AI" ||
    status === "VALIDATING"
  );
}

export const AI_DEDUP_LABEL: Record<AIJobDeduplicatedBy, string> = {
  NONE: "Yeni iş kuyruğa alındı",
  IDEMPOTENCY_KEY: "Aynı işlem anahtarıyla mevcut iş döndürüldü",
  ACTIVE_JOB: "Aynı hedef için zaten aktif olan iş döndürüldü",
};

export const DOC_CLASSIFICATION_LABEL: Record<DocumentClassification, string> = {
  QUOTE: "Teklif",
  INVOICE: "Fatura",
  PROFORMA: "Proforma",
  UNKNOWN: "Bilinmiyor",
};

export const DETECTED_LANGUAGE_LABEL: Record<DetectedLanguage, string> = {
  tr: "Türkçe",
  en: "İngilizce",
  mixed: "Karma (TR/EN)",
  unknown: "Belirlenemedi",
};

export const DISCREPANCY_SEVERITY_LABEL: Record<DiscrepancySeverity, string> = {
  INFO: "Bilgi",
  WARNING: "Uyarı",
  HIGH: "Yüksek Önem",
};

export const DISCREPANCY_SEVERITY_TONE: Record<DiscrepancySeverity, BadgeTone> = {
  INFO: "info",
  WARNING: "warning",
  HIGH: "danger",
};

export const DISCREPANCY_SOURCE_LABEL: Record<DiscrepancyDataSource, string> = {
  AI_EXTRACTED_VS_DOC_META: "AI Çıkarımı vs. Belge Üst Verisi",
  AI_INTERNAL_MATH: "İç Matematik Kontrolü",
  AI_SECURITY_SIGNAL: "Güvenlik Sinyali",
};

export const EXTRACTION_REVIEW_STATUS_LABEL: Record<ExtractionReviewStatus, string> = {
  UNVERIFIED: "İnsan Doğrulaması Bekliyor",
  HUMAN_CONFIRMED: "İnsan Tarafından Doğrulandı",
  HUMAN_CORRECTED: "İnsan Tarafından Düzeltildi",
  HUMAN_REJECTED: "İnsan İncelemesinde Reddedildi",
};

export const EXTRACTION_REVIEW_STATUS_TONE: Record<ExtractionReviewStatus, BadgeTone> = {
  UNVERIFIED: "warning",
  HUMAN_CONFIRMED: "success",
  HUMAN_CORRECTED: "info",
  HUMAN_REJECTED: "danger",
};

export const AI_REVIEW_REASON_LABEL: Record<string, string> = {
  UNVERIFIED_AI_EXTRACTION: "İnsan doğrulaması yapılmamış AI çıkarımı",
  HUMAN_REVIEW_REJECTED: "Önceki insan incelemesinde reddedildi",
  PROMPT_INJECTION_SIGNAL: "Prompt-injection güvenlik sinyali tespit edildi",
  HIGH_SEVERITY_DISCREPANCY: "Yüksek önemde uyuşmazlık mevcut",
  DISCREPANCIES_PRESENT: "Belge üst verileriyle uyuşmazlık tespit edildi",
  LOW_OVERALL_CONFIDENCE: "Genel güven skoru eşik değerin (%80) altında",
};

export function formatConfidencePercentTr(decimalStr: string | null | undefined): string {
  if (!decimalStr) return "—";
  const num = Number(decimalStr);
  if (!Number.isFinite(num)) return decimalStr;
  return `%${(num * 100).toFixed(1)}`;
}

// ---------------------------------------------------------------------------
// Phase 2 / Paket 3D-4 Audit & Policy Rule Formatters
// ---------------------------------------------------------------------------

export const AUDIT_CATEGORY_LABEL: Record<AuditEventCategory, string> = {
  AUTH_SECURITY: "Kimlik Doğrulama ve Güvenlik",
  IDENTITY_ADMIN: "Kimlik ve Sistem Yönetimi",
  BUSINESS_OPERATIONS: "İş Operasyonları",
};

export const AUDIT_CATEGORY_TONE: Record<AuditEventCategory, BadgeTone> = {
  AUTH_SECURITY: "warning",
  IDENTITY_ADMIN: "info",
  BUSINESS_OPERATIONS: "neutral",
};

export const AUDIT_ACTOR_TYPE_LABEL: Record<AuditActorType, string> = {
  USER: "Kullanıcı",
  SYSTEM: "Sistem",
};

export const POLICY_RULE_TYPE_LABEL: Record<PolicyRuleType, string> = {
  QUOTE_THRESHOLDS: "Teklif Sayısı Eşikleri",
  BUDGET_WARNING: "Düşük Bütçe Uyarı Eşiği",
  SPLIT_PURCHASE: "Bölünmüş Alım Tespiti",
  FX_STALENESS: "Döviz Kuru Geçerlilik Süresi",
  APPROVAL_THRESHOLDS: "Onay Zinciri Eşikleri",
  AI_PRECHECK_GATE: "AI Belge Ön Kontrol Kapısı",
};

export const POLICY_RULE_TYPE_TONE: Record<PolicyRuleType, BadgeTone> = {
  QUOTE_THRESHOLDS: "info",
  BUDGET_WARNING: "warning",
  SPLIT_PURCHASE: "warning",
  FX_STALENESS: "neutral",
  APPROVAL_THRESHOLDS: "info",
  AI_PRECHECK_GATE: "danger",
};

export function truncateHash(
  hash: string | null | undefined,
  head = 10,
  tail = 8
): string {
  if (!hash) return "—";
  if (hash.length <= head + tail + 3) return hash;
  return `${hash.slice(0, head)}…${hash.slice(-tail)}`;
}
