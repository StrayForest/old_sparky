"use client";

import {
  createContext,
  type ReactNode,
  type RefObject,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState
} from "react";
import { registerPlatformUnauthorizedHandler } from "@/lib/auth-session-signal";
import { PlatformApiError, platformApiRequest, resetPlatformCsrfToken } from "@/lib/platform-api";
import type { PlatformUser } from "@/lib/platform-types";

export type AuthStatus = "authenticated" | "anonymous" | "unavailable";

type AuthUserPatch = Partial<PlatformUser> | ((user: PlatformUser) => PlatformUser);

type LogoutGuard = {
  settleEdits: () => Promise<boolean>;
  setLeaving: (value: boolean) => void;
};

type AuthContextValue = {
  status: AuthStatus;
  user: PlatformUser | null;
  clearUser: () => void;
  logoutGuard: RefObject<LogoutGuard | null>;
  refreshUser: () => Promise<void>;
  setUser: (user: PlatformUser | null) => void;
  updateUser: (userId: string, patch: AuthUserPatch) => void;
};

const AuthContext = createContext<AuthContextValue | null>(null);

export function createAuthSessionActions(
  setUser: (user: PlatformUser | null) => void,
  setStatus: (status: AuthStatus) => void,
) {
  let pending: AbortController | null = null;

  function cancelRefresh() {
    pending?.abort();
    pending = null;
  }

  function replaceUser(nextUser: PlatformUser | null) {
    cancelRefresh();
    if (!nextUser) {
      resetPlatformCsrfToken();
    }
    setUser(nextUser);
    setStatus(nextUser ? "authenticated" : "anonymous");
  }

  async function refreshUser() {
    cancelRefresh();
    const controller = new AbortController();
    pending = controller;
    try {
      const nextUser = await platformApiRequest<PlatformUser>("/users/me", { signal: controller.signal });
      if (!controller.signal.aborted) replaceUser(nextUser);
    } catch (error) {
      if (controller.signal.aborted) return;
      if (error instanceof PlatformApiError && error.status === 401) {
        replaceUser(null);
        return;
      }
      setStatus("unavailable");
      throw error;
    } finally {
      if (pending === controller) pending = null;
    }
  }

  return { replaceUser, refreshUser, cancelRefresh };
}

export function AuthProvider({
  children,
  initialStatus,
  initialUser
}: {
  children: ReactNode;
  initialStatus: AuthStatus;
  initialUser: PlatformUser | null;
}) {
  // Root layouts persist across client navigation. Intentionally use the
  // server value only as the initializer so a route transition cannot reset a
  // newer login/logout/profile mutation to a loading or anonymous state.
  const [user, setUser] = useState<PlatformUser | null>(initialUser);
  const [status, setStatus] = useState<AuthStatus>(initialStatus);
  const logoutGuard = useRef<LogoutGuard | null>(null);
  const [{ replaceUser, refreshUser, cancelRefresh }] = useState(
    () => createAuthSessionActions(setUser, setStatus)
  );
  const clearUser = useCallback(() => replaceUser(null), [replaceUser]);
  const updateUser = useCallback((userId: string, patch: AuthUserPatch) => {
    setUser((current) => {
      if (!current || current.id !== userId) {
        return current;
      }
      return typeof patch === "function" ? patch(current) : { ...current, ...patch };
    });
  }, []);
  useEffect(() => {
    const unregister = registerPlatformUnauthorizedHandler(clearUser);
    return () => {
      unregister();
      cancelRefresh();
    };
  }, [cancelRefresh, clearUser]);
  const value = useMemo(
    () => ({ status, user, clearUser, logoutGuard, refreshUser, setUser: replaceUser, updateUser }),
    [clearUser, refreshUser, replaceUser, status, updateUser, user]
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const value = useContext(AuthContext);
  if (!value) {
    throw new Error("useAuth must be used inside AuthProvider.");
  }
  return value;
}
