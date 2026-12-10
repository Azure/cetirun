// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { PropsWithChildren } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { fetchInstanceByName } from "../api/instance";
import { PortalError, SESSION_EXPIRED_MESSAGE } from "../api/fetch";
import type { Instance } from "../types/instance";
import { useInstanceByNameQuery } from "./useInstance";

let viewerError: Error | null = null;
vi.mock("../context/MeContext", () => ({
  useMe: () => ({ me: { alias: "alice", email: "alice@example.com" }, error: viewerError }),
}));
vi.mock("../api/instance", async (importOriginal) => ({
  ...await importOriginal<typeof import("../api/instance")>(),
  fetchInstanceByName: vi.fn(),
}));

afterEach(() => { viewerError = null; vi.resetAllMocks(); vi.useRealTimers(); });

// A denial because the viewer does not own the Agent does not change when the
// query asks again. A request that failed is retried and polled as before.
it("neither retries nor polls an ownership denial", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  for (const [status, calls] of [[403, 1], [500, 2]] as const) {
    vi.mocked(fetchInstanceByName).mockReset().mockRejectedValue(new PortalError("Failed to fetch instance bob", status));
    const client = new QueryClient();
    const wrapper = ({ children }: PropsWithChildren) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
    const hook = renderHook(() => useInstanceByNameQuery("bob"), { wrapper });
    try {
      await waitFor(() => expect(hook.result.current.error).toBeInstanceOf(PortalError), { timeout: 5000 });
      expect(fetchInstanceByName).toHaveBeenCalledTimes(calls);
      await vi.advanceTimersByTimeAsync(31_000);
      if (status === 403) expect(fetchInstanceByName).toHaveBeenCalledTimes(1);
      else expect(vi.mocked(fetchInstanceByName).mock.calls.length).toBeGreaterThan(calls);
    } finally {
      hook.unmount();
      client.clear();
    }
  }
});

it("keeps the same viewer cache after session expiry without hiding the refetch error", async () => {
  const instance: Instance = {
    instanceName: "alice", alias: "alice", displayName: "Alice", team: "example",
    uid: "synthetic-agent", resourceVersion: "1", agent: { type: "openclaw" },
    phase: "Ready", createdAt: "2026-01-01T00:00:00Z", upgradeAvailable: false,
  };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const wrapper = ({ children }: PropsWithChildren) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  vi.mocked(fetchInstanceByName).mockResolvedValue(instance);
  const hook = renderHook(() => {
    const query = useInstanceByNameQuery("alice");
    return { data: query.data, error: query.error, refetch: query.refetch };
  }, { wrapper });
  try {
    await waitFor(() => expect(hook.result.current.data).toEqual(instance));
    viewerError = new Error(SESSION_EXPIRED_MESSAGE);
    hook.rerender();
    expect(hook.result.current.data).toEqual(instance);
    vi.mocked(fetchInstanceByName).mockRejectedValue(viewerError);
    await hook.result.current.refetch();
    await waitFor(() => expect(hook.result.current.error?.message).toBe(SESSION_EXPIRED_MESSAGE));
    expect(hook.result.current.data).toEqual(instance);
    expect(fetchInstanceByName).toHaveBeenCalledTimes(2);
  } finally {
    hook.unmount();
    client.clear();
  }
});
