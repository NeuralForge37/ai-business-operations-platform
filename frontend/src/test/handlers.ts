import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import type {
  AIJobPublicRead,
  AuditLogRead,
  AuditVerifyResponse,
  BudgetRead,
  DepartmentRead,
  DocumentAIAnalysisView,
  DocumentRead,
  FXRateRead,
  LeaveBalanceRead,
  NotificationRead,
  OperationalTaskEventRead,
  OperationalTaskRead,
  PendingApprovalItemRead,
  PolicyRuleRead,
  PurchaseRequestRead,
  RequestAISummaryView,
  RequestApprovalHistoryRead,
  Role,
  RuleEvaluationRead,
  StorageReconciliationReport,
  UserMeResponse,
  UserRead,
  VendorRead,
} from "../types/api";

export function makeUser(role: Role, overrides: Partial<UserMeResponse> = {}): UserMeResponse {
  return {
    id: `user-${role}`,
    email: `${role}@company.local`,
    full_name: `Test ${role}`,
    role,
    department_id: "dept-ops-1",
    is_active: true,
    ...overrides,
  };
}

export const SAMPLE_DEPARTMENTS: DepartmentRead[] = [
  { id: "dept-ops-1", code: "OPS", name: "Operasyon", cost_center: "CC-100", is_active: true },
  { id: "dept-fin-2", code: "FIN", name: "Finans", cost_center: "CC-200", is_active: true },
];

export const SAMPLE_USERS: UserRead[] = [
  makeUser("employee", { id: "user-employee", full_name: "Ayşe Çalışan" }),
  makeUser("department_manager", { id: "user-department_manager", full_name: "Mehmet Yönetici" }),
  makeUser("procurement_officer", { id: "user-procurement_officer", full_name: "Zeynep SatınAlma" }),
  makeUser("finance_officer", { id: "user-finance_officer", full_name: "Can Finans" }),
];

export const SAMPLE_NOTIFICATIONS: NotificationRead[] = [
  {
    id: "notif-1",
    recipient_user_id: "user-employee",
    source_domain: "OPERATIONAL_TASK",
    request_id: null,
    event_id: null,
    task_id: "task-1",
    task_event_id: "task-ev-1",
    notification_type: "TASK_ASSIGNED",
    title: "Yeni Görev Atandı",
    body_safe: "Operasyon kontrol listesi size atandı.",
    is_read: false,
    read_at: null,
    created_at: "2026-06-01T09:00:00Z",
  },
  {
    id: "notif-2",
    recipient_user_id: "user-employee",
    source_domain: "HR_LEAVE",
    request_id: null,
    event_id: null,
    task_id: null,
    task_event_id: null,
    notification_type: "LEAVE_SUBMITTED",
    title: "İzin Talebi Güncellendi",
    body_safe: "Yıllık izin talebiniz onay sürecinde.",
    is_read: true,
    read_at: "2026-06-01T09:30:00Z",
    created_at: "2026-06-01T08:30:00Z",
  },
];

export const SAMPLE_TASKS: OperationalTaskRead[] = [
  {
    id: "task-1",
    task_type: "OPERATIONAL_TASK",
    source_domain: "OPERATIONS",
    source_entity_type: null,
    source_entity_id: null,
    approval_step_id: null,
    purchase_request_id: null,
    leave_request_id: null,
    title: "Aylık envanter doğrulaması",
    description: "Depo sayım kontrolü ve tutanak hazırlanması",
    status: "OPEN",
    resolution_code: null,
    priority: "HIGH",
    origin_department_id: "dept-ops-1",
    assigned_department_id: "dept-ops-1",
    assigned_user_id: "user-employee",
    assigned_role: "employee",
    created_by_user_id: "user-department_manager",
    completed_by_user_id: null,
    due_at: "2026-06-15T15:00:00Z",
    completed_at: null,
    version: 1,
    is_overdue: false,
    is_system_managed: false,
    created_at: "2026-06-01T08:00:00Z",
    updated_at: "2026-06-01T08:00:00Z",
  },
  {
    id: "task-proj-1",
    task_type: "PROCUREMENT_APPROVAL",
    source_domain: "PROCUREMENT",
    source_entity_type: "approval_step",
    source_entity_id: "step-1",
    approval_step_id: "step-1",
    purchase_request_id: "req-1",
    leave_request_id: null,
    title: "Approval required: PR-2026-0001 (Step 1)",
    description: "Sunucu yenileme alımı",
    status: "OPEN",
    resolution_code: null,
    priority: "NORMAL",
    origin_department_id: "dept-ops-1",
    assigned_department_id: "dept-ops-1",
    assigned_user_id: null,
    assigned_role: "department_manager",
    created_by_user_id: "user-employee",
    completed_by_user_id: null,
    due_at: null,
    completed_at: null,
    version: 1,
    is_overdue: false,
    is_system_managed: true,
    created_at: "2026-06-02T09:00:00Z",
    updated_at: "2026-06-02T09:00:00Z",
  },
];

export const SAMPLE_TASK_EVENTS: OperationalTaskEventRead[] = [
  {
    id: "tev-1",
    task_id: "task-1",
    event_type: "TASK_CREATED",
    from_status: null,
    to_status: "OPEN",
    from_department_id: null,
    to_department_id: "dept-ops-1",
    from_user_id: null,
    to_user_id: "user-employee",
    actor_id: "user-department_manager",
    actor_role: "department_manager",
    audit_log_id: "audit-log-11111111",
    source_approval_event_id: null,
    note_safe: "İlk görev oluşturuldu.",
    metadata: {},
    created_at: "2026-06-01T08:00:00Z",
  },
];

export const SAMPLE_PENDING_APPROVALS: PendingApprovalItemRead[] = [
  {
    step_id: "step-1",
    workflow_id: "wf-1",
    cycle_no: 1,
    step_order: 1,
    total_steps: 2,
    required_role: "department_manager",
    is_final_step: false,
    activated_at: "2026-06-02T09:00:00Z",
    request_id: "req-1",
    request_number: "PR-2026-0001",
    title: "Sunucu yenileme alımı",
    category: "IT_HARDWARE",
    currency: "TRY",
    declared_amount: "85000.00",
    base_currency_amount: "85000.00",
    department_id: "dept-ops-1",
    requester_id: "user-employee",
    risk_level: "MEDIUM",
    risk_score: 42,
    current_request_version: 3,
  },
];

