import { useCallback, useEffect, useRef } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { newsApi, type NewsArticle, type NewsEvent } from "@/lib/api";
import { useDebouncedInvalidate } from "./useDebouncedInvalidate";
import { useSseStream } from "./useSseStream";

export const NEWS_QUERY_KEY = ["news"] as const;

const STALE_PENDING_AGE_MS = 5 * 60_000;

export function isSummaryPending(article: NewsArticle): boolean {
  return !article.enriched_at && article.summary_status !== "failed";
}

export interface UseLiveNewsFeedOptions {
  initialData?: NewsArticle[];
  initialDataUpdatedAt?: number;
}

export function useLiveNewsFeed({ initialData, initialDataUpdatedAt }: UseLiveNewsFeedOptions = {}) {
  const queryClient = useQueryClient();
  const sseConnectedRef = useRef(false);
  const scheduleInvalidate = useDebouncedInvalidate(NEWS_QUERY_KEY);

  const query = useQuery({
    queryKey: NEWS_QUERY_KEY,
    queryFn: newsApi.list,
    initialData,
    initialDataUpdatedAt,
    staleTime: 60_000,
    refetchInterval: (q) => {
      const pending = q.state.data?.filter(isSummaryPending) ?? [];
      if (pending.length === 0) return false;
      const now = Date.now();
      const hasFreshPending = pending.some((article) => {
        const scraped = Date.parse(article.scraped_at);
        return Number.isNaN(scraped) || now - scraped < STALE_PENDING_AGE_MS;
      });
      if (!hasFreshPending) return 60_000;
      return sseConnectedRef.current ? 15_000 : 5_000;
    },
  });

  const handleEvent = useCallback(
    (event: NewsEvent) => {
      if (event.kind === "pruned") {
        queryClient.invalidateQueries({ queryKey: NEWS_QUERY_KEY });
        return;
      }
      if (
        event.id &&
        (event.kind === "created" || event.kind === "summarized" || event.kind === "failed")
      ) {
        let sawExisting = false;
        queryClient.setQueryData<NewsArticle[]>(NEWS_QUERY_KEY, (old) => {
          if (!old) return old;
          const existing = old.find((a) => a.id === event.id);
          if (existing) {
            sawExisting = true;
            return old.map((a) =>
              a.id === event.id
                ? {
                    ...a,
                    ...(event.title !== undefined ? { title: event.title } : {}),
                    ...(event.url !== undefined ? { url: event.url } : {}),
                    ...(event.source_domain !== undefined ? { source_domain: event.source_domain } : {}),
                    ...(event.published_at !== undefined ? { published_at: event.published_at } : {}),
                    ...(event.scraped_at ? { scraped_at: event.scraped_at } : {}),
                    ...(event.summary !== undefined ? { summary: event.summary } : {}),
                    ...(event.categories !== undefined ? { categories: event.categories } : {}),
                    ...(event.tags !== undefined ? { tags: event.tags } : {}),
                    ...(event.enriched_at !== undefined ? { enriched_at: event.enriched_at } : {}),
                    summary_status:
                      event.summary_status ??
                      (event.kind === "failed" ? "failed" : a.summary_status),
                  }
                : a,
            );
          }
          const incoming: NewsArticle = {
            id: event.id!,
            title: event.title ?? null,
            url: event.url ?? "",
            source_domain: event.source_domain ?? "",
            published_at: event.published_at ?? null,
            scraped_at: event.scraped_at ?? new Date().toISOString(),
            summary: event.summary ?? null,
            categories: event.categories ?? null,
            tags: event.tags ?? null,
            enriched_at: event.enriched_at ?? null,
            summary_status: event.summary_status ?? (event.kind === "failed" ? "failed" : "raw"),
          };
          return [incoming, ...old];
        });
        if (event.kind === "created" || !sawExisting) {
          scheduleInvalidate();
        }
      }
    },
    [queryClient, scheduleInvalidate],
  );

  const { connected: sseConnected } = useSseStream<NewsEvent>({
    path: "/api/v1/stream/news",
    eventName: "news",
    onEvent: handleEvent,
  });

  useEffect(() => {
    sseConnectedRef.current = sseConnected;
  }, [sseConnected]);

  return {
    ...query,
    articles: query.data,
    count: query.data?.length ?? 0,
    sseConnected,
  };
}
