// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { apiFetch, PortalError } from "./fetch";

/**
 * The usage of a group of rows of the AI Gateway request log. The log writes
 * a line for each attempt of a call, so the Portal counts answered requests
 * and failed attempts, never "calls".
 */
export interface UsageMetrics {
  answered: number;
  failedAttempts: number;
  inputTokens: number;
  outputTokens: number;
  cachedTokens: number;
  /** The spend that the AI Gateway counted for the budgets. */
  spendUSD: number;
  /** The part of spendUSD on the owners' GitHub Copilot routes, at the list price. */
  copilotSpendUSD: number;
}

/** One group of a usage report: an Agent, a model, a day, a Team or a user. */
export interface UsageGroup extends UsageMetrics {
  /** The Agent UID, the model, the day, the Team or the AI Gateway user ID; empty for rows without one. */
  key: string;
  /** A model group of GitHub Copilot routes. */
  copilot?: boolean;
  /** The name of the Agent in its rows. */
  agent?: string;
  /** The display name of a current Agent, or of a user. */
  displayName?: string;
  /** Whether the Agent of an Agent group exists. */
  current?: boolean;
  /** Owner aliases from the rows of a user group. */
  aliases?: string[];
}

export interface UsageGap {
  from: string;
  to: string;
  reasons: string[];
}

/** Which times of a period the collection covered: zero usage means no calls only there. */
export interface UsageCoverage {
  coveredUntil: string | null;
  gaps: UsageGap[];
  gapCount: number;
  /** Days, as YYYY-MM-DD, whose usage may be incomplete. */
  incompleteDays: string[];
}

export interface UsagePeriod {
  fromDay: string;
  toDay: string;
}

/** Why a response has no usage: the usage report is not configured, is checking, or is off. */
export type UsageState = "disabled" | "checking" | "off";

interface UsageAvailability {
  available: boolean;
  state?: UsageState;
  /** Only for Portal administrators. */
  reason?: string;
}

export interface UsageReport extends UsageAvailability {
  period?: UsagePeriod;
  groupBy?: UsageGroupBy;
  totals?: UsageMetrics;
  groupCount?: number;
  page?: number;
  pageSize?: number;
  /** The groups after the 1,000th have no page; the totals count them. */
  truncated?: boolean;
  groups?: UsageGroup[];
  /** Absent when the Portal cannot read the coverage. */
  coverage?: UsageCoverage;
}

export interface ModelUsage extends UsageMetrics {
  model: string;
  copilot: boolean;
}

export interface DayUsage extends UsageMetrics {
  day: string;
}

export interface AgentUsage extends UsageAvailability {
  period?: UsagePeriod;
  totals?: UsageMetrics;
  models?: ModelUsage[];
  /** The days with rows. */
  days?: DayUsage[];
  coverage?: UsageCoverage;
}

export type UsageGroupBy = "agent" | "model" | "day" | "team" | "user";

export interface UsageFilters {
  team?: string;
  user?: string;
  agent?: string;
  model?: string;
  /** "true" keeps the rows of the owners' GitHub Copilot routes, "false" the other rows. */
  copilot?: "true" | "false";
}

export interface UsageQuery extends UsageFilters {
  fromDay: string;
  toDay: string;
  groupBy: UsageGroupBy;
  page?: number;
}

async function readUsage<T>(path: string, fallback: string): Promise<T> {
  const response = await apiFetch(path);
  let body: unknown;
  try {
    body = await response.json();
  } catch {
    body = undefined;
  }
  if (!response.ok) {
    const error = (body as { error?: { code?: string; message?: string } } | undefined)?.error;
    throw new PortalError(error?.message || fallback, response.status, error?.code);
  }
  return body as T;
}

/**
 * The query of a usage report. An empty filter keeps every row: the API
 * cannot keep only the rows without a value, such as those without a Team.
 */
export function usageSearch(query: UsageQuery): string {
  const search = new URLSearchParams({ fromDay: query.fromDay, toDay: query.toDay, groupBy: query.groupBy });
  for (const name of ["team", "user", "agent", "model", "copilot"] as const) {
    const value = query[name];
    if (value) search.set(name, value);
  }
  if (query.page && query.page > 1) search.set("page", String(query.page));
  return search.toString();
}

/** The usage of the signed-in user: the user's AI Gateway user and current Agents. */
export function getUsage(query: UsageQuery): Promise<UsageReport> {
  return readUsage(`/api/v1/usage?${usageSearch(query)}`, "Failed to load the usage");
}

/** The usage of the cluster, for Portal administrators. */
export function getAdminUsage(query: UsageQuery): Promise<UsageReport> {
  return readUsage(`/api/v1/admin/usage?${usageSearch(query)}`, "Failed to load the usage");
}

/** The usage of an Agent in the last days, through the owner's or the administrator's route. */
export function getAgentUsage(name: string, days: number, admin = false): Promise<AgentUsage> {
  const base = admin ? "/api/v1/admin/instances" : "/api/v1/instances";
  return readUsage(`${base}/${encodeURIComponent(name)}/usage?days=${days}`, "Failed to load the usage of the Agent");
}