export const SAMPLE_PURCHASE_REQUEST: PurchaseRequestRead = {
  id: "req-1",
  request_number: "PR-2026-0001",
  requester_id: "user-employee",
  department_id: "dept-ops-1",
  vendor_id: null,
  vendor_name_input: "Anadolu BT Tedarik A.Ş.",
  title: "Sunucu yenileme alımı",
  description: "Üretim kümesi için 2 adet raf tipi sunucu ve bakım paketi temini.",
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
  version: 3,
  submitted_at: "2026-06-02T08:55:00Z",
  finalized_at: null,
  created_at: "2026-06-01T14:00:00Z",
  updated_at: "2026-06-02T08:55:00Z",
  items: [
    {
      id: "item-1",
      sort_order: 1,
      description: "2U Raf Sunucu (64GB RAM)",
      quantity: "2.00",
      unit: "adet",
      unit_price: "35416.67",
      tax_rate: "0.2000",
      line_subtotal: "70833.33",
      line_tax: "14166.67",
      line_total: "85000.00",
    },
  ],
};

export const SAMPLE_VENDORS: VendorRead[] = [
  {
    id: "vend-1",
    name: "Anadolu BT Tedarik A.Ş.",
    tax_id: "1234567890",
    status: "APPROVED",
    default_currency: "TRY",
    notes: "Onaylı donanım tedarikçisi",
    created_by: "user-procurement_officer",
    created_at: "2026-01-10T08:00:00Z",
    updated_at: "2026-01-10T08:00:00Z",
  },
  {
    id: "vend-2",
    name: "Marmara Ofis Çözümleri Ltd.",
    tax_id: "9876543210",
    status: "UNVERIFIED",
    default_currency: "TRY",
    notes: null,
    created_by: "user-procurement_officer",
    created_at: "2026-02-01T08:00:00Z",
    updated_at: "2026-02-01T08:00:00Z",
  },
];

export const SAMPLE_DOCUMENTS: DocumentRead[] = [
  {
    id: "doc-1",
    request_id: "req-draft-1",
    uploaded_by: "user-employee",
    doc_type: "QUOTE",
    metadata_source: "USER_DECLARED",
    original_filename_sanitized: "anadolu_teklif_2026.pdf",
    mime_type_verified: "application/pdf",
    size_bytes: 245760,
    sha256_hash: "a".repeat(64),
    page_count: 2,
    image_width: null,
    image_height: null,
    document_number: "QT-2026-101",
    vendor_tax_id_declared: "1234567890",
    document_amount: "48000.00",
    document_currency: "TRY",
    document_date: "2026-06-01",
    valid_until: "2026-07-01",
    is_active: true,
    uploaded_at: "2026-06-01T14:10:00Z",
  },
];

export const SAMPLE_BUDGETS: BudgetRead[] = [
  {
    id: "bgt-1",
    department_id: "dept-ops-1",
    fiscal_year: 2026,
    fiscal_quarter: 2,
    category: "IT_HARDWARE",
    currency: "TRY",
    allocated_amount: "500000.00",
    committed_amount: "85000.00",
    spent_amount: "115000.00",
    available_amount: "300000.00",
    version: 2,
    created_at: "2026-04-01T08:00:00Z",
    updated_at: "2026-05-15T10:00:00Z",
  },
];

export const SAMPLE_FX_RATES: FXRateRead[] = [
  {
    id: "fx-1",
    from_currency: "USD",
    to_currency: "TRY",
    rate: "38.450000",
    effective_date: "2026-06-01",
    source: "TCMB",
    created_by: "user-finance_officer",
    created_at: "2026-06-01T08:00:00Z",
  },
];

export const SAMPLE_AI_JOBS: AIJobPublicRead[] = [
  {
    id: "job-1",
    job_type: "DOCUMENT_ANALYSIS",
    request_id: "req-draft-1",
    document_id: "doc-1",
    status: "COMPLETED",
    provider_name: "mock",
    model_name: "mock-deterministic-v1",
    prompt_version: "v1",
    attempt_count: 1,
    max_attempts: 3,
    next_retry_at: null,
    cancel_requested: false,
    error_code: null,
    error_detail_safe: null,
    requested_by: "user-employee",
    started_at: "2026-06-01T14:11:00Z",
    completed_at: "2026-06-01T14:11:05Z",
    created_at: "2026-06-01T14:10:55Z",
    updated_at: "2026-06-01T14:11:05Z",
  },
  {
    id: "job-2",
    job_type: "REQUEST_SUMMARY",
    request_id: "req-draft-1",
    document_id: null,
    status: "QUEUED",
    provider_name: "mock",
    model_name: "mock-deterministic-v1",
    prompt_version: "v1",
    attempt_count: 0,
    max_attempts: 3,
    next_retry_at: null,
    cancel_requested: false,
    error_code: null,
    error_detail_safe: null,
    requested_by: "user-employee",
    started_at: null,
    completed_at: null,
    created_at: "2026-06-01T14:12:00Z",
    updated_at: "2026-06-01T14:12:00Z",
  },
];

export const SAMPLE_DOCUMENT_AI_ANALYSIS: DocumentAIAnalysisView = {
  id: "ana-1",
  job_id: "job-1",
  document_id: "doc-1",
  request_id: "req-draft-1",
  document_sha256: "a".repeat(64),
  document_metadata_version: 1,
  analysis_seq: 1,
  is_current: true,
  provider_name: "mock",
  model_name: "mock-deterministic-v1",
  prompt_version: "v1",
  schema_version: "1.0",
  detected_language: "tr",
  document_classification: "QUOTE",
  overall_confidence: "0.7400",
  extracted_fields: {
    supplier_name: {
      raw_value: "Anadolu BT Tedarik A.Ş.",
      normalized_value: "Anadolu BT Tedarik A.Ş.",
      evidence_quote: "Tedarikçi: Anadolu BT Tedarik A.Ş.",
      evidence_page: 1,
      evidence_verified_in_source: true,
      is_reliable: true,
    },
    grand_total: {
      raw_value: "49.500,00 TL",
      normalized_decimal: "49500.00",
      evidence_quote: "Genel Toplam: 49.500,00 TL",
      evidence_page: 2,
      evidence_verified_in_source: true,
      is_reliable: true,
    },
  },
  normalized_totals: {
    currency: "TRY",
    subtotal: "41250.00",
    vat_amount: "8250.00",
    grand_total: "49500.00",
    recomputed_grand_total: "49500.00",
  },
  prompt_injection_flagged: true,
  discrepancies: [
    {
      id: "disc-1",
      analysis_id: "ana-1",
      request_id: "req-draft-1",
      document_id: "doc-1",
      discrepancy_code: "AMOUNT_MISMATCH",
      severity: "HIGH",
      field_path: "grand_total",
      user_declared_value: "48000.00",
      ai_extracted_value: "49500.00",
      evidence_quote: "Genel Toplam: 49.500,00 TL",
      evidence_page: 2,
      ai_confidence: "0.9200",
      data_source: "AI_EXTRACTED_VS_DOC_META",
      detail: "Belgede çıkarılan genel toplam ile kullanıcı beyanı arasında 1500.00 TRY fark var.",
      created_at: "2026-06-01T14:11:05Z",
    },
  ],
  human_review_status: "UNVERIFIED",
  human_verified: false,
  needs_human_review: true,
  review_reasons: [
    "UNVERIFIED_AI_EXTRACTION",
    "PROMPT_INJECTION_SIGNAL",
    "HIGH_SEVERITY_DISCREPANCY",
    "LOW_OVERALL_CONFIDENCE",
  ],
  advisory_only: true,
  advisory_disclaimer:
    "Bu AI belge cikarimi insan tarafindan dogrulanmamistir; yalnizca danisma amaclidir.",
  created_at: "2026-06-01T14:11:05Z",
};

