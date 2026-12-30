export type SponsorshipStatus = "sponsorship_available" | "citizenship" | "no_sponsorship";
export type SponsorshipBadgeVariant = "citizenship" | "no_sponsorship" | "sponsorship";

export interface SponsorshipInfo {
  status: SponsorshipStatus;
  label: string;
  badgeVariant: SponsorshipBadgeVariant;
  isCitizenOnly: boolean;
  isF1Eligible: boolean;
}

function buildSponsorshipInfo(status: SponsorshipStatus, label?: string | null): SponsorshipInfo {
  if (status === "citizenship") {
    return {
      status,
      label: label || "US Citizen Required",
      badgeVariant: "citizenship",
      isCitizenOnly: true,
      isF1Eligible: false,
    };
  }
  if (status === "no_sponsorship") {
    return {
      status,
      label: label || "No Sponsorship",
      badgeVariant: "no_sponsorship",
      isCitizenOnly: false,
      isF1Eligible: false,
    };
  }
  return {
    status,
    label: label || "Sponsorship Available",
    badgeVariant: "sponsorship",
    isCitizenOnly: false,
    isF1Eligible: true,
  };
}

const CITIZEN_REGEX =
  /\b(?:u\.?s\.?\s+citizen(?:ship)?\s+(?:required|only|is required|mandatory)|must be a u\.?s\.?\s+citizen|you are a u\.?s\.?\s+citizen|u\.?s\.?\s+citizen(?:ship)?\s*,\s*(?:u\.?s\.?\s+)?permanent resident|u\.?s\.?\s+citizen(?:ship)?\s+(?:or|and)\s+(?:u\.?s\.?\s+)?permanent resident|u\.?s\.?\s+person\b|security clearance\b|active secret clearance\b|top secret\b|dod clearance\b|itar\b|export control laws?\b)/i;
const WITH_OR_WITHOUT_SPONSOR_REGEX = /\bwith\s+or\s+without\s+(?:[\w\s]{0,30}\s+)?sponsorship\b/i;
const NO_SPONSOR_REGEX =
  /\b(?:will not sponsor|does not sponsor|no visa sponsorship|not eligible for (?:visa\s+)?sponsorship|without (?:the\s+)?need for (?:visa\s+)?sponsorship|sponsorship (?:is\s+)?not available|must not require (?:work\s+)?(?:visa\s+)?sponsorship|without\s+(?:[\w\s]{1,30}\s+)?sponsorship|not provide (?:visa\s+|work\s+)?sponsorship|(?:f-?1|cpt|opt|j-?1|m-?1).*?not eligible)\b/i;
const SPONSOR_AVAILABLE_REGEX =
  /\b(?:visa sponsorship (?:is\s+)?available|offers? (?:visa\s+)?sponsorship|will sponsor (?:work\s+)?visas?|provides? (?:visa\s+)?sponsorship|h-?1b (?:sponsorship|sponsor|visa support)|sponsors? h-?1b|accepts?\s+(?:cpt|opt)|(?:cpt|opt)\s+accepted|cpt\/opt\s+eligible|f-?1\s+visa\s+sponsorship)\b/i;

/**
 * Determine sponsorship classification for a job, using backend metadata if present
 * or evaluating title and description heuristics.
 * Returns null if sponsorship/citizenship is not confirmed.
 */
export function getJobSponsorship(job: {
  title: string;
  description?: string | null;
  sponsorship_status?: string | null;
  sponsorship_label?: string | null;
}): SponsorshipInfo | null {
  if (job.sponsorship_status) {
    if (job.sponsorship_status === "citizenship") {
      return buildSponsorshipInfo("citizenship", job.sponsorship_label);
    }
    if (job.sponsorship_status === "no_sponsorship") {
      return buildSponsorshipInfo("no_sponsorship", job.sponsorship_label);
    }
    if (
      job.sponsorship_status === "sponsorship_available" ||
      job.sponsorship_status === "cpt_opt" ||
      job.sponsorship_status === "h1b"
    ) {
      return buildSponsorshipInfo("sponsorship_available", job.sponsorship_label);
    }
    return null;
  }

  const text = `${job.title} ${job.description || ""}`;

  if (CITIZEN_REGEX.test(text)) {
    return buildSponsorshipInfo("citizenship");
  }

  if (SPONSOR_AVAILABLE_REGEX.test(text)) {
    return buildSponsorshipInfo("sponsorship_available");
  }

  // Avoid flagging inclusive equal-opportunity phrasing like "with or without sponsorship"
  const scrubbedText = text.replace(WITH_OR_WITHOUT_SPONSOR_REGEX, "");
  if (NO_SPONSOR_REGEX.test(scrubbedText)) {
    return buildSponsorshipInfo("no_sponsorship");
  }

  // Not explicitly confirmed: leave untagged
  return null;
}
