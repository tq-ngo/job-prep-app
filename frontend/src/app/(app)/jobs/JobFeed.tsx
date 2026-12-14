"use client";

import { useEffect, useRef, useState, type MouseEvent } from "react";
import { Briefcase } from "lucide-react";
import type { JobListResponse, JobSummary } from "@/lib/api";
import { hasActiveFilters, type JobFilters } from "@/lib/job-filters";
import { useJob, useLiveJobsFeed } from "@/hooks/useJobs";
import { DESKTOP_QUERY, useMediaQuery } from "@/hooks/useMediaQuery";
import Alert from "@/components/ui/Alert";
import { Button } from "@/components/ui/Button";
import { cn } from "@/components/ui/cn";
import EmptyState from "@/components/ui/EmptyState";
import JobDetailPane from "@/components/jobs/JobDetailPane";
import JobFeedToolbar from "@/components/jobs/JobFeedToolbar";
import JobList, { JobListSkeleton } from "@/components/jobs/JobList";
import JobListPagination from "@/components/jobs/JobListPagination";
import { useJobFeedUrlState } from "@/components/jobs/useJobFeedUrlState";

interface JobFeedProps {
  initialData?: JobListResponse;
  initialDataUpdatedAt?: number;
  /** The filters the server fetched initialData for (from the same URL). */
  initialFilters?: JobFilters;
}

/**
 * List and detail side by side (lg+), or one at a time below lg: the list,
 * or the selected job with a way back. Which one shows is pure CSS keyed on
 * ?jobId=, so the server HTML is already right for every screen size.
 */