export const SAMPLE_REQUEST_AI_SUMMARY: RequestAISummaryView = {
  id: "sum-1",
  job_id: "job-2",
  request_id: "req-draft-1",
  request_version_at_run: 1,
  rule_evaluation_id: "eval-1",
  summary_seq: 1,
  is_current: true,
  provider_name: "mock",
  model_name: "mock-deterministic-v1",
  prompt_version: "v1",
  language: "tr",
  summary_text:
    "PR-2026-000012 numaralı talep için danışma amaçlı AI özetidir; 1 belge analizi ve 1 yüksek önemde tutar uyuşmazlığı derlenmiştir.",
  key_findings: ["Talep tutarı 48000.00 TRY, belge toplamı 49500.00 TRY olarak çıkarıldı."],
  discrepancy_highlights: ["[HIGH] AMOUNT_MISMATCH: 1500.00 TRY tutar farkı mevcut."],
  recommended_human_checks: [
    "Fatura/teklif genel toplamını ham PDF üzerinden manuel doğrulayın.",
  ],
  advisory_only: true,
  is_binding_decision: false,
  disclaimer:
    "Bu AI ozeti yalnizca bilgilendirme ve danisma amaclidir; onay, ret veya butce karari yerine gecmez.",
  citations: [
    {
      id: "cit-1",
      summary_id: "sum-1",
      policy_document_id: "pdoc-1",
      policy_chunk_id: "pchunk-1",
      policy_code: "POL-PROC-001",
      policy_version: 3,
      section_ref: "Madde 4.2",
      heading: "Teklif Tutarı ve Beyan Uyumu",
      chunk_sha256: "b".repeat(64),
      quoted_excerpt:
        "Talep edilen tutar ile tedarikçi teklifi arasındaki fark onay öncesi kontrol edilmelidir.",
      citation_order: 0,
      created_at: "2026-06-01T14:12:10Z",
    },
  ],
  created_at: "2026-06-01T14:12:10Z",
};

export const SAMPLE_DRAFT_PURCHASE_REQUEST: PurchaseRequestRead = {
  ...SAMPLE_PURCHASE_REQUEST,
  id: "req-draft-1",
  request_number: "PR-2026-000012",
  requester_id: "user-employee",
  department_id: "dept-ops-1",
  vendor_id: "vend-1",
  vendor_name_input: "Anadolu BT Tedarik A.Ş.",
  title: "Geliştirme ekibi monitör tedariği",
  description: "Yeni katılan mühendisler için 4 adet 27 inç IPS monitör alımı.",
  category: "IT_HARDWARE",
  currency: "TRY",
  declared_amount: "48000.00",
  computed_subtotal: "40000.00",
  computed_tax_total: "8000.00",
  computed_total: "48000.00",
  base_currency: "TRY",
  fx_rate_used: "1.000000",
  fx_rate_date: "2026-06-01",
  base_currency_amount: "48000.00",
  status: "DRAFT",
  risk_level: null,
  risk_score: null,
  version: 1,
  submitted_at: null,
  finalized_at: null,
  items: [
    {
      id: "item-draft-1",
      sort_order: 0,
      description: "27 inç IPS Monitör",
      quantity: "4.0000",
      unit: "adet",
      unit_price: "10000.00",
      tax_rate: "0.2000",
      line_subtotal: "40000.00",
      line_tax: "8000.00",
      line_total: "48000.00",
    },
  ],
};

export const SAMPLE_RULE_EVALUATION: RuleEvaluationRead = {
  id: "eval-1",
  request_id: "req-draft-1",
  triggered_by: "user-employee",
  request_version: 1,
  documents_digest: "0".repeat(64),
  has_blocking_findings: false,
  risk_score: 25,
  risk_level: "MEDIUM",
  recommended_approval_chain: ["department_manager", "procurement_officer"],
  evaluated_at: "2026-06-02T09:15:00Z",
  findings: [
    {
      id: "find-1",
      rule_code: "R001_AMOUNT_MATCH",
      passed: true,
      severity: "INFO",
      data_source: "COMPUTED",
      title: "Kalem toplamı beyan edilen tutarla uyumlu",
      detail: "Hesaplanan toplam (48000.00 TRY) beyan edilen tutarla eşleşiyor.",
      policy_ref: "POL-PROC-001",
      field_path: "declared_amount",
      evidence: { declared: "48000.00", computed: "48000.00" },
      created_at: "2026-06-02T09:15:00Z",
    },
  ],
};

export const SAMPLE_APPROVAL_HISTORY: RequestApprovalHistoryRead = {
  request_id: "req-1",
  request_number: "PR-2026-0001",
  status: "IN_REVIEW",
  version: 3,
  workflows: [
    {
      id: "wf-1",
      request_id: "req-1",
      cycle_no: 1,
      evaluation_id: "eval-1",
      request_version_at_submit: 3,
      current_request_version: 3,
      documents_digest_at_submit: "abc123",
      status: "ACTIVE",
      current_step_order: 1,
      total_steps: 2,
      chain_snapshot: {},
      reserved_budget_id: null,
      reserved_amount: null,
      reservation_status: "NONE",
      reserved_at: null,
      released_at: null,
      release_reason: null,
      started_by: "user-employee",
      started_at: "2026-06-02T08:55:00Z",
      completed_at: null,
      steps: [
        {
          id: "step-1",
          workflow_id: "wf-1",
          request_id: "req-1",
          step_order: 1,
          required_role: "department_manager",
          target_department_id: "dept-ops-1",
          status: "PENDING",
          is_final_step: false,
          activated_at: "2026-06-02T09:00:00Z",
          decided_at: null,
          created_at: "2026-06-02T08:55:00Z",
        },
        {
          id: "step-2",
          workflow_id: "wf-1",
          request_id: "req-1",
          step_order: 2,
          required_role: "finance_officer",
          target_department_id: "dept-ops-1",
          status: "WAITING",
          is_final_step: true,
          activated_at: null,
          decided_at: null,
          created_at: "2026-06-02T08:55:00Z",
        },
      ],
      decisions: [],
    },
  ],
  events: [],
};

