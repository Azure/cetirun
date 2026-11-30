// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { UsageGroup, UsageReport as Report } from "../api/usage";
import * as usageApi from "../api/usage";
import { UsageReport } from "./UsageReport";

vi.mock("../api/usage", async (original) => ({
  ...(await original<typeof import("../api/usage")>()),
  getUsage: vi.fn(),
  getAdminUsage: vi.fn(),
}));

const zero = { answered: 0, failedAttempts: 0, inputTokens: 0, outputTokens: 0, cachedTokens: 0, spendUSD: 0, copilotSpendUSD: 0 };
const group = (fields: Partial<UsageGroup>): UsageGroup => ({ key: "", ...zero, ...fields });

function report(groups: UsageGroup[], fields: Partial<Report> = {}): Report {
  return {
    available: true,
    period: { fromDay: "2026-11-01", toDay: "2026-11-29" },
    totals: { ...zero, answered: 290, failedAttempts: 3, spendUSD: 0.44, copilotSpendUSD: 0.004 },
    groupCount: groups.length,
    page: 1,
    pageSize: 100,
    truncated: false,
    groups,
    coverage: {
      coveredUntil: "2026-11-29T10:50:00Z",
      gaps: [{ from: "2026-11-25T23:55:00Z", to: "2026-11-26T00:10:00Z", reasons: ["collection not observed", "missed heartbeat"] }],
      gapCount: 1,
      incompleteDays: ["2026-11-25"],
    },
    ...fields,
  };
}

