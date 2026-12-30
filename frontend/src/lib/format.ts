import type { JobSummary } from "@/lib/api";
import { getJobSponsorship, type SponsorshipInfo } from "@/lib/sponsorship";

// Fixed locale and time zone: server and browser must format identically,
// or the server-rendered text and the hydrated text disagree. UTC is also
// what the dates mean: postings are calendar dates stored as midnight UTC,
// which a US browser's local zone turned into the previous day.
const LOCALE = "en-US";

const dateFormat = new Intl.DateTimeFormat(LOCALE, { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
const relativeFormat = new Intl.RelativeTimeFormat(LOCALE, { numeric: "auto" });

/** "Mar 1, 2026" */
export function formatDate(iso: string): string {
  return dateFormat.format(new Date(iso));
}

const DAY = 86_400_000;
const UNITS: [Intl.RelativeTimeFormatUnit, number][] = [
  ["year", 365 * DAY],
  ["month", 30 * DAY],
  ["week", 7 * DAY],
  ["day", DAY],
];

/**
 * "today", "yesterday", "3 days ago", "last week"... Day granularity:
 * posting dates are often date-only, so hours would be false precision.
 */
export function formatPostedAgo(iso: string, now: number = Date.now()): string {
  const elapsed = now - new Date(iso).getTime();
  if (elapsed < DAY) return "today";
  for (const [unit, ms] of UNITS) {
    if (elapsed >= ms) return relativeFormat.format(-Math.floor(elapsed / ms), unit);
  }
  return "today";
}

/**
 * Compact minute-granularity relative time: "just now", "5m ago", "2h ago", "3d ago".
 */
export function formatTimeAgo(iso: string, now: number = Date.now()): string {
  const minutes = Math.floor((now - new Date(iso).getTime()) / 60_000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  return `${Math.floor(hours / 24)}d ago`;
}

/** "$60 – $75/hr", "$120,000/yr", or null when the posting lists no pay. */
export function formatPay(job: Pick<JobSummary, "salary_min" | "salary_max" | "salary_period">): string | null {
  const { salary_min: lo, salary_max: hi, salary_period: period } = job;
  if (!lo && !hi) return null;
  const fmt = (n: number) => `$${n.toLocaleString(LOCALE)}`;
  const range = lo && hi && lo !== hi ? `${fmt(lo)} – ${fmt(hi)}` : fmt((lo || hi)!);
  return period === "hour" ? `${range}/hr` : period === "year" ? `${range}/yr` : range;
}

/** Location line for a job, falling back to "Remote" or a placeholder. */
export function formatLocation(job: Pick<JobSummary, "location" | "is_remote">, fallback = "Location unspecified"): string {
  return job.location || (job.is_remote ? "Remote" : fallback);
}

export type WorkTypeLabel = "Remote" | "Hybrid" | "On-site";

/**
 * Derive a display work-type label using explicit `work_type` first, then
 * `is_remote`, then location text hints, falling back to "On-site".
 */
export function formatWorkType(
  job: Pick<JobSummary, "work_type" | "is_remote" | "location">,
): WorkTypeLabel {
  if (job.work_type === "remote") return "Remote";
  if (job.work_type === "hybrid") return "Hybrid";
  if (job.work_type === "onsite") return "On-site";
  if (job.is_remote) return "Remote";
  const loc = job.location?.toLowerCase();
  if (loc?.includes("remote")) return "Remote";
  if (loc?.includes("hybrid")) return "Hybrid";
  return "On-site";
}

export interface JobDisplayMeta {
  pay: string | null;
  location: string;
  workType: WorkTypeLabel;
  showRemoteBadge: boolean;
  sponsorship: SponsorshipInfo | null;
}

type JobDisplayInput = Pick<
  JobSummary,
  | "title"
  | "location"
  | "is_remote"
  | "work_type"
  | "salary_min"
  | "salary_max"
  | "salary_period"
  | "sponsorship_status"
  | "sponsorship_label"
> & { description?: string | null };

/** Consolidated presentation metadata shared by list rows and detail views. */
export function getJobDisplayMeta(
  job: JobDisplayInput,
  options?: { locationFallback?: string },
): JobDisplayMeta {
  return {
    pay: formatPay(job),
    location: formatLocation(job, options?.locationFallback),
    workType: formatWorkType(job),
    showRemoteBadge: Boolean(job.is_remote && job.location),
    sponsorship: getJobSponsorship(job),
  };
}