const SAMPLE_BALANCES: LeaveBalanceRead[] = [
  {
    id: "bal-1",
    employee_user_id: "user-employee",
    leave_type_id: "lt-annual",
    accrual_year: new Date().getFullYear(),
    entitled_days: "14.00",
    carryover_days: "2.00",
    adjustment_days: "0.00",
    pending_days: "2.00",
    used_days: "4.00",
    available_days: "10.00",
    version: 1,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-06-01T08:00:00Z",
  },
];

export const SAMPLE_LEAVE_TYPES = [
  {
    id: "lt-annual",
    code: "ANNUAL",
    name_tr: "Yıllık İzin",
    name_en: "Annual Leave",
    is_paid: true,
    deducts_from_balance: true,
    requires_second_approval: false,
    second_approval_role: null,
    allow_half_day: true,
    min_notice_days: 0,
    max_consecutive_days: 30,
    is_active: true,
    version: 1,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
  },
];

export const SAMPLE_EMPLOYEES = [
  {
    id: "prof-emp-1",
    user_id: "user-employee",
    email: "employee@company.local",
    full_name: "Ayşe Çalışan",
    role: "employee" as const,
    department_id: "dept-ops-1",
    employee_number: "EMP-1001",
    manager_user_id: "user-department_manager",
    calendar_code: "TR_STD",
    job_title: "Operasyon Uzmanı",
    employment_status: "ACTIVE" as const,
    hire_date: "2023-03-01",
    termination_date: null,
    is_restricted_view: false,
    version: 1,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
  },
];

export const SAMPLE_LEAVE_REQUEST = {
  id: "lr-1",
  request_number: "LR-2026-000001",
  employee_user_id: "user-employee",
  department_id: "dept-ops-1",
  leave_type_id: "lt-annual",
  accrual_year: 2026,
  start_date: "2026-08-10",
  end_date: "2026-08-12",
  start_half_day: false,
  end_half_day: false,
  requested_days: "3.00",
  calendar_snapshot: { calendar_code: "TR_STD", requested_days: "3.00" },
  status: "DRAFT" as const,
  current_approver_role: null,
  current_approver_user_id: null,
  reason_safe: "Yaz izni planı",
  version: 1,
  submitted_at: null,
  finalized_at: null,
  created_at: "2026-06-01T09:00:00Z",
  updated_at: "2026-06-01T09:00:00Z",
};

