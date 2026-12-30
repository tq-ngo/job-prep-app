import { renderHook, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import type { ReactNode } from "react";
import { POLL_TIMEOUT_MS, useNewsScrape, type TaskStatus } from "@/components/news/useNewsScrape";
import { NEWS_QUERY_KEY } from "@/hooks/useNews";
import { newsApi, tasksApi } from "@/lib/api";

const pending: TaskStatus = { status: "PENDING", result: null, error: null };
const TEST_URL = "https://techcrunch.com/article";

function makeWrapper() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  return { queryClient, wrapper };
}

async function tick(ms = 2000) {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
    vi.advanceTimersByTime(ms);
    await Promise.resolve();
  });
}

describe("useNewsScrape (collapsed submit + poll lifecycle)", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.restoreAllMocks();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("uses newsApi.triggerScrape, tasksApi.getStatus, and default messages when called with no options", async () => {
    const triggerSpy = vi.spyOn(newsApi, "triggerScrape").mockResolvedValueOnce({ task_id: "default-task" });
    const statusSpy = vi
      .spyOn(tasksApi, "getStatus")
      .mockResolvedValueOnce(pending)
      .mockResolvedValueOnce({ status: "FAILURE", result: null, error: "Blocked" });

    const { wrapper } = makeWrapper();
    const { result } = renderHook(() => useNewsScrape(), { wrapper });

    await act(async () => {
      await result.current.run(TEST_URL);
    });
    expect(triggerSpy).toHaveBeenCalledWith(TEST_URL);
    expect(result.current.progress).toBe("Analyzing article content and generating a summary…");

    await tick();
    expect(statusSpy).toHaveBeenCalledWith("default-task");
    expect(result.current.busy).toBe(false);
    expect(result.current.error).toBe("Couldn't analyze that article. The task failed: Blocked");
  });

  it("does not poll until run() returns a task_id", () => {
    const getStatus = vi.fn();
    const { wrapper } = makeWrapper();
    renderHook(
      () =>
        useNewsScrape({
          start: async () => ({ task_id: "task-1" }),
          queuedMessage: "Queued…",
          failureMessage: "Failed.",
          getStatus,
        }),
      { wrapper },
    );
    expect(getStatus).not.toHaveBeenCalled();
  });

  it("tracks progress, invalidates news cache on SUCCESS, and stops polling", async () => {
    const getStatus = vi
      .fn<() => Promise<TaskStatus>>()
      .mockResolvedValueOnce(pending)
      .mockResolvedValueOnce({ ...pending, status: "PROGRESS", meta: { percent: 50, message: "Parsing…" } })
      .mockResolvedValueOnce({ status: "SUCCESS", result: { ok: true }, error: null });

    const { queryClient, wrapper } = makeWrapper();
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");

    const { result } = renderHook(
      () =>
        useNewsScrape({
          start: async () => ({ task_id: "t-1" }),
          queuedMessage: "Queued…",
          failureMessage: "Failed.",
          getStatus,
        }),
      { wrapper },
    );

    await act(async () => {
      await result.current.run(TEST_URL);
    });
    expect(result.current.busy).toBe(true);
    expect(result.current.progress).toBe("Queued…");

    await tick();
    expect(result.current.progress).toBe("Parsing…");

    await tick();
    expect(result.current.busy).toBe(false);
    expect(result.current.error).toBeNull();
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: NEWS_QUERY_KEY });

    await tick(10_000);
    expect(getStatus).toHaveBeenCalledTimes(3);
  });

  it("surfaces FAILURE, soft-fail SUCCESS, and PARTIAL_FAILURE with failure prefix", async () => {
    const cases: Array<[TaskStatus, string]> = [
      [{ status: "FAILURE", result: null, error: "Rate limited" }, "Failed. The task failed: Rate limited"],
      [
        { status: "SUCCESS", result: { status: "failed", error: "Upstream 403" }, error: null },
        "Failed. The task failed: Upstream 403",
      ],
      [
        { status: "PARTIAL_FAILURE", result: null, error: "2 URLs timed out" },
        "Failed. The task partially failed: 2 URLs timed out",
      ],
    ];

    for (const [statusPayload, expectedError] of cases) {
      const getStatus = vi.fn().mockResolvedValueOnce(statusPayload);
      const { wrapper } = makeWrapper();
      const { result } = renderHook(
        () =>
          useNewsScrape({
            start: async () => ({ task_id: "t" }),
            queuedMessage: "Queued…",
            failureMessage: "Failed.",
            getStatus,
          }),
        { wrapper },
      );

      await act(async () => {
        await result.current.run(TEST_URL);
      });
      await tick();
      expect(result.current.busy).toBe(false);
      expect(result.current.error).toBe(expectedError);
      expect(getStatus).toHaveBeenCalledTimes(1);
    }
  });

  it("fails fast on 4xx, tolerates transient network errors up to 3, and enforces timeout", async () => {
    const notFound = { response: { status: 404 } };
    const getStatus404 = vi.fn().mockRejectedValueOnce(notFound);
    const { wrapper: w1 } = makeWrapper();
    const { result: r1 } = renderHook(
      () =>
        useNewsScrape({
          start: async () => ({ task_id: "t-404" }),
          queuedMessage: "Queued…",
          failureMessage: "Failed.",
          getStatus: getStatus404,
        }),
      { wrapper: w1 },
    );
    await act(async () => {
      await r1.current.run(TEST_URL);
    });
    await tick();
    expect(r1.current.error).toBe("Failed. Couldn't check the task's progress.");
    expect(getStatus404).toHaveBeenCalledTimes(1);

    const getStatusNet = vi.fn().mockRejectedValue(new Error("Network error"));
    const { wrapper: w2 } = makeWrapper();
    const { result: r2 } = renderHook(
      () =>
        useNewsScrape({
          start: async () => ({ task_id: "t-net" }),
          queuedMessage: "Queued…",
          failureMessage: "Failed.",
          getStatus: getStatusNet,
        }),
      { wrapper: w2 },
    );
    await act(async () => {
      await r2.current.run(TEST_URL);
    });
    await tick();
    await tick();
    await tick();
    expect(r2.current.error).toContain("Lost contact with the server");
    expect(getStatusNet).toHaveBeenCalledTimes(3);

    const getStatusSlow = vi.fn().mockResolvedValue(pending);
    const { wrapper: w3 } = makeWrapper();
    const { result: r3 } = renderHook(
      () =>
        useNewsScrape({
          start: async () => ({ task_id: "t-slow" }),
          queuedMessage: "Queued…",
          failureMessage: "Failed.",
          getStatus: getStatusSlow,
        }),
      { wrapper: w3 },
    );
    await act(async () => {
      await r3.current.run(TEST_URL);
    });
    vi.setSystemTime(Date.now() + POLL_TIMEOUT_MS + 1000);
    await tick();
    expect(r3.current.error).toContain("taking longer than expected");
  });
});
