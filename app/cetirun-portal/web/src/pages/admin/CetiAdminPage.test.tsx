// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Instance } from "../../types/instance";
import * as adminInstances from "../../api/adminInstance";
import { PortalError, SESSION_EXPIRED_MESSAGE } from "../../api/fetch";
import { useInstanceByNameQuery } from "../../hooks/useInstance";
import { CetiAdminPage } from "./CetiAdminPage";

// The page uses only the owner's detail of CetiAdmin, not the list of the viewer's own Agents.
const owner = vi.hoisted(() => ({ query: { data: undefined, isLoading: false, error: null } as { data?: unknown; isLoading: boolean; error: Error | null } }));
vi.mock("../../hooks/useInstance", () => ({ useInstanceByNameQuery: vi.fn(() => owner.query) }));
vi.mock("../../api/adminInstance");
vi.mock("../../api/hermes", () => ({ signInToHermes: vi.fn() }));
vi.mock("../../components/OverviewSection", () => ({
  OverviewSection: ({ instance }: { instance: Instance }) => <div>Overview of {instance.instanceName}</div>,
}));
vi.mock("./InstanceDetailPage", () => ({
  InstanceDetailPage: ({ instanceName }: { instanceName?: string }) => <div>Details of {instanceName}</div>,
}));

// cetiadmin.instanceName is configurable: this CetiAdmin is named operations.
const cetiAdmin: Instance = {
  uid: "cetiadmin-uid", resourceVersion: "1", instanceName: "operations", agent: { type: "hermes" }, displayName: "",
  alias: "owner", team: "cetiadmin", phase: "Ready", accessUrl: "https://agents.example.com/ui/operations/",
  upgradeAvailable: false, createdAt: "2026-01-01T00:00:00Z", cetiAdmin: true,
};
const fleet = [
  { name: "research", alias: "alice", uid: "1", agent: { type: "openclaw" as const }, ready: true, phase: "Ready", createdAt: "2026-01-01T00:00:00Z" },
  { name: "operations", alias: "owner", uid: "2", agent: { type: "hermes" as const }, ready: true, phase: "Ready", createdAt: "2026-01-01T00:00:00Z", cetiAdmin: true },
];

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}><MemoryRouter><CetiAdminPage /></MemoryRouter></QueryClientProvider>);
}

describe("CetiAdminPage", () => {
  beforeEach(() => {
    owner.query = { data: undefined, isLoading: false, error: null };
    vi.mocked(useInstanceByNameQuery).mockClear();
    vi.mocked(adminInstances.listAllInstances).mockReset().mockResolvedValue(fleet);
  });

  it("gives the owner the page of the Agent, with the links to open it", async () => {
    owner.query = { data: cetiAdmin, isLoading: false, error: null };
    renderPage();
    expect(await screen.findByRole("heading", { name: "CetiAdmin" })).toBeInTheDocument();
    expect(vi.mocked(useInstanceByNameQuery)).toHaveBeenLastCalledWith("operations");
    expect(screen.getByRole("navigation", { name: "Open CetiAdmin" })).toHaveTextContent("Agent UI");
    expect(screen.getByRole("button", { name: "Agent UI" })).toBeEnabled();
    expect(screen.getByRole("link", { name: "Terminal" })).toHaveAttribute("href");
    expect(screen.getByText("Overview of operations")).toBeInTheDocument();
    expect(screen.queryByText(/Only the owner of CetiAdmin/)).not.toBeInTheDocument();
  });

  it("does not open a CetiAdmin that is not Ready", async () => {
    owner.query = { data: { ...cetiAdmin, phase: "Suspended" }, isLoading: false, error: null };
    renderPage();
    expect(await screen.findByRole("button", { name: "Agent UI" })).toBeDisabled();
    expect(screen.getByText("Terminal").closest("a")).not.toHaveAttribute("href");
  });

  it("gives another administrator the details only when the owner's detail is denied", async () => {
    owner.query = { data: undefined, isLoading: false, error: new PortalError("Failed to fetch instance operations: Forbidden", 403) };
    renderPage();
    expect(await screen.findByText("Only the owner of CetiAdmin, owner, can open it and restart, suspend, or resume it.")).toBeInTheDocument();
    expect(screen.getByText("Details of operations")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Agent UI" })).not.toBeInTheDocument();
  });

  // A failed refresh keeps the last detail in the query: the page shows the
  // error instead, without the owner's data or controls and without the
  // details for another administrator.
  it.each([
    ["a failed request", new PortalError("Failed to fetch instance operations: Internal Server Error", 500)],
    ["an expired session", new Error(SESSION_EXPIRED_MESSAGE)],
  ])("shows %s instead of the cached detail", async (_, error) => {
    owner.query = { data: cetiAdmin, isLoading: false, error };
    renderPage();
    expect(await screen.findByText(`Failed to load CetiAdmin: ${error.message}`)).toBeInTheDocument();
    expect(screen.queryByText("Overview of operations")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Agent UI" })).not.toBeInTheDocument();
    expect(screen.queryByText("Details of operations")).not.toBeInTheDocument();
  });

  it("shows a failed list of the Agents instead of saying there is no CetiAdmin", async () => {
    vi.mocked(adminInstances.listAllInstances).mockRejectedValue(new Error("Failed to list Agents"));
    renderPage();
    expect(await screen.findByText("Failed to load CetiAdmin: Failed to list Agents")).toBeInTheDocument();
    expect(screen.queryByText("This installation has no CetiAdmin.")).not.toBeInTheDocument();
  });

  it("says when the installation has no CetiAdmin", async () => {
    vi.mocked(adminInstances.listAllInstances).mockResolvedValue([fleet[0]]);
    renderPage();
    expect(await screen.findByText("This installation has no CetiAdmin.")).toBeInTheDocument();
    expect(vi.mocked(useInstanceByNameQuery)).not.toHaveBeenCalled();
  });
});