export const defaultHandlers = [
  http.post("/api/v1/auth/login", () => {
    document.cookie = "csrf_token=test-csrf-token; path=/";
    return HttpResponse.json({
      access_token: "test-access-token-initial",
      token_type: "bearer",
      expires_in: 900,
      user_id: "user-employee",
      role: "employee",
      department_id: "dept-ops-1",
    });
  }),
  http.post("/api/v1/auth/refresh", () => {
    return HttpResponse.json({
      access_token: "test-access-token-refreshed",
      token_type: "bearer",
      expires_in: 900,
      user_id: "user-employee",
      role: "employee",
      department_id: "dept-ops-1",
    });
  }),
  http.post("/api/v1/auth/logout", () => {
    document.cookie = "csrf_token=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/";
    return HttpResponse.json({
      status: "ok",
      revoked_sessions: 1,
      timestamp: "2026-06-01T10:00:00Z",
    });
  }),
  http.post("/api/v1/auth/logout-all", () => {
    document.cookie = "csrf_token=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/";
    return HttpResponse.json({
      status: "ok",
      revoked_sessions: 2,
      timestamp: "2026-06-01T10:00:00Z",
    });
  }),
  http.get("/api/v1/auth/me", () => HttpResponse.json(makeUser("employee"))),
  http.get("/api/v1/notifications", () => HttpResponse.json(SAMPLE_NOTIFICATIONS)),
  http.post("/api/v1/notifications/:id/read", ({ params }) => {
    const found = SAMPLE_NOTIFICATIONS.find((n) => n.id === params.id) ?? SAMPLE_NOTIFICATIONS[0]!;
    return HttpResponse.json({
      ...found,
      id: String(params.id),
      is_read: true,
      read_at: "2026-06-01T10:00:00Z",
    });
  }),
  http.get("/api/v1/tasks", () => HttpResponse.json([SAMPLE_TASKS[0]!])),
  http.get("/api/v1/tasks/:taskId", ({ params }) => {
    const found = SAMPLE_TASKS.find((t) => t.id === params.taskId);
    if (!found) {
      return HttpResponse.json(
        { error: { code: "SCOPE_FORBIDDEN", message: "Forbidden", correlation_id: "cid-t403" } },
        { status: 403 }
      );
    }
    return HttpResponse.json(found);
  }),
  http.get("/api/v1/tasks/:taskId/events", () => HttpResponse.json(SAMPLE_TASK_EVENTS)),
  http.post("/api/v1/tasks", async ({ request }) => {
    const body = (await request.json()) as Record<string, unknown>;
    return HttpResponse.json(
      {
        ...SAMPLE_TASKS[0]!,
        id: "task-created-1",
        title: String(body.title ?? "Yeni Görev"),
        description: String(body.description ?? ""),
        priority: String(body.priority ?? "NORMAL"),
      },
      { status: 201 }
    );
  }),
  http.patch("/api/v1/tasks/:taskId/status", async ({ params, request }) => {
    const body = (await request.json()) as { status: OperationalTaskRead["status"]; expected_version: number };
    const found = SAMPLE_TASKS.find((t) => t.id === params.taskId) ?? SAMPLE_TASKS[0]!;
    return HttpResponse.json({
      ...found,
      status: body.status,
      version: body.expected_version + 1,
    });
  }),
  http.patch("/api/v1/tasks/:taskId/assignment", async ({ params, request }) => {
    const body = (await request.json()) as {
      target_department_id?: string | null;
      assigned_user_id?: string | null;
      assigned_role?: string | null;
      expected_version: number;
    };
    const found = SAMPLE_TASKS.find((t) => t.id === params.taskId) ?? SAMPLE_TASKS[0]!;
    return HttpResponse.json({
      ...found,
      assigned_department_id: body.target_department_id ?? found.assigned_department_id,
      assigned_user_id: body.assigned_user_id ?? null,
      assigned_role: body.assigned_role ?? null,
      version: body.expected_version + 1,
    });
  }),
  http.get("/api/v1/approvals/pending", () => HttpResponse.json(SAMPLE_PENDING_APPROVALS)),
  http.post("/api/v1/approvals/steps/:stepId/decide", async ({ params, request }) => {
    const body = (await request.json()) as {
      decision: "APPROVE" | "REJECT" | "REQUEST_REVISION";
      reason: string;
      expected_request_version: number;
    };
    return HttpResponse.json({
      request_id: "req-1",
      request_number: "PR-2026-0001",
      request_status:
        body.decision === "APPROVE"
          ? "IN_REVIEW"
          : body.decision === "REJECT"
            ? "REJECTED"
            : "NEEDS_REVISION",
      previous_request_version: body.expected_request_version,
      new_request_version: body.expected_request_version + 1,
      workflow_id: "wf-1",
      workflow_status:
        body.decision === "APPROVE"
          ? "ACTIVE"
          : body.decision === "REJECT"
            ? "REJECTED"
            : "REVISION_REQUESTED",
      workflow_current_request_version: body.expected_request_version + 1,
      reservation_status: "NONE",
      reserved_amount: null,
      decision: {
        id: "dec-1",
        step_id: String(params.stepId),
        evaluation_id: "eval-1",
        decided_by: "user-department_manager",
        actor_role_at_decision: "department_manager",
        decision: body.decision,
        reason: body.reason,
        summary_only: false,
        request_version: body.expected_request_version,
        budget_reserved_amount: null,
        decided_at: "2026-06-02T10:00:00Z",
      },
    });
  }),
  http.get("/api/v1/requests/:requestId", ({ params }) => {
    if (params.requestId === "req-draft-1") {
      return HttpResponse.json(SAMPLE_DRAFT_PURCHASE_REQUEST);
    }
    return HttpResponse.json(SAMPLE_PURCHASE_REQUEST);
  }),
  http.patch("/api/v1/requests/:requestId", async ({ request }) => {
    const body = (await request.json()) as Record<string, unknown>;
    return HttpResponse.json({
      ...SAMPLE_DRAFT_PURCHASE_REQUEST,
      title: String(body.title ?? SAMPLE_DRAFT_PURCHASE_REQUEST.title),
      declared_amount: String(body.declared_amount ?? SAMPLE_DRAFT_PURCHASE_REQUEST.declared_amount),
      version: Number(body.expected_version ?? 1) + 1,
    });
  }),
  http.post("/api/v1/requests/:requestId/evaluate", () =>
    HttpResponse.json(SAMPLE_RULE_EVALUATION)
  ),
  http.get("/api/v1/requests/:requestId/evaluations", () =>
    HttpResponse.json([SAMPLE_RULE_EVALUATION])
  ),
  http.post("/api/v1/requests/:requestId/submit", async ({ request }) => {
    const body = (await request.json()) as { expected_version: number };
    return HttpResponse.json({
      request_id: SAMPLE_DRAFT_PURCHASE_REQUEST.id,
      request_number: SAMPLE_DRAFT_PURCHASE_REQUEST.request_number,
      status: "IN_REVIEW",
      version: body.expected_version + 1,
      workflow: SAMPLE_APPROVAL_HISTORY.workflows[0]!,
    });
  }),
  http.post("/api/v1/requests/:requestId/cancel", async ({ request }) => {
    const body = (await request.json()) as { expected_version: number };
    return HttpResponse.json({
      ...SAMPLE_DRAFT_PURCHASE_REQUEST,
      status: "CANCELLED",
      version: body.expected_version + 1,
    });
  }),
  http.post("/api/v1/requests/:requestId/cancel-approved", async ({ request }) => {
    const body = (await request.json()) as { expected_version: number };
    return HttpResponse.json({
      ...SAMPLE_PURCHASE_REQUEST,
      status: "CANCELLED",
      version: body.expected_version + 1,
    });
  }),
  http.get("/api/v1/requests/:requestId/approvals", () =>
    HttpResponse.json(SAMPLE_APPROVAL_HISTORY)
  ),
  http.post("/api/v1/requests", async ({ request }) => {
    const body = (await request.json()) as Record<string, unknown>;
    return HttpResponse.json(
      {
        ...SAMPLE_DRAFT_PURCHASE_REQUEST,
        title: String(body.title ?? SAMPLE_DRAFT_PURCHASE_REQUEST.title),
        declared_amount: String(body.declared_amount ?? "48000.00"),
      },
      { status: 201 }
    );
  }),
  http.get("/api/v1/vendors", () => HttpResponse.json(SAMPLE_VENDORS)),
  http.get("/api/v1/vendors/:vendorId", ({ params }) => {
    const found = SAMPLE_VENDORS.find((v) => v.id === params.vendorId) ?? SAMPLE_VENDORS[0]!;
    return HttpResponse.json(found);
  }),
  http.post("/api/v1/vendors", async ({ request }) => {
    const body = (await request.json()) as Record<string, unknown>;
    return HttpResponse.json(
      {
        ...SAMPLE_VENDORS[0]!,
        id: "vend-new",
        name: String(body.name ?? "Yeni Tedarikçi"),
        tax_id: (body.tax_id as string | null) ?? null,
        status: String(body.status ?? "UNVERIFIED"),
      },
      { status: 201 }
    );
  }),
  http.patch("/api/v1/vendors/:vendorId/status", async ({ request, params }) => {
    const body = (await request.json()) as Record<string, unknown>;
    const base = SAMPLE_VENDORS.find((v) => v.id === params.vendorId) ?? SAMPLE_VENDORS[0]!;
    return HttpResponse.json({
      ...base,
      status: String(body.status ?? base.status),
      notes: body.notes !== undefined ? (body.notes as string | null) : base.notes,
    });
  }),
  http.get("/api/v1/requests/:requestId/documents", () => HttpResponse.json(SAMPLE_DOCUMENTS)),
  http.post("/api/v1/requests/:requestId/documents", () =>
    HttpResponse.json(
      {
        ...SAMPLE_DOCUMENTS[0]!,
        id: "doc-uploaded-1",
        original_filename_sanitized: "fatura_2026.pdf",
      },
      { status: 201 }
    )
  ),
  http.patch("/api/v1/documents/:documentId/metadata", async ({ request }) => {
    const body = (await request.json()) as Record<string, unknown>;
    return HttpResponse.json({
      ...SAMPLE_DOCUMENTS[0]!,
      doc_type: String(body.doc_type ?? SAMPLE_DOCUMENTS[0]!.doc_type),
      document_number: (body.document_number as string | null) ?? null,
      document_amount: (body.document_amount as string | null) ?? null,
    });
  }),
  http.post("/api/v1/documents/:documentId/deactivate", () =>
    HttpResponse.json({
      ...SAMPLE_DOCUMENTS[0]!,
      is_active: false,
    })
  ),
  http.get("/api/v1/documents/:documentId/download", () =>
    new HttpResponse(new Blob(["%PDF-1.7 sample"], { type: "application/pdf" }), {
      status: 200,
      headers: {
        "Content-Type": "application/pdf",
        "Content-Disposition": 'attachment; filename="anadolu_teklif_2026.pdf"',
      },
    })
  ),
  http.get("/api/v1/budgets/:budgetId", ({ params }) => {
    const found = SAMPLE_BUDGETS.find((b) => b.id === params.budgetId) ?? SAMPLE_BUDGETS[0]!;
    return HttpResponse.json(found);
  }),
  http.post("/api/v1/budgets", async ({ request }) => {
    const body = (await request.json()) as Record<string, unknown>;
    return HttpResponse.json(
      {
        ...SAMPLE_BUDGETS[0]!,
        id: "bgt-new",
        department_id: String(body.department_id),
        category: String(body.category),
        allocated_amount: String(body.allocated_amount),
        available_amount: String(body.allocated_amount),
        version: 1,
      },
      { status: 201 }
    );
  }),
  http.patch("/api/v1/budgets/:budgetId", async ({ request }) => {
    const body = (await request.json()) as {
      allocated_amount: string;
      expected_version: number;
    };
    return HttpResponse.json({
      ...SAMPLE_BUDGETS[0]!,
      allocated_amount: body.allocated_amount,
      version: body.expected_version + 1,
    });
  }),
  http.get("/api/v1/fx-rates", () => HttpResponse.json(SAMPLE_FX_RATES)),
  http.post("/api/v1/fx-rates", async ({ request }) => {
    const body = (await request.json()) as Record<string, unknown>;
    return HttpResponse.json(
      {
        ...SAMPLE_FX_RATES[0]!,
        from_currency: String(body.from_currency),
        to_currency: String(body.to_currency),
        rate: String(body.rate),
        effective_date: String(body.effective_date),
        source: String(body.source),
      },
      { status: 201 }
    );
  }),
  http.post("/api/v1/requests/:requestId/documents/:documentId/ai-analysis", ({ params }) =>
    HttpResponse.json(
      {
        job: {
          ...SAMPLE_AI_JOBS[1]!,
          id: "job-doc-new",
          job_type: "DOCUMENT_ANALYSIS",
          request_id: String(params.requestId),
          document_id: String(params.documentId),
          status: "QUEUED",
        },
        created: true,
        deduplicated_by: "NONE",
      },
      { status: 202 }
    )
  ),
  http.post("/api/v1/requests/:requestId/ai-summary", ({ params }) =>
    HttpResponse.json(
      {
        job: {
          ...SAMPLE_AI_JOBS[1]!,
          id: "job-sum-new",
          job_type: "REQUEST_SUMMARY",
          request_id: String(params.requestId),
          document_id: null,
          status: "QUEUED",
        },
        created: true,
        deduplicated_by: "NONE",
      },
      { status: 202 }
    )
  ),
  http.get("/api/v1/requests/:requestId/ai-jobs", () => HttpResponse.json(SAMPLE_AI_JOBS)),
  http.get("/api/v1/ai/jobs/:jobId", ({ params }) => {
    const found = SAMPLE_AI_JOBS.find((j) => j.id === params.jobId) ?? SAMPLE_AI_JOBS[0]!;
    return HttpResponse.json(found);
  }),
  http.post("/api/v1/ai/jobs/:jobId/cancel", ({ params }) =>
    HttpResponse.json({
      ...SAMPLE_AI_JOBS[1]!,
      id: String(params.jobId),
      status: "CANCELLED",
      cancel_requested: true,
      error_code: "JOB_CANCELLED",
    })
  ),
  http.get("/api/v1/documents/:documentId/ai-analysis", () =>
    HttpResponse.json(SAMPLE_DOCUMENT_AI_ANALYSIS)
  ),
  http.get("/api/v1/requests/:requestId/ai-analyses", () =>
    HttpResponse.json([SAMPLE_DOCUMENT_AI_ANALYSIS])
  ),
  http.get("/api/v1/requests/:requestId/ai-summary", () =>
    HttpResponse.json(SAMPLE_REQUEST_AI_SUMMARY)
  ),
  http.get("/api/v1/ai/reviews/pending", () =>
    HttpResponse.json([SAMPLE_DOCUMENT_AI_ANALYSIS])
  ),
  http.get("/api/v1/hr/leave-requests/pending-approvals", () => HttpResponse.json([])),
  http.get("/api/v1/hr/balances/me", () => HttpResponse.json(SAMPLE_BALANCES)),
  http.get("/api/v1/hr/balances", () => HttpResponse.json(SAMPLE_BALANCES)),
  http.get("/api/v1/hr/balances/:balanceId/ledger", () =>
    HttpResponse.json([
      {
        id: "led-1",
        balance_id: "bal-1",
        leave_request_id: null,
        entry_type: "ACCRUAL_GRANT",
        delta_entitled: "14.00",
        delta_carryover: "0.00",
        delta_adjustment: "0.00",
        delta_pending: "0.00",
        delta_used: "0.00",
        actor_id: "user-hr_officer",
        actor_role: "hr_officer",
        audit_log_id: "audit-led-1",
        reason_safe: "2026 yıllık izin tahakkuku",
        created_at: "2026-01-01T00:00:00Z",
      },
    ])
  ),
  http.post("/api/v1/hr/balances/accrue", () => HttpResponse.json(SAMPLE_BALANCES[0]!, { status: 201 })),
  http.post("/api/v1/hr/balances/:balanceId/adjust", async ({ request }) => {
    const body = (await request.json()) as { expected_version: number; delta_days: string };
    return HttpResponse.json({
      ...SAMPLE_BALANCES[0]!,
      adjustment_days: body.delta_days,
      available_days: "12.00",
      version: body.expected_version + 1,
    });
  }),
  http.get("/api/v1/hr/leave-types", () => HttpResponse.json(SAMPLE_LEAVE_TYPES)),
  http.post("/api/v1/hr/leave-types", () => HttpResponse.json(SAMPLE_LEAVE_TYPES[0]!, { status: 201 })),
  http.patch("/api/v1/hr/leave-types/:id", () => HttpResponse.json(SAMPLE_LEAVE_TYPES[0]!)),
  http.get("/api/v1/hr/leave-policies", () => HttpResponse.json([])),
  http.post("/api/v1/hr/leave-policies", async ({ request }) => {
    const body = (await request.json()) as Record<string, unknown>;
    return HttpResponse.json(
      {
        id: "pol-1",
        policy_code: String(body.policy_code ?? "TR_STD_ANNUAL"),
        version: 1,
        leave_type_id: String(body.leave_type_id ?? "lt-annual"),
        min_tenure_months: 0,
        max_tenure_months: null,
        annual_entitlement_days: String(body.annual_entitlement_days ?? "14.00"),
        carryover_cap_days: null,
        accrual_mode: "ANNUAL_GRANT",
        effective_from: String(body.effective_from ?? "2026-01-01"),
        effective_to: null,
        is_active: true,
        created_by_user_id: "user-hr_officer",
        created_at: "2026-01-01T00:00:00Z",
        updated_at: "2026-01-01T00:00:00Z",
      },
      { status: 201 }
    );
  }),
  http.get("/api/v1/hr/work-calendars", () =>
    HttpResponse.json([
      {
        code: "TR_STD",
        name: "Türkiye Standart",
        weekend_days: [5, 6],
        is_default: true,
        is_active: true,
        created_at: "2026-01-01T00:00:00Z",
        updated_at: "2026-01-01T00:00:00Z",
      },
    ])
  ),
  http.get("/api/v1/hr/holidays", () => HttpResponse.json([])),
  http.post("/api/v1/hr/holidays", async ({ request }) => {
    const body = (await request.json()) as Record<string, unknown>;
    return HttpResponse.json(
      {
        id: "hol-1",
        calendar_code: String(body.calendar_code ?? "TR_STD"),
        holiday_date: String(body.holiday_date ?? "2026-10-29"),
        name: String(body.name ?? "Cumhuriyet Bayramı"),
        day_fraction: String(body.day_fraction ?? "1.00"),
        is_active: true,
        created_at: "2026-01-01T00:00:00Z",
        updated_at: "2026-01-01T00:00:00Z",
      },
      { status: 201 }
    );
  }),
  http.post("/api/v1/hr/previews/working-days", async ({ request }) => {
    const body = (await request.json()) as {
      calendar_code: string;
      start_date: string;
      end_date: string;
      start_half_day: boolean;
      end_half_day: boolean;
    };
    return HttpResponse.json({
      calendar_code: body.calendar_code,
      start_date: body.start_date,
      end_date: body.end_date,
      start_half_day: body.start_half_day,
      end_half_day: body.end_half_day,
      requested_days: "3.00",
      weekend_dates: [],
      full_holiday_dates: [],
      half_holiday_dates: [],
      snapshot: {},
      snapshot_json: "{}",
    });
  }),
  http.get("/api/v1/hr/leave-requests", () => HttpResponse.json([SAMPLE_LEAVE_REQUEST])),
  http.post("/api/v1/hr/leave-requests", () =>
    HttpResponse.json(SAMPLE_LEAVE_REQUEST, { status: 201 })
  ),
  http.get("/api/v1/hr/leave-requests/:id", () => HttpResponse.json(SAMPLE_LEAVE_REQUEST)),
  http.get("/api/v1/hr/leave-requests/:id/events", () => HttpResponse.json([])),
  http.post("/api/v1/hr/leave-requests/:id/submit", () =>
    HttpResponse.json({
      ...SAMPLE_LEAVE_REQUEST,
      status: "PENDING_MANAGER",
      current_approver_role: "department_manager",
      version: 2,
    })
  ),
  http.post("/api/v1/hr/leave-requests/:id/decide", async ({ request }) => {
    const body = (await request.json()) as { decision: string; expected_version: number };
    return HttpResponse.json({
      ...SAMPLE_LEAVE_REQUEST,
      status:
        body.decision === "APPROVE"
          ? "APPROVED"
          : body.decision === "REJECT"
            ? "REJECTED"
            : "NEEDS_REVISION",
      current_approver_role: null,
      version: body.expected_version + 1,
    });
  }),
  http.post("/api/v1/hr/leave-requests/:id/cancel", async ({ request }) => {
    const body = (await request.json()) as { expected_version: number };
    return HttpResponse.json({
      leave_request: {
        ...SAMPLE_LEAVE_REQUEST,
        status: "CANCELLED",
        version: body.expected_version + 1,
      },
      balance_released_days: "3.00",
      balance_refunded_days: "0.00",
      balance_refunded: false,
    });
  }),
  http.get("/api/v1/hr/employees/me", () => HttpResponse.json(SAMPLE_EMPLOYEES[0]!)),
  http.get("/api/v1/hr/employees", () => HttpResponse.json(SAMPLE_EMPLOYEES)),
  http.get("/api/v1/requests", () => HttpResponse.json([])),
  http.get("/api/v1/budgets", () => HttpResponse.json([])),
  http.get("/api/v1/audit/logs", () =>
    HttpResponse.json({
      total: SAMPLE_AUDIT_LOGS_ADMIN.length,
      items: SAMPLE_AUDIT_LOGS_ADMIN.slice(0, 10),
      limit: 10,
      offset: 0,
    })
  ),
  http.get("/api/v1/audit/verify", () => HttpResponse.json(SAMPLE_AUDIT_VERIFY_VALID)),
  http.get("/api/v1/documents/reconcile", () => HttpResponse.json(SAMPLE_RECONCILE_CLEAN)),
  http.get("/api/v1/policy-rules", () => HttpResponse.json(SAMPLE_POLICY_RULES)),
  http.patch("/api/v1/policy-rules/:ruleCode", async ({ params, request }) => {
    const body = (await request.json()) as {
      config: Record<string, unknown>;
      is_active: boolean;
      expected_version?: number;
      reason: string;
    };
    const found =
      SAMPLE_POLICY_RULES.find((r) => r.rule_code === params.ruleCode) ??
      SAMPLE_POLICY_RULES[0]!;
    return HttpResponse.json({
      ...found,
      config: body.config,
      is_active: body.is_active,
      version: (body.expected_version ?? found.version) + 1,
      updated_at: "2026-06-15T12:00:00Z",
    });
  }),
  http.get("/api/v1/users", () => HttpResponse.json(SAMPLE_USERS)),
  http.get("/api/v1/users/:userId", ({ params }) => {
    const found = SAMPLE_USERS.find((u) => u.id === params.userId) ?? SAMPLE_USERS[0]!;
    return HttpResponse.json(found);
  }),
  http.get("/api/v1/departments", () => HttpResponse.json(SAMPLE_DEPARTMENTS)),
  http.get("/api/v1/departments/:deptId", ({ params }) => {
    const found =
      SAMPLE_DEPARTMENTS.find((d) => d.id === params.deptId) ?? SAMPLE_DEPARTMENTS[0]!;
    return HttpResponse.json(found);
  }),
];

