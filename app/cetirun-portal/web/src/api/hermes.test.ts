// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { afterEach, describe, expect, it, vi } from "vitest";
import { signInToHermes } from "./hermes";
import type { Instance } from "../types/instance";

const current = { uid: "00000000-0000-4000-8000-000000000001", instanceName: "alice-hermes", agent: { type: "hermes" }, phase: "Ready",
  webUIUrl: "https://alice-hermes-00000000-0000-4000-8000-000000000001.apps.example.com/", apiServerKey: "synthetic-key" } as Instance;
function reply(body: unknown, status = 200) { return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } }); }
afterEach(() => vi.unstubAllGlobals());

describe("Hermes isolated-origin sign-in", () => {
  it("navigates to platform handoff without sending credentials from Portal JS", async () => {
    const fetch = vi.fn().mockResolvedValue(reply(current)); vi.stubGlobal("fetch", fetch);
    await expect(signInToHermes(current, new AbortController().signal)).resolves.toBe(`${current.webUIUrl}_cetirun/auth/start`);
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(fetch.mock.calls[0][0]).toBe("/api/v1/instances/alice-hermes");
    expect(fetch.mock.calls[0][1].body).toBeUndefined();
  });
  it.each([{ uid: "replacement" }, { instanceName: "another" }, { agent: { type: "custom" } }, { phase: "Suspended" }, { suspended: true }, { webUIUrl: undefined }])("rejects a stale or unavailable target: %j", async (change) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(reply({ ...current, ...change })));
    await expect(signInToHermes(current, new AbortController().signal)).rejects.toThrow();
  });
  it.each(["https://portal.example.com/ui/alice-hermes/", "https://other.apps.example.com/", "javascript:alert(1)", current.webUIUrl + "?token=secret", current.webUIUrl!.replace("https:", "http:")])("rejects an invalid instance destination: %s", async (webUIUrl) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(reply({ ...current, webUIUrl })));
    await expect(signInToHermes(current, new AbortController().signal)).rejects.toThrow();
  });
  it.each([401, 403, 404])("stops when owner-scoped read fails (%s)", async (status) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(reply({}, status)));
    await expect(signInToHermes(current, new AbortController().signal)).rejects.toThrow();
  });
  it("does not require a key in browser state", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(reply({ ...current, apiServerKey: undefined })));
    await expect(signInToHermes(current, new AbortController().signal)).resolves.toContain("/_cetirun/auth/start");
  });
  it("does not start an aborted request", async () => {
    const fetch = vi.fn(); vi.stubGlobal("fetch", fetch);
    await expect(signInToHermes(current, AbortSignal.abort())).rejects.toThrow();
    expect(fetch).not.toHaveBeenCalled();
  });
});
