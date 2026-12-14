/**
 * Shared auth cookie names and resume-redirect path used across Edge `proxy.ts`,
 * SSR layouts, and browser session transport. Edge-safe (no Node/Next imports).
 */
export const ACCESS_COOKIE_NAME = "access_token";
export const CSRF_COOKIE_NAME = "csrf_token";
export const RESUME_GUARD_COOKIE_NAME = "auth_resume_attempt";
export const AUTH_RESUME_PATH = "/api/v1/auth/resume";

export function buildAuthResumeUrl(nextPath: string): string {
  return `${AUTH_RESUME_PATH}?next=${encodeURIComponent(nextPath)}`;
}