export const SAMPLE_AUDIT_LOGS_ADMIN: AuditLogRead[] = [
  {
    id: "audit-seq-3",
    sequence_no: 3,
    event_category: "BUSINESS_OPERATIONS",
    event_type: "PURCHASE_REQUEST_APPROVED",
    actor_type: "USER",
    actor_id: "user-finance_officer",
    actor_role: "finance_officer",
    entity_type: "purchase_request",
    entity_id: "req-1001",
    correlation_id: "corr-biz-003",
    ip_address: "10.0.10.22",
    payload: { summary_only: true, field_count: 6 },
    prev_hash: "2222222222222222222222222222222222222222222222222222222222222222",
    entry_hash: "3333333333333333333333333333333333333333333333333333333333333333",
    created_at: "2026-06-15T10:30:00Z",
  },
  {
    id: "audit-seq-2",
    sequence_no: 2,
    event_category: "IDENTITY_ADMIN",
    event_type: "POLICY_RULE_UPDATED",
    actor_type: "USER",
    actor_id: "user-system_admin",
    actor_role: "system_admin",
    entity_type: "policy_rule",
    entity_id: "QUOTE_THRESHOLDS",
    correlation_id: "corr-adm-002",
    ip_address: "10.0.10.5",
    payload: { old_version: 1, new_version: 2, reason: "Q2 esik guncellemesi" },
    prev_hash: "1111111111111111111111111111111111111111111111111111111111111111",
    entry_hash: "2222222222222222222222222222222222222222222222222222222222222222",
    created_at: "2026-06-15T09:15:00Z",
  },
  {
    id: "audit-seq-1",
    sequence_no: 1,
    event_category: "AUTH_SECURITY",
    event_type: "LOGIN_SUCCESS",
    actor_type: "USER",
    actor_id: "user-system_admin",
    actor_role: "system_admin",
    entity_type: "user_session",
    entity_id: "sess-1",
    correlation_id: "corr-auth-001",
    ip_address: "10.0.10.5",
    payload: { session_id: "sess-1", mfa: false },
    prev_hash: "0000000000000000000000000000000000000000000000000000000000000000",
    entry_hash: "1111111111111111111111111111111111111111111111111111111111111111",
    created_at: "2026-06-15T08:00:00Z",
  },
];

