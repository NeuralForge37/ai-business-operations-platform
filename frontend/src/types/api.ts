/** Strict TypeScript contracts mirroring verified backend /api/v1 Pydantic v2 schemas. */

export type Role =
  | "employee"
  | "department_manager"
  | "procurement_officer"
  | "finance_officer"
  | "hr_officer"
  | "system_admin";

export interface ApiErrorEnvelope {
  error: {
    code: string;
    message: string;
    correlation_id: string;
  };
}

export interface LoginPayload {
  email: string;
  password: string;
}

export interface TokenResponse {
  access_token: string;
  token_type: string;
  expires_in: number;
  user_id: string;
  role: Role;
  department_id: string;
}

export interface UserMeResponse {
  id: string;
  email: string;
  full_name: string;
  role: Role;
  department_id: string;
  is_active: boolean;
}

export interface LogoutResponse {
  status: string;
  revoked_sessions: number;
  timestamp: string;
}

export type NotificationSourceDomain =
  | "PROCUREMENT_APPROVAL"
  | "OPERATIONAL_TASK"
  | "HR_LEAVE";

export interface NotificationRead {
  id: string;
  recipient_user_id: string;
  source_domain: NotificationSourceDomain;
  request_id: string | null;
  event_id: string | null;
  task_id: string | null;
  task_event_id: string | null;
  notification_type: string;
  title: string;
  body_safe: string;
  is_read: boolean;
  read_at: string | null;
  created_at: string;
}

export type TaskStatus = "OPEN" | "IN_PROGRESS" | "BLOCKED" | "COMPLETED" | "CANCELLED";
export type TaskPriority = "LOW" | "NORMAL" | "HIGH" | "URGENT";
export type TaskType = "PROCUREMENT_APPROVAL" | "OPERATIONAL_TASK" | "LEAVE_APPROVAL";
export type TaskSourceDomain = "PROCUREMENT" | "OPERATIONS" | "HR";
export type TaskResolutionCode =
  | "APPROVED"
  | "REJECTED"
  | "REVISION_REQUESTED"
  | "CANCELLED_BY_REQUESTER"
  | "INVALIDATED"
  | "MANUAL_COMPLETED"
  | "MANUAL_CANCELLED";

export type TaskEventType =
  | "TASK_CREATED"
  | "STATUS_CHANGED"
  | "ASSIGNED"
  | "HANDED_OFF"
  | "PRIORITY_CHANGED"
  | "DUE_DATE_CHANGED"
  | "SYNCED_FROM_APPROVAL"
  | "COMPLETED"
  | "CANCELLED";

export interface OperationalTaskRead {
  id: string;
  task_type: TaskType;
  source_domain: TaskSourceDomain;
  source_entity_type: string | null;
  source_entity_id: string | null;
  approval_step_id: string | null;
  purchase_request_id: string | null;
  leave_request_id: string | null;
  title: string;
  description: string;
  status: TaskStatus;
  resolution_code: TaskResolutionCode | null;
  priority: TaskPriority;
  origin_department_id: string;
  assigned_department_id: string;
  assigned_user_id: string | null;
  assigned_role: string | null;
  created_by_user_id: string;
  completed_by_user_id: string | null;
  due_at: string | null;
  completed_at: string | null;
  version: number;
  is_overdue: boolean;
  is_system_managed: boolean;
  created_at: string;
  updated_at: string;
}

export interface OperationalTaskEventRead {
  id: string;
  task_id: string;
  event_type: TaskEventType;
  from_status: TaskStatus | null;
  to_status: TaskStatus;
  from_department_id: string | null;
  to_department_id: string | null;
  from_user_id: string | null;
  to_user_id: string | null;
  actor_id: string | null;
  actor_role: string | null;
  audit_log_id: string;
  source_approval_event_id: string | null;
  note_safe: string | null;
  metadata: Record<string, unknown>;
  created_at: string;
}

