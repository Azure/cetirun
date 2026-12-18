// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { useEffect, useState, type FormEvent } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button, Divider, Field, Input, MessageBar, Select, Spinner, Text } from "@fluentui/react-components";
import {
  createSandbox,
  getSandbox,
  getSandboxStorageOptions,
  updateSandbox,
  type SandboxHomeAccessMode,
  type SandboxSpec,
  type SandboxStorageOptions,
  type SandboxUpsertRequest,
} from "../../api/adminSandbox";
import { filterSandboxStorageOptions } from "../../api/sandboxStorageFilter";
import { AdminConfigurationErrorMessage } from "../../components/AdminConfigurationErrorMessage";

type SandboxForm = SandboxUpsertRequest & SandboxSpec;

const runtimeOrder: SandboxSpec["type"][] = ["kata", "gvisor", "container"];
const runtimeLabels: Record<SandboxSpec["type"], string> = {
  kata: "Kata",
  gvisor: "gVisor",
  container: "Container (runc, shared node kernel)",
};

const emptyForm: SandboxForm = {
  name: "", type: "kata",
  resources: {
    agent: { requests: { cpu: "500m", memory: "1Gi", "ephemeral-storage": "1Gi" }, limits: { cpu: "2", memory: "4Gi", "ephemeral-storage": "8Gi" } },
    helpers: { requests: { cpu: "100m", memory: "128Mi", "ephemeral-storage": "128Mi" }, limits: { cpu: "500m", memory: "2Gi", "ephemeral-storage": "1Gi" } },
  },
  storage: { home: { storageClassName: "", size: "10Gi", accessMode: "ReadWriteOncePod" }, scratch: { sizeLimit: "1Gi" } },
};

function applyTargetSelection(
  current: SandboxForm,
  nextType: SandboxSpec["type"],
  nextPool: string,
  options: SandboxStorageOptions | undefined,
): SandboxForm {
  const trimmedPool = nextPool.trim();
  const next: SandboxForm = {
    ...current,
    type: nextType,
    pool: trimmedPool || undefined,
  };
  if (!options) {
    return next;
  }
  const filtered = filterSandboxStorageOptions(options, nextType, trimmedPool);
  let storageClassName = current.storage.home.storageClassName;
  if (!filtered.storageClasses.some((item) => item.name === storageClassName)) {
    storageClassName = filtered.defaultStorageClassName || (filtered.storageClasses.length === 1 ? filtered.storageClasses[0].name : "");
  }
  let accessMode = current.storage.home.accessMode;
  if (filtered.homeAccessModes.length > 0 && !filtered.homeAccessModes.includes(accessMode)) {
    accessMode = filtered.homeAccessModes[0];
  }
  return {
    ...next,
    storage: {
      ...current.storage,
      home: {
        ...current.storage.home,
        storageClassName,
        accessMode,
      },
    },
  };
}