export default function JobFeed({ initialData, initialDataUpdatedAt, initialFilters }: JobFeedProps) {
  const { filters, activeJobId, setFilter, clearFilters, setPage, jobHref, openJob, closeJob } = useJobFeedUrlState();
  const isDesktop = useMediaQuery(DESKTOP_QUERY);

  const { data, jobs, listParams, isLoading, isError, isPlaceholderData, refetch, sseConnected } = useLiveJobsFeed(filters, {
    initialData,
    initialDataUpdatedAt,
    initialFilters,
  });

  const listPaneRef = useRef<HTMLElement>(null);
  const scrollListToTop = () => {
    listPaneRef.current?.scrollTo?.({ top: 0 });
    if (!isDesktop) window.scrollTo({ top: 0 });
  };

  const handlePage = (page: number) => {
    setPage(page);
    scrollListToTop();
  };

  // ── Selection ──────────────────────────────────────────────────────────
  // With nothing selected, desktop shows the first result without writing to
  // the URL. Track the first seen job per filter signature during render (same
  // pattern as SearchBox) so an SSE prepend doesn't yank a reader mid-read and
  // avoids calling setState inside an effect.
  const filterSignature = JSON.stringify(listParams);
  const firstJobId = jobs[0]?.id ?? null;
  const [pinnedDefault, setPinnedDefault] = useState<{ sig: string; id: string | null }>({
    sig: filterSignature,
    id: firstJobId,
  });

  const pinnedStillVisible =
    pinnedDefault.sig === filterSignature &&
    pinnedDefault.id !== null &&
    jobs.some((j) => j.id === pinnedDefault.id);

  const stableFirstId = pinnedStillVisible ? pinnedDefault.id : firstJobId;

  if (pinnedDefault.sig !== filterSignature || (!pinnedStillVisible && pinnedDefault.id !== firstJobId)) {
    setPinnedDefault({ sig: filterSignature, id: firstJobId });
  }

  const defaultJobId = !activeJobId && isDesktop ? stableFirstId : null;
  const shownId = activeJobId ?? stableFirstId;
  const row = jobs.find((j) => j.id === shownId);
  const detail = useJob(activeJobId ?? defaultJobId, row);
  const shownJob = detail.data ?? row ?? null;

  const focusTitleRequestRef = useRef(false);
  const listScrollY = useRef(0);
  const openedFromList = useRef(false);

  const handleSelect = (job: JobSummary, e: MouseEvent<HTMLAnchorElement>) => {
    focusTitleRequestRef.current = e.detail === 0 || !isDesktop;
    listScrollY.current = window.scrollY;
    openedFromList.current = true;
    openJob(job.id);
  };

  const handleBack = () => {
    if (openedFromList.current) window.history.back();
    else closeJob("push");
  };

  const prevActiveJobId = useRef(activeJobId);
  useEffect(() => {
    const prev = prevActiveJobId.current;
    prevActiveJobId.current = activeJobId;
    if (activeJobId || !prev) {
      if (activeJobId && !prev && !isDesktop) window.scrollTo({ top: 0 });
      return;
    }
    openedFromList.current = false;
    if (isDesktop) return;
    window.scrollTo({ top: listScrollY.current });
    document.querySelector<HTMLElement>(`a[data-job-id="${CSS.escape(prev)}"]`)?.focus({ preventScroll: true });
  }, [activeJobId, isDesktop]);

  const totalLabel = data
    ? `${data.total}${data.capped ? "+" : ""} roles`
    : isError
      ? "Unavailable"
      : "Loading…";
  const filtered = hasActiveFilters(filters);

  return (
    <div className="bg-surface text-on-surface font-sans flex flex-col lg:h-[calc(100dvh-3.5rem)]">
      {/* Keep a page-level h1 in the accessibility tree when mobile replaces the toolbar with the detail pane. */}
      {activeJobId && <h1 className="sr-only lg:hidden">Job Board</h1>}

      <JobFeedToolbar
        className={activeJobId ? "hidden lg:block" : undefined}
        filters={filters}
        onFilter={setFilter}
        onClearAll={clearFilters}
        totalLabel={totalLabel}
        liveConnected={sseConnected}
      />

      <div className="flex-1 min-h-0 w-full lg:flex border-t border-outline-variant">
        <section
          ref={listPaneRef}
          aria-label="Results"
          className={cn(
            "flex-col lg:flex lg:w-[400px] xl:w-[440px] lg:shrink-0 lg:border-r border-outline-variant lg:overflow-y-auto",
            activeJobId ? "hidden" : "flex",
          )}
        >
          {isError && (
            <Alert
              variant="error"
              className="m-4"
              action={
                <Button variant="outlined" size="sm" onClick={() => refetch()}>
                  Retry
                </Button>
              }
            >
              Couldn&apos;t load jobs. Check your connection and try again.
            </Alert>
          )}

          {isLoading ? (
            <>
              <p role="status" className="sr-only">
                Loading jobs
              </p>
              <JobListSkeleton />
            </>
          ) : jobs.length === 0 && !isError ? (
            <EmptyState
              icon={<Briefcase size={20} strokeWidth={1.5} />}
              title="No positions found"
              description={
                filters.q
                  ? `No job matches for "${filters.q}". Try a different keyword or clear your filters.`
                  : filtered
                    ? "No roles match these filters."
                    : "The board is waiting for new postings from the background crawlers."
              }
              action={
                filtered && (
                  <Button variant="outlined" size="sm" onClick={clearFilters}>
                    Clear filters
                  </Button>
                )
              }
            />
          ) : (
            <>
              <JobList
                jobs={jobs}
                activeJobId={activeJobId}
                defaultJobId={defaultJobId}
                jobHref={jobHref}
                onSelect={handleSelect}
                stale={isPlaceholderData}
              />
              {data && (
                <JobListPagination
                  page={filters.page}
                  pages={data.pages}
                  total={data.total}
                  capped={data.capped}
                  onPage={handlePage}
                />
              )}
            </>
          )}
        </section>

        <JobDetailPane
          className={activeJobId ? "flex" : "hidden lg:flex"}
          job={shownJob}
          descriptionLoading={detail.isPlaceholderData || (!detail.data && !detail.isError)}
          loading={isLoading || (!!activeJobId && !shownJob && !detail.isError)}
          unavailable={!!activeJobId && detail.isError && !row}
          onBack={handleBack}
          focusTitleRequestRef={focusTitleRequestRef}
        />
      </div>
    </div>
  );
}
