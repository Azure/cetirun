// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { describe, expect, it } from "vitest";
import type { UsageGroup } from "../api/usage";
import {
  ADMIN_GROUPINGS,
  attemptsSentence,
  coverageSentence,
  dayRanges,
  drillDown,
  earliestDay,
  formatSpend,
  formatTokens,
  gapText,
  groupLabel,
  groupName,
  incompleteSentence,
  presetPeriod,
  spendSentence,
  todayUTC,
  tokensSentence,
  unavailableText,
  USER_GROUPINGS,
  userNote,
} from "./usage";

const metrics = { answered: 0, failedAttempts: 0, inputTokens: 0, outputTokens: 0, cachedTokens: 0, spendUSD: 0, copilotSpendUSD: 0 };
const group = (fields: Partial<UsageGroup>): UsageGroup => ({ key: "", ...metrics, ...fields });

describe("usage periods", () => {
  // 30 November 2026, 23:30 in UTC-5, is 1 December, 04:30 UTC: the days are UTC days.
  const now = new Date("2026-12-01T04:30:00Z");

  it("takes this month, last month and the last 90 days in UTC", () => {
    expect(todayUTC(now)).toBe("2026-12-01");
    expect(presetPeriod("thisMonth", now)).toEqual({ fromDay: "2026-12-01", toDay: "2026-12-01" });
    expect(presetPeriod("lastMonth", now)).toEqual({ fromDay: "2026-11-01", toDay: "2026-11-30" });
    expect(presetPeriod("last90", now)).toEqual({ fromDay: "2026-09-03", toDay: "2026-12-01" });
    expect(presetPeriod("lastMonth", new Date("2026-03-15T00:00:00Z"))).toEqual({ fromDay: "2026-02-01", toDay: "2026-02-28" });
    expect(presetPeriod("lastMonth", new Date("2026-01-10T00:00:00Z"))).toEqual({ fromDay: "2025-12-01", toDay: "2025-12-31" });
  });

  it("starts the earliest period 400 days before tomorrow", () => {
    expect(earliestDay(now)).toBe("2025-10-28");
  });
});

describe("usage numbers", () => {
  it("counts answered requests and failed attempts, never calls", () => {
    expect(attemptsSentence({ ...metrics, answered: 1281, failedAttempts: 3 })).toBe("1,281 requests answered, 3 failed attempts");
    expect(attemptsSentence({ ...metrics, answered: 1, failedAttempts: 1 })).toBe("1 request answered, 1 failed attempt");
  });

  it("shows the spend with its GitHub Copilot part", () => {
    expect(spendSentence({ ...metrics, spendUSD: 12.4 })).toBe("12.40 USD");
    expect(spendSentence({ ...metrics, spendUSD: 12.4, copilotSpendUSD: 0.4234 })).toBe("12.40 USD, of which 0.42 USD through GitHub Copilot");
    expect(formatSpend(0.0000092)).toBe("0.0000092");
    expect(formatSpend(0)).toBe("0.00");
    // A sum of spends can leave a floating-point residue instead of 0.
    expect(formatSpend(0.1 + 0.2 - 0.3)).toBe("0.00");
  });

  it("counts the cached tokens as part of the input tokens", () => {
    expect(tokensSentence({ ...metrics, inputTokens: 2_000_000, outputTokens: 300_000, cachedTokens: 120_000 })).toBe("2M input tokens (120K cached), 300K output tokens");
    expect(tokensSentence({ ...metrics, inputTokens: 900, outputTokens: 1 })).toBe("900 input tokens, 1 output token");
  });

  it("shortens large token counts", () => {
    expect(formatTokens(9999)).toBe("9,999");
    expect(formatTokens(1_234_567)).toBe("1.2M");
  });
});

describe("usage coverage", () => {
  const coverage = { coveredUntil: "2026-11-29T10:20:00Z", gaps: [], gapCount: 0, incompleteDays: [] as string[] };

  it("says until when the collection covered the period, or that it did not", () => {
    expect(coverageSentence(coverage)).toBe("Covered until 2026-11-29 10:20 UTC.");
    expect(coverageSentence({ ...coverage, coveredUntil: null })).toMatch(/covered no time of this period/);
    expect(coverageSentence(undefined)).toMatch(/cannot read which times the collection covered/);
  });

  it("names the incomplete days as ranges", () => {
    expect(incompleteSentence(coverage)).toBeUndefined();
    expect(incompleteSentence({ ...coverage, incompleteDays: ["2026-11-27", "2026-11-25", "2026-11-26", "2026-11-29"] }))
      .toBe("The usage of 2026-11-25 to 2026-11-27 and 2026-11-29 may be incomplete: the collection did not cover all of these days.");
    expect(dayRanges(["2026-11-30", "2026-12-01", "2026-12-03", "2026-12-05"])).toBe("2026-11-30 to 2026-12-01, 2026-12-03 and 2026-12-05");
    expect(dayRanges(["2026-11-03"])).toBe("2026-11-03");
  });

  it("names the times that the collection did not cover, with their reasons", () => {
    expect(gapText({ from: "2026-11-29T01:40:00Z", to: "2026-11-29T01:50:00Z", reasons: ["collection not observed"] }))
      .toBe("2026-11-29 01:40 to 01:50 UTC: collection not observed");
    expect(gapText({ from: "2026-08-31T00:00:00Z", to: "2026-11-27T09:50:00Z", reasons: ["collection not observed", "missed heartbeat"] }))
      .toBe("2026-08-31 00:00 to 2026-11-27 09:50 UTC: collection not observed, missed heartbeat");
    expect(gapText({ from: "soon", to: "later", reasons: [] })).toBe("soon to later");
  });

  it("names why there is no usage", () => {
    expect(unavailableText("checking")).toMatch(/has not checked its usage database yet/);
    expect(unavailableText("off")).toBe("The usage report is off.");
    expect(unavailableText("disabled")).toBe("This Portal does not read the usage history.");
  });
});

