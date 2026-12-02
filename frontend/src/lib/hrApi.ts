/** Typed REST wrappers for all /api/v1/hr endpoints (Phase 6 Step 2D contract). */

import type {
  EmployeeProfileCreatePayload,
  EmployeeProfileRead,
  EmployeeProfileUpdatePayload,
  EmploymentStatus,
  LeaveAccrualRunPayload,
  LeaveApprovalEventRead,
  LeaveBalanceAdjustPayload,
  LeaveBalanceLedgerRead,
  LeaveBalanceRead,
  LeaveCancelResultRead,
  LeavePolicyCreatePayload,
  LeavePolicyNewVersionPayload,
  LeavePolicyRead,
  LeaveRequestCancelPayload,
  LeaveRequestCreatePayload,
  LeaveRequestDecisionPayload,
  LeaveRequestRead,
  LeaveRequestStatus,
  LeaveRequestUpdatePayload,
  LeaveTypeCreatePayload,
  LeaveTypeRead,
  LeaveTypeUpdatePayload,
  PublicHolidayCreatePayload,
  PublicHolidayRead,
  PublicHolidayUpdatePayload,
  WorkCalendarCreatePayload,
  WorkCalendarRead,
  WorkCalendarUpdatePayload,
  WorkingDayPreviewPayload,
  WorkingDayPreviewRead,
} from "../types/api";
import { apiRequest } from "./apiClient";

// ---------------------------------------------------------------------------
// Employee Profiles
// ---------------------------------------------------------------------------

export async function listHrEmployees(params: {
  departmentId?: string;
  employmentStatus?: EmploymentStatus | "";
  managerUserId?: string;
  limit?: number;
  offset?: number;
} = {}): Promise<EmployeeProfileRead[]> {
  return apiRequest<EmployeeProfileRead[]>("/hr/employees", {
    method: "GET",
    query: {
      department_id: params.departmentId || undefined,
      employment_status: params.employmentStatus || undefined,
      manager_user_id: params.managerUserId || undefined,
      limit: params.limit ?? 50,
      offset: params.offset ?? 0,
    },
  });
}

export async function getMyEmployeeProfile(): Promise<EmployeeProfileRead> {
  return apiRequest<EmployeeProfileRead>("/hr/employees/me", { method: "GET" });
}

export async function getEmployeeProfileByUserId(userId: string): Promise<EmployeeProfileRead> {
  return apiRequest<EmployeeProfileRead>(`/hr/employees/${encodeURIComponent(userId)}`, {
    method: "GET",
  });
}

export async function createEmployeeProfile(
  payload: EmployeeProfileCreatePayload
): Promise<EmployeeProfileRead> {
  return apiRequest<EmployeeProfileRead>("/hr/employees", {
    method: "POST",
    body: payload,
  });
}

export async function updateEmployeeProfile(
  userId: string,
  payload: EmployeeProfileUpdatePayload
): Promise<EmployeeProfileRead> {
  return apiRequest<EmployeeProfileRead>(`/hr/employees/${encodeURIComponent(userId)}`, {
    method: "PATCH",
    body: payload,
  });
}

// ---------------------------------------------------------------------------
// Work Calendars & Public Holidays
// ---------------------------------------------------------------------------

export async function listWorkCalendars(includeInactive = false): Promise<WorkCalendarRead[]> {
  return apiRequest<WorkCalendarRead[]>("/hr/work-calendars", {
    method: "GET",
    query: includeInactive ? { include_inactive: true } : undefined,
  });
}

export async function createWorkCalendar(
  payload: WorkCalendarCreatePayload
): Promise<WorkCalendarRead> {
  return apiRequest<WorkCalendarRead>("/hr/work-calendars", {
    method: "POST",
    body: payload,
  });
}

export async function updateWorkCalendar(
  code: string,
  payload: WorkCalendarUpdatePayload
): Promise<WorkCalendarRead> {
  return apiRequest<WorkCalendarRead>(`/hr/work-calendars/${encodeURIComponent(code)}`, {
    method: "PATCH",
    body: payload,
  });
}

export async function listPublicHolidays(params: {
  calendarCode: string;
  year?: number;
  includeInactive?: boolean;
}): Promise<PublicHolidayRead[]> {
  return apiRequest<PublicHolidayRead[]>("/hr/holidays", {
    method: "GET",
    query: {
      calendar_code: params.calendarCode,
      year: params.year,
      include_inactive: params.includeInactive ? true : undefined,
    },
  });
}