export const SAMPLE_AUDIT_LOGS_FINANCE: AuditLogRead[] = [
  {
    id: "audit-seq-3",
    sequence_no: 3,
    event_category: "BUSINESS_OPERATIONS",
    event_type: "PURCHASE_REQUEST_APPROVED",
    actor_type: "USER",
    actor_id: "user-finance_officer",
    actor_role: "finance_officer",
    entity_type: "purchase_request",
    entity_id: "req-1001",
    correlation_id: "corr-biz-003",
    ip_address: null,
    payload: {
      request_number: "PR-2026-0001",
      approved_amount: "45000.00",
      currency: "TRY",
    },
    prev_hash: "2222222222222222222222222222222222222222222222222222222222222222",
    entry_hash: "3333333333333333333333333333333333333333333333333333333333333333",
    created_at: "2026-06-15T10:30:00Z",
  },
  {
    id: "audit-seq-2",
    sequence_no: 2,
    event_category: "IDENTITY_ADMIN",
    event_type: "POLICY_RULE_UPDATED",
    actor_type: "USER",
    actor_id: "user-system_admin",
    actor_role: "system_admin",
    entity_type: "policy_rule",
    entity_id: "QUOTE_THRESHOLDS",
    correlation_id: "corr-adm-002",
    ip_address: null,
    payload: { old_version: 1, new_version: 2, reason: "Q2 esik guncellemesi" },
    prev_hash: "1111111111111111111111111111111111111111111111111111111111111111",
    entry_hash: "2222222222222222222222222222222222222222222222222222222222222222",
    created_at: "2026-06-15T09:15:00Z",
  },
];

