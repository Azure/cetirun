// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { afterEach, describe, expect, it, vi } from "vitest";
import { signOutPlatform } from "./session";

afterEach(() => vi.unstubAllGlobals());

describe("Platform sign-out", () => {
  it("revokes server-side instance access before returning the destination", async () => {
    const fetch = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
    vi.stubGlobal("fetch", fetch);
    await expect(signOutPlatform()).resolves.toBe("/oauth2/sign_in");
    expect(fetch).toHaveBeenCalledWith("/api/v1/instance-auth/logout", expect.objectContaining({ method: "POST" }));
  });
  it("does not return a navigation target if revocation fails", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(null, { status: 503 })));
    await expect(signOutPlatform()).rejects.toThrow("Platform sign-out failed");
  });
});
