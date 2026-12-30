import { describe, expect, it } from "vitest";
import { formatDate, formatPay, formatPostedAgo, formatTimeAgo, formatWorkType, getJobDisplayMeta } from "@/lib/format";
import { parseJobFilters, sameFilters, toListParams } from "@/lib/job-filters";

describe("formatPay", () => {
  it("formats hourly, annual and single values", () => {
    expect(formatPay({ salary_min: 60, salary_max: 75, salary_period: "hour" })).toBe("$60 – $75/hr");
    expect(formatPay({ salary_min: 120000, salary_max: 130000, salary_period: "year" })).toBe("$120,000 – $130,000/yr");
    expect(formatPay({ salary_min: 50, salary_max: 50, salary_period: null })).toBe("$50");
    expect(formatPay({ salary_min: null, salary_max: 90, salary_period: "hour" })).toBe("$90/hr");
  });

  it("returns null when pay isn't listed", () => {
    expect(formatPay({ salary_min: null, salary_max: null, salary_period: null })).toBeNull();
  });
});

describe("formatDate", () => {
  it("shows the calendar date in UTC, whatever the viewer's zone", () => {
    expect(formatDate("2026-03-01T00:00:00Z")).toBe("Mar 1, 2026");
    expect(formatDate("2026-03-01T23:30:00Z")).toBe("Mar 1, 2026");
  });
});

describe("formatPostedAgo", () => {
  const now = Date.parse("2026-03-20T12:00:00Z");
  it.each([
    ["2026-03-20T00:00:00Z", "today"],
    ["2026-03-19T06:00:00Z", "yesterday"],
    ["2026-03-17T00:00:00Z", "3 days ago"],
    ["2026-03-10T00:00:00Z", "last week"],
    ["2026-01-10T00:00:00Z", "2 months ago"],
    ["2026-03-21T00:00:00Z", "today"], // a little in the future (time zones)
  ])("%s → %s", (iso, expected) => {
    expect(formatPostedAgo(iso, now)).toBe(expected);
  });
});

describe("formatTimeAgo", () => {
  const now = Date.parse("2026-03-20T12:00:00Z");
  it.each([
    ["2026-03-20T12:05:00Z", "just now"], // future timestamp
    ["2026-03-20T12:00:00Z", "just now"], // exact now
    ["2026-03-20T11:59:01Z", "just now"], // 59 seconds ago
    ["2026-03-20T11:59:00Z", "1m ago"], // 1 minute ago
    ["2026-03-20T11:01:00Z", "59m ago"], // 59 minutes ago
    ["2026-03-20T11:00:00Z", "1h ago"], // 1 hour ago
    ["2026-03-19T13:00:00Z", "23h ago"], // 23 hours ago
    ["2026-03-19T12:00:00Z", "1d ago"], // 24 hours ago
    ["2026-03-17T10:00:00Z", "3d ago"], // multi-day
  ])("%s → %s", (iso, expected) => {
    expect(formatTimeAgo(iso, now)).toBe(expected);
  });
});

describe("formatWorkType", () => {
  it("follows explicit work_type -> is_remote -> location fallback -> On-site precedence", () => {
    expect(formatWorkType({ work_type: "remote", is_remote: false, location: "Boston, MA" })).toBe("Remote");
    expect(formatWorkType({ work_type: "hybrid", is_remote: true, location: "Remote" })).toBe("Hybrid");
    expect(formatWorkType({ work_type: "onsite", is_remote: true, location: "Remote" })).toBe("On-site");
    expect(formatWorkType({ work_type: null, is_remote: true, location: "New York (Hybrid)" })).toBe("Remote");
    expect(formatWorkType({ work_type: null, is_remote: false, location: "Remote - US" })).toBe("Remote");
    expect(formatWorkType({ work_type: null, is_remote: false, location: "San Francisco (Hybrid)" })).toBe("Hybrid");
    expect(formatWorkType({ work_type: null, is_remote: false, location: "Austin, TX" })).toBe("On-site");
    expect(formatWorkType({ work_type: null, is_remote: null, location: null })).toBe("On-site");
  });
});