export async function createPublicHoliday(
  payload: PublicHolidayCreatePayload
): Promise<PublicHolidayRead> {
  return apiRequest<PublicHolidayRead>("/hr/holidays", {
    method: "POST",
    body: payload,
  });
}

export async function updatePublicHoliday(
  holidayId: string,
  payload: PublicHolidayUpdatePayload
): Promise<PublicHolidayRead> {
  return apiRequest<PublicHolidayRead>(`/hr/holidays/${encodeURIComponent(holidayId)}`, {
    method: "PATCH",
    body: payload,
  });
}

// ---------------------------------------------------------------------------
// Leave Types, Versioned Policies & Deterministic Preview
// ---------------------------------------------------------------------------

export async function listLeaveTypes(includeInactive = false): Promise<LeaveTypeRead[]> {
  return apiRequest<LeaveTypeRead[]>("/hr/leave-types", {
    method: "GET",
    query: includeInactive ? { include_inactive: true } : undefined,
  });
}

export async function createLeaveType(
  payload: LeaveTypeCreatePayload
): Promise<LeaveTypeRead> {
  return apiRequest<LeaveTypeRead>("/hr/leave-types", {
    method: "POST",
    body: payload,
  });
}

export async function updateLeaveType(
  leaveTypeId: string,
  payload: LeaveTypeUpdatePayload
): Promise<LeaveTypeRead> {
  return apiRequest<LeaveTypeRead>(`/hr/leave-types/${encodeURIComponent(leaveTypeId)}`, {
    method: "PATCH",
    body: payload,
  });
}

export async function listLeavePolicies(params: {
  leaveTypeId?: string;
  policyCode?: string;
  includeInactive?: boolean;
} = {}): Promise<LeavePolicyRead[]> {
  return apiRequest<LeavePolicyRead[]>("/hr/leave-policies", {
    method: "GET",
    query: {
      leave_type_id: params.leaveTypeId || undefined,
      policy_code: params.policyCode || undefined,
      include_inactive: params.includeInactive ? true : undefined,
    },
  });
}

export async function createLeavePolicy(
  payload: LeavePolicyCreatePayload
): Promise<LeavePolicyRead> {
  return apiRequest<LeavePolicyRead>("/hr/leave-policies", {
    method: "POST",
    body: payload,
  });
}

export async function createLeavePolicyVersion(
  policyCode: string,
  payload: LeavePolicyNewVersionPayload
): Promise<LeavePolicyRead> {
  return apiRequest<LeavePolicyRead>(
    `/hr/leave-policies/${encodeURIComponent(policyCode)}/versions`,
    {
      method: "POST",
      body: payload,
    }
  );
}

export async function deactivateLeavePolicy(
  policyId: string,
  reason: string
): Promise<LeavePolicyRead> {
  return apiRequest<LeavePolicyRead>(
    `/hr/leave-policies/${encodeURIComponent(policyId)}/deactivate`,
    {
      method: "POST",
      body: { reason },
    }
  );
}

export async function previewWorkingDays(
  payload: WorkingDayPreviewPayload
): Promise<WorkingDayPreviewRead> {
  return apiRequest<WorkingDayPreviewRead>("/hr/previews/working-days", {
    method: "POST",
    body: payload,
  });
}

// ---------------------------------------------------------------------------
// Leave Balances & Ledger
// ---------------------------------------------------------------------------

export async function listMyBalances(params: {
  accrualYear?: number;
  leaveTypeId?: string;
} = {}): Promise<LeaveBalanceRead[]> {
  return apiRequest<LeaveBalanceRead[]>("/hr/balances/me", {
    method: "GET",
    query: {
      accrual_year: params.accrualYear,
      leave_type_id: params.leaveTypeId || undefined,
    },
  });
}

export async function listHrBalances(params: {
  employeeUserId?: string;
  departmentId?: string;
  accrualYear?: number;
  leaveTypeId?: string;
  limit?: number;
  offset?: number;
} = {}): Promise<LeaveBalanceRead[]> {
  return apiRequest<LeaveBalanceRead[]>("/hr/balances", {
    method: "GET",
    query: {
      employee_user_id: params.employeeUserId || undefined,
      department_id: params.departmentId || undefined,
      accrual_year: params.accrualYear,
      leave_type_id: params.leaveTypeId || undefined,
      limit: params.limit ?? 50,
      offset: params.offset ?? 0,
    },
  });
}

export async function listLeaveBalanceLedger(
  balanceId: string
): Promise<LeaveBalanceLedgerRead[]> {
  return apiRequest<LeaveBalanceLedgerRead[]>(
    `/hr/balances/${encodeURIComponent(balanceId)}/ledger`,
    { method: "GET" }
  );
}