export interface OperationalTaskCreatePayload {
  title: string;
  description?: string;
  priority: TaskPriority;
  assigned_department_id: string;
  assigned_user_id?: string | null;
  assigned_role?: Exclude<Role, "system_admin"> | null;
  due_at?: string | null;
}

export interface OperationalTaskStatusUpdatePayload {
  status: TaskStatus;
  expected_version: number;
  note?: string | null;
}

export interface OperationalTaskAssignmentUpdatePayload {
  target_department_id?: string | null;
  assigned_user_id?: string | null;
  assigned_role?: Exclude<Role, "system_admin"> | null;
  expected_version: number;
  reason?: string | null;
  note?: string | null;
}

export type ApprovalDecisionType = "APPROVE" | "REJECT" | "REQUEST_REVISION";
export type ApprovalStepStatus =
  | "WAITING"
  | "PENDING"
  | "APPROVED"
  | "REJECTED"
  | "REVISION_REQUESTED"
  | "INVALIDATED"
  | "CANCELLED";
export type ApprovalWorkflowStatus =
  | "ACTIVE"
  | "APPROVED"
  | "REJECTED"
  | "REVISION_REQUESTED"
  | "CANCELLED";
export type BudgetReservationStatus = "NONE" | "COMMITTED" | "RELEASED";
export type RiskLevel = "LOW" | "MEDIUM" | "HIGH" | "CRITICAL";

export interface PendingApprovalItemRead {
  step_id: string;
  workflow_id: string;
  cycle_no: number;
  step_order: number;
  total_steps: number;
  required_role: string;
  is_final_step: boolean;
  activated_at: string | null;
  request_id: string;
  request_number: string;
  title: string;
  category: string;
  currency: string;
  declared_amount: string;
  base_currency_amount: string | null;
  department_id: string;
  requester_id: string;
  risk_level: RiskLevel | null;
  risk_score: number | null;
  current_request_version: number;
}

export interface ApprovalDecisionCreatePayload {
  decision: ApprovalDecisionType;
  reason: string;
  expected_request_version: number;
}

export interface ApprovalStepRead {
  id: string;
  workflow_id: string;
  request_id: string;
  step_order: number;
  required_role: string;
  target_department_id: string;
  status: ApprovalStepStatus;
  is_final_step: boolean;
  activated_at: string | null;
  decided_at: string | null;
  created_at: string;
}

export interface ApprovalDecisionRead {
  id: string;
  step_id: string;
  evaluation_id: string;
  decided_by: string;
  actor_role_at_decision: string;
  decision: ApprovalDecisionType;
  reason: string | null;
  summary_only: boolean;
  request_version: number;
  budget_reserved_amount: string | null;
  decided_at: string;
}

export interface ApprovalWorkflowRead {
  id: string;
  request_id: string;
  cycle_no: number;
  evaluation_id: string;
  request_version_at_submit: number;
  current_request_version: number;
  documents_digest_at_submit: string;
  status: ApprovalWorkflowStatus;
  current_step_order: number;
  total_steps: number;
  chain_snapshot: Record<string, unknown>;
  reserved_budget_id: string | null;
  reserved_amount: string | null;
  reservation_status: BudgetReservationStatus;
  reserved_at: string | null;
  released_at: string | null;
  release_reason: string | null;
  started_by: string;
  started_at: string;
  completed_at: string | null;
  steps: ApprovalStepRead[];
  decisions: ApprovalDecisionRead[];
}

export interface ApprovalDecisionActionResponse {
  request_id: string;
  request_number: string;
  request_status: string;
  previous_request_version: number;
  new_request_version: number;
  workflow_id: string;
  workflow_status: ApprovalWorkflowStatus;
  workflow_current_request_version: number;
  reservation_status: BudgetReservationStatus;
  reserved_amount: string | null;
  decision: ApprovalDecisionRead;
}