export const SAMPLE_AUDIT_VERIFY_VALID: AuditVerifyResponse = {
  valid: true,
  checked_count: 3,
  last_sequence_no: 3,
  first_broken_sequence: null,
  reason: null,
  verified_at: "2026-06-15T11:00:00Z",
};

export const SAMPLE_AUDIT_VERIFY_BROKEN: AuditVerifyResponse = {
  valid: false,
  checked_count: 1,
  last_sequence_no: 3,
  first_broken_sequence: 2,
  reason: "Entry hash tampering detected at sequence 2.",
  verified_at: "2026-06-15T11:05:00Z",
};

export const SAMPLE_RECONCILE_CLEAN: StorageReconciliationReport = {
  stale_temp_files: [],
  orphan_files: [],
  missing_files: [],
  checked_at: "2026-06-15T11:10:00Z",
};

export const SAMPLE_RECONCILE_WITH_FINDINGS: StorageReconciliationReport = {
  stale_temp_files: [".tmp/upload-abandoned-1.part"],
  orphan_files: ["2026/06/orphan-file-99.pdf"],
  missing_files: ["2026/06/missing-invoice-42.pdf"],
  checked_at: "2026-06-15T11:12:00Z",
};

export const SAMPLE_POLICY_RULES: PolicyRuleRead[] = [
  {
    id: "pol-1",
    rule_code: "QUOTE_THRESHOLDS",
    name: "Teklif Sayısı Eşikleri",
    version: 2,
    rule_type: "QUOTE_THRESHOLDS",
    config: { quote_tier_1_max: "25000.00", quote_tier_2_max: "100000.00" },
    is_active: true,
    updated_by: "user-system_admin",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-06-01T08:00:00Z",
  },
  {
    id: "pol-2",
    rule_code: "POL-AI-PRECHECK",
    name: "AI Belge Ön Kontrol Kapısı (Varsayılan Kapalı)",
    version: 1,
    rule_type: "AI_PRECHECK_GATE",
    config: { min_base_amount: "0.00", required_doc_types: ["QUOTE"] },
    is_active: false,
    updated_by: "user-system_admin",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-06-01T08:00:00Z",
  },
];

export const server = setupServer(...defaultHandlers);