function renderReport(admin: boolean, path = "/usage") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="*" element={<UsageReport admin={admin} />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const lastCall = (mock: unknown) => {
  const calls = vi.mocked(mock as (...args: unknown[]) => unknown).mock.calls;
  return calls[calls.length - 1][0];
};

describe("UsageReport for a Portal administrator", () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-11-29T11:00:00Z"));
    vi.mocked(usageApi.getAdminUsage).mockReset();
  });
  afterEach(() => vi.useRealTimers());

  it("drills down from a Team to its users and their Agents, and drops a filter", async () => {
    const alice = "11111111-1111-1111-1111-111111111111/22222222-2222-2222-2222-222222222222";
    vi.mocked(usageApi.getAdminUsage).mockImplementation(async (query) => {
      if (query.groupBy === "team") return report([group({ key: "sm-team", spendUSD: 0.3 }), group({ key: "", spendUSD: 0.1 })], { groupBy: "team" });
      if (query.groupBy === "user") {
        return report([
          group({ key: alice, aliases: ["alice"], displayName: "alice@example.com" }),
          group({ key: "agent:33333333-3333-3333-3333-333333333333", aliases: ["bob"], displayName: "bob@example.com" }),
          group({ key: "bob", aliases: ["bob"] }),
        ], { groupBy: "user" });
      }
      return report([
        group({ key: "uid-1", agent: "alice-oc", current: true, displayName: "Alice's agent", spendUSD: 0.2, copilotSpendUSD: 0.05 }),
        group({ key: "uid-2", agent: "gone", current: false }),
        group({ key: "" }),
      ], { groupBy: "agent" });
    });
    renderReport(true, "/admin/usage");

    const teams = await screen.findByRole("table", { name: "Usage by team" });
    expect(lastCall(usageApi.getAdminUsage)).toEqual({ fromDay: "2026-11-01", toDay: "2026-11-29", groupBy: "team", page: 1 });
    // The rows without a Team cannot be kept by a filter, so they have no drill-down.
    expect(within(teams).getByText("No Team")).not.toHaveRole("button");
    fireEvent.click(within(teams).getByRole("button", { name: "sm-team" }));

    const users = await screen.findByRole("table", { name: "Usage by user" });
    expect(lastCall(usageApi.getAdminUsage)).toMatchObject({ groupBy: "user", team: "sm-team" });
    expect(within(users).getAllByRole("row").slice(1).map((row) => within(row).getAllByRole("cell")[0].textContent)).toEqual([
      "alicealice@example.com",
      "bobbob@example.comAn Agent without a verified owner (agent:33333333-3333-3333-3333-333333333333)",
      "bobAn alias from before CetiRun v0.2.0 (bob)",
    ]);
    fireEvent.click(within(users).getByRole("button", { name: "alice" }));

    const agents = await screen.findByRole("table", { name: "Usage by agent" });
    expect(lastCall(usageApi.getAdminUsage)).toMatchObject({ groupBy: "agent", team: "sm-team", user: alice });
    expect(within(agents).getByText("Alice's agent")).toBeInTheDocument();
    expect(within(agents).getByText("0.05 through GitHub Copilot")).toBeInTheDocument();
    const gone = within(agents).getByRole("button", { name: "gone" }).closest("tr")!;
    expect(within(gone).getByText("Deleted")).toHaveClass("status-label");
    expect(within(agents).getByText("Other keys")).toBeInTheDocument();
    expect(within(agents).getByText("Keys that belong to no Agent")).toBeInTheDocument();

    const filters = screen.getByRole("group", { name: "Filters" });
    expect(within(filters).getByRole("button", { name: "Remove the filter User: alice" })).toBeInTheDocument();
    fireEvent.click(within(filters).getByRole("button", { name: "Remove the filter Team: sm-team" }));
    await vi.waitFor(() => expect(lastCall(usageApi.getAdminUsage)).toEqual({
      fromDay: "2026-11-01", toDay: "2026-11-29", groupBy: "agent", user: alice, page: 1,
    }));
  });

  it("shows the totals, the coverage and the pages, and says when groups have no page", async () => {
    const groups = Array.from({ length: 100 }, (_, index) => group({ key: `user-${index}`, aliases: [`user${index}`] }));
    vi.mocked(usageApi.getAdminUsage).mockResolvedValue(report(groups, { groupBy: "user", groupCount: 1234, truncated: true }));
    renderReport(true, "/admin/usage?groupBy=user");

    const totals = await screen.findByRole("group", { name: "Totals" });
    expect(within(totals).getByText("0.44")).toBeInTheDocument();
    expect(within(totals).getByText("0.004 through GitHub Copilot")).toBeInTheDocument();
    expect(within(totals).getByText("290")).toBeInTheDocument();
    expect(screen.getByText(/Covered until 2026-11-29 10:50 UTC. The usage of 2026-11-25 may be incomplete/)).toBeInTheDocument();
    expect(screen.getByText("Times that the collection did not cover: 1")).toBeInTheDocument();
    expect(screen.getByText("2026-11-25 23:55 to 2026-11-26 00:10 UTC: collection not observed, missed heartbeat")).toBeInTheDocument();
    expect(within(totals).getByText("Cached input tokens")).toBeInTheDocument();
    expect(screen.getByText(/This period has 1,234 groups. Only the first 1,000 have pages/)).toBeInTheDocument();
    const pages = screen.getByRole("group", { name: "Pages" });
    expect(within(pages).getByText("1 to 100 of 1,000")).toBeInTheDocument();
    expect(within(pages).getByRole("button", { name: "Previous" })).toBeDisabled();
    fireEvent.click(within(pages).getByRole("button", { name: "Next" }));
    await vi.waitFor(() => expect(lastCall(usageApi.getAdminUsage)).toMatchObject({ groupBy: "user", page: 2 }));
    // Another grouping starts at its first page.
    fireEvent.change(screen.getByRole("combobox", { name: "Group by" }), { target: { value: "model" } });
    await vi.waitFor(() => expect(lastCall(usageApi.getAdminUsage)).toMatchObject({ groupBy: "model", page: 1 }));
  });

  it("gives an administrator the reason why there is no usage", async () => {
    vi.mocked(usageApi.getAdminUsage).mockResolvedValue({ available: false, state: "checking", reason: "the Kusto query failed with HTTP 403" });
    renderReport(true, "/admin/usage");
    expect(await screen.findByText("The Portal has not checked its usage database yet. Try again in a few minutes. the Kusto query failed with HTTP 403")).toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });
});