export interface ApprovalEventRead {
  id: string;
  request_id: string;
  workflow_id: string | null;
  step_id: string | null;
  event_type: string;
  from_status: string | null;
  to_status: string;
  actor_id: string | null;
  actor_role: string | null;
  audit_log_id: string | null;
  metadata: Record<string, unknown>;
  created_at: string;
}

export interface RequestApprovalHistoryRead {
  request_id: string;
  request_number: string;
  status: string;
  version: number;
  workflows: ApprovalWorkflowRead[];
  events: ApprovalEventRead[];
}

export interface PurchaseRequestItemRead {
  id: string;
  sort_order: number;
  description: string;
  quantity: string;
  unit: string;
  unit_price: string;
  tax_rate: string;
  line_subtotal: string;
  line_tax: string;
  line_total: string;
}

export type LeaveRequestStatus =
  | "DRAFT"
  | "PENDING_MANAGER"
  | "PENDING_HR"
  | "NEEDS_REVISION"
  | "APPROVED"
  | "REJECTED"
  | "CANCELLED";

export type EmploymentStatus = "ACTIVE" | "ON_LEAVE" | "SUSPENDED" | "TERMINATED";
export type AccrualMode = "ANNUAL_GRANT" | "MONTHLY_PRORATA";
export type LeaveDecisionAction = "APPROVE" | "REJECT" | "REQUEST_REVISION";
export type LeaveApprovalEventType =
  | "CREATED"
  | "SUBMITTED"
  | "MANAGER_APPROVED"
  | "HR_APPROVED"
  | "REVISION_REQUESTED"
  | "REJECTED"
  | "CANCELLED";
export type LeaveBalanceLedgerEntryType =
  | "ACCRUAL_GRANT"
  | "CARRYOVER_IN"
  | "HR_ADJUSTMENT"
  | "RESERVE_PENDING"
  | "COMMIT_USED"
  | "RELEASE_PENDING"
  | "REFUND_USED";

export interface WorkCalendarRead {
  code: string;
  name: string;
  weekend_days: number[];
  is_default: boolean;
  is_active: boolean;
  created_at: string;
  updated_at: string;
}

export interface WorkCalendarCreatePayload {
  code: string;
  name: string;
  weekend_days: number[];
  is_default: boolean;
  is_active: boolean;
}

export interface WorkCalendarUpdatePayload {
  name?: string | null;
  weekend_days?: number[] | null;
  is_default?: boolean | null;
  is_active?: boolean | null;
  reason: string;
}

export interface PublicHolidayRead {
  id: string;
  calendar_code: string;
  holiday_date: string;
  name: string;
  day_fraction: string;
  is_active: boolean;
  created_at: string;
  updated_at: string;
}

export interface PublicHolidayCreatePayload {
  calendar_code: string;
  holiday_date: string;
  name: string;
  day_fraction: "0.50" | "1.00";
  is_active: boolean;
}

export interface PublicHolidayUpdatePayload {
  name?: string | null;
  day_fraction?: "0.50" | "1.00" | null;
  is_active?: boolean | null;
  reason: string;
}

export interface LeaveTypeRead {
  id: string;
  code: string;
  name_tr: string;
  name_en: string;
  is_paid: boolean;
  deducts_from_balance: boolean;
  requires_second_approval: boolean;
  second_approval_role: string | null;
  allow_half_day: boolean;
  min_notice_days: number;
  max_consecutive_days: number | null;
  is_active: boolean;
  version: number;
  created_at: string;
  updated_at: string;
}

export interface LeaveTypeCreatePayload {
  code: string;
  name_tr: string;
  name_en: string;
  is_paid: boolean;
  deducts_from_balance: boolean;
  requires_second_approval: boolean;
  second_approval_role?: "hr_officer" | null;
  allow_half_day: boolean;
  min_notice_days: number;
  max_consecutive_days?: number | null;
  is_active: boolean;
}

