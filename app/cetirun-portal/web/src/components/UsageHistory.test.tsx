// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AgentUsage } from "../api/usage";
import * as usageApi from "../api/usage";
import type { Features } from "../types/features";
import { UsageHistory } from "./UsageHistory";

const features = vi.hoisted(() => ({ data: undefined as Features | undefined }));
vi.mock("../hooks/useFeatures", () => ({ useFeatures: () => features }));
vi.mock("../api/usage", async (original) => ({ ...(await original<typeof import("../api/usage")>()), getAgentUsage: vi.fn() }));

const zero = { answered: 0, failedAttempts: 0, inputTokens: 0, outputTokens: 0, cachedTokens: 0, spendUSD: 0, copilotSpendUSD: 0 };

const usage: AgentUsage = {
  available: true,
  period: { fromDay: "2026-10-31", toDay: "2026-11-29" },
  totals: { answered: 1281, failedAttempts: 3, inputTokens: 2_000_000, outputTokens: 300_000, cachedTokens: 120_000, spendUSD: 12.4, copilotSpendUSD: 0.42 },
  models: [
    { ...zero, model: "gpt-6-sol", copilot: false, answered: 250, failedAttempts: 3, inputTokens: 800_000, outputTokens: 200_000, cachedTokens: 120_000, spendUSD: 11.3 },
    { ...zero, model: "claude-sonnet-5", copilot: true, answered: 54, inputTokens: 100_000, outputTokens: 5_000, spendUSD: 0.42, copilotSpendUSD: 0.42 },
  ],
  days: [
    { ...zero, day: "2026-11-25", answered: 16, spendUSD: 0.03 },
    { ...zero, day: "2026-11-28", answered: 5, spendUSD: 0.1 },
  ],
  coverage: {
    coveredUntil: "2026-11-29T10:20:00Z",
    gaps: [{ from: "2026-11-25T10:00:00Z", to: "2026-11-26T02:05:00Z", reasons: ["collection not observed"] }],
    gapCount: 3,
    incompleteDays: ["2026-11-25", "2026-11-26"],
  },
};

function renderHistory(admin = false, uid = "uid-alice-oc") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}><UsageHistory instanceName="alice-oc" uid={uid} admin={admin} /></QueryClientProvider>);
}

describe("UsageHistory", () => {
  beforeEach(() => {
    features.data = { tailscaleEnabled: false, agentIdentityEnabled: false, agentToolsEnabled: false, maxInstancesPerUser: 1, usageReportEnabled: true };
    vi.mocked(usageApi.getAgentUsage).mockReset();
  });

  it("shows the totals, the models with the GitHub Copilot marker, the days and the coverage", async () => {
    vi.mocked(usageApi.getAgentUsage).mockResolvedValue(usage);
    renderHistory();
    expect(await screen.findByText("1,281 requests answered, 3 failed attempts; 12.40 USD, of which 0.42 USD through GitHub Copilot.")).toBeInTheDocument();
    expect(screen.getByText("2M input tokens (120K cached), 300K output tokens.")).toBeInTheDocument();
    expect(usageApi.getAgentUsage).toHaveBeenCalledWith("alice-oc", 30, false);
    const rows = within(screen.getByRole("table", { name: "Usage by model" })).getAllByRole("row");
    expect(rows.map((row) => row.textContent)).toEqual([
      "ModelAnsweredFailed attemptsInput / output tokensCached inputSpend (USD)",
      "gpt-6-sol2503800K / 200K120K11.30",
      "claude-sonnet-5 *540100K / 5,00000.42",
    ]);
    expect(within(rows[2]).getByLabelText("through GitHub Copilot")).toBeInTheDocument();
    expect(screen.getByText(/Answered through the owner's GitHub Copilot subscription. The budget counts the list price of the model./)).toBeInTheDocument();
    expect(screen.getByText(/It is not an invoice. Covered until 2026-11-29 10:20 UTC./)).toBeInTheDocument();
    expect(screen.getByText("The usage of 2026-11-25 to 2026-11-26 may be incomplete: the collection did not cover all of these days.")).toBeInTheDocument();
    expect(screen.getByText("Times that the collection did not cover: 3")).toBeInTheDocument();
    expect(screen.getByText("2026-11-25 10:00 to 2026-11-26 02:05 UTC: collection not observed")).toBeInTheDocument();
    expect(screen.getByText("The list shows the earliest 1.")).toBeInTheDocument();
    const days = within(screen.getByRole("list", { name: "Spend by day" })).getAllByRole("listitem");
    expect(days).toHaveLength(30);
    expect(days[28]).toHaveAccessibleName("2026-11-28: 0.10 USD, 5 answered");
    expect(days[25]).toHaveAccessibleName("2026-11-25: 0.03 USD, 16 answered, may be incomplete");
    expect(days[26]).toHaveAccessibleName("2026-11-26: 0.00 USD, 0 answered, may be incomplete");
    expect(days[28].style.height).toBe("44px");
    expect(days[25]).toHaveClass("usage-day", "usage-day--incomplete");
    expect(days[26]).toHaveClass("usage-day--empty", "usage-day--incomplete");
    expect(days[28]).not.toHaveClass("usage-day--incomplete");
    expect(days[28]).not.toHaveClass("usage-day--empty");
  });

  it("reads through the administrator's route on the admin page", async () => {
    vi.mocked(usageApi.getAgentUsage).mockResolvedValue({ ...usage, models: [], days: [] });
    renderHistory(true);
    expect(await screen.findByText("No calls recorded in the last 30 days.")).toBeInTheDocument();
    expect(usageApi.getAgentUsage).toHaveBeenCalledWith("alice-oc", 30, true);
    expect(screen.queryByText(/GitHub Copilot subscription/)).not.toBeInTheDocument();
  });

  it("says why there is no history, with the reason that an administrator gets", async () => {
    vi.mocked(usageApi.getAgentUsage).mockResolvedValue({ available: false, state: "off", reason: "the logs database also holds rows of another cluster" });
    renderHistory(true);
    expect(await screen.findByText("The usage report is off. the logs database also holds rows of another cluster")).toBeInTheDocument();
  });

  it("reads the history again for a new Agent with the name of a deleted one", async () => {
    vi.mocked(usageApi.getAgentUsage).mockResolvedValueOnce(usage).mockResolvedValueOnce({ ...usage, totals: zero, models: [], days: [] });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const view = (uid: string) => <QueryClientProvider client={client}><UsageHistory instanceName="alice-oc" uid={uid} /></QueryClientProvider>;
    const { rerender } = render(view("uid-deleted"));
    expect(await screen.findByText(/^1,281 requests answered/)).toBeInTheDocument();
    // The same Agent keeps the history that the Portal has read.
    rerender(view("uid-deleted"));
    expect(usageApi.getAgentUsage).toHaveBeenCalledTimes(1);
    rerender(view("uid-new"));
    expect(await screen.findByText("No calls recorded in the last 30 days.")).toBeInTheDocument();
    expect(screen.queryByText(/^1,281 requests answered/)).not.toBeInTheDocument();
    expect(usageApi.getAgentUsage).toHaveBeenCalledTimes(2);
  });

  it("renders nothing and reads nothing without the usage report", () => {
    features.data = { ...features.data!, usageReportEnabled: false };
    const { container } = renderHistory();
    expect(container).toBeEmptyDOMElement();
    expect(usageApi.getAgentUsage).not.toHaveBeenCalled();
  });
});
