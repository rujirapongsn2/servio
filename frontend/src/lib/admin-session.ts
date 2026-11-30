import { useEffect } from "react";

const SESSION_KEYS = ["adminToken", "adminUsername", "isSuperAdmin", "isOperatorOnly", "isWorkspaceOnly", "isViewerOnly", "canManageUsers"];

export function clearAdminSession() {
  for (const key of SESSION_KEYS) localStorage.removeItem(key);
}

export function tokenExpired(token: string, now = Date.now()): boolean {
  try {
    const payload: unknown = JSON.parse(atob(token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/")));
    const exp = typeof payload === "object" && payload !== null && "exp" in payload ? payload.exp : undefined;
    return typeof exp === "number" && exp * 1000 <= now;
  } catch {
    return false;
  }
}

// The backend marks a rejected admin token with a Bearer challenge. The login call and
// "current password is incorrect" also answer 401, so only a challenged non-login admin call counts.
export function isSessionRejection(url: string, response: Pick<Response, "status" | "headers">): boolean {
  let path: string;
  try {
    path = new URL(url, "http://local").pathname;
  } catch {
    return false;
  }
  return response.status === 401 && path.startsWith("/api/admin/") && path !== "/api/admin/auth/login"
    && /^bearer/i.test(response.headers.get("www-authenticate") ?? "");
}

export function loginPathAfterExpiry(location: Pick<Location, "pathname" | "search">): string {
  return `/admin/login?expired=1&next=${encodeURIComponent(location.pathname + location.search)}`;
}

export function safeNextPath(next: string | null): string | null {
  return next && next.startsWith("/admin") && !next.startsWith("/admin/login") && !next.includes("//") && !next.includes("\\") ? next : null;
}

const SESSION_EXPIRED_EVENT = "admin-session-expired";

// Pages fetch from their own effects, which run before the layout's, so the guard wraps fetch at module load.
export function installSessionGuard() {
  if (typeof window === "undefined" || "sessionGuard" in window.fetch) return;
  const original = window.fetch;
  const guarded = async (input: RequestInfo | URL, init?: RequestInit) => {
    const response = await original(input, init);
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    if (isSessionRejection(url, response)) window.dispatchEvent(new Event(SESSION_EXPIRED_EVENT));
    return response;
  };
  window.fetch = Object.assign(guarded, { sessionGuard: true });
}

export function useSessionExpiry(active: boolean, onExpired: () => void) {
  useEffect(() => {
    if (!active) return;
    const check = () => {
      const token = localStorage.getItem("adminToken");
      if (token && tokenExpired(token)) onExpired();
    };
    const onVisible = () => { if (document.visibilityState === "visible") check(); };
    window.addEventListener(SESSION_EXPIRED_EVENT, onExpired);
    window.addEventListener("focus", check);
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      window.removeEventListener(SESSION_EXPIRED_EVENT, onExpired);
      window.removeEventListener("focus", check);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [active, onExpired]);
}
