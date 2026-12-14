import { cookies } from "next/headers";
import type { User } from "@/lib/api";

/**
 * Base URL for server-side fetches (server components, ISR). The browser
 * talks to the same-origin /api through nginx; the server can't, so it uses
 * the backend's address on the internal network.
 */
export const INTERNAL_API_URL = process.env.INTERNAL_API_URL || "http://localhost:8000";

export interface ServerSeedResult<T> {
  data?: T;
  updatedAt?: number;
}

export type ServerSessionResolution =
  | { status: "authenticated"; user: User }
  | { status: "unauthenticated" }
  | { status: "unavailable" };

/**
 * Authenticated per-user SSR seed fetch. Always forwards caller cookies with
 * `cache: "no-store"` and extracts the response `Date` header for React Query
 * `initialDataUpdatedAt`. Falls back to `{}` on non-OK or network errors.
 */
export async function fetchServerSeed<T>(
  path: string,
  query?: URLSearchParams,
): Promise<ServerSeedResult<T>> {
  try {
    const cookieHeader = (await cookies()).toString();
    const qs = query?.toString();
    const url = `${INTERNAL_API_URL}${path}${qs ? `?${qs}` : ""}`;
    const res = await fetch(url, {
      headers: cookieHeader ? { cookie: cookieHeader } : {},
      cache: "no-store",
    });
    if (!res.ok) return {};
    const data = (await res.json()) as T;
    const updatedAt = Date.parse(res.headers.get("date") ?? "") || undefined;
    return { data, updatedAt };
  } catch {
    return {};
  }
}

/**
 * Authoritative server-side session verification against `/api/v1/auth/me`.
 *
 * Fails CLOSED (`unavailable`) on 5xx / 429 / network outages so a revoked or
 * disabled session can never bypass this check during a backend hiccup.
 */
export async function resolveServerSession(): Promise<ServerSessionResolution> {
  const cookieHeader = (await cookies()).toString();
  if (!cookieHeader) return { status: "unauthenticated" };
  try {
    const res = await fetch(`${INTERNAL_API_URL}/api/v1/auth/me`, {
      headers: { cookie: cookieHeader },
      cache: "no-store",
    });
    if (res.status === 401 || res.status === 403) {
      return { status: "unauthenticated" };
    }
    if (!res.ok) {
      return { status: "unavailable" };
    }
    const user = (await res.json()) as User;
    return { status: "authenticated", user };
  } catch {
    return { status: "unavailable" };
  }
}
