import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { renderHook, act, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import type { JobEvent, JobListResponse, NewsArticle, NewsEvent } from "@/lib/api";
import type { JobFilters } from "@/lib/job-filters";
import { useLiveJobsFeed } from "@/hooks/useJobs";
import { isSummaryPending, useLiveNewsFeed } from "@/hooks/useNews";

const sseHandlers: Record<string, ((event: unknown) => void) | undefined> = {};

vi.mock("@/hooks/useSseStream", () => ({
  useSseStream: ({
    eventName,
    onEvent,
  }: {
    eventName: string;
    onEvent?: (event: unknown) => void;
  }) => {
    sseHandlers[eventName] = onEvent;
    return { connected: true };
  },
}));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    jobsApi: {
      ...actual.jobsApi,
      list: vi.fn(),
    },
    newsApi: {
      ...actual.newsApi,
      list: vi.fn(),
    },
  };
});

function makeWrapper(client: QueryClient) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  };
}

describe("Deep live feed modules (useLiveJobsFeed & useLiveNewsFeed)", () => {
  beforeEach(() => {
    Object.keys(sseHandlers).forEach((k) => delete sseHandlers[k]);
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("reconciles created and enriched job SSE events into the seeded page-1 cache", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const initialData: JobListResponse = {
      items: [
        {
          id: "j-1",
          title: "SWE Intern",
          company: "Acme",
          company_domain: "acme.com",
          location: "Remote",
          skills: [],
          apply_url: "https://acme.com/1",
          source: "github",
          is_remote: true,
          sponsorship_status: null,
          sponsorship_label: null,
          category: null,
          posted_at: null,
          scraped_at: "2026-12-13T10:00:00Z",
          salary_min: null,
          salary_max: null,
          salary_currency: "USD",
          salary_period: null,
        },
      ],
      total: 1,
      page: 1,
      page_size: 30,
      pages: 1,
      capped: false,
    };

    const defaultFilters: JobFilters = {
      q: "",
      category: "",
      source: "",
      work_type: "",
      sponsorship: "",
      skill: "",
      sort_by: "date",
      remote: false,
      page: 1,
    };
    const { result } = renderHook(
      () =>
        useLiveJobsFeed(defaultFilters, {
          initialData,
          initialDataUpdatedAt: Date.now(),
          initialFilters: defaultFilters,
        }),
      { wrapper: makeWrapper(client) },
    );

    expect(result.current.jobs).toHaveLength(1);
    expect(result.current.sseConnected).toBe(true);

    act(() => {
      const created: JobEvent = {
        kind: "created",
        id: "j-2",
        title: "ML Intern",
        company: "Beta",
        location: "NYC",
        skills: ["Python"],
        apply_url: "https://beta.com/2",
        source: "github",
        is_remote: false,
      };
      sseHandlers.job?.(created);
    });

    await waitFor(() => {
      expect(result.current.jobs.map((j) => j.id)).toEqual(["j-2", "j-1"]);
    });

    act(() => {
      const enriched: JobEvent = {
        kind: "enriched",
        id: "j-1",
        title: "SWE Intern",
        company: "Acme",
        location: "Remote",
        skills: ["TypeScript", "Go"],
        apply_url: "https://acme.com/1",
        source: "github",
        is_remote: true,
      };
      sseHandlers.job?.(enriched);
    });

    await waitFor(() => {
      const updated = result.current.jobs.find((j) => j.id === "j-1");
      expect(updated?.skills).toEqual(["TypeScript", "Go"]);
    });
  });

  it("reconciles created, summarized, and failed news SSE events into the news cache", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const initial: NewsArticle[] = [
      {
        id: "n-1",
        title: "AI Chips Launch",
        url: "https://news.example/1",
        source_domain: "news.example",
        published_at: null,
        scraped_at: new Date().toISOString(),
        summary: null,
        categories: null,
        tags: null,
        enriched_at: null,
        summary_status: "queued",
      },
    ];
    expect(isSummaryPending(initial[0])).toBe(true);

    const { result } = renderHook(
      () => useLiveNewsFeed({ initialData: initial, initialDataUpdatedAt: Date.now() }),
      { wrapper: makeWrapper(client) },
    );

    act(() => {
      const summarized: NewsEvent = {
        kind: "summarized",
        id: "n-1",
        summary: "Fast chips announced.",
        enriched_at: "2026-12-13T12:00:00Z",
        summary_status: "enriched",
      };
      sseHandlers.news?.(summarized);
    });

    await waitFor(() => {
      expect(result.current.articles?.[0].summary).toBe("Fast chips announced.");
      expect(isSummaryPending(result.current.articles![0])).toBe(false);
    });

    act(() => {
      const failed: NewsEvent = {
        kind: "failed",
        id: "n-2",
        title: "Broken Article",
        url: "https://news.example/2",
        source_domain: "news.example",
        summary_status: "failed",
      };
      sseHandlers.news?.(failed);
    });

    await waitFor(() => {
      const added = result.current.articles?.find((a) => a.id === "n-2");
      expect(added?.summary_status).toBe("failed");
      expect(isSummaryPending(added!)).toBe(false);
    });
  });
});
