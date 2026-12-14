import { useCallback } from "react";
import { keepPreviousData, useQuery, useQueryClient } from "@tanstack/react-query";
import { jobsApi, type Job, type JobEvent, type JobListResponse, type JobSummary } from "@/lib/api";
import { sameFilters, toListParams, type JobFilters, type JobListParams } from "@/lib/job-filters";
import { useDebouncedInvalidate } from "./useDebouncedInvalidate";
import { useSseStream } from "./useSseStream";

export type { JobListParams };

export const JOBS_QUERY_KEY = ["jobs"] as const;
export const jobQueryKey = (id: string) => ["job", id] as const;

const JOBS_STALE_TIME = 1000 * 60 * 5;
const MAX_DISPLAY_TOTAL = 500;

function isUnfilteredDatePageOne(params: JobListParams | undefined): boolean {
  if (!params) return false;
  return (
    (params.page ?? 1) === 1 &&
    !params.q &&
    !params.category &&
    !params.source &&
    !params.work_type &&
    !params.sponsorship &&
    !params.skill &&
    !params.is_remote &&
    (!params.sort_by || params.sort_by === "date")
  );
}

export function useJobs(
  params: JobListParams,
  options: { initialData?: JobListResponse; initialDataUpdatedAt?: number } = {},
) {
  return useQuery({
    queryKey: [...JOBS_QUERY_KEY, params],
    queryFn: () => jobsApi.list(params),
    staleTime: JOBS_STALE_TIME,
    // Background polling fallback to guarantee constant data freshness alongside live SSE
    refetchInterval: 60_000,
    initialData: options.initialData,
    initialDataUpdatedAt: options.initialDataUpdatedAt,
    placeholderData: keepPreviousData,
  });
}

export interface UseLiveJobsFeedOptions {
  initialData?: JobListResponse;
  initialDataUpdatedAt?: number;
  initialFilters?: JobFilters;
}

/**
 * Deep live jobs feed module: owns SSR seed matching, paginated query caching,
 * SSE `created`/`enriched` cache reconciliation, 500-row display cap, and
 * 300ms debounced invalidation.
 */
export function useLiveJobsFeed(
  filters: JobFilters,
  { initialData, initialDataUpdatedAt, initialFilters }: UseLiveJobsFeedOptions = {},
) {
  const queryClient = useQueryClient();
  const scheduleInvalidate = useDebouncedInvalidate(JOBS_QUERY_KEY);

  const seeded = Boolean(initialData && initialFilters && sameFilters(initialFilters, filters));
  const listParams = toListParams(filters);
  const query = useJobs(listParams, seeded ? { initialData, initialDataUpdatedAt } : {});

  const handleEvent = useCallback(
    (event: JobEvent) => {
      if (event.kind === "created") {
        queryClient.setQueriesData<JobListResponse>(
          {
            queryKey: JOBS_QUERY_KEY,
            predicate: (q) => isUnfilteredDatePageOne(q.queryKey[1] as JobListParams | undefined),
          },
          (old) => {
            if (!old) return old;
            if (old.items.some((job) => job.id === event.id)) return old;

            const newJob: JobSummary = {
              id: event.id,
              title: event.title,
              company: event.company,
              company_domain: event.company_domain ?? null,
              location: event.location,
              skills: event.skills ?? [],
              apply_url: event.apply_url,
              source: event.source,
              is_remote: event.is_remote,
              sponsorship_status: event.sponsorship_status ?? null,
              sponsorship_label: event.sponsorship_label ?? null,
              category: event.category ?? null,
              posted_at: event.posted_at ?? null,
              scraped_at: new Date().toISOString(),
              salary_min: event.salary_min ?? null,
              salary_max: event.salary_max ?? null,
              salary_currency: event.salary_currency ?? "USD",
              salary_period: (event.salary_period as "hour" | "year") ?? null,
            };

            const hitCap = Boolean(old.capped) || old.total >= MAX_DISPLAY_TOTAL;
            const nextTotal = hitCap ? Math.min(old.total, MAX_DISPLAY_TOTAL) : old.total + 1;
            const maxItems = old.page_size || old.items.length + 1;

            return {
              ...old,
              total: nextTotal,
              capped: hitCap || nextTotal >= MAX_DISPLAY_TOTAL ? true : old.capped,
              items: [newJob, ...old.items].slice(0, maxItems),
            };
          },
        );
        scheduleInvalidate();
      } else if (event.kind === "enriched") {
        const patch = {
          skills: event.skills,
          ...(event.location !== undefined ? { location: event.location } : {}),
          ...(event.is_remote !== undefined ? { is_remote: event.is_remote } : {}),
          ...(event.sponsorship_status !== undefined ? { sponsorship_status: event.sponsorship_status } : {}),
          ...(event.sponsorship_label !== undefined ? { sponsorship_label: event.sponsorship_label } : {}),
          ...(event.category !== undefined ? { category: event.category } : {}),
          ...(event.salary_min !== undefined ? { salary_min: event.salary_min } : {}),
          ...(event.salary_max !== undefined ? { salary_max: event.salary_max } : {}),
          ...(event.salary_currency !== undefined ? { salary_currency: event.salary_currency } : {}),
          ...(event.salary_period !== undefined
            ? { salary_period: (event.salary_period as "hour" | "year" | null) ?? null }
            : {}),
        };

        queryClient.setQueriesData<JobListResponse>({ queryKey: JOBS_QUERY_KEY }, (old) => {
          if (!old) return old;
          return {
            ...old,
            items: old.items.map((job) => (job.id === event.id ? { ...job, ...patch } : job)),
          };
        });
        queryClient.setQueryData<Job>(jobQueryKey(event.id), (old) => {
          if (!old) return old;
          return { ...old, ...patch };
        });
        queryClient.invalidateQueries({ queryKey: jobQueryKey(event.id) });
      }
    },
    [queryClient, scheduleInvalidate],
  );

  const { connected: sseConnected } = useSseStream<JobEvent>({
    path: "/api/v1/stream/jobs/alerts",
    eventName: "job",
    onEvent: handleEvent,
  });

  return {
    ...query,
    jobs: query.data?.items ?? [],
    listParams,
    sseConnected,
  };
}

/**
 * Full job (with description) for the detail pane. The feed row is shown as
 * placeholder data, so the header and metadata render instantly while the
 * description loads.
 */
export function useJob(id: string | null, placeholder?: JobSummary) {
  return useQuery({
    queryKey: jobQueryKey(id ?? ""),
    queryFn: () => jobsApi.get(id!),
    enabled: !!id,
    staleTime: JOBS_STALE_TIME,
    placeholderData: placeholder ? { ...placeholder, description: null } : undefined,
  });
}

export function usePrefetchJob() {
  const queryClient = useQueryClient();
  return (id: string) =>
    queryClient.prefetchQuery({
      queryKey: jobQueryKey(id),
      queryFn: () => jobsApi.get(id),
      staleTime: JOBS_STALE_TIME,
    });
}
