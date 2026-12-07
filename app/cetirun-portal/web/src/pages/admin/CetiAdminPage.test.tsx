// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Instance } from "../../types/instance";
import * as adminInstances from "../../api/adminInstance";
import { CetiAdminPage } from "./CetiAdminPage";

const owner = vi.hoisted(() => ({ owned: [] as unknown[], detail: undefined as unknown }));
vi.mock("../../hooks/useInstance", () => ({
  useInstancesQuery: () => ({ data: owner.owned, isLoading: false }),
  useInstanceByNameQuery: () => ({ data: owner.detail, isLoading: false, error: null }),
}));
vi.mock("../../api/adminInstance");
vi.mock("../../api/hermes", () => ({ signInToHermes: vi.fn() }));
vi.mock("../../components/OverviewSection", () => ({
  OverviewSection: ({ instance }: { instance: Instance }) => <div>Overview of {instance.instanceName}</div>,
}));
vi.mock("./InstanceDetailPage", () => ({
  InstanceDetailPage: ({ instanceName }: { instanceName?: string }) => <div>Details of {instanceName}</div>,
}));

const cetiAdmin: Instance = {
  uid: "cetiadmin-uid", resourceVersion: "1", instanceName: "cetiadmin", agent: { type: "hermes" }, displayName: "",
  alias: "owner", team: "cetiadmin", phase: "Ready", accessUrl: "https://agents.example.com/ui/cetiadmin/",
  upgradeAvailable: false, createdAt: "2026-01-01T00:00:00Z", cetiAdmin: true,
};

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}><MemoryRouter><CetiAdminPage /></MemoryRouter></QueryClientProvider>);
}

describe("CetiAdminPage", () => {
  beforeEach(() => {
    owner.owned = [];
    owner.detail = undefined;
    vi.mocked(adminInstances.listAllInstances).mockReset().mockResolvedValue([]);
  });

  it("gives the owner the page of the Agent, with the links to open it", () => {
    owner.owned = [cetiAdmin];
    owner.detail = cetiAdmin;
    renderPage();
    expect(screen.getByRole("heading", { name: "CetiAdmin" })).toBeInTheDocument();
    const links = screen.getByRole("navigation", { name: "Open CetiAdmin" });
    expect(links).toHaveTextContent("Agent UI");
    expect(screen.getByRole("button", { name: "Agent UI" })).toBeEnabled();
    expect(screen.getByRole("link", { name: "Terminal" })).toHaveAttribute("href");
    expect(screen.getByText("Overview of cetiadmin")).toBeInTheDocument();
    expect(screen.queryByText(/Only the owner of CetiAdmin/)).not.toBeInTheDocument();
  });

  it("does not open a CetiAdmin that is not Ready", () => {
    owner.owned = [cetiAdmin];
    owner.detail = { ...cetiAdmin, phase: "Suspended" };
    renderPage();
    expect(screen.getByRole("button", { name: "Agent UI" })).toBeDisabled();
    expect(screen.getByText("Terminal").closest("a")).not.toHaveAttribute("href");
  });

  it("gives another administrator the details, and names the owner who can open it", async () => {
    // The administrator owns an ordinary Agent, which is not CetiAdmin.
    owner.owned = [{ ...cetiAdmin, uid: "own-uid", instanceName: "own-agent", cetiAdmin: undefined }];
    vi.mocked(adminInstances.listAllInstances).mockResolvedValue([
      { name: "research", alias: "alice", uid: "1", agent: { type: "openclaw" }, ready: true, phase: "Ready", createdAt: "2026-01-01T00:00:00Z" },
      { name: "operations", alias: "owner", uid: "2", agent: { type: "hermes" }, ready: true, phase: "Ready", createdAt: "2026-01-01T00:00:00Z", cetiAdmin: true },
    ]);
    renderPage();
    expect(await screen.findByText("Only the owner of CetiAdmin, owner, can open it and restart, suspend, or resume it.")).toBeInTheDocument();
    expect(screen.getByText("Details of operations")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Agent UI" })).not.toBeInTheDocument();
  });

  it("says when the installation has no CetiAdmin", async () => {
    renderPage();
    expect(await screen.findByText("This installation has no CetiAdmin.")).toBeInTheDocument();
  });
});