export async function runLeaveAccrual(
  payload: LeaveAccrualRunPayload,
  idempotencyKey: string
): Promise<LeaveBalanceRead> {
  return apiRequest<LeaveBalanceRead>("/hr/balances/accrue", {
    method: "POST",
    body: payload,
    idempotencyKey,
  });
}

export async function adjustLeaveBalance(
  balanceId: string,
  payload: LeaveBalanceAdjustPayload,
  idempotencyKey: string
): Promise<LeaveBalanceRead> {
  return apiRequest<LeaveBalanceRead>(
    `/hr/balances/${encodeURIComponent(balanceId)}/adjust`,
    {
      method: "POST",
      body: payload,
      idempotencyKey,
    }
  );
}

// ---------------------------------------------------------------------------
// Leave Requests & Approval Workflow
// ---------------------------------------------------------------------------

export async function listHrLeaveRequests(params: {
  mineOnly?: boolean;
  employeeUserId?: string;
  status?: LeaveRequestStatus | "";
  leaveTypeId?: string;
  fromDate?: string;
  toDate?: string;
  limit?: number;
  offset?: number;
} = {}): Promise<LeaveRequestRead[]> {
  return apiRequest<LeaveRequestRead[]>("/hr/leave-requests", {
    method: "GET",
    query: {
      mine_only: params.mineOnly ? true : undefined,
      employee_user_id: params.employeeUserId || undefined,
      status: params.status || undefined,
      leave_type_id: params.leaveTypeId || undefined,
      from_date: params.fromDate || undefined,
      to_date: params.toDate || undefined,
      limit: params.limit ?? 50,
      offset: params.offset ?? 0,
    },
  });
}

export async function listPendingLeaveRequests(
  limit = 50,
  offset = 0
): Promise<LeaveRequestRead[]> {
  return apiRequest<LeaveRequestRead[]>("/hr/leave-requests/pending-approvals", {
    method: "GET",
    query: { limit, offset },
  });
}

export async function getLeaveRequestById(leaveRequestId: string): Promise<LeaveRequestRead> {
  return apiRequest<LeaveRequestRead>(
    `/hr/leave-requests/${encodeURIComponent(leaveRequestId)}`,
    { method: "GET" }
  );
}

export async function listLeaveRequestEvents(
  leaveRequestId: string
): Promise<LeaveApprovalEventRead[]> {
  return apiRequest<LeaveApprovalEventRead[]>(
    `/hr/leave-requests/${encodeURIComponent(leaveRequestId)}/events`,
    { method: "GET" }
  );
}

export async function createLeaveRequest(
  payload: LeaveRequestCreatePayload,
  idempotencyKey: string
): Promise<LeaveRequestRead> {
  return apiRequest<LeaveRequestRead>("/hr/leave-requests", {
    method: "POST",
    body: payload,
    idempotencyKey,
  });
}

export async function updateLeaveRequest(
  leaveRequestId: string,
  payload: LeaveRequestUpdatePayload
): Promise<LeaveRequestRead> {
  return apiRequest<LeaveRequestRead>(
    `/hr/leave-requests/${encodeURIComponent(leaveRequestId)}`,
    {
      method: "PATCH",
      body: payload,
    }
  );
}

export async function submitLeaveRequest(
  leaveRequestId: string,
  expectedVersion: number,
  idempotencyKey: string
): Promise<LeaveRequestRead> {
  return apiRequest<LeaveRequestRead>(
    `/hr/leave-requests/${encodeURIComponent(leaveRequestId)}/submit`,
    {
      method: "POST",
      body: { expected_version: expectedVersion },
      idempotencyKey,
    }
  );
}

export async function decideLeaveRequest(
  leaveRequestId: string,
  payload: LeaveRequestDecisionPayload,
  idempotencyKey: string
): Promise<LeaveRequestRead> {
  return apiRequest<LeaveRequestRead>(
    `/hr/leave-requests/${encodeURIComponent(leaveRequestId)}/decide`,
    {
      method: "POST",
      body: payload,
      idempotencyKey,
    }
  );
}

export async function cancelLeaveRequest(
  leaveRequestId: string,
  payload: LeaveRequestCancelPayload,
  idempotencyKey: string
): Promise<LeaveCancelResultRead> {
  return apiRequest<LeaveCancelResultRead>(
    `/hr/leave-requests/${encodeURIComponent(leaveRequestId)}/cancel`,
    {
      method: "POST",
      body: payload,
      idempotencyKey,
    }
  );
}
