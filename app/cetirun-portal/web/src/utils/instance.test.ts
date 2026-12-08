// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { describe, expect, it } from "vitest";
import { agentTypeLabel, agentUIUrl, desktopUrl, terminalUrl } from "./instance";
import type { Instance } from "../types/instance";

describe("agentTypeLabel", () => {
  it.each([
    ["hermes", "Hermes"],
    ["openclaw", "OpenClaw"],
    ["custom", "Custom"],
    ["future-agent", "future-agent"],
    ["", "—"],
    [undefined, "—"],
  ])("labels %s without guessing an absent type", (type, label) => {
    expect(agentTypeLabel(type)).toBe(label);
  });
});

describe("Instance browser endpoints", () => {
  const origin = "https://alice-00000000-0000-4000-8000-000000000001.apps.example.com";
  const instance: Pick<Instance, "agent" | "instanceName" | "accessUrl" | "webUIUrl" | "terminalUrl" | "desktopUrl"> = {
    agent: { type: "custom" }, instanceName: "alice", accessUrl: `${origin}/`, terminalUrl: `${origin}/term/`,
  };
  it("uses only endpoints explicitly supplied by the backend", () => {
    expect(terminalUrl(instance)).toBe(`${origin}/term/`);
    expect(desktopUrl(instance)).toBeUndefined();
    expect(agentUIUrl(instance)).toBeUndefined();
    expect(terminalUrl({ ...instance, terminalUrl: undefined })).toBeUndefined();
  });
  it("keeps application and platform service links separate", () => {
    const editor = { ...instance, agent: { type: "custom" as const, webUI: true }, webUIUrl: `${origin}/`, desktopUrl: `${origin}/desktop/` };
    expect(agentUIUrl(editor)).toBe(`${origin}/`);
    expect(terminalUrl(editor)).toBe(`${origin}/term/`);
    expect(desktopUrl(editor)).toBe(`${origin}/desktop/`);
    expect(agentUIUrl({ ...editor, webUIUrl: undefined })).toBeUndefined();
  });
  it.each(["javascript:alert(1)", "http://apps.example.com/", `${origin}/ui/alice/`, `${origin}/?token=secret`, `https://user:password@${new URL(origin).host}/`])("rejects unsafe or obsolete UI addresses: %s", (webUIUrl) => {
    expect(agentUIUrl({ ...instance, agent: { type: "hermes" }, webUIUrl })).toBeUndefined();
  });
  it("does not fall back to shared-domain service paths", () => {
    expect(terminalUrl({ ...instance, terminalUrl: "https://portal.example.com/alice/term" })).toBeUndefined();
    expect(desktopUrl({ ...instance, desktopUrl: "https://portal.example.com/alice/desktop/" })).toBeUndefined();
  });
});
