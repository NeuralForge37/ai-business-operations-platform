/**
 * Authentication state provider:
 * - Access token stays strictly in JS memory via apiClient.
 * - Restores session silently via /auth/refresh ONLY when csrf_token cookie is present.
 * - Clears React Query cache completely on logout or session expiry.
 */

import { useQueryClient } from "@tanstack/react-query";
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import {
  clearAccessToken,
  onSessionExpired,
  readCsrfCookie,
  refreshAccessToken,
} from "../lib/apiClient";
import {
  fetchCurrentUser,
  loginWithPassword,
  logoutAllSessions,
  logoutCurrentSession,
} from "../lib/authApi";
import type { LoginPayload, UserMeResponse } from "../types/api";

export type AuthStatus = "initializing" | "authenticated" | "unauthenticated";

export interface AuthContextValue {
  status: AuthStatus;
  user: UserMeResponse | null;
  login: (payload: LoginPayload) => Promise<UserMeResponse>;
  logout: () => Promise<void>;
  logoutAll: () => Promise<void>;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const [status, setStatus] = useState<AuthStatus>("initializing");
  const [user, setUser] = useState<UserMeResponse | null>(null);

  const resetClientSession = useCallback(() => {
    clearAccessToken();
    setUser(null);
    setStatus("unauthenticated");
    queryClient.clear();
  }, [queryClient]);

  useEffect(() => {
    const unsubscribe = onSessionExpired(() => {
      setUser(null);
      setStatus("unauthenticated");
      queryClient.clear();
    });
    return unsubscribe;
  }, [queryClient]);

  useEffect(() => {
    let active = true;

    async function bootstrapSession() {
      if (!readCsrfCookie()) {
        if (active) {
          setStatus("unauthenticated");
        }
        return;
      }
      try {
        await refreshAccessToken();
        const me = await fetchCurrentUser();
        if (active) {
          setUser(me);
          setStatus("authenticated");
        }
      } catch {
        if (active) {
          resetClientSession();
        }
      }
    }

    void bootstrapSession();
    return () => {
      active = false;
    };
  }, [resetClientSession]);

  const login = useCallback(
    async (payload: LoginPayload): Promise<UserMeResponse> => {
      await loginWithPassword(payload);
      const me = await fetchCurrentUser();
      queryClient.clear();
      setUser(me);
      setStatus("authenticated");
      return me;
    },
    [queryClient]
  );

  const logout = useCallback(async (): Promise<void> => {
    try {
      await logoutCurrentSession();
    } catch {
      // Even if network fails, client state and query cache must be cleared
    } finally {
      resetClientSession();
    }
  }, [resetClientSession]);

  const logoutAll = useCallback(async (): Promise<void> => {
    try {
      await logoutAllSessions();
    } catch {
      // Always clear local session even on error
    } finally {
      resetClientSession();
    }
  }, [resetClientSession]);

  const value = useMemo<AuthContextValue>(
    () => ({ status, user, login, logout, logoutAll }),
    [status, user, login, logout, logoutAll]
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error("useAuth must be used within AuthProvider.");
  }
  return ctx;
}