export function SandboxEditPage() {
  const { name } = useParams<{ name: string }>();
  const isCreate = !name;
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [form, setForm] = useState<SandboxForm>(emptyForm);
  const [submitError, setSubmitError] = useState<Error | null>(null);
  const { data: existing, isLoading, error } = useQuery({ queryKey: ["admin", "sandbox", name], queryFn: () => getSandbox(name!), enabled: !isCreate });
  const storageOptions = useQuery({ queryKey: ["admin", "sandbox-storage-options"], queryFn: getSandboxStorageOptions, retry: false });
  const pools = storageOptions.data?.pools ?? [];
  const namedPool = form.pool?.trim() || "";
  const defaultRegisteredTypes = runtimeOrder.filter((type) => (storageOptions.data?.homeAccessModes[type]?.length ?? 0) > 0);
  const poolRegisteredTypes = runtimeOrder.filter((type) => pools.some((item) => item.type === type));
  // Only runtimes registered directly or through a named pool appear as registered.
  const registeredTypes = runtimeOrder.filter((type) => defaultRegisteredTypes.includes(type) || poolRegisteredTypes.includes(type));
  const hasDefaultForType = defaultRegisteredTypes.includes(form.type);
  const targetOptions = storageOptions.data ? filterSandboxStorageOptions(storageOptions.data, form.type, namedPool) : undefined;
  const selectedPool = targetOptions?.selectedPool;
  const classes = targetOptions?.storageClasses ?? [];
  const homeAccessModes = targetOptions?.homeAccessModes ?? [];
  const selectedStorageClassIsApproved = classes.some((item) => item.name === form.storage.home.storageClassName);
  const selectedAccessModeIsSupported = homeAccessModes.includes(form.storage.home.accessMode);
  const selectedTypeIsRegistered = targetOptions?.registered ?? false;
  const runtimeOptionsReady = !!storageOptions.data && !storageOptions.isFetching && !storageOptions.isError;
  const showPoolSelector = pools.length > 0 || !!namedPool;
  useEffect(() => {
    if (!isCreate || !storageOptions.data || storageOptions.isError) return;
    const data = storageOptions.data;
    const availablePools = data.pools ?? [];
    const defaultTypes = runtimeOrder.filter((type) => (data.homeAccessModes[type]?.length ?? 0) > 0);
    const poolTypes = runtimeOrder.filter((type) => availablePools.some((item) => item.type === type));
    const registered = runtimeOrder.filter((type) => defaultTypes.includes(type) || poolTypes.includes(type));
    if (registered.length === 0) return;
    const nextType = registered.includes(form.type) ? form.type : registered[0];
    const currentPool = form.pool?.trim() || "";
    let nextPool = currentPool;
    if (!currentPool && !defaultTypes.includes(nextType)) {
      const matchingPools = availablePools.filter((item) => item.type === nextType);
      if (matchingPools.length === 1) {
        nextPool = matchingPools[0].name;
      }
    }
    if (nextType === form.type && nextPool === currentPool) return;
    setForm((current) => applyTargetSelection(current, nextType, nextPool, data,));
  }, [isCreate, storageOptions.data, storageOptions.isError, form.type, form.pool]);
  useEffect(() => {
    if (existing) {
      setForm({
        name: existing.name,
        uid: existing.uid,
        resourceVersion: existing.resourceVersion,
        type: existing.type,
        ...(existing.pool ? { pool: existing.pool } : {}),
        resources: existing.resources,
        storage: existing.storage,
      });
    }
  }, [existing]);
  useEffect(() => {
    if (!isCreate || !storageOptions.data || form.storage.home.storageClassName) return;
    if (!namedPool && !hasDefaultForType && pools.some((item) => item.type === form.type)) return;
    const configuredDefault = targetOptions?.defaultStorageClassName ?? "";
    const selected = configuredDefault || (classes.length === 1 ? classes[0].name : "");
    if (selected) setForm((current) => ({ ...current, storage: { ...current.storage, home: { ...current.storage.home, storageClassName: selected } } }));
  }, [isCreate, storageOptions.data, targetOptions?.defaultStorageClassName, classes, form.storage.home.storageClassName, namedPool, hasDefaultForType, pools, form.type]);
  useEffect(() => {
    if (!isCreate || !storageOptions.data) return;
    if (homeAccessModes.includes(form.storage.home.accessMode) || homeAccessModes.length === 0) return;
    setForm((current) => ({ ...current, storage: { ...current.storage, home: { ...current.storage.home, accessMode: homeAccessModes[0] } } }));
  }, [isCreate, storageOptions.data, homeAccessModes, form.storage.home.accessMode]);
  const success = () => {
    queryClient.invalidateQueries({ queryKey: ["admin", "sandboxes"] });
    if (name) queryClient.invalidateQueries({ queryKey: ["admin", "sandbox", name] });
    navigate("/admin/sandboxes");
  };
  const mutation = useMutation({ mutationFn: (request: SandboxUpsertRequest) => isCreate ? createSandbox(request) : updateSandbox(name!, request), onSuccess: success, onError: (error: Error) => setSubmitError(error) });
  const submit = (event: FormEvent) => {
    event.preventDefault();
    setSubmitError(null);
    if (mutation.isPending || existing?.deleting) return;
    if (isCreate && !/^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$/.test(form.name?.trim() || "")) {
      setSubmitError(new Error("Name must be a DNS-1123 label: lowercase, start with a letter, max 63 chars.")); return;
    }
    if (storageOptions.isFetching) { setSubmitError(new Error("Approved StorageClasses are still loading.")); return; }
    if (storageOptions.isError) { setSubmitError(new Error("Approved StorageClasses could not be loaded. Retry before saving.")); return; }
    if (!selectedTypeIsRegistered) { setSubmitError(new Error(namedPool ? `The ${namedPool} pool is not registered for the ${form.type} runtime.` : `Choose a registered pool or runtime.`)); return; }
    if (!selectedStorageClassIsApproved) { setSubmitError(new Error("Choose an approved StorageClass used for Agent HOME.")); return; }
    if (!selectedAccessModeIsSupported) { setSubmitError(new Error(namedPool ? `Choose a HOME access mode supported by pool ${namedPool}.` : `Choose a HOME access mode supported by the ${form.type} runtime.`)); return; }
    const payload: SandboxUpsertRequest = {
      ...form,
      name: form.name?.trim(),
      storage: { ...form.storage, home: { ...form.storage.home, storageClassName: form.storage.home.storageClassName.trim() } },
    };
    if (namedPool) {
      payload.pool = namedPool;
    } else if (!isCreate && existing?.pool) {
      payload.pool = "";
    } else {
      delete payload.pool;
    }
    mutation.mutate(payload);
  };
  if (!isCreate && isLoading) return <Spinner label="Loading Sandbox..." />;
  if (!isCreate && error) return <MessageBar intent="error">Failed to load: {error.message}</MessageBar>;
  return (
    <form onSubmit={submit} className="portal-form">
      <h1 className="portal-page-title portal-page-title--section">{isCreate ? "New Sandbox" : `Sandbox: ${name}`}</h1>
      <p className="portal-page-lede">A Sandbox defines reusable runtime, resource and storage settings. The selected runtime requires an explicitly registered RuntimeClass and verified handler; the StorageClass must also be approved.</p>
      <Field label="Name" required><Input value={form.name || ""} disabled={!isCreate} onChange={(_, data) => setForm(current => ({ ...current, name: data.value }))} placeholder="e.g. standard" required /></Field>
      <Field label="Runtime" required hint="Only runtimes that the platform registered are listed."><Select value={form.type} disabled={!runtimeOptionsReady} onChange={event => {
        const type = event.target.value as SandboxSpec["type"];
        const matchingPools = pools.filter((item) => item.type === type);
        const keepCurrentPool = !!namedPool && matchingPools.some((item) => item.name === namedPool);
        let nextPool = keepCurrentPool ? namedPool : "";
        if (!nextPool && !defaultRegisteredTypes.includes(type) && matchingPools.length === 1) {
          nextPool = matchingPools[0].name;
        }
        setForm(current => applyTargetSelection(current, type, nextPool, storageOptions.data));
      }}>
        {runtimeOrder.filter((type) => !registeredTypes.includes(type) && (type === form.type || type === existing?.type)).map((type) =>
          <option key={type} value={type}>{runtimeLabels[type]}{runtimeOptionsReady && !(namedPool && selectedPool && type === form.type) ? " (not registered)" : ""}</option>)}
        {registeredTypes.map((type) => <option key={type} value={type}>{runtimeLabels[type]}</option>)}
      </Select></Field>
      {showPoolSelector && (
        <Field
          label="Pool"
          required={!hasDefaultForType}
          hint="Selects a registered runtime pool and filters approved HOME StorageClasses and access modes."
        >
          <Select
            value={namedPool}
            disabled={!runtimeOptionsReady}
            onChange={event => {
              const nextPool = event.target.value;
              const matchedPool = pools.find((item) => item.name === nextPool);
              const nextType = matchedPool ? matchedPool.type : form.type;
              setForm(current => applyTargetSelection(current, nextType, nextPool, storageOptions.data));
            }}
          >
            {hasDefaultForType ? (
              <option value="">(default — no named pool)</option>
            ) : (
              <option value="" disabled={isCreate || !!existing?.pool}>
                {isCreate || !!existing?.pool ? "Choose a registered pool" : "(default — not registered)"}
              </option>
            )}
            {namedPool && !pools.some((item) => item.name === namedPool) && (
              <option value={namedPool}>{namedPool}{runtimeOptionsReady ? " (not registered)" : ""}</option>
            )}
            {pools.map((poolOption) => {
              const typeSuffix = poolOption.type !== form.type ? ` (${runtimeLabels[poolOption.type]})` : "";
              const statusSuffix = poolOption.status
                ? (poolOption.status.ready ? ` — ${poolOption.status.readyNodeCount} Ready node${poolOption.status.readyNodeCount === 1 ? "" : "s"}` : " (not ready)")
                : "";
              return (
                <option key={poolOption.name} value={poolOption.name}>
                  {poolOption.name}{typeSuffix}{statusSuffix}
                </option>
              );
            })}
          </Select>
        </Field>
      )}
      {namedPool && (
        <MessageBar intent="info">
          Named pools enforce workload placement onto the selected pool&apos;s nodes and storage only, not Portal user isolation. Any signed-in Portal user can select any Team.
        </MessageBar>
      )}
      {runtimeOptionsReady && !namedPool && registeredTypes.length === 0 && <MessageBar intent="warning">No Sandbox runtime is registered. Register a runtime before creating a Sandbox.</MessageBar>}
      {runtimeOptionsReady && !namedPool && registeredTypes.length > 0 && !hasDefaultForType && !pools.some((item) => item.type === form.type) && <MessageBar intent="warning">The {runtimeLabels[form.type]} runtime is not registered. Agents cannot start in this Sandbox until it is registered.</MessageBar>}
      {runtimeOptionsReady && !namedPool && !hasDefaultForType && pools.some((item) => item.type === form.type) && <MessageBar intent="info">Choose a registered pool for the {runtimeLabels[form.type]} runtime to load its approved HOME StorageClasses and access modes.</MessageBar>}
      {runtimeOptionsReady && namedPool && !selectedPool && <MessageBar intent="warning">The {namedPool} pool is not registered for the {runtimeLabels[form.type]} runtime. Agents cannot start in this Sandbox until it is registered.</MessageBar>}
      {runtimeOptionsReady && namedPool && selectedPool?.status && !selectedPool.status.ready && (
        <MessageBar intent="warning">
          Pool {namedPool} is not ready{[selectedPool.status.reason, selectedPool.status.message].filter(Boolean).length > 0 ? ` (${[selectedPool.status.reason, selectedPool.status.message].filter(Boolean).join(": ")})` : ""}. Agents cannot start in this pool until its nodes and prerequisites are healthy.
        </MessageBar>
      )}
      {form.type === "container" && <MessageBar intent="warning">Ordinary containers share the node kernel and do not provide Kata VM isolation. AgentPolicy, HOME ownership and lifecycle controls still apply. Resource limits are per container; no VM overhead is added automatically.</MessageBar>}
      {!isCreate && <Text size={300}>Changing this configuration does not convert a running Agent to another runtime. Use a separate Sandbox and a new Agent for a different backend.</Text>}
      {(["agent", "helpers"] as const).map(container => <div key={container} style={{ display: "flex", flexDirection: "column", gap: 12 }}>
        <Divider />
        <h2 className="portal-section-title">{container === "agent" ? "Agent resources" : "Resources per helper container"}</h2>
        <div className="portal-form-grid">
          {(["cpu", "memory", "ephemeral-storage"] as const).flatMap(resource => (["requests", "limits"] as const).map(bound => <Field key={`${resource}-${bound}`}
            label={`${container === "agent" ? "Agent" : "Helper"} ${resource} ${bound === "requests" ? "request" : "limit"}`} required>
            <Input value={form.resources[container][bound][resource]} required onChange={(_, data) => setForm(current => ({ ...current, resources: { ...current.resources, [container]: { ...current.resources[container], [bound]: { ...current.resources[container][bound], [resource]: data.value } } } }))} />
          </Field>))}
        </div>
        <Text size={300}>Use Kubernetes quantities such as 500m for CPU and 1Gi for memory or storage. Requests must not exceed limits.</Text>
        {container === "helpers" && <Text size={300}>OpenClaw initialization can exceed 512Mi; 2Gi is the recommended starting memory limit per helper container.</Text>}
      </div>)}
      <Divider />
      <h2 className="portal-section-title">Agent HOME</h2>
      <Field label="HOME StorageClass" required hint={namedPool ? `Choose a StorageClass approved for pool ${namedPool}.` : "Choose an approved StorageClass for Agent HOME."}>
        <Select value={form.storage.home.storageClassName} required disabled={storageOptions.isFetching || storageOptions.isError || (!namedPool && !hasDefaultForType && pools.some((item) => item.type === form.type)) || classes.length === 0}
          onChange={event => {
            const storageClassName = event.target.value;
            setForm(current => ({ ...current, storage: { ...current.storage, home: { ...current.storage.home, storageClassName } } }));
          }}>
          <option value="" disabled>Choose an approved StorageClass</option>
          {!selectedStorageClassIsApproved && form.storage.home.storageClassName && <option value={form.storage.home.storageClassName}>{form.storage.home.storageClassName}{storageOptions.data && !storageOptions.isError ? " (unavailable)" : ""}</option>}
          {classes.map((storageClass) => <option key={storageClass.name} value={storageClass.name}>{storageClass.name} ({storageClass.provisioner}{storageClass.allowVolumeExpansion ? ", expansion supported" : ""})</option>)}
        </Select>
      </Field>
      {storageOptions.isPending && <Spinner size="tiny" label="Loading approved StorageClasses..." />}
      {storageOptions.isError && <MessageBar intent="warning">Failed to load approved StorageClasses: {storageOptions.error.message}</MessageBar>}
      {!storageOptions.isPending && !storageOptions.isError && selectedTypeIsRegistered && classes.length === 0 && <MessageBar intent="warning">No approved StorageClasses are available{namedPool ? ` for pool ${namedPool}` : ""}. Configure one before creating a Sandbox.</MessageBar>}
      {!storageOptions.isPending && !storageOptions.isError && selectedTypeIsRegistered && form.storage.home.storageClassName && !selectedStorageClassIsApproved && <MessageBar intent="warning">The selected StorageClass is no longer available or approved{namedPool ? ` for pool ${namedPool}` : ""}. Choose another StorageClass before saving.</MessageBar>}
      <Button type="button" appearance="subtle" style={{ alignSelf: "flex-start" }} disabled={storageOptions.isFetching} onClick={() => { void storageOptions.refetch(); }}>{storageOptions.isError ? "Retry StorageClasses" : "Refresh StorageClasses"}</Button>
      <Field label="HOME size" required><Input value={form.storage.home.size} required onChange={(_, data) => setForm(current => ({ ...current, storage: { ...current.storage, home: { ...current.storage.home, size: data.value } } }))} /></Field>
      <Field label="HOME access mode" required hint={namedPool ? `Pool ${namedPool} determines the supported access modes.` : "The selected runtime determines the supported access modes."}><Select value={form.storage.home.accessMode} disabled={storageOptions.isFetching || storageOptions.isError || homeAccessModes.length === 0} onChange={event => {
        const accessMode = event.target.value as SandboxHomeAccessMode;
        setForm(current => ({ ...current, storage: { ...current.storage, home: { ...current.storage.home, accessMode } } }));
      }}>
        {!selectedAccessModeIsSupported && <option value={form.storage.home.accessMode}>{form.storage.home.accessMode}{storageOptions.data && !storageOptions.isError ? (namedPool ? ` (not supported by pool ${namedPool})` : " (not supported by this runtime)") : ""}</option>}
        {homeAccessModes.map((accessMode) => <option key={accessMode} value={accessMode}>{accessMode}</option>)}
      </Select></Field>
      {!storageOptions.isPending && !storageOptions.isError && selectedTypeIsRegistered && !selectedAccessModeIsSupported && <MessageBar intent="warning">The selected HOME access mode is not supported by {namedPool ? `pool ${namedPool}` : `the ${form.type} runtime`}. Choose a supported mode before saving.</MessageBar>}
      <Field label="Scratch size limit" required><Input value={form.storage.scratch.sizeLimit} required onChange={(_, data) => setForm(current => ({ ...current, storage: { ...current.storage, scratch: { sizeLimit: data.value } } }))} /></Field>
      {submitError && <AdminConfigurationErrorMessage error={submitError} />}
      <div className="portal-form-actions">
        <Button appearance="primary" type="submit" disabled={mutation.isPending || !!existing?.deleting || storageOptions.isFetching || storageOptions.isError || !selectedTypeIsRegistered || !selectedStorageClassIsApproved || !selectedAccessModeIsSupported}>{mutation.isPending ? "Saving..." : isCreate ? "Create" : "Save"}</Button>
        <Button type="button" onClick={() => navigate("/admin/sandboxes")}>Cancel</Button>
      </div>
    </form>
  );
}