export interface LeaveTypeUpdatePayload {
  expected_version: number;
  name_tr?: string | null;
  name_en?: string | null;
  is_paid?: boolean | null;
  deducts_from_balance?: boolean | null;
  requires_second_approval?: boolean | null;
  second_approval_role?: "hr_officer" | null;
  allow_half_day?: boolean | null;
  min_notice_days?: number | null;
  max_consecutive_days?: number | null;
  clear_max_consecutive_days?: boolean;
  is_active?: boolean | null;
  reason: string;
}

export interface LeavePolicyRead {
  id: string;
  policy_code: string;
  version: number;
  leave_type_id: string;
  min_tenure_months: number;
  max_tenure_months: number | null;
  annual_entitlement_days: string;
  carryover_cap_days: string | null;
  accrual_mode: AccrualMode;
  effective_from: string;
  effective_to: string | null;
  is_active: boolean;
  created_by_user_id: string;
  created_at: string;
  updated_at: string;
}

export interface LeavePolicyCreatePayload {
  policy_code: string;
  leave_type_id: string;
  min_tenure_months: number;
  max_tenure_months?: number | null;
  annual_entitlement_days: string;
  carryover_cap_days?: string | null;
  accrual_mode: AccrualMode;
  effective_from: string;
  effective_to?: string | null;
  is_active: boolean;
  reason: string;
}

export interface LeavePolicyNewVersionPayload {
  min_tenure_months: number;
  max_tenure_months?: number | null;
  annual_entitlement_days: string;
  carryover_cap_days?: string | null;
  accrual_mode: AccrualMode;
  effective_from: string;
  effective_to?: string | null;
  is_active: boolean;
  close_previous_version: boolean;
  reason: string;
}

export interface WorkingDayPreviewPayload {
  calendar_code: string;
  start_date: string;
  end_date: string;
  leave_type_id?: string | null;
  start_half_day: boolean;
  end_half_day: boolean;
}

export interface WorkingDayPreviewRead {
  calendar_code: string;
  start_date: string;
  end_date: string;
  start_half_day: boolean;
  end_half_day: boolean;
  requested_days: string;
  weekend_dates: string[];
  full_holiday_dates: string[];
  half_holiday_dates: string[];
  snapshot: Record<string, unknown>;
  snapshot_json: string;
}

