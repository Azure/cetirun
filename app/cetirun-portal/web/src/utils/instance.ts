// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import type { Instance } from "../types/instance";

export function agentTypeLabel(type?: string): string {
  if (!type) return "—";
  switch (type) {
    case "openclaw": return "OpenClaw";
    case "hermes": return "Hermes";
    case "custom": return "Custom";
    default: return type;
  }
}

/** Validate a server-provided browser endpoint without copying query credentials. */
function endpoint(value: string | undefined, path: string): string | undefined {
  if (!value) return undefined;
  try {
    const u = new URL(value);
    if (u.protocol !== "https:" || u.username || u.password || u.port ||
      u.pathname !== path || u.search || u.hash) return undefined;
    return u.href;
  } catch {
    return undefined;
  }
}

export function agentUIUrl(instance: Pick<Instance, "agent" | "accessUrl" | "webUIUrl">): string | undefined {
  if (instance.agent.type === "custom" && !instance.agent.webUI) return undefined;
  return endpoint(instance.webUIUrl, "/");
}

type InstanceAccess = Pick<Instance, "agent" | "instanceName" | "accessUrl"> &
  Partial<Pick<Instance, "conditions" | "terminalUrl" | "desktopUrl">>;

export function terminalUrl(instance: InstanceAccess): string | undefined {
  return endpoint(instance.terminalUrl, "/term/");
}

export function desktopUrl(instance: InstanceAccess): string | undefined {
  return endpoint(instance.desktopUrl, "/desktop/");
}