describe("usage groups", () => {
  it("names the groups without a key", () => {
    expect(groupLabel(group({}), "agent")).toBe("Other keys");
    expect(groupLabel(group({}), "team")).toBe("No Team");
    expect(groupLabel(group({}), "user")).toBe("Unknown user");
    expect(groupLabel(group({ key: "uid-1", agent: "sm-oc" }), "agent")).toBe("sm-oc");
    expect(groupLabel(group({ key: "tenant/object", aliases: ["al", "zoe"] }), "user")).toBe("al, zoe");
  });

  it("says which users are not verified owners", () => {
    expect(userNote("11111111-1111-1111-1111-111111111111/22222222-2222-2222-2222-222222222222")).toBeUndefined();
    expect(userNote("")).toBeUndefined();
    expect(userNote("agent:33333333-3333-3333-3333-333333333333")).toBe("An Agent without a verified owner (agent:33333333-3333-3333-3333-333333333333)");
    expect(userNote("alice")).toBe("An alias from before CetiRun v0.2.0 (alice)");
  });

  it("tells Agents of the same name apart by the start of their UID", () => {
    const old = group({ key: "16f4556a-e42a-4012-ae9a-15df5e2bff1a", agent: "alice-oc", current: false });
    const renewed = group({ key: "d18171ff-3584-49d2-949a-481484b55e16", agent: "alice-oc", current: true });
    const other = group({ key: "f1527ad2-726a-4352-a91c-c0a2897f8434", agent: "bob-oc", current: true });
    const groups = [old, renewed, other, group({})];
    expect(groupName(old, "agent", groups)).toBe("alice-oc (16f4556a)");
    expect(groupName(renewed, "agent", groups)).toBe("alice-oc (d18171ff)");
    expect(groupName(other, "agent", groups)).toBe("bob-oc");
    expect(groupName(group({}), "agent", groups)).toBe("Other keys");
    expect(groupName(group({ key: "gpt-6-sol" }), "model", [group({ key: "gpt-6-sol" }), group({ key: "gpt-6-sol", copilot: true })])).toBe("gpt-6-sol");
    // UIDs with the same start show as many characters as tell them apart.
    const first = group({ key: "00000000-0000-4000-8000-0000000000c1", agent: "probe" });
    const second = group({ key: "00000000-0000-4000-8000-0000000000c2", agent: "probe" });
    const third = group({ key: "00000000-0000-4000-9000-000000000000", agent: "probe" });
    expect([first, second, third].map((each) => groupName(each, "agent", [first, second, third]))).toEqual([
      "probe (00000000-0000-4000-8000-0000000000c1)",
      "probe (00000000-0000-4000-8000-0000000000c2)",
      "probe (00000000-0000-4000-9)",
    ]);
  });

  it("drills down from a Team to its users, its Agents, their models and the days", () => {
    expect(drillDown(group({ key: "sm-team" }), "team", ADMIN_GROUPINGS)).toEqual({ filter: "team", groupBy: "user" });
    expect(drillDown(group({ key: "t/o" }), "user", ADMIN_GROUPINGS)).toEqual({ filter: "user", groupBy: "agent" });
    expect(drillDown(group({ key: "uid" }), "agent", ADMIN_GROUPINGS)).toEqual({ filter: "agent", groupBy: "model" });
    expect(drillDown(group({ key: "gpt" }), "model", USER_GROUPINGS)).toEqual({ filter: "model", groupBy: "day" });
    // A model's group keeps its route: the owners' GitHub Copilot routes, or the others.
    expect(drillDown(group({ key: "gpt", copilot: true }), "model", ADMIN_GROUPINGS)).toEqual({ filter: "model", groupBy: "day", copilot: "true" });
    expect(drillDown(group({ key: "gpt", copilot: false }), "model", USER_GROUPINGS)).toEqual({ filter: "model", groupBy: "day", copilot: "false" });
    expect(drillDown(group({ key: "2026-11-03" }), "day", ADMIN_GROUPINGS)).toBeUndefined();
    // An empty filter keeps every row, so a group without a key has no drill-down.
    expect(drillDown(group({}), "team", ADMIN_GROUPINGS)).toBeUndefined();
  });
});
