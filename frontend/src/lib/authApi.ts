/** Typed API wrappers for backend /api/v1/auth, /notifications, and overview sources. */

import type {
  AuditLogListResponse,
  BudgetRead,
  DepartmentRead,
  EmployeeProfileRead,
  LeaveBalanceRead,
  LeaveRequestRead,
  LoginPayload,
  LogoutResponse,
  NotificationRead,
  OperationalTaskRead,
  PendingApprovalItemRead,
  PurchaseRequestRead,
  TokenResponse,
  UserMeResponse,
  UserRead,
} from "../types/api";
import { apiRequest, clearAccessToken, setAccessToken } from "./apiClient";

export async function loginWithPassword(payload: LoginPayload): Promise<TokenResponse> {
  const token = await apiRequest<TokenResponse>("/auth/login", {
    method: "POST",
    body: payload,
    includeCredentials: true,
    skipAuthHeader: true,
    skipAuthRefresh: true,
  });
  setAccessToken(token.access_token);
  return token;
}

export async function fetchCurrentUser(): Promise<UserMeResponse> {
  return apiRequest<UserMeResponse>("/auth/me", { method: "GET" });
}

export async function logoutCurrentSession(): Promise<LogoutResponse | null> {
  try {
    return await apiRequest<LogoutResponse>("/auth/logout", {
      method: "POST",
      includeCredentials: true,
      includeCsrf: true,
      skipAuthRefresh: true,
    });
  } finally {
    clearAccessToken();
  }
}

export async function logoutAllSessions(): Promise<LogoutResponse | null> {
  try {
    return await apiRequest<LogoutResponse>("/auth/logout-all", {
      method: "POST",
      includeCredentials: true,
      includeCsrf: true,
      skipAuthRefresh: true,
    });
  } finally {
    clearAccessToken();
  }
}

export async function fetchNotifications(params?: {
  unreadOnly?: boolean;
  limit?: number;
}): Promise<NotificationRead[]> {
  return apiRequest<NotificationRead[]>("/notifications", {
    method: "GET",
    query: {
      unread_only: params?.unreadOnly ?? false,
      limit: params?.limit ?? 50,
    },
  });
}

export async function markNotificationAsRead(
  notificationId: string
): Promise<NotificationRead> {
  return apiRequest<NotificationRead>(`/notifications/${notificationId}/read`, {
    method: "POST",
  });
}

// ---------------------------------------------------------------------------
// Overview Read-Only Data Sources (Real /api/v1 endpoints only)
// ---------------------------------------------------------------------------

export async function fetchMyTasks(limit = 50): Promise<OperationalTaskRead[]> {
  return apiRequest<OperationalTaskRead[]>("/tasks", {
    method: "GET",
    query: { limit },
  });
}

export async function fetchPendingProcurementApprovals(
  limit = 50
): Promise<PendingApprovalItemRead[]> {
  return apiRequest<PendingApprovalItemRead[]>("/approvals/pending", {
    method: "GET",
    query: { limit },
  });
}

export async function fetchPendingLeaveApprovals(
  limit = 50
): Promise<LeaveRequestRead[]> {
  return apiRequest<LeaveRequestRead[]>("/hr/leave-requests/pending-approvals", {
    method: "GET",
    query: { limit },
  });
}

export async function fetchMyLeaveBalances(): Promise<LeaveBalanceRead[]> {
  return apiRequest<LeaveBalanceRead[]>("/hr/balances/me", { method: "GET" });
}

export async function fetchMyLeaveRequests(limit = 20): Promise<LeaveRequestRead[]> {
  return apiRequest<LeaveRequestRead[]>("/hr/leave-requests", {
    method: "GET",
    query: { mine_only: true, limit },
  });
}

export async function fetchEmployeeProfiles(limit = 50): Promise<EmployeeProfileRead[]> {
  return apiRequest<EmployeeProfileRead[]>("/hr/employees", {
    method: "GET",
    query: { limit },
  });
}

export async function fetchPurchaseRequests(): Promise<PurchaseRequestRead[]> {
  return apiRequest<PurchaseRequestRead[]>("/requests", { method: "GET" });
}

export async function fetchBudgets(): Promise<BudgetRead[]> {
  return apiRequest<BudgetRead[]>("/budgets", { method: "GET" });
}

export async function fetchAuditLogsSummary(limit = 10): Promise<AuditLogListResponse> {
  return apiRequest<AuditLogListResponse>("/audit/logs", {
    method: "GET",
    query: { limit, offset: 0 },
  });
}

export async function fetchUsersList(): Promise<UserRead[]> {
  return apiRequest<UserRead[]>("/users", { method: "GET" });
}

export async function fetchDepartmentsList(): Promise<DepartmentRead[]> {
  return apiRequest<DepartmentRead[]>("/departments", { method: "GET" });
}
