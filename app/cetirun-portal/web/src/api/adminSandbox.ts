// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { apiFetch } from "./fetch";
import { adminResponseError } from "./adminError";

export type SandboxResources = Record<"cpu" | "memory" | "ephemeral-storage", string>;
export interface SandboxSpec {
  type: "kata" | "gvisor" | "container";
  pool?: string;
  resources: Record<"agent" | "helpers", { requests: SandboxResources; limits: SandboxResources }>;
  storage: {
    home: { storageClassName: string; size: string; accessMode: "ReadWriteOncePod" | "ReadWriteOnce" };
    scratch: { sizeLimit: string };
  };
}
export interface SandboxDTO extends SandboxSpec {
  name: string;
  uid: string;
  resourceVersion: string;
  generation: number;
  observedGeneration?: number;
  conditions?: { type: string; status: string; reason?: string; message?: string; observedGeneration?: number }[];
  ready: string;
  deleting: boolean;
}
export interface SandboxUpsertRequest extends Omit<SandboxSpec, "type"> {
  type?: SandboxSpec["type"] | null;
  name?: string;
  uid?: string;
  resourceVersion?: string;
}

export type SandboxHomeAccessMode = SandboxSpec["storage"]["home"]["accessMode"];
export interface SandboxStorageClassOption {
  name: string;
  provisioner: string;
  allowVolumeExpansion: boolean;
}
export interface SandboxPoolStatus {
  ready: boolean;
  readyNodeCount: number;
  reason?: string;
  message?: string;
}
export interface SandboxPoolOption {
  name: string;
  type: SandboxSpec["type"];
  allowedHomeStorageClasses: string[];
  homeAccessModes: SandboxHomeAccessMode[];
  skillsStorage: boolean;
  status?: SandboxPoolStatus;
}
export interface SandboxStorageOptions {
  storageClasses: SandboxStorageClassOption[];
  defaultStorageClassName: string;
  homeAccessModes: Partial<Record<SandboxSpec["type"], SandboxHomeAccessMode[]>>;
  allowedHomeStorageClasses?: Partial<Record<SandboxSpec["type"], string[]>>;
  pools?: SandboxPoolOption[];
}
export interface SandboxStorageTargetQuery {
  type: SandboxSpec["type"];
  pool?: string;
}
export { filterSandboxStorageOptions, type FilteredSandboxStorageOptions } from "./sandboxStorageFilter";

function isTargetQuery(value: unknown): value is SandboxStorageTargetQuery {
  return !!value && typeof value === "object" && "type" in value && typeof (value as SandboxStorageTargetQuery).type === "string";
}

async function request(path: string, method = "GET", body?: unknown): Promise<Response> {
  const response = await apiFetch(`/api/v1/admin/sandboxes${path}`, { method, body: body === undefined ? undefined : JSON.stringify(body) });
  if (!response.ok) {
    throw await adminResponseError(response, "Unable to manage Sandbox");
  }
  return response;
}
export async function listSandboxes(): Promise<SandboxDTO[]> {
  return (await (await request("")).json()).sandboxes || [];
}
export async function getSandbox(name: string): Promise<SandboxDTO> {
  return (await request(`/${encodeURIComponent(name)}`)).json();
}
export async function createSandbox(body: SandboxUpsertRequest): Promise<SandboxDTO> {
  return (await request("", "POST", body)).json();
}
export async function updateSandbox(name: string, body: SandboxUpsertRequest): Promise<SandboxDTO> {
  return (await request(`/${encodeURIComponent(name)}`, "PUT", body)).json();
}
export async function deleteSandbox(box: Pick<SandboxDTO, "name" | "uid" | "resourceVersion">): Promise<void> {
  await request(`/${encodeURIComponent(box.name)}`, "DELETE", { uid: box.uid, resourceVersion: box.resourceVersion });
}

export async function getSandboxStorageOptions(target?: SandboxStorageTargetQuery | unknown): Promise<SandboxStorageOptions> {
  let url = "/api/v1/admin/sandbox-storage-options";
  if (isTargetQuery(target)) {
    const params = new URLSearchParams({ type: target.type });
    if (target.pool?.trim()) {
      params.set("pool", target.pool.trim());
    }
    url += `?${params.toString()}`;
  }
  const response = await apiFetch(url);
  if (!response.ok) {
    throw await adminResponseError(response, "Unable to load approved Sandbox StorageClasses");
  }
  return response.json();
}