export interface LeaveRequestRead {
  id: string;
  request_number: string;
  employee_user_id: string;
  department_id: string;
  leave_type_id: string;
  accrual_year: number;
  start_date: string;
  end_date: string;
  start_half_day: boolean;
  end_half_day: boolean;
  requested_days: string;
  calendar_snapshot: Record<string, unknown>;
  status: LeaveRequestStatus;
  current_approver_role: string | null;
  current_approver_user_id: string | null;
  reason_safe: string;
  version: number;
  submitted_at: string | null;
  finalized_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface LeaveRequestCreatePayload {
  leave_type_id: string;
  start_date: string;
  end_date: string;
  start_half_day: boolean;
  end_half_day: boolean;
  reason: string;
}

export interface LeaveRequestUpdatePayload {
  expected_version: number;
  leave_type_id?: string | null;
  start_date?: string | null;
  end_date?: string | null;
  start_half_day?: boolean | null;
  end_half_day?: boolean | null;
  reason?: string | null;
}

export interface LeaveRequestDecisionPayload {
  decision: LeaveDecisionAction;
  expected_version: number;
  comment?: string | null;
}

export interface LeaveRequestCancelPayload {
  expected_version: number;
  reason: string;
}

export interface LeaveCancelResultRead {
  leave_request: LeaveRequestRead;
  balance_released_days: string;
  balance_refunded_days: string;
  balance_refunded: boolean;
}

export interface LeaveApprovalEventRead {
  id: string;
  leave_request_id: string;
  event_type: LeaveApprovalEventType;
  from_status: LeaveRequestStatus | null;
  to_status: LeaveRequestStatus;
  actor_id: string;
  actor_role: string;
  audit_log_id: string;
  comment_safe: string | null;
  metadata: Record<string, unknown>;
  created_at: string;
}

export interface LeaveBalanceRead {
  id: string;
  employee_user_id: string;
  leave_type_id: string;
  accrual_year: number;
  entitled_days: string;
  carryover_days: string;
  adjustment_days: string;
  pending_days: string;
  used_days: string;
  available_days: string;
  version: number;
  created_at: string;
  updated_at: string;
}

export interface LeaveBalanceLedgerRead {
  id: string;
  balance_id: string;
  leave_request_id: string | null;
  entry_type: LeaveBalanceLedgerEntryType;
  delta_entitled: string;
  delta_carryover: string;
  delta_adjustment: string;
  delta_pending: string;
  delta_used: string;
  actor_id: string | null;
  actor_role: string | null;
  audit_log_id: string;
  reason_safe: string;
  created_at: string;
}

export interface LeaveAccrualRunPayload {
  employee_user_id: string;
  leave_type_id: string;
  accrual_year: number;
  as_of_date: string;
  prior_unused_days?: string;
  active_months_in_year?: number | null;
  reason: string;
}

export interface LeaveBalanceAdjustPayload {
  expected_version: number;
  delta_days: string;
  reason: string;
}

export interface EmployeeProfileRead {
  id: string;
  user_id: string;
  email: string;
  full_name: string;
  role: Role;
  department_id: string;
  employee_number: string;
  manager_user_id: string | null;
  calendar_code: string;
  job_title: string;
  employment_status: EmploymentStatus;
  hire_date: string | null;
  termination_date: string | null;
  is_restricted_view: boolean;
  version: number;
  created_at: string;
  updated_at: string;
}

export interface EmployeeProfileCreatePayload {
  user_id: string;
  employee_number: string;
  manager_user_id?: string | null;
  calendar_code: string;
  job_title: string;
  employment_status: EmploymentStatus;
  hire_date: string;
  termination_date?: string | null;
}

export interface EmployeeProfileUpdatePayload {
  expected_version: number;
  manager_user_id?: string | null;
  clear_manager?: boolean;
  calendar_code?: string | null;
  job_title?: string | null;
  employment_status?: EmploymentStatus | null;
  hire_date?: string | null;
  termination_date?: string | null;
  clear_termination_date?: boolean;
  reason: string;
}

export type CurrencyCode = "TRY" | "USD" | "EUR";
export type VendorStatus = "APPROVED" | "UNVERIFIED" | "BLOCKED";
export type PurchaseRequestStatus =
  | "DRAFT"
  | "SUBMITTED"
  | "ANALYZING"
  | "IN_REVIEW"
  | "NEEDS_REVISION"
  | "APPROVED"
  | "REJECTED"
  | "CANCELLED";

export type FindingSeverity = "INFO" | "WARNING" | "HIGH" | "BLOCKING";
export type FindingDataSource = "SYSTEM_RECORD" | "COMPUTED" | "USER_DECLARED";

export type DocumentType = "QUOTE" | "INVOICE" | "SPEC" | "CONTRACT" | "OTHER";
export type DocumentMetadataSource = "USER_DECLARED" | "AI_EXTRACTED" | "HUMAN_VERIFIED";

export interface DocumentRead {
  id: string;
  request_id: string;
  uploaded_by: string;
  doc_type: DocumentType;
  metadata_source: DocumentMetadataSource;
  original_filename_sanitized: string;
  mime_type_verified: string;
  size_bytes: number;
  sha256_hash: string;
  page_count: number | null;
  image_width: number | null;
  image_height: number | null;
  document_number: string | null;
  vendor_tax_id_declared: string | null;
  document_amount: string | null;
  document_currency: CurrencyCode | null;
  document_date: string | null;
  valid_until: string | null;
  is_active: boolean;
  uploaded_at: string;
}

export interface DocumentUploadPayload {
  file: File;
  doc_type: DocumentType;
  document_number?: string | null;
  vendor_tax_id_declared?: string | null;
  /** Exact Decimal string (never JS float). */
  document_amount?: string | null;
  document_currency?: CurrencyCode | null;
  document_date?: string | null;
  valid_until?: string | null;
}

export interface DocumentMetadataUpdatePayload {
  expected_request_version: number;
  doc_type: DocumentType;
  document_number?: string | null;
  vendor_tax_id_declared?: string | null;
  /** Exact Decimal string (JSON floats are rejected by backend Pydantic v2). */
  document_amount?: string | null;
  document_currency?: CurrencyCode | null;
  document_date?: string | null;
  valid_until?: string | null;
}

export interface DocumentDeactivatePayload {
  expected_request_version: number;
  reason: string;
}

export interface VendorRead {
  id: string;
  name: string;
  tax_id: string | null;
  status: VendorStatus;
  default_currency: CurrencyCode;
  notes: string | null;
  created_by: string;
  created_at: string;
  updated_at: string;
}

export interface VendorCreatePayload {
  name: string;
  tax_id?: string | null;
  status: VendorStatus;
  default_currency: CurrencyCode;
  notes?: string | null;
}

export interface VendorStatusUpdatePayload {
  status: VendorStatus;
  notes?: string | null;
  reason: string;
}

export interface BudgetCreatePayload {
  department_id: string;
  fiscal_year: number;
  fiscal_quarter: number;
  category: string;
  currency: "TRY";
  /** Exact Decimal string >= 0 (JSON floats are rejected by backend Pydantic v2). */
  allocated_amount: string;
}

export interface BudgetUpdatePayload {
  /** Exact Decimal string >= 0 (JSON floats are rejected by backend Pydantic v2). */
  allocated_amount: string;
  expected_version: number;
  reason: string;
}

export interface FXRateRead {
  id: string;
  from_currency: CurrencyCode;
  to_currency: CurrencyCode;
  rate: string;
  effective_date: string;
  source: string;
  created_by: string;
  created_at: string;
}

export interface FXRateUpsertPayload {
  from_currency: CurrencyCode;
  to_currency: CurrencyCode;
  /** Exact positive Decimal string up to 6 decimal places (JSON floats are rejected). */
  rate: string;
  effective_date: string;
  source: string;
}

export interface PurchaseRequestItemInput {
  description: string;
  /** Exact Decimal string (JSON floats are rejected by backend Pydantic v2). */
  quantity: string;
  unit: string;
  /** Exact Decimal string (JSON floats are rejected by backend Pydantic v2). */
  unit_price: string;
  /** Exact Decimal string in [0, 1], e.g. "0.2000". */
  tax_rate: string;
}

export interface PurchaseRequestCreatePayload {
  title: string;
  description: string;
  category: string;
  currency: CurrencyCode;
  /** Exact Decimal string (JSON floats are rejected by backend Pydantic v2). */
  declared_amount: string;
  vendor_id?: string | null;
  vendor_name_input?: string | null;
  fiscal_year: number;
  fiscal_quarter: number;
  needed_by_date?: string | null;
  items: PurchaseRequestItemInput[];
}

export interface PurchaseRequestUpdatePayload extends PurchaseRequestCreatePayload {
  expected_version: number;
}

export interface PurchaseRequestCancelPayload {
  expected_version: number;
  reason: string;
}

export interface PurchaseRequestSubmitPayload {
  expected_version: number;
}

export interface SubmitRequestResponse {
  request_id: string;
  request_number: string;
  status: PurchaseRequestStatus;
  version: number;
  workflow: ApprovalWorkflowRead;
}

export interface ValidationFindingRead {
  id: string;
  rule_code: string;
  passed: boolean;
  severity: FindingSeverity;
  data_source: FindingDataSource;
  title: string;
  detail: string;
  policy_ref: string;
  field_path: string | null;
  evidence: Record<string, unknown>;
  created_at: string;
}

export interface RuleEvaluationRead {
  id: string;
  request_id: string;
  triggered_by: string;
  request_version: number;
  documents_digest: string;
  has_blocking_findings: boolean;
  risk_score: number;
  risk_level: RiskLevel;
  recommended_approval_chain: string[];
  evaluated_at: string;
  findings: ValidationFindingRead[];
}

export interface PurchaseRequestRead {
  id: string;
  request_number: string;
  requester_id: string;
  department_id: string;
  vendor_id: string | null;
  vendor_name_input: string | null;
  title: string;
  description: string;
  category: string;
  currency: CurrencyCode;
  declared_amount: string;
  computed_subtotal: string;
  computed_tax_total: string;
  computed_total: string;
  base_currency: CurrencyCode;
  fx_rate_used: string | null;
  fx_rate_date: string | null;
  base_currency_amount: string | null;
  fiscal_year: number;
  fiscal_quarter: number;
  needed_by_date: string | null;
  status: PurchaseRequestStatus;
  risk_level: RiskLevel | null;
  risk_score: number | null;
  version: number;
  submitted_at: string | null;
  finalized_at: string | null;
  created_at: string;
  updated_at: string;
  items: PurchaseRequestItemRead[];
}

export interface BudgetRead {
  id: string;
  department_id: string;
  fiscal_year: number;
  fiscal_quarter: number;
  category: string;
  currency: CurrencyCode;
  allocated_amount: string;
  committed_amount: string;
  spent_amount: string;
  available_amount: string;
  version: number;
  created_at: string;
  updated_at: string;
}

export type AuditEventCategory =
  | "AUTH_SECURITY"
  | "IDENTITY_ADMIN"
  | "BUSINESS_OPERATIONS";

export type AuditActorType = "USER" | "SYSTEM";

export interface AuditLogRead {
  id: string;
  sequence_no: number;
  event_category: AuditEventCategory;
  event_type: string;
  actor_type: AuditActorType;
  actor_id: string | null;
  actor_role: string | null;
  entity_type: string;
  entity_id: string;
  correlation_id: string;
  ip_address: string | null;
  payload: Record<string, unknown>;
  prev_hash: string;
  entry_hash: string;
  created_at: string;
}

export interface AuditLogListResponse {
  items: AuditLogRead[];
  total: number;
  limit: number;
  offset: number;
}

export interface AuditVerifyResponse {
  valid: boolean;
  checked_count: number;
  last_sequence_no: number;
  first_broken_sequence: number | null;
  reason: string | null;
  verified_at: string;
}

export interface StorageReconciliationReport {
  stale_temp_files: string[];
  orphan_files: string[];
  missing_files: string[];
  checked_at: string;
}

export type PolicyRuleType =
  | "QUOTE_THRESHOLDS"
  | "BUDGET_WARNING"
  | "SPLIT_PURCHASE"
  | "FX_STALENESS"
  | "APPROVAL_THRESHOLDS"
  | "AI_PRECHECK_GATE";

export interface PolicyRuleRead {
  id: string;
  rule_code: string;
  name: string;
  version: number;
  rule_type: PolicyRuleType;
  config: Record<string, unknown>;
  is_active: boolean;
  updated_by: string | null;
  created_at: string;
  updated_at: string;
}

export interface PolicyRuleUpdatePayload {
  config: Record<string, unknown>;
  is_active: boolean;
  expected_version?: number;
  reason: string;
}

export interface UserRead {
  id: string;
  email: string;
  full_name: string;
  role: Role;
  department_id: string;
  is_active: boolean;
}

export interface DepartmentRead {
  id: string;
  code: string;
  name: string;
  cost_center: string;
  is_active: boolean;
}

// ---------------------------------------------------------------------------
// Phase 5 / Paket 3D-3 Advisory AI Contracts (backend/app/schemas/ai_*.py)
// ---------------------------------------------------------------------------

export type AIJobType = "DOCUMENT_ANALYSIS" | "REQUEST_SUMMARY";

export type AIJobStatus =
  | "QUEUED"
  | "EXTRACTING_TEXT"
  | "RUNNING_AI"
  | "VALIDATING"
  | "COMPLETED"
  | "STALE"
  | "FAILED"
  | "CANCELLED"
  | "TIMED_OUT";

export type AIJobDeduplicatedBy = "NONE" | "IDEMPOTENCY_KEY" | "ACTIVE_JOB";
export type DetectedLanguage = "tr" | "en" | "mixed" | "unknown";
export type DocumentClassification = "QUOTE" | "INVOICE" | "PROFORMA" | "UNKNOWN";
export type DiscrepancySeverity = "INFO" | "WARNING" | "HIGH";
export type DiscrepancyDataSource =
  | "AI_EXTRACTED_VS_DOC_META"
  | "AI_INTERNAL_MATH"
  | "AI_SECURITY_SIGNAL";
export type ExtractionReviewStatus =
  | "UNVERIFIED"
  | "HUMAN_CONFIRMED"
  | "HUMAN_REJECTED"
  | "HUMAN_CORRECTED";

export interface AIAnalysisTriggerPayload {
  prompt_version?: string;
  max_attempts?: number | null;
}

export interface AIJobCancelPayload {
  reason?: string | null;
}

export interface AIJobPublicRead {
  id: string;
  job_type: AIJobType;
  request_id: string;
  document_id: string | null;
  status: AIJobStatus;
  provider_name: string;
  model_name: string;
  prompt_version: string;
  attempt_count: number;
  max_attempts: number;
  next_retry_at: string | null;
  cancel_requested: boolean;
  error_code: string | null;
  error_detail_safe: string | null;
  requested_by: string;
  started_at: string | null;
  completed_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface AIJobEnqueuePublicResponse {
  job: AIJobPublicRead;
  created: boolean;
  deduplicated_by: AIJobDeduplicatedBy;
}

export interface DocumentDiscrepancyRead {
  id: string;
  analysis_id: string;
  request_id: string;
  document_id: string;
  discrepancy_code: string;
  severity: DiscrepancySeverity;
  field_path: string;
  user_declared_value: string | null;
  ai_extracted_value: string | null;
  evidence_quote: string | null;
  evidence_page: number | null;
  ai_confidence: string | null;
  data_source: DiscrepancyDataSource;
  detail: string;
  created_at: string;
}

export interface DocumentAIAnalysisView {
  id: string;
  job_id: string;
  document_id: string;
  request_id: string;
  document_sha256: string;
  document_metadata_version: number;
  analysis_seq: number;
  is_current: true;
  provider_name: string;
  model_name: string;
  prompt_version: string;
  schema_version: string;
  detected_language: DetectedLanguage;
  document_classification: DocumentClassification;
  overall_confidence: string;
  extracted_fields: Record<string, unknown>;
  normalized_totals: Record<string, string | null>;
  prompt_injection_flagged: boolean;
  discrepancies: DocumentDiscrepancyRead[];
  human_review_status: ExtractionReviewStatus;
  human_verified: boolean;
  needs_human_review: boolean;
  review_reasons: string[];
  advisory_only: true;
  advisory_disclaimer: string;
  created_at: string;
}

export interface RequestAISummaryCitationRead {
  id: string;
  summary_id: string;
  policy_document_id: string;
  policy_chunk_id: string;
  policy_code: string;
  policy_version: number;
  section_ref: string;
  heading: string;
  chunk_sha256: string;
  quoted_excerpt: string;
  citation_order: number;
  created_at: string;
}

export interface RequestAISummaryView {
  id: string;
  job_id: string;
  request_id: string;
  request_version_at_run: number;
  rule_evaluation_id: string | null;
  summary_seq: number;
  is_current: true;
  provider_name: string;
  model_name: string;
  prompt_version: string;
  language: string;
  summary_text: string;
  key_findings: string[];
  discrepancy_highlights: string[];
  recommended_human_checks: string[];
  advisory_only: true;
  is_binding_decision: false;
  disclaimer: string;
  citations: RequestAISummaryCitationRead[];
  created_at: string;
}
