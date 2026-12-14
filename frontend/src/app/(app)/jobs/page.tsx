import { Suspense } from "react";
import type { JobListResponse } from "@/lib/api";
import { parseJobFilters, toListParams } from "@/lib/job-filters";
import { fetchServerSeed } from "@/lib/server-api";
import { JobListSkeleton } from "@/components/jobs/JobList";
import JobFeed from "./JobFeed";

type SearchParams = Record<string, string | string[] | undefined>;

export default async function JobsPage({ searchParams }: { searchParams: Promise<SearchParams> }) {
  const params = await searchParams;
  const filters = parseJobFilters((k) => {
    const v = params[k];
    if (Array.isArray(v)) return v[0] ?? null;
    return typeof v === "string" ? v : null;
  });

  const query = new URLSearchParams(
    Object.entries(toListParams(filters)).map(([k, v]) => [k, String(v)]),
  );
  const { data: initialData, updatedAt: initialDataUpdatedAt } =
    await fetchServerSeed<JobListResponse>("/api/v1/jobs/", query);

  return (
    <Suspense fallback={<JobListSkeleton />}>
      <JobFeed initialData={initialData} initialDataUpdatedAt={initialDataUpdatedAt} initialFilters={filters} />
    </Suspense>
  );
}
