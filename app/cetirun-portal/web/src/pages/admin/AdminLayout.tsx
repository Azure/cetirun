// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { NavLink, Outlet } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import {
  Bot20Regular,
  Box20Regular,
  DataUsage20Regular,
  PeopleTeam20Regular,
  PuzzlePiece20Regular,
  ShieldKeyhole20Regular,
  ShieldTask20Regular,
} from "@fluentui/react-icons";
import { useFeatures } from "../../hooks/useFeatures";
import { listAllInstances, type AdminInstanceSummary } from "../../api/adminInstance";

export function AdminLayout() {
  const { data: features } = useFeatures();
  // The entry for CetiAdmin appears when the installation has CetiAdmin.
  const { data: instances } = useQuery<AdminInstanceSummary[], Error>({
    queryKey: ["admin", "instances"],
    queryFn: listAllInstances,
    staleTime: 30_000,
  });
  const cetiAdmin = instances?.some((instance) => instance.cetiAdmin);
  return (
    <div className="portal-split">
      <aside className="portal-side">
        <span className="portal-side-heading">Admin</span>
        <div className="portal-side-nav">
          <NavLink to="/admin/teams" className="portal-side-link">
            <PeopleTeam20Regular />
            Teams
          </NavLink>
          <NavLink to="/admin/policies" className="portal-side-link">
            <ShieldTask20Regular />
            Agent policies
          </NavLink>
          <NavLink to="/admin/sandboxes" className="portal-side-link">
            <Box20Regular />
            Sandboxes
          </NavLink>
          {features?.skillMarketplaceEnabled && (
            <NavLink to="/admin/skills" className="portal-side-link">
              <PuzzlePiece20Regular />
              Skills
            </NavLink>
          )}
          <NavLink to="/admin/instances" className="portal-side-link">
            <Bot20Regular />
            Agents
          </NavLink>
          {cetiAdmin && (
            <NavLink to="/admin/cetiadmin" className="portal-side-link">
              <ShieldKeyhole20Regular />
              CetiAdmin
            </NavLink>
          )}
          {features?.usageReportEnabled && (
            <NavLink to="/admin/usage" className="portal-side-link">
              <DataUsage20Regular />
              Usage
            </NavLink>
          )}
        </div>
      </aside>
      <main className="portal-split-main">
        <div className="portal-split-scroll">
          <Outlet />
        </div>
      </main>
    </div>
  );
}
