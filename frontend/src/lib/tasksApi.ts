/** Typed REST wrappers for /api/v1/tasks endpoints (Phase 6 Step 1B contract). */

import type {
  DepartmentRead,
  OperationalTaskAssignmentUpdatePayload,
  OperationalTaskCreatePayload,
  OperationalTaskEventRead,
  OperationalTaskRead,
  OperationalTaskStatusUpdatePayload,
  TaskPriority,
  TaskStatus,
  TaskType,
  UserRead,
} from "../types/api";
import { apiRequest } from "./apiClient";

export interface ListTasksParams {
  status?: TaskStatus | "";
  priority?: TaskPriority | "";
  taskType?: TaskType | "";
  overdueOnly?: boolean;
  limit?: number;
  offset?: number;
}

export async function listTasks(params: ListTasksParams = {}): Promise<OperationalTaskRead[]> {
  return apiRequest<OperationalTaskRead[]>("/tasks", {
    method: "GET",
    query: {
      status: params.status || undefined,
      priority: params.priority || undefined,
      task_type: params.taskType || undefined,
      overdue_only: params.overdueOnly ? true : undefined,
      limit: params.limit ?? 100,
      offset: params.offset ?? 0,
    },
  });
}

export async function getTaskById(taskId: string): Promise<OperationalTaskRead> {
  return apiRequest<OperationalTaskRead>(`/tasks/${encodeURIComponent(taskId)}`, {
    method: "GET",
  });
}

export async function listTaskEvents(taskId: string): Promise<OperationalTaskEventRead[]> {
  return apiRequest<OperationalTaskEventRead[]>(`/tasks/${encodeURIComponent(taskId)}/events`, {
    method: "GET",
  });
}

export async function createTask(
  payload: OperationalTaskCreatePayload,
  idempotencyKey: string
): Promise<OperationalTaskRead> {
  return apiRequest<OperationalTaskRead>("/tasks", {
    method: "POST",
    body: payload,
    idempotencyKey,
  });
}

export async function updateTaskStatus(
  taskId: string,
  payload: OperationalTaskStatusUpdatePayload,
  idempotencyKey: string
): Promise<OperationalTaskRead> {
  return apiRequest<OperationalTaskRead>(`/tasks/${encodeURIComponent(taskId)}/status`, {
    method: "PATCH",
    body: payload,
    idempotencyKey,
  });
}

export async function updateTaskAssignment(
  taskId: string,
  payload: OperationalTaskAssignmentUpdatePayload,
  idempotencyKey: string
): Promise<OperationalTaskRead> {
  return apiRequest<OperationalTaskRead>(`/tasks/${encodeURIComponent(taskId)}/assignment`, {
    method: "PATCH",
    body: payload,
    idempotencyKey,
  });
}

export async function listAccessibleDepartments(): Promise<DepartmentRead[]> {
  return apiRequest<DepartmentRead[]>("/departments", { method: "GET" });
}

export async function listAccessibleUsers(departmentId?: string): Promise<UserRead[]> {
  return apiRequest<UserRead[]>("/users", {
    method: "GET",
    query: departmentId ? { department_id: departmentId } : undefined,
  });
}
