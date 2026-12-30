/**
 * Shared auth cookie names and unauthenticated redirect policy used across Edge
 * `proxy.ts`, SSR layouts, and browser session transport. Edge-safe (no Node/Next imports).
 */
export const ACCESS_COOKIE_NAME = "access_token";
export const CSRF_COOKIE_NAME = "csrf_token";
export const RESUME_GUARD_COOKIE_NAME = "auth_resume_attempt";
export const AUTH_RESUME_PATH = "/api/v1/auth/resume";
export const LOGIN_PATH = "/login";

export interface CookieStoreLike {
  has?: (name: string) => boolean;
}

export type UnauthenticatedRedirectAction = "resume" | "login";

export interface UnauthenticatedRedirectDecision {
  action: UnauthenticatedRedirectAction;
  pathname: string;
  search: string;
  url: string;
}

export function canAttemptAuthResume(cookies: CookieStoreLike): boolean {
  if (typeof cookies.has !== "function") {
    return false;
  }
  return cookies.has(CSRF_COOKIE_NAME) && !cookies.has(RESUME_GUARD_COOKIE_NAME);
}

export function buildAuthResumeUrl(nextPath: string): string {
  return `${AUTH_RESUME_PATH}?next=${encodeURIComponent(nextPath)}`;
}

export function buildLoginUrl(nextPath: string, reason?: string): string {
  const search = reason
    ? `?next=${encodeURIComponent(nextPath)}&reason=${encodeURIComponent(reason)}`
    : `?next=${encodeURIComponent(nextPath)}`;
  return `${LOGIN_PATH}${search}`;
}

export function resolveUnauthenticatedRedirect(
  cookies: CookieStoreLike,
  nextPath: string,
  options?: { loginReason?: string },
): UnauthenticatedRedirectDecision {
  if (canAttemptAuthResume(cookies)) {
    const search = `?next=${encodeURIComponent(nextPath)}`;
    return {
      action: "resume",
      pathname: AUTH_RESUME_PATH,
      search,
      url: `${AUTH_RESUME_PATH}${search}`,
    };
  }

  const search = options?.loginReason
    ? `?next=${encodeURIComponent(nextPath)}&reason=${encodeURIComponent(options.loginReason)}`
    : `?next=${encodeURIComponent(nextPath)}`;
  return {
    action: "login",
    pathname: LOGIN_PATH,
    search,
    url: `${LOGIN_PATH}${search}`,
  };
}
