// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import type { UsageCoverage, UsageFilters, UsageGap, UsageGroup, UsageGroupBy, UsageMetrics, UsageState } from "../api/usage";
import { formatUSD, formatUTC } from "./budget";

/** A usage period has at most this many days, all within the last MAX_DAYS days. */
export const MAX_DAYS = 400;

const counts = new Intl.NumberFormat("en-US");
const compact = new Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 });

/** A whole number, such as "1,281". */
export function formatCount(value: number): string {
  return counts.format(value);
}

/** A number of tokens, short above 10,000, such as "1.2M". */
export function formatTokens(value: number): string {
  return value < 10_000 ? counts.format(value) : compact.format(value);
}

/** A spend in USD, rounded to cents, or to two significant digits under a cent. */
export function formatSpend(value: number): string {
  return formatUSD(String(value));
}

function plural(value: number, one: string, many: string): string {
  return `${formatCount(value)} ${value === 1 ? one : many}`;
}

/** The answered requests and the failed attempts, such as "1,281 requests answered, 3 failed attempts". */
export function attemptsSentence(metrics: UsageMetrics): string {
  return `${plural(metrics.answered, "request", "requests")} answered, ${plural(metrics.failedAttempts, "failed attempt", "failed attempts")}`;
}

/** The spend, with the part that GitHub Copilot subscriptions answered. */
export function spendSentence(metrics: UsageMetrics): string {
  const spend = `${formatSpend(metrics.spendUSD)} USD`;
  return metrics.copilotSpendUSD > 0
    ? `${spend}, of which ${formatSpend(metrics.copilotSpendUSD)} USD through GitHub Copilot`
    : spend;
}

/** The tokens, such as "2M input tokens (120K cached), 300K output tokens": the input tokens include the cached ones. */
export function tokensSentence(metrics: UsageMetrics): string {
  const tokens = (value: number, kind: string) => `${formatTokens(value)} ${kind} ${value === 1 ? "token" : "tokens"}`;
  const cached = metrics.cachedTokens > 0 ? ` (${formatTokens(metrics.cachedTokens)} cached)` : "";
  return `${tokens(metrics.inputTokens, "input")}${cached}, ${tokens(metrics.outputTokens, "output")}`;
}

/** A day in UTC as YYYY-MM-DD. */
function dayOf(date: Date): string {
  return date.toISOString().slice(0, 10);
}

/** Today in UTC, as YYYY-MM-DD: the days of the usage report are UTC days. */
export function todayUTC(now: Date = new Date()): string {
  return dayOf(now);
}

/** The first day that a period can have: MAX_DAYS days with today. */
export function earliestDay(now: Date = new Date()): string {
  return dayOf(new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate() - (MAX_DAYS - 1))));
}

export type PeriodPreset = "thisMonth" | "lastMonth" | "last90";

export interface DayRange {
  fromDay: string;
  toDay: string;
}

/** The days of a preset period, in UTC, both included. */
export function presetPeriod(preset: PeriodPreset, now: Date = new Date()): DayRange {
  const year = now.getUTCFullYear();
  const month = now.getUTCMonth();
  const today = now.getUTCDate();
  switch (preset) {
    case "lastMonth":
      return { fromDay: dayOf(new Date(Date.UTC(year, month - 1, 1))), toDay: dayOf(new Date(Date.UTC(year, month, 0))) };
    case "last90":
      return { fromDay: dayOf(new Date(Date.UTC(year, month, today - 89))), toDay: todayUTC(now) };
    default:
      return { fromDay: dayOf(new Date(Date.UTC(year, month, 1))), toDay: todayUTC(now) };
  }
}

/** Consecutive days as ranges, such as "2026-11-01 to 2026-11-27 and 2026-11-29". */
export function dayRanges(days: string[]): string {
  const sorted = [...days].sort();
  const ranges: string[] = [];
  let first = "";
  let last = "";
  const next = (day: string) => {
    const date = new Date(`${day}T00:00:00Z`);
    date.setUTCDate(date.getUTCDate() + 1);
    return dayOf(date);
  };
  for (const day of sorted) {
    if (first && day === next(last)) {
      last = day;
      continue;
    }
    if (first) ranges.push(first === last ? first : `${first} to ${last}`);
    first = day;
    last = day;
  }
  if (first) ranges.push(first === last ? first : `${first} to ${last}`);
  if (ranges.length <= 1) return ranges.join("");
  return `${ranges.slice(0, -1).join(", ")} and ${ranges[ranges.length - 1]}`;
}

/** Until when the collection covered the period, or why a zero can also be missing data. */
export function coverageSentence(coverage?: UsageCoverage): string {
  if (!coverage) return "The Portal cannot read which times the collection covered, so a zero can also be missing data.";
  if (!coverage.coveredUntil) return "The collection covered no time of this period, so a zero can also be missing data.";
  return `Covered until ${formatUTC(coverage.coveredUntil)}.`;
}

