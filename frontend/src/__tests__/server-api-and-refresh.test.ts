import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { apiClient, authApi } from "@/lib/api";
import { fetchServerSeed, resolveServerSession } from "@/lib/server-api";

let mockCookieHeader = "";

vi.mock("next/headers", () => ({
  cookies: vi.fn(async () => ({
    toString: () => mockCookieHeader,
  })),
}));

describe("SSR seeding (lib/server-api.ts)", () => {
  const originalFetch = global.fetch;

  beforeEach(() => {
    mockCookieHeader = "access_token=abc; csrf_token=xyz";
    vi.clearAllMocks();
  });

  afterEach(() => {
    global.fetch = originalFetch;
  });

  it("fetchServerSeed forwards cookies with cache: no-store and extracts Date updatedAt", async () => {
    const serverDate = "Sun, 13 Dec 2026 18:00:00 GMT";
    const fetchSpy = vi.fn().mockResolvedValue(
      new Response(JSON.stringify([{ id: "1" }]), {
        status: 200,
        headers: { "content-type": "application/json", date: serverDate },
      }),
    );
    global.fetch = fetchSpy as unknown as typeof fetch;

    const result = await fetchServerSeed<Array<{ id: string }>>("/api/v1/news/");
    expect(result.data).toEqual([{ id: "1" }]);
    expect(result.updatedAt).toBe(Date.parse(serverDate));
    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining("/api/v1/news/"),
      expect.objectContaining({
        cache: "no-store",
        headers: { cookie: mockCookieHeader },
      }),
    );
  });

  it("fetchServerSeed returns empty object on non-OK or network error", async () => {
    global.fetch = vi.fn().mockResolvedValue(new Response("err", { status: 503 })) as unknown as typeof fetch;
    expect(await fetchServerSeed("/api/v1/news/")).toEqual({});

    global.fetch = vi.fn().mockRejectedValue(new Error("ECONNREFUSED")) as unknown as typeof fetch;
    expect(await fetchServerSeed("/api/v1/news/")).toEqual({});
  });

  it("resolveServerSession fails closed on 5xx and marks 401/403 or empty cookies unauthenticated", async () => {
    mockCookieHeader = "";
    expect(await resolveServerSession()).toEqual({ status: "unauthenticated" });

    mockCookieHeader = "access_token=expired";
    global.fetch = vi.fn().mockResolvedValue(new Response("", { status: 401 })) as unknown as typeof fetch;
    expect(await resolveServerSession()).toEqual({ status: "unauthenticated" });

    global.fetch = vi.fn().mockResolvedValue(new Response("", { status: 502 })) as unknown as typeof fetch;
    expect(await resolveServerSession()).toEqual({ status: "unavailable" });
  });
});

describe("Single-flight client refresh (lib/api.ts)", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("coalesces concurrent authApi.refresh calls into a single POST", async () => {
    let resolvePost!: (val: unknown) => void;
    const postSpy = vi.spyOn(apiClient, "post").mockImplementation(
      () =>
        new Promise((resolve) => {
          resolvePost = resolve;
        }),
    );

    const p1 = authApi.refresh();
    const p2 = authApi.refresh();

    expect(postSpy).toHaveBeenCalledTimes(1);
    expect(postSpy).toHaveBeenCalledWith("/api/v1/auth/refresh");

    resolvePost({ status: 200, data: {} });
    await Promise.all([p1, p2]);
  });
});
