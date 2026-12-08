// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import type { Instance } from "../types/instance";
import { fetchInstanceByName } from "./instance";

/** The platform establishes native cookies on the instance origin after SSO. */
export async function signInToHermes(
  expected: Pick<Instance, "uid" | "instanceName">,
  signal: AbortSignal,
): Promise<string> {
  signal.throwIfAborted();
  const instance = await fetchInstanceByName(expected.instanceName, signal);
  signal.throwIfAborted();
  if (!expected.uid || instance.uid !== expected.uid || instance.instanceName !== expected.instanceName || instance.agent.type !== "hermes") {
    throw new Error("The Agent changed. Refresh the page before opening its Webapp.");
  }
  if (instance.phase !== "Ready" || instance.suspended) {
    throw new Error("The Hermes Agent is not ready. Wait for Ready, then try again.");
  }
  let target: URL;
  try {
    target = new URL(instance.webUIUrl ?? "");
  } catch {
    throw new Error("The Hermes Webapp address is unavailable. Refresh the page and try again.");
  }
  if (target.protocol !== "https:" || target.username || target.password || target.port ||
      target.pathname !== "/" || target.search || target.hash ||
      !target.hostname.split(".")[0].endsWith(`-${instance.uid}`)) {
    throw new Error("The Hermes Webapp address does not match this Agent.");
  }
  return new URL("/_cetirun/auth/start", target).href;
}
