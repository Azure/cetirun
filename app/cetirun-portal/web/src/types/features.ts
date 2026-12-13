// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import type { AgentType } from "./instance";

export interface Features {
  customChatEnabled?: boolean;
  tailscaleEnabled: boolean;
  agentIdentityEnabled: boolean;
  agentToolsEnabled: boolean;
  maxInstancesPerUser: number; // 0 = unlimited
  allowedAgentTypes?: AgentType[];
  /** Whether standard non-Sandbox Kata Agent creation is available on this cluster. */
  standardRuntimeEnabled?: boolean;
  /** The platform AI Gateway: model sources, GitHub Copilot sign-in, Team required. */
  aiGatewayEnabled?: boolean;
  /** The Skill Marketplace: Teams choose skills from one synchronized repository. */
  skillMarketplaceEnabled?: boolean;
  /** The usage report: the Portal reads the AI Gateway usage from Azure Data Explorer. */
  usageReportEnabled?: boolean;
}