describe("UsageReport for a user", () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-11-29T11:00:00Z"));
    vi.mocked(usageApi.getUsage).mockReset();
  });
  afterEach(() => vi.useRealTimers());

  it("groups the user's own usage by Agent, model or day only, and drills down from an Agent to its models", async () => {
    vi.mocked(usageApi.getUsage).mockImplementation(async (query) => query.groupBy === "agent"
      ? report([group({ key: "uid-1", agent: "alice-oc", current: true })], { groupBy: "agent" })
      : report([group({ key: "claude-haiku-5.5", copilot: true }), group({ key: "claude-haiku-5.5", copilot: false })], { groupBy: "model" }));
    renderReport(false);

    await screen.findByRole("table", { name: "Usage by agent" });
    expect(lastCall(usageApi.getUsage)).toEqual({ fromDay: "2026-11-01", toDay: "2026-11-29", groupBy: "agent", page: 1 });
    const groupBy = screen.getByRole("combobox", { name: "Group by" });
    expect(within(groupBy).getAllByRole("option").map((option) => option.textContent)).toEqual(["Agent", "Model", "Day"]);

    fireEvent.click(screen.getByRole("button", { name: "alice-oc" }));
    const models = await screen.findByRole("table", { name: "Usage by model" });
    expect(lastCall(usageApi.getUsage)).toMatchObject({ groupBy: "model", agent: "uid-1" });
    expect(within(models).getAllByRole("button", { name: "claude-haiku-5.5" })).toHaveLength(2);
    expect(within(models).getByText("GitHub Copilot")).toHaveClass("status-label");
    expect(screen.getByRole("button", { name: "Remove the filter Agent: alice-oc" })).toBeInTheDocument();

    // The days of a model's GitHub Copilot group keep its route.
    const [viaCopilot, viaShared] = within(models).getAllByRole("button", { name: "claude-haiku-5.5" });
    expect(viaCopilot).toHaveAttribute("title", "Show the usage of claude-haiku-5.5 (GitHub Copilot) by day");
    expect(viaShared).toHaveAttribute("title", "Show the usage of claude-haiku-5.5 (Shared models) by day");
    fireEvent.click(viaCopilot);
    await vi.waitFor(() => expect(lastCall(usageApi.getUsage)).toEqual({
      fromDay: "2026-11-01", toDay: "2026-11-29", groupBy: "day", agent: "uid-1", model: "claude-haiku-5.5", copilot: "true", page: 1,
    }));
    const filters = screen.getByRole("group", { name: "Filters" });
    expect(within(filters).getByRole("button", { name: "Remove the filter Route: GitHub Copilot" })).toBeInTheDocument();
    fireEvent.click(within(filters).getByRole("button", { name: "Remove the filter Route: GitHub Copilot" }));
    await vi.waitFor(() => expect(lastCall(usageApi.getUsage)).toEqual({
      fromDay: "2026-11-01", toDay: "2026-11-29", groupBy: "day", agent: "uid-1", model: "claude-haiku-5.5", page: 1,
    }));
  });

  it("drills down into the days of a model's group through the shared models", async () => {
    vi.mocked(usageApi.getUsage).mockResolvedValue(
      report([group({ key: "gpt-6-astra", copilot: true }), group({ key: "gpt-6-astra", copilot: false })], { groupBy: "model" }));
    renderReport(false, "/usage?groupBy=model");
    const models = await screen.findByRole("table", { name: "Usage by model" });
    fireEvent.click(within(models).getAllByRole("button", { name: "gpt-6-astra" })[1]);
    await vi.waitFor(() => expect(lastCall(usageApi.getUsage)).toMatchObject({ groupBy: "day", model: "gpt-6-astra", copilot: "false" }));
    expect(screen.getByRole("button", { name: "Remove the filter Route: Shared models" })).toBeInTheDocument();
  });

  it("reads last month, and dates in UTC", async () => {
    vi.mocked(usageApi.getUsage).mockResolvedValue(report([]));
    renderReport(false);
    await screen.findByText("No calls recorded in this period.");
    fireEvent.change(screen.getByRole("combobox", { name: "Period" }), { target: { value: "lastMonth" } });
    await vi.waitFor(() => expect(lastCall(usageApi.getUsage)).toMatchObject({ fromDay: "2026-10-01", toDay: "2026-10-31" }));

    fireEvent.change(screen.getByRole("combobox", { name: "Period" }), { target: { value: "custom" } });
    const from = await screen.findByLabelText("From (UTC)");
    expect(from).toHaveValue("2026-10-01");
    expect(from).toHaveAttribute("min", "2025-10-26");
    fireEvent.change(from, { target: { value: "2026-10-15" } });
    await vi.waitFor(() => expect(lastCall(usageApi.getUsage)).toMatchObject({ fromDay: "2026-10-15", toDay: "2026-10-31" }));
  });

  it("ignores the filters and groupings of the admin report in the address", async () => {
    vi.mocked(usageApi.getUsage).mockResolvedValue(report([]));
    renderReport(false, "/usage?groupBy=team&team=sm-team&user=tenant-1/object-bob&model=gpt-6-sol&copilot=yes");
    await screen.findByText("No calls recorded in this period with these filters.");
    // A route filter other than true or false is ignored too.
    expect(lastCall(usageApi.getUsage)).toEqual({ fromDay: "2026-11-01", toDay: "2026-11-29", groupBy: "agent", model: "gpt-6-sol", page: 1 });
  });
});
