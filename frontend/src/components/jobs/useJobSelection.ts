"use client";

import { useCallback, useEffect, useRef, useState, type MouseEvent } from "react";
import type { JobSummary } from "@/lib/api";

export interface UseJobSelectionOptions {
  jobs: JobSummary[];
  /** Current query parameters used to scope desktop default-job pinning. */
  listParams: unknown;
  activeJobId: string | null;
  isDesktop: boolean;
  openJob: (id: string) => void;
  closeJob: (mode?: "push" | "replace") => void;
  /** Called on mobile back navigation to restore focus to the previously open job row. */
  onRestoreListFocus?: (jobId: string) => void;
}

export interface JobSelectionState {
  /** First pinned result shown in the detail pane on desktop when no ?jobId= is selected. */
  defaultJobId: string | null;
  /** Job ID to fetch full details for (explicit selection or desktop default). */
  detailJobId: string | null;
  /** Matching list row for the currently displayed job, if present in the current page. */
  selectedRow: JobSummary | undefined;
  /** Monotonically increasing declarative signal for JobDetailPane to focus its title. */
  focusTitleTrigger: number;
  handleSelect: (job: JobSummary, e: MouseEvent<HTMLAnchorElement>) => void;
  handleBack: () => void;
}

/**
 * Owns Job Board selection, desktop default-job pinning (resistant to SSE prepends),
 * keyboard-vs-mouse title-focus intent, and mobile scroll/back-history restoration.
 */
export function useJobSelection({
  jobs,
  listParams,
  activeJobId,
  isDesktop,
  openJob,
  closeJob,
  onRestoreListFocus,
}: UseJobSelectionOptions): JobSelectionState {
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
  const detailJobId = activeJobId ?? defaultJobId;
  const shownId = activeJobId ?? stableFirstId;
  const selectedRow = jobs.find((j) => j.id === shownId);

  const [focusTitleTrigger, setFocusTitleTrigger] = useState(0);
  const listScrollY = useRef(0);
  const openedFromList = useRef(false);
  const restoreListFocusRef = useRef(onRestoreListFocus);

  useEffect(() => {
    restoreListFocusRef.current = onRestoreListFocus;
  }, [onRestoreListFocus]);

  const handleSelect = useCallback(
    (job: JobSummary, e: MouseEvent<HTMLAnchorElement>) => {
      if (e.detail === 0 || !isDesktop) {
        setFocusTitleTrigger((n) => n + 1);
      }
      listScrollY.current = window.scrollY;
      openedFromList.current = true;
      openJob(job.id);
    },
    [isDesktop, openJob],
  );

  const handleBack = useCallback(() => {
    if (openedFromList.current) window.history.back();
    else closeJob("push");
  }, [closeJob]);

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
    restoreListFocusRef.current?.(prev);
  }, [activeJobId, isDesktop]);

  return {
    defaultJobId,
    detailJobId,
    selectedRow,
    focusTitleTrigger,
    handleSelect,
    handleBack,
  };
}
