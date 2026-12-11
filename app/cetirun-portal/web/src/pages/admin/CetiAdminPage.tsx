// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { useQuery } from "@tanstack/react-query";
import { Button, MessageBar, Spinner } from "@fluentui/react-components";
import { Chat20Regular, Desktop20Regular, WindowConsole20Regular } from "@fluentui/react-icons";
import { listAllInstances, type AdminInstanceSummary } from "../../api/adminInstance";
import { PortalError } from "../../api/fetch";
import { useInstanceByNameQuery } from "../../hooks/useInstance";
import { HermesWebappButton } from "../../components/HermesWebappButton";
import { AgentPhase } from "../../components/Lifecycle";
import { OverviewSection } from "../../components/OverviewSection";
import { BudgetReachedLabel } from "../../components/UsageBlock";
import type { Instance } from "../../types/instance";
import { agentUIUrl, desktopUrl, terminalUrl } from "../../utils/instance";
import { InstanceDetailPage } from "./InstanceDetailPage";

/** The owner opens and operates CetiAdmin here, as on the page of an Agent. */
function OwnerView({ instance }: { instance: Instance }) {
  // As on the page of an Agent, the links open only a Ready CetiAdmin.
  const closed = instance.phase !== "Ready";
  const links = { agent: agentUIUrl(instance), terminal: terminalUrl(instance), desktop: desktopUrl(instance) };
  return (
    <div>
      <div className="portal-page-head">
        <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
          <h1 className="portal-page-title portal-page-title--section">CetiAdmin</h1>
          <AgentPhase phase={instance.phase} />
          <BudgetReachedLabel budget={instance.aiGateway?.budget} />
        </div>
        <div role="navigation" aria-label="Open CetiAdmin" style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
          {instance.agent.type === "hermes"
            ? <HermesWebappButton instance={instance} disabled={closed} appearance="secondary" />
            : <Button as="a" href={links.agent} disabled={closed || !links.agent} appearance="secondary" icon={<Chat20Regular />}>Agent UI</Button>}
          <Button as="a" href={links.terminal} disabled={closed || !links.terminal} appearance="secondary" icon={<WindowConsole20Regular />}>Terminal</Button>
          <Button as="a" href={links.desktop} disabled={closed || !links.desktop} appearance="secondary" icon={<Desktop20Regular />}>Desktop</Button>
        </div>
      </div>
      <OverviewSection key={instance.uid} instance={instance} />
    </div>
  );
}

/**
 * The owner's detail of CetiAdmin decides the view. The owner gets the page of
 * the Agent. Only a denial because the viewer does not own CetiAdmin gives the
 * read-only details for another administrator. Any other failure shows the
 * error, and neither cached data nor controls.
 */
function CetiAdminView({ summary }: { summary: AdminInstanceSummary }) {
  const { data: instance, error } = useInstanceByNameQuery(summary.name);
  if (error instanceof PortalError && error.status === 403) {
    return (
      <div>
        <MessageBar intent="info">
          Only the owner of CetiAdmin, {summary.alias}, can open it and restart, suspend, or resume it.
        </MessageBar>
        <InstanceDetailPage instanceName={summary.name} />
      </div>
    );
  }
  if (error) return <MessageBar intent="error">Failed to load CetiAdmin: {error.message}</MessageBar>;
  if (!instance) return <Spinner label="Loading CetiAdmin..." />;
  return <OwnerView instance={instance} />;
}

/** CetiAdmin, under Admin instead of among the Agents of its owner. */
export function CetiAdminPage() {
  const all = useQuery<AdminInstanceSummary[], Error>({
    queryKey: ["admin", "instances"],
    queryFn: listAllInstances,
    refetchInterval: 30_000,
  });
  // The list of all Agents names CetiAdmin, whatever cetiadmin.instanceName is.
  const listed = all.data?.find((instance) => instance.cetiAdmin);
  if (listed) return <CetiAdminView summary={listed} />;
  if (all.isLoading) return <Spinner label="Loading CetiAdmin..." />;
  if (all.error) return <MessageBar intent="error">Failed to load CetiAdmin: {all.error.message}</MessageBar>;
  return <div className="portal-empty">This installation has no CetiAdmin.</div>;
}
