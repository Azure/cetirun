// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { PortalError } from "./fetch";
import { getAdminUsage, getAgentUsage, getUsage } from "./usage";

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

describe("usage API", () => {
  const fetchMock = vi.fn();
  beforeEach(() => {
    fetchMock.mockReset();
    vi.stubGlobal("fetch", fetchMock);
  });

  it("sends the period, the grouping, the filters and the page", async () => {
    fetchMock.mockResolvedValue(jsonResponse(200, { available: true, groups: [] }));
    await getAdminUsage({ fromDay: "2026-11-01", toDay: "2026-11-29", groupBy: "user", team: "sm team", user: "", page: 2 });
    expect(fetchMock.mock.calls[0][0]).toBe("/api/v1/admin/usage?fromDay=2026-11-01&toDay=2026-11-29&groupBy=user&team=sm+team&page=2");
    await getUsage({ fromDay: "2026-11-01", toDay: "2026-11-29", groupBy: "agent", page: 1 });
    expect(fetchMock.mock.calls[1][0]).toBe("/api/v1/usage?fromDay=2026-11-01&toDay=2026-11-29&groupBy=agent");
    // The route filter of a model's group goes along with the model.
    await getUsage({ fromDay: "2026-11-01", toDay: "2026-11-29", groupBy: "day", model: "gpt-6-astra", copilot: "false" });
    expect(fetchMock.mock.calls[2][0]).toBe("/api/v1/usage?fromDay=2026-11-01&toDay=2026-11-29&groupBy=day&model=gpt-6-astra&copilot=false");
  });

  it("reads an Agent's usage through the owner's or the administrator's route", async () => {
    fetchMock.mockResolvedValue(jsonResponse(200, { available: false, state: "checking" }));
    await expect(getAgentUsage("alice gw", 30)).resolves.toEqual({ available: false, state: "checking" });
    expect(fetchMock.mock.calls[0][0]).toBe("/api/v1/instances/alice%20gw/usage?days=30");
    await getAgentUsage("alice-gw", 7, true);
    expect(fetchMock.mock.calls[1][0]).toBe("/api/v1/admin/instances/alice-gw/usage?days=7");
  });

  it("surfaces the Portal's error with its status and code", async () => {
    fetchMock.mockResolvedValue(jsonResponse(502, { error: { code: "usage_query_failed", message: "The Portal cannot read the usage" } }));
    const failure = await getUsage({ fromDay: "2026-11-01", toDay: "2026-11-29", groupBy: "agent" }).catch((error: unknown) => error);
    expect(failure).toBeInstanceOf(PortalError);
    expect(failure).toMatchObject({ message: "The Portal cannot read the usage", status: 502, code: "usage_query_failed" });
  });
});
