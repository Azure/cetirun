// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Features } from "../../types/features";
import * as adminInstances from "../../api/adminInstance";
import { AdminLayout } from "./AdminLayout";

const features = vi.hoisted(() => ({ data: undefined as Features | undefined }));
vi.mock("../../hooks/useFeatures", () => ({ useFeatures: () => features }));
vi.mock("../../api/adminInstance");

const base: Features = { tailscaleEnabled: false, agentIdentityEnabled: false, agentToolsEnabled: false, maxInstancesPerUser: 1 };

function renderLayout() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}><MemoryRouter initialEntries={["/admin/skills"]}><Routes>
    <Route path="/admin" element={<AdminLayout />}>
      <Route path="skills" element={<div>Skills page</div>} />
    </Route>
  </Routes></MemoryRouter></QueryClientProvider>);
}

describe("AdminLayout", () => {
  beforeEach(() => {
    features.data = undefined;
    vi.mocked(adminInstances.listAllInstances).mockReset().mockResolvedValue([]);
  });

  it.each([undefined, false])("hides the Skills entry when skillMarketplaceEnabled is %s", (enabled) => {
    features.data = enabled === undefined ? undefined : { ...base, skillMarketplaceEnabled: enabled };
    renderLayout();
    expect(screen.getByRole("link", { name: "Teams" })).toHaveAttribute("href", "/admin/teams");
    expect(screen.queryByRole("link", { name: "Skills" })).not.toBeInTheDocument();
  });

  it("links to the Skills page when the Skill Marketplace is enabled", () => {
    features.data = { ...base, skillMarketplaceEnabled: true };
    renderLayout();
    expect(screen.getByRole("link", { name: "Skills" })).toHaveAttribute("href", "/admin/skills");
    expect(screen.getByText("Skills page")).toBeInTheDocument();
  });

  it("links to the Usage page only when the Portal reads the usage report", () => {
    features.data = { ...base, usageReportEnabled: false };
    const { unmount } = renderLayout();
    expect(screen.queryByRole("link", { name: "Usage" })).not.toBeInTheDocument();
    unmount();
    features.data = { ...base, usageReportEnabled: true };
    renderLayout();
    expect(screen.getByRole("link", { name: "Usage" })).toHaveAttribute("href", "/admin/usage");
  });

  it("links to the CetiAdmin page only when the installation has CetiAdmin", async () => {
    vi.mocked(adminInstances.listAllInstances).mockResolvedValue([
      { name: "research", alias: "alice", uid: "1", agent: { type: "openclaw" }, ready: true, phase: "Ready", createdAt: "2026-01-01T00:00:00Z" },
    ]);
    const { unmount } = renderLayout();
    await screen.findByText("Skills page");
    await vi.waitFor(() => expect(adminInstances.listAllInstances).toHaveBeenCalled());
    expect(screen.queryByRole("link", { name: "CetiAdmin" })).not.toBeInTheDocument();
    unmount();
    vi.mocked(adminInstances.listAllInstances).mockResolvedValue([
      { name: "cetiadmin", alias: "owner", uid: "2", agent: { type: "hermes" }, ready: true, phase: "Ready", createdAt: "2026-01-01T00:00:00Z", cetiAdmin: true },
    ]);
    renderLayout();
    expect(await screen.findByRole("link", { name: "CetiAdmin" })).toHaveAttribute("href", "/admin/cetiadmin");
  });
});