/** The days whose usage may be incomplete, or undefined when there are none. */
export function incompleteSentence(coverage?: UsageCoverage): string | undefined {
  if (!coverage || coverage.incompleteDays.length === 0) return undefined;
  return `The usage of ${dayRanges(coverage.incompleteDays)} may be incomplete: the collection did not cover all of ${coverage.incompleteDays.length === 1 ? "that day" : "these days"}.`;
}

/** A time that the collection did not cover, such as "2026-11-29 01:40 to 01:50 UTC: collection not observed". */
export function gapText(gap: UsageGap): string {
  const from = formatUTC(gap.from);
  const to = formatUTC(gap.to);
  const valid = from !== gap.from && to !== gap.to;
  const range = !valid
    ? `${gap.from} to ${gap.to}`
    : from.slice(0, 10) === to.slice(0, 10)
      ? `${from.slice(0, 16)} to ${to.slice(11)}`
      : `${from.slice(0, 16)} to ${to}`;
  return gap.reasons.length > 0 ? `${range}: ${gap.reasons.join(", ")}` : range;
}

/** Why the Portal shows no usage history. */
export function unavailableText(state?: UsageState): string {
  switch (state) {
    case "checking":
      return "The Portal has not checked its usage database yet. Try again in a few minutes.";
    case "off":
      return "The usage report is off.";
    default:
      return "This Portal does not read the usage history.";
  }
}

/** The name of a group in a table. */
export function groupLabel(group: UsageGroup, groupBy: UsageGroupBy): string {
  switch (groupBy) {
    case "agent":
      return group.key ? group.agent || group.key : "Other keys";
    case "model":
      return group.key || "Unknown model";
    case "team":
      return group.key || "No Team";
    case "user":
      return group.aliases && group.aliases.length > 0 ? group.aliases.join(", ") : group.key || "Unknown user";
    default:
      return group.key;
  }
}

const VERIFIED_USER = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/**
 * The name of a group among the groups of a page. An Agent group whose name
 * another Agent group of the page has too, for example a deleted Agent and a
 * new one with its name, also shows the start of its UID: at least 8
 * characters, and as many as tell it from the others.
 */
export function groupName(group: UsageGroup, groupBy: UsageGroupBy, groups: UsageGroup[]): string {
  const label = groupLabel(group, groupBy);
  if (groupBy !== "agent" || !group.key || !group.agent) return label;
  const others = groups.filter((other) => other.key && other.key !== group.key && other.agent === group.agent).map((other) => other.key);
  if (others.length === 0) return label;
  let length = 8;
  while (length < group.key.length && others.some((key) => key.slice(0, length) === group.key.slice(0, length))) length++;
  return `${label} (${group.key.slice(0, length)})`;
}

/**
 * What an AI Gateway user ID other than a verified owner's is. Since CetiRun
 * v0.2.0 a key's user is the owner's tenant and object IDs, or agent:<Agent UID>
 * for an Agent without them; earlier keys had the owner's alias. One person can
 * so have several user groups, which the Portal does not merge.
 */
export function userNote(key: string): string | undefined {
  if (!key || VERIFIED_USER.test(key)) return undefined;
  if (key.toLowerCase().startsWith("agent:")) return `An Agent without a verified owner (${key})`;
  return `An alias from before CetiRun v0.2.0 (${key})`;
}

/** The groupings of each report: a user sees the user's own Agents only. */
export const USER_GROUPINGS: UsageGroupBy[] = ["agent", "model", "day"];
export const ADMIN_GROUPINGS: UsageGroupBy[] = ["team", "user", "agent", "model", "day"];

export const GROUPING_LABELS: Record<UsageGroupBy, string> = {
  team: "Team",
  user: "User",
  agent: "Agent",
  model: "Model",
  day: "Day",
};

/**
 * The drill-down of a group: the filter that keeps its rows and the grouping
 * that splits them. Groups without a key have none, because an empty filter
 * keeps every row. A model's group also keeps its route: the owners' GitHub
 * Copilot routes, or the other ones.
 */
export function drillDown(group: UsageGroup, groupBy: UsageGroupBy, groupings: UsageGroupBy[]): {
  filter: keyof UsageFilters;
  groupBy: UsageGroupBy;
  copilot?: "true" | "false";
} | undefined {
  if (!group.key || groupBy === "day") return undefined;
  const filter = groupBy as keyof UsageFilters;
  const order = groupings.indexOf(groupBy);
  const next = groupings[order + 1];
  if (!next) return undefined;
  return groupBy === "model" && group.copilot !== undefined
    ? { filter, groupBy: next, copilot: group.copilot ? "true" : "false" }
    : { filter, groupBy: next };
}

/** The name of a route filter. */
export function routeLabel(copilot: "true" | "false"): string {
  return copilot === "true" ? "GitHub Copilot" : "Shared models";
}