describe("getJobDisplayMeta", () => {
  const baseJob = {
    title: "Software Engineering Intern",
    location: "New York, NY",
    is_remote: true,
    work_type: null as string | null,
    salary_min: 60,
    salary_max: 75,
    salary_period: "hour" as const,
    sponsorship_status: "citizenship",
    sponsorship_label: "US Citizen Required",
  };

  it("derives pay, location, workType, showRemoteBadge, and sponsorship with badgeVariant", () => {
    expect(getJobDisplayMeta(baseJob)).toEqual({
      pay: "$60 – $75/hr",
      location: "New York, NY",
      workType: "Remote",
      showRemoteBadge: true,
      sponsorship: {
        status: "citizenship",
        label: "US Citizen Required",
        badgeVariant: "citizenship",
        isCitizenOnly: true,
        isF1Eligible: false,
      },
    });
  });

  it("hides remote badge when location is missing and honors custom locationFallback", () => {
    expect(
      getJobDisplayMeta(
        {
          ...baseJob,
          location: null,
          is_remote: true,
          salary_min: null,
          salary_max: null,
          sponsorship_status: null,
          sponsorship_label: null,
        },
        { locationFallback: "—" },
      ),
    ).toEqual({
      pay: null,
      location: "Remote",
      workType: "Remote",
      showRemoteBadge: false,
      sponsorship: null,
    });

    expect(
      getJobDisplayMeta(
        {
          ...baseJob,
          location: null,
          is_remote: false,
          sponsorship_status: "sponsorship_available",
          sponsorship_label: null,
        },
        { locationFallback: "—" },
      ),
    ).toEqual({
      pay: "$60 – $75/hr",
      location: "—",
      workType: "On-site",
      showRemoteBadge: false,
      sponsorship: {
        status: "sponsorship_available",
        label: "Sponsorship Available",
        badgeVariant: "sponsorship",
        isCitizenOnly: false,
        isF1Eligible: true,
      },
    });
  });
});

describe("parseJobFilters", () => {
  const parse = (qs: string) => parseJobFilters((k) => new URLSearchParams(qs).get(k));

  it("reads every filter", () => {
    expect(parse("q=%20rust%20&category=Quant&source=linkedin&remote=true&page=3&sponsorship=f1_eligible&skill=Python&sort_by=relevance")).toEqual({
      q: "rust",
      category: "Quant",
      source: "linkedin",
      remote: true,
      page: 3,
      sponsorship: "sponsorship_available",
      skill: "Python",
      work_type: "remote",
      sort_by: "relevance",
    });
  });

  it("normalizes legacy and tier-based sponsorship values", () => {
    expect(parse("sponsorship=citizenship").sponsorship).toBe("requires_citizenship");
    expect(parse("sponsorship=requires_citizenship").sponsorship).toBe("requires_citizenship");
    expect(parse("sponsorship=no_sponsorship").sponsorship).toBe("no_sponsorship");
    expect(parse("sponsorship=not_sponsored").sponsorship).toBe("no_sponsorship");
    expect(parse("sponsorship=sponsorship_available").sponsorship).toBe("sponsorship_available");
    expect(parse("sponsorship=cpt_opt").sponsorship).toBe("sponsorship_available");
    expect(parse("sponsorship=h1b").sponsorship).toBe("sponsorship_available");
  });

  it("drops values the API wouldn't accept instead of sending them", () => {
    expect(parse("category=Nope&source=indeed&remote=yes&page=-2&sponsorship=bad&sort_by=random")).toEqual({
      q: "",
      category: "",
      source: "",
      remote: false,
      page: 1,
      sponsorship: "",
      skill: "",
      work_type: "",
      sort_by: "date",
    });
    expect(parse(`q=${"x".repeat(300)}`).q).toHaveLength(200);
  });

  it("builds API params with only the set filters", () => {
    expect(toListParams(parse("category=FAANG%2B&remote=1&sponsorship=h1b&skill=React&sort_by=relevance"))).toEqual({
      page: 1,
      page_size: 30,
      category: "FAANG+",
      is_remote: true,
      work_type: "remote",
      sponsorship: "sponsorship_available",
      skill: "React",
      sort_by: "relevance",
    });
  });

  it("compares filter sets", () => {
    expect(sameFilters(parse("q=a&page=2"), parse("page=2&q=a"))).toBe(true);
    expect(sameFilters(parse("q=a"), parse("q=a&page=2"))).toBe(false);
  });
});
