"use client";

import { useEffect, useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { newsApi, tasksApi } from "@/lib/api";
import { apiErrorMessage, errorStatus } from "@/lib/errors";
import { NEWS_QUERY_KEY } from "@/hooks/useNews";

export type TaskStatus = Awaited<ReturnType<typeof tasksApi.getStatus>>;

const POLL_INTERVAL_MS = 2000;
/** Scrapes are capped at 30 min server-side, but nobody watches a spinner that long. */
export const POLL_TIMEOUT_MS = 10 * 60 * 1000;
/** Consecutive network failures tolerated before giving up (a blip shouldn't). */
const MAX_NETWORK_ERRORS = 3;

const DEFAULT_QUEUED_MESSAGE = "Analyzing article content and generating a summary…";
const DEFAULT_FAILURE_MESSAGE = "Couldn't analyze that article.";

export interface NewsScrapeOptions {
  /** Status shown once the task is queued, until it reports progress. */
  queuedMessage?: string;
  /** Prefix for a failure, e.g. "Couldn't analyze that article." */
  failureMessage?: string;
  /** Injectable scrape-trigger adapter (defaults to `newsApi.triggerScrape`). */
  start?: (url: string) => Promise<{ task_id?: string }>;
  /** Injectable task-status adapter (defaults to `tasksApi.getStatus`). */
  getStatus?: (taskId: string) => Promise<TaskStatus>;
}

/**
 * Deep news scrape module: submits a crawl URL, polls its Celery task until
 * completion (handling progress, soft failures, 4xx fail-fast, transient
 * network blips, and timeouts), and invalidates the news feed cache when done.
 */
export function useNewsScrape({
  queuedMessage = DEFAULT_QUEUED_MESSAGE,
  failureMessage = DEFAULT_FAILURE_MESSAGE,
  start = newsApi.triggerScrape,
  getStatus = tasksApi.getStatus,
}: NewsScrapeOptions = {}) {
  const queryClient = useQueryClient();
  const [taskId, setTaskId] = useState<string | null>(null);
  const [progress, setProgress] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const getStatusRef = useRef(getStatus);

  useEffect(() => {
    getStatusRef.current = getStatus;
  }, [getStatus]);

  useEffect(() => {
    if (!taskId) return;

    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let networkErrors = 0;
    const deadline = Date.now() + POLL_TIMEOUT_MS;

    const fail = (detail: string) => {
      if (cancelled) return;
      setTaskId(null);
      setProgress(null);
      setError(`${failureMessage} ${detail}`);
    };

    const succeed = () => {
      if (cancelled) return;
      setTaskId(null);
      setProgress(null);
      queryClient.invalidateQueries({ queryKey: NEWS_QUERY_KEY });
    };

    async function poll() {
      if (cancelled) return;
      if (Date.now() > deadline) {
        fail("This is taking longer than expected. It may still finish in the background; check back later.");
        return;
      }

      try {
        const result = await getStatusRef.current(taskId!);
        if (cancelled) return;
        networkErrors = 0;

        if (result.status === "SUCCESS") {
          const payload = result.result as { status?: string; error?: string; message?: string } | null;
          if (payload && typeof payload === "object" && (payload.status === "failed" || payload.status === "error")) {
            const detail = payload.error || payload.message || "Unknown error";
            fail(`The task failed: ${detail}`);
            return;
          }
          succeed();
          return;
        }
        if (result.status === "PARTIAL_FAILURE") {
          fail(result.error ? `The task partially failed: ${result.error}` : "Some items could not be processed.");
          return;
        }
        if (result.status === "FAILURE" || result.status === "REVOKED") {
          fail(result.error ? `The task failed: ${result.error}` : "The task failed.");
          return;
        }
        if (result.status === "PROGRESS" && result.meta) {
          setProgress(result.meta.message || queuedMessage);
        }
      } catch (err) {
        if (cancelled) return;
        const status = errorStatus(err);
        if (status !== undefined && status < 500 && status !== 429) {
          fail("Couldn't check the task's progress.");
          return;
        }
        if (++networkErrors >= MAX_NETWORK_ERRORS) {
          fail("Lost contact with the server while checking progress. The task may still finish; refresh later.");
          return;
        }
      }

      if (!cancelled) timer = setTimeout(poll, POLL_INTERVAL_MS);
    }

    poll();

    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [taskId, failureMessage, queuedMessage, queryClient]);

  const mutation = useMutation({
    mutationFn: (url: string) => start(url),
    onMutate: () => setError(null),
    onSuccess: (data) => {
      if (data?.task_id) {
        setTaskId(data.task_id);
        setProgress(queuedMessage);
      } else {
        setTaskId(null);
        setProgress(null);
        queryClient.invalidateQueries({ queryKey: NEWS_QUERY_KEY });
      }
    },
    onError: (err) => setError(apiErrorMessage(err, { fallback: `${failureMessage} Try again in a moment.` })),
  });

  return {
    run: mutation.mutateAsync,
    busy: mutation.isPending || !!taskId,
    progress: mutation.isPending ? null : progress,
    error,
    dismissError: () => setError(null),
  };
}
