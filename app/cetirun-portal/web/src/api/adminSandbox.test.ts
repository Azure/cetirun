// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createSandbox, getSandboxStorageOptions, updateSandbox, type SandboxUpsertRequest } from "./adminSandbox";
import { filterSandboxStorageOptions } from "./sandboxStorageFilter";

const request: SandboxUpsertRequest = {
  name: "example",
  resources: {
    agent: {
      requests: { cpu: "125m", memory: "128Mi", "ephemeral-storage": "128Mi" },
      limits: { cpu: "1", memory: "1Gi", "ephemeral-storage": "1Gi" },
    },
    helpers: {
      requests: { cpu: "100m", memory: "128Mi", "ephemeral-storage": "128Mi" },
      limits: { cpu: "500m", memory: "2Gi", "ephemeral-storage": "512Mi" },
    },
  },
  storage: {
    home: { storageClassName: "example-csi", size: "10Gi", accessMode: "ReadWriteOncePod" },
    scratch: { sizeLimit: "1Gi" },
  },
};

describe("admin Sandbox defaults", () => {
  const fetchMock = vi.fn();
  beforeEach(() => {
    fetchMock.mockReset();
    vi.stubGlobal("fetch", fetchMock);
  });
  afterEach(() => vi.unstubAllGlobals());

  it.each([undefined, null, "kata", "gvisor", "container"] as const)("preserves the request type %s and every resource field", async (type) => {
    const body: SandboxUpsertRequest = { ...request, type };
    const stored = { ...request, type: type ?? "kata", uid: "example-uid", resourceVersion: "42", ready: "Unknown", deleting: false };
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(stored), {
      status: 201, headers: { "content-type": "application/json" },
    }));
    expect(await createSandbox(body)).toEqual(stored);
    expect(fetchMock.mock.calls[0][0]).toBe("/api/v1/admin/sandboxes");
    expect(fetchMock.mock.calls[0][1]).toMatchObject({ method: "POST", body: JSON.stringify(body) });

    const update: SandboxUpsertRequest = { ...body, uid: stored.uid, resourceVersion: stored.resourceVersion };
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(stored), {
      status: 200, headers: { "content-type": "application/json" },
    }));
    expect(await updateSandbox("example", update)).toEqual(stored);
    expect(fetchMock.mock.calls[1][0]).toBe("/api/v1/admin/sandboxes/example");
    expect(fetchMock.mock.calls[1][1]).toMatchObject({ method: "PUT", body: JSON.stringify(update) });
  });

  it("keeps validation failures explicit instead of selecting a fallback runtime", async () => {
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({
      error: { code: "invalid_sandbox", message: "type must be kata, gvisor or container" },
    }), { status: 400, headers: { "content-type": "application/json" } }));
    await expect(createSandbox(request)).rejects.toThrow("type must be kata, gvisor or container");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("loads approved StorageClasses and runtime-specific HOME access modes", async () => {
    const options = {
      storageClasses: [{ name: "managed-csi", provisioner: "disk.csi.azure.com", allowVolumeExpansion: true }],
      defaultStorageClassName: "managed-csi",
      homeAccessModes: { kata: ["ReadWriteOncePod"] as const },
    };
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(options), {
      status: 200, headers: { "content-type": "application/json" },
    }));
    await expect(getSandboxStorageOptions()).resolves.toEqual(options);
    expect(fetchMock).toHaveBeenCalledWith("/api/v1/admin/sandbox-storage-options", expect.objectContaining({
      headers: { "Content-Type": "application/json" },
    }));
  });

  it("encodes (type, pool) query parameters and ignores TanStack Query context objects", async () => {
    const empty = { storageClasses: [], defaultStorageClassName: "", homeAccessModes: {} };
    fetchMock.mockImplementation(() =>
      Promise.resolve(new Response(JSON.stringify(empty), { status: 200, headers: { "content-type": "application/json" } })),
    );
    await getSandboxStorageOptions({ queryKey: ["admin", "sandbox-storage-options"] });
    await getSandboxStorageOptions({ type: "container", pool: "flex-site-a" });
    await getSandboxStorageOptions({ type: "kata" });
    expect(fetchMock.mock.calls[0][0]).toBe("/api/v1/admin/sandbox-storage-options");
    expect(fetchMock.mock.calls[1][0]).toBe("/api/v1/admin/sandbox-storage-options?type=container&pool=flex-site-a");
    expect(fetchMock.mock.calls[2][0]).toBe("/api/v1/admin/sandbox-storage-options?type=kata");
  });

  it("returns empty StorageClasses and default when unpooled runtime is unregistered", () => {
    const options = {
      storageClasses: [{ name: "aks-premium", provisioner: "disk.csi.azure.com", allowVolumeExpansion: true }],
      defaultStorageClassName: "aks-premium",
      homeAccessModes: {},
      pools: [{
        name: "flex-site-a",
        type: "container" as const,
        allowedHomeStorageClasses: ["aks-premium"],
        homeAccessModes: ["ReadWriteOncePod" as const],
        skillsStorage: false,
      }],
    };
    expect(filterSandboxStorageOptions(options, "container", "")).toEqual({
      registered: false,
      poolTypeMismatch: false,
      storageClasses: [],
      homeAccessModes: [],
      defaultStorageClassName: "",
    });
  });

  it("filters unpooled runtime StorageClasses by allowedHomeStorageClasses and fails closed when empty", () => {
    const options = {
      storageClasses: [
        { name: "aks-premium", provisioner: "disk.csi.azure.com", allowVolumeExpansion: true },
        { name: "nfs-site-a", provisioner: "nfs.csi.k8s.io", allowVolumeExpansion: false },
      ],
      defaultStorageClassName: "aks-premium",
      homeAccessModes: { kata: ["ReadWriteOncePod" as const] },
      allowedHomeStorageClasses: { kata: ["aks-premium"] },
    };
    expect(filterSandboxStorageOptions(options, "kata", "")).toEqual({
      registered: true,
      poolTypeMismatch: false,
      storageClasses: [{ name: "aks-premium", provisioner: "disk.csi.azure.com", allowVolumeExpansion: true }],
      homeAccessModes: ["ReadWriteOncePod"],
      defaultStorageClassName: "aks-premium",
    });
    expect(filterSandboxStorageOptions({ ...options, allowedHomeStorageClasses: { kata: [] } }, "kata", "")).toEqual({
      registered: true,
      poolTypeMismatch: false,
      storageClasses: [],
      homeAccessModes: ["ReadWriteOncePod"],
      defaultStorageClassName: "",
    });
  });
});
