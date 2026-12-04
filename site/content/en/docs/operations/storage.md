---
title: "Storage"
description: "Configure Azure Disk home volumes and shared storage for skills."
weight: 20
---

CetiRun uses persistent volumes for the HOME of each Agent and separate
read-only volumes for shared skills.

## Two storage purposes

The HOME of an Agent, `/home/vibe`, contains its private state. By default,
the operator, the standalone agent chart, and Custom Agents all use a `100Gi`
`ReadWriteOnce` home claim with the StorageClass named `default`. On
AKS, this class uses Azure Disk. If `persistence.storageClass` is empty,
Kubernetes selects the cluster's default class instead. That class can have a
different name. The namespace is `cetirun-<metadata.name>`, which is not always
the owner's alias.

Sources: [controller values]({{< repo "app/cetirun-operator/internal/controller/helpers.go" >}}),
[agent chart values]({{< repo "app/cetirun-chart/values.yaml" >}}), and
[StatefulSet storage]({{< repo "app/cetirun-chart/templates/statefulset.yaml" >}}).

If `skills.shared` is enabled or a team supplies `skillStorage`, shared skills
use a separate static PV/PVC. The agent mounts this PV/PVC read-only. The
defaults for shared skills stay `azureblob-nfs-premium`, `ReadWriteMany`, and
`100Gi`. The agent chart disables `skills.shared` by default, but
`make deploy` enables it for all Agents. Refer to
[Shared skills storage for `make deploy`](#shared-skills-storage-for-make-deploy).

## Home provisioning

Hermes, OpenClaw, and Custom Agents create HOME through the agent chart's
StatefulSet `volumeClaimTemplates`. A single Helm installation submits the
StatefulSet. The StatefulSet controller creates the PVC and the Pod.

The operator can prepare the release before the PVC exists. For
`WaitForFirstConsumer`, volume binding starts when the Agent Pod is scheduled.
A Bound HOME and a ready workload are necessary for Ready. Custom examines the
namespace, the claim name, the Agent ownership, and the storage specification,
but not the PVC UID. For Custom, an approved claim template is necessary. A
pre-created HOME PVC is not an alternative way to provision HOME.

The changes to the default values do not migrate or resize claims that already
exist. When you upgrade, keep the explicit storage settings of built-in
Agents that already exist. Custom HOME must match the configured storage
profile and the recorded claim template of the Agent. A separate approved
migration or expansion is still necessary to change the storage class or size
of a claim that already exists.

### Grow the HOME of an Agent

This procedure is for Hermes and OpenClaw Agents without a Sandbox, in the
namespace `cetirun-<name>`. The StorageClass of the HOME claim must allow
volume expansion.

1. Find the claim that holds HOME in the running Pod:

   ```bash
   kubectl get pod cetirun-<name>-0 -n cetirun-<name> \
     -o jsonpath='{.spec.volumes[?(@.name=="data")].persistentVolumeClaim.claimName}'
   ```

   With the default values, it is `data-cetirun-<name>-0`, the claim of the
   claim template of the StatefulSet. An existing claim or a claim that the
   chart creates has another name. Without output, HOME is an `emptyDir`,
   which cannot grow this way.

2. Increase the storage request of that claim. The CSI driver expands the disk
   and the file system while the Agent runs:

   ```bash
   kubectl patch pvc <claim> -n cetirun-<name> --type merge \
     -p '{"spec":{"resources":{"requests":{"storage":"120Gi"}}}}'
   ```

3. Set `spec.helm.values.persistence.size` of the Agent to the same size when
   the chart creates the claim. Otherwise the next upgrade asks Kubernetes to
   make the claim smaller again, which Kubernetes refuses, so the upgrade fails:

   - For `data-cetirun-<name>-0`, the claim of the claim template, the claim
     template of the StatefulSet then agrees with the claim. Kubernetes cannot
     change this template in place. The upgrade hook of the chart deletes only
     the StatefulSet object. Helm creates it again with the new size. The Pod
     keeps running.
   - For `cetirun-<name>-data`, the claim that the chart creates when
     `persistence.useStatefulSetVolumeClaim` is `false`, the chart writes
     `persistence.size` into the request of the claim. With the new size, the
     next upgrade keeps the request.
   - An existing claim, `persistence.existingClaim`, does not get its size from
     the chart. Keep `persistence.size` as it is.

Agent charts 0.2.2 and earlier cannot apply a larger `persistence.size` to the
claim template. Their upgrade hook does not replace the StatefulSet, so each
later Helm upgrade of the Agent fails with
`spec.volumeClaimTemplates: ... field is immutable`, and the Agent stays
`Provisioning`. For these Agents, when HOME is in `data-cetirun-<name>-0`, do
only steps 1 and 2. If `persistence.size` was already changed, set it back to
the size in the StatefulSet template. The claim keeps its larger size.
Alternatively, delete only the StatefulSet object:

```bash
kubectl delete statefulset cetirun-<name> -n cetirun-<name> --cascade=orphan
```

The next retry of the operator creates the StatefulSet with the new size. The
Pod and the claim stay the same.

## Sandbox HOME class selection

When native Sandbox sources are configured, Portal administrators choose HOME
StorageClasses from a list rather than typing a cluster-specific name. The list
contains the StorageClasses that `platform.json` approves. This file is in the
platform source ConfigMap that `sandboxSources.platformConfigMapName` names,
`sandbox-platform` in the examples. Refer to
[The platform registration](../policy-teams/#the-platform-registration). The
Portal verifies the referenced ConfigMap and each selected class's UID and
provisioner before showing it. A configured default is only a form preference;
it is not an approval.

The Portal does not show a stale, missing, or replaced class as a choice. It
keeps that value visible when editing an older Sandbox so that a Portal
administrator can make an explicit replacement. A failed source read or an
empty approved set prevents a save. HOME access modes are declared by the
selected runtime registration. They are not inferred from the storage driver.

This UI behavior is not a CSI qualification. Sandbox admission and the
controller continue to verify the selected class when configuration is saved
and before execution.

## Encrypted Azure Files NFS

Use `backend: azure-files-nfs` when skills storage must retain secure-transfer
requirements. This mode uses Premium Azure Files NFS 4.1 over TLS and a private
`file` endpoint. It is a platform storage choice for shared skills and the
Marketplace; it does not change HOME disks or introduce a Team API field.

Provision a new account with `infra/storage`, using
`storageBackend: azure-files-nfs`, a `shareName`, and an explicit share quota.
Follow the [storage infrastructure instructions]({{< repo "infra/storage/README.md" >}}).
The account must disable public access and shared-key access, retain
`supportsHttpsTrafficOnly: true`, and require NFS encryption in transit in
`fileServices/default.protocolSettings.nfs.encryptionInTransit.required`.
The file private DNS zone must resolve the account to its private endpoint
from every eligible node. NFS TLS uses TCP **2049**, not TCP 443.

Prerequisites include a supported Linux node OS, Azure Files CSI with
`encryptInTransit` support, and the Azure Files mount proxy/AzNFS helper.
See [Azure Files encryption in transit](https://learn.microsoft.com/azure/storage/files/files-encryption-in-transit)
and the [CSI driver parameters](https://github.com/kubernetes-sigs/azurefile-csi-driver/blob/v1.35.11/docs/driver-parameters.md).
Qualify the installed driver, node image, and runtime together. Ordinary Kata
host-mounted volumes and confidential-container direct volumes are different
paths; this configuration does not establish support for `kata-cc`.

Use separate shares for shared skills and Marketplace releases. For example,
in the complete deployment environment file:

```yaml
sharedSkills:
  backend: azure-files-nfs
  resourceGroup: example-storage-rg
  storageAccount: exampleskills
  shareName: shared-skills
  storageClassName: azurefile-csi-premium

skillMarketplace:
  repository:
    url: https://github.com/example/skills.git
    auth: none
  storage:
    backend: azure-files-nfs
    resourceGroup: example-storage-rg
    storageAccount: exampleskills
    shareName: marketplace
    storageClassName: azurefile-csi-premium
```

The Marketplace also needs native Sandbox execution; refer to
[Skill Marketplace](../skill-marketplace/). The named StorageClass must exist,
but these shares use static PVs and are not dynamically provisioned by that
class. The complete deployment helper clears the Blob `containerName` default.
When setting standalone Agent chart values or Operator `helmValues` directly,
set `skills.containerName: ""` alongside `skills.backend` and `skills.shareName`.
A nonempty Blob container and a file share cannot be combined. Team
`spec.skillStorage` overrides remain Blob-specific and are rejected when the
platform selects Azure Files.

The generated CSI volumes fix `protocol: nfs`, `encryptInTransit: "true"`,
`mountPermissions: "0"`, and `fsGroupChangePolicy: None`. Agent volumes also set
CSI read-only and `ro`. The Marketplace writer uses its separate share without
read-only flags. Arbitrary CSI drivers, TLS overrides, credential Secrets, and
writable Agent mount options are rejected. No storage-account key or
per-Agent federated credential is distributed for this backend.

NFS authorizes the trusted node network and POSIX identities; this is not
per-Agent Azure RBAC. Retain protected PVCs, admission controls, read-only
mounts, and Marketplace Team subdirectory checks. The module enables root
squashing. Verify that the writer UID/GID (65532) can create and rename files in
the destination before enabling synchronization. CSI does not recursively
change ownership or permissions in this mode. Shared readers must have read
and directory-traversal permissions on published content.

Changing a backend or share does not migrate data or immutable PVs. Provision
new storage, publish content, and coordinate claim replacement before moving
existing Agents. Use Operator and chart artifacts built from a release that
includes this backend; older images do not gain support from chart values alone.

Before production use, verify the server's required-encryption setting and
private DNS, then exercise an encrypted writer mount, atomic rename and fsync,
cross-node readers, denied Agent writes, and the selected Kata runtime. Also
verify that a mount without TLS is rejected. Offline rendering and a Bound PVC
alone do not establish these properties.

## Provision shared Blob NFS

[infra/storage]({{< repo "infra/storage" "tree" >}}) defines a Premium BlockBlobStorage
account and a private container (default `aks-skills`). Its top-level Bicep
accepts `location`, `storageAccountName`, `containerName`, `tags`,
`allowedSubnetIds`, `privateEndpointSubnetId`, `privateDnsZoneId`, and
`publicNetworkAccess`. This account serves shared artifacts. If you provision it,
this does not create the HOME StorageClass or mount a volume.

Prerequisites:

- Azure CLI with Bicep and authorization for the selected resource group.
- A resource group that already exists. The storage helper does not create one.
- AKS with Blob CSI enabled.
- A known node subnet or permission to find it.
- A reviewed `PARAM_FILE`. The default `main.bicepparam` is not in this
  repository. `location` and `storageAccountName` have no defaults.

**Offline syntax check**, with an already-installed Bicep executable:

```bash
bicep build infra/storage/main.bicep --stdout > /dev/null
```

This command does not examine Azure access or if nodes can mount NFS.

**Connected, mutating:** unless `AKS_SUBNET_ID` is set, the helper finds the
subnet from the node pool or the node resource group. It then updates the
subnet’s service endpoints, validates and creates the deployment, and queries
the outputs. With a [private endpoint](#private-endpoint), the helper skips the
subnet steps.

```bash
AZURE_SUBSCRIPTION_ID="<subscription-id>" AZURE_TENANT_ID="<tenant-id>" \
RESOURCE_GROUP=example-rg AKS_CLUSTER_NAME=example-cluster \
PARAM_FILE=/absolute/path/storage.bicepparam \
  bash infra/storage/deploy.sh
```

You must set `RESOURCE_GROUP` and `AKS_CLUSTER_NAME` even when you supply a
subnet. Set `AZURE_SUBSCRIPTION_ID` and `AZURE_TENANT_ID` explicitly; the helper
verifies this pair and passes the subscription to every resource command. It
never changes the default Azure subscription. The required tools include
Python 3, the pinned Bicep CLI on `PATH`, and GNU-compatible `grep -P`.

Review the subnet update carefully. It supplies `Microsoft.Storage` to
`--service-endpoints`. Do not expect that it keeps unrelated endpoint
configuration. It also overrides `allowedSubnetIds` with the **single** resolved
subnet and replaces any list in the parameter file. For multi-subnet access, a
separately reviewed deployment is necessary.

The helper compiles and snapshots the Bicep inputs locally before the subnet
write. Local compilation or parameter-file parsing errors stop before a
network change. The subnet write still precedes connected Azure deployment
validation. The helper uses the
same compiled JSON for validation and deployment, then reads the container
through `az storage container-rm show`. This control-plane verification works
when the workstation is outside the NFS subnet allowlist. It does not prove an
NFS mount; verify a workload mount separately.

### Private endpoint

To reach the account only through a private endpoint, set
`PRIVATE_ENDPOINT_SUBNET_ID`. The helper then creates a private endpoint for
the blob service in that subnet. It does not update the service endpoints of a
subnet or add a subnet rule to the account.

`PRIVATE_DNS_ZONE_ID` names an existing private DNS zone for blob private
links, `privatelink.blob.core.windows.net`. The private endpoint registers its
address in that zone. The zone must be linked to the cluster's virtual network,
so that nodes resolve the account to the private address. The helper does not
create the zone or the link.

`PUBLIC_NETWORK_ACCESS` is `Enabled` by default. `Disabled` leaves only private
endpoints, so the helper requires `PRIVATE_ENDPOINT_SUBNET_ID` with it. The helper verifies the container through Azure Resource Manager in both modes.

```bash
AZURE_SUBSCRIPTION_ID="<subscription-id>" AZURE_TENANT_ID="<tenant-id>" \
RESOURCE_GROUP=example-rg AKS_CLUSTER_NAME=example-cluster \
PARAM_FILE=/absolute/path/storage.bicepparam \
PRIVATE_ENDPOINT_SUBNET_ID="/subscriptions/<subscription-id>/resourceGroups/example-network-rg/providers/Microsoft.Network/virtualNetworks/example-vnet/subnets/example-nodes" \
PRIVATE_DNS_ZONE_ID="/subscriptions/<subscription-id>/resourceGroups/example-network-rg/providers/Microsoft.Network/privateDnsZones/privatelink.blob.core.windows.net" \
PUBLIC_NETWORK_ACCESS=Disabled \
  bash infra/storage/deploy.sh
```

### Shared skills storage for `make deploy`

`make deploy` sets `skills.shared: true` for all Agents. With the default
`blob` backend, each standard Agent outside a Sandbox mounts a static Blob NFS volume. The volume uses the
top-level `sharedSkills` fields of the environment file.

> **Warning:** `make deploy` examines only that the StorageClass exists. It
> does not examine the storage account or the container. If they do not exist,
> the shared skills volume cannot mount, and the Agent Pods stay in
> `ContainerCreating`. Provision the storage before the first `make deploy`.

Set the four necessary `sharedSkills` fields. Copy three of them from the
`Deployment Summary` that the storage helper prints:

| Environment file field | Value |
| --- | --- |
| `sharedSkills.resourceGroup` | `Resource Group` in the summary |
| `sharedSkills.storageAccount` | `Storage Account` in the summary |
| `sharedSkills.containerName` | `Container` in the summary |
| `sharedSkills.storageClassName` | A Blob NFS StorageClass that exists in the cluster, for example `azureblob-nfs-premium` |

## NFS security properties

This section describes the default `blob` backend. For mandatory encryption,
use [Azure Files NFS](#encrypted-azure-files-nfs).

The [storage module]({{< repo "infra/storage/modules/storage-account.bicep" >}})
sets hierarchical namespace and NFS v3 when it creates the account. It disables
HTTPS-only enforcement for NFS traffic and does not allow anonymous blob access.
It uses `networkAcls.defaultAction: Deny` with explicitly allowed subnets.
The SKU is `Premium_LRS`, and `networkAcls.bypass` is `AzureServices`.
The module creates a private endpoint only when `privateEndpointSubnetId` is
set. A container with `publicAccess: None` is not the same as
private-endpoint-only networking.

HTTPS does not protect NFS traffic. Network access is central to this mount
path. Do not describe Azure AD/RBAC or account-key authentication as the NFS
data-plane authentication mechanism. Data ownership, mount permissions, network
isolation, and backups must get a separate review.

NFS 3.0 authorizes clients only by network. The Skill Marketplace writes the
Team releases into its own container. For that container, use a storage account
that only private endpoints reach, and disable its public network access:
set `PRIVATE_ENDPOINT_SUBNET_ID`, `PRIVATE_DNS_ZONE_ID`, and
`PUBLIC_NETWORK_ACCESS=Disabled`.

## Shared skills mounts

Configure `skills.resourceGroup`, `skills.storageAccount`, and
`skills.containerName`, or supply the equivalent `Team.skillStorage`. The Agent
reads the shared claim but does not change it.

For OpenClaw and Hermes, the agent chart mounts the shared claim read-only at
`skills.mountPath`, `/home/vibe/.aks/skills` by default. Files that you publish
appear in this mount without a restart. The platform Memory skill comes from
`/opt/cetirun-memory/skills`, and `$HOME/.agents/skills` stays a writable
personal directory.

A Custom Agent instead receives one read-only view at `$HOME/.agents`. Runtime
init combines the skills of the shared claim with the Memory skill in
`$HOME/.agents/skills`, and it rebuilds the view for each new Pod. A
non-default `skills.mountPath` adds an alias of that view. Refer to
[Skill sources of an Agent](../skill-marketplace/#skill-sources-of-an-agent).

### Publish shared material

CetiRun has no tool that writes to the shared skills container. Write the
material with a client that the storage account accepts:

- The account accepts network access only from its allowed subnet or through
  its private endpoint. Use a client in such a network, with a data role on
  the container.
- Put each skill in its own directory at the root of the container, for
  example `<skill>/SKILL.md`.
- For a Custom Agent, runtime init copies each entry at the root into the view
  of the Agent. Do not use the name `cetirun-memory`, or another name that the
  CetiRun context of the Agent already uses. Use only directories, regular
  files, and symbolic links. Otherwise, initialization fails with
  `SharedSkillConflictsWithCanonicalContext` or `UnsupportedSkillFile`.
- A Custom Agent sees a change only after its Pod starts again. Publish the
  material before a controlled replacement of its Pods.

NFS is the default. `skills.protocol` also accepts `fuse` and `fuse2` for
separately configured Blobfuse mounts. For those modes, `skills.secretName`
must refer to a staging Secret that already exists in
**each instance namespace**. The chart does not create that Secret. The team
storage fields do not select the protocol or Secret. Use reviewed Helm values
for those settings.

The [static PV template]({{< repo "app/cetirun-chart/templates/shared-skills-pv.yaml" >}})
creates a PV/PVC pair for each release, not a cross-namespace PVC. Each pair can
refer to the same container. The runtime mounts it read-only. Protocol, Secret
reference, and mount options are install-time settings for this chart. They are
not a live protocol-switch workflow. Before you retire storage that already
exists, plan replacement PV/PVC resources or a replacement instance.

Shared mounts and npm-installed skills are separate paths. The
[skill installer]({{< repo "app/cetirun-chart/configs/init-skills.sh" >}})
writes npm skills into `/home/vibe/.cetirun/skills/npm` and prunes entries that
are no longer requested. When any requested install fails, the installer fails
initialization.

By default, the installer uses the public npm registry,
`https://registry.npmjs.org/`. To use your approved registry, set
`skills.npmRegistry`. With `make deploy`, set it as `sharedSkills.npmRegistry`
for all Agents. `skills.clawHub` entries are not installed.

## Retention is not deletion protection

With the default StatefulSet claim templates, the value
`persistence.retainPolicy: Retain` keeps PVCs when the StatefulSet is deleted or
scaled down. The template adds that retention field only for a rendered
Kubernetes version of at least 1.25. This setting does not override a PV's
reclaim policy or protect a PVC from namespace deletion. The AKS `default`
StorageClass usually uses a `Delete` reclaim policy. As a result, the deletion
of a HOME PVC can also delete its Azure Disk. Before you delete an Agent,
examine the actual PV policy and arrange a backup, as
[Make and restore backups](../backup-restore/) shows.

The [Agent deletion handler]({{< repo "app/cetirun-operator/internal/controller/agent_controller.go" >}})
uninstalls Helm and deletes the entire instance namespace, which includes the
PVCs. The PV and its data then follow the actual reclaim policy and CSI
behavior. Suspension keeps the home of an operator-managed Agent: while the
Agent is suspended, the Operator sets `persistence.retainPolicy: Retain`, also
when the values select `Delete`. In a standalone agent chart release, a
`persistence.retainPolicy: Delete` value can delete claims on scale-down. Do
not use suspension as a backup.

## Recovery checks

Before you change the workload, examine the PVC binding, the selected
StorageClass and CSI driver, subnet access, and mount events. Keep sensitive
file listings out of public diagnostics. Test restore procedures. Neither pod
persistence nor a `Retain` policy is a substitute for backup.

When immutable fields differ, the agent chart's
[pre-upgrade/pre-rollback hook]({{< repo "app/cetirun-chart/templates/pre-upgrade-hook.yaml" >}})
can orphan-delete and recreate a StatefulSet that keeps its name. A changed
selector, for example after a change of `nameOverride`, stops the upgrade
instead: a StatefulSet with another selector cannot take over the running Pod.
So does a Pod that an unfinished upgrade left without its StatefulSet, when the
new selector does not match its labels. Set `nameOverride` back. A switch to
the claim template stops too while the running Pod keeps HOME elsewhere:
Kubernetes does not change the volumes of a running Pod.

The hook also stops an upgrade whose values omit the chart's claim,
`cetirun-<name>-data`, while this claim exists and Helm does not keep it. If
the Agent's release created the claim, the upgrade deletes it and its files,
also after a restore that dropped or changed its Helm annotations. So the hook
stops for any such claim before it changes anything. It does so also for a
change to only `persistence.existingClaim`, while no Pod runs, as for a
suspended Agent, and without a StatefulSet.

To keep the claim, restore the persistence values that create it. Or first
annotate the claim, so that Helm keeps it:

```bash
kubectl annotate pvc cetirun-<name>-data -n cetirun-<name> helm.sh/resource-policy=keep --overwrite
```

Helm compares the value exactly: a value that ends with a newline, as a YAML
block scalar writes it, does not keep the claim. Kubernetes deletes a claim
that has a `deletionTimestamp`, and its files, when no Pod mounts the claim.
The annotation does not stop this deletion. When `cetirun-<name>-data` has a
`deletionTimestamp`, the hook also stops an upgrade whose values omit the
claim. Copy the files out of the Pod that mounts the claim before that Pod
stops.

The message can also tell how to replace the StatefulSet or its Pod by hand
and keep HOME. It does so when the running Pod keeps HOME in the claim that the
new StatefulSet mounts. That claim must also stay: the upgrade does not delete
it, and it has no `deletionTimestamp`. And `cetirun-<name>-data` must not stop
the upgrade, or no upgrade could create the Pod again.

The hook does not protect a rename. Without `fullnameOverride`, a change of
`nameOverride` can also change the name of the StatefulSet. The hook then
finds no StatefulSet of the new name. Helm creates one with a new, empty HOME
claim and deletes the old StatefulSet. With `persistence.retainPolicy: Delete`,
this also deletes the old HOME claim. Keep the name of the StatefulSet: set
`fullnameOverride` to the current name before you change `nameOverride`.

The hook does not migrate data or automatically resize a PVC that already
exists. After a successful chart update, you must examine the mounted storage
class, size, and contents.

Before you delete an Agent or its namespace, read
[Delete only with a recovery plan](../agent-lifecycle/#delete-only-with-a-recovery-plan).
