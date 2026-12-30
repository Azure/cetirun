---
title: "Flex node operations on AKS"
description: "Check site health, isolate a fault, test a pool and upgrade an AKS Flex installation."
weight: 51
---

| Task | Start here |
| --- | --- |
| Inspect a running site | [Check the cluster](#check-the-cluster) and [Monitor the sites](#monitor-the-sites) |
| Restore service | [Diagnose connection and storage failures](#diagnose-connection-and-storage-failures) |
| Check a new or changed pool | [Check the pool](#check-the-pool) and [Run the full check](#run-the-full-check) |
| Plan maintenance | [Upgrade AKS and the network](#upgrade-aks-and-the-network) or [Upgrade the platform registration](#upgrade-the-platform-registration) |
| Create a cluster | [Flex node installation on AKS](aks-flex.md) and [Installation settings](#installation-settings) |

## Check the cluster

Use the private `KUBECONFIG` and `WORK` from the installation.
Verify the subscription, cluster ID and `kube-system` UID against your records.
These commands only read Azure and Kubernetes.

```bash
TARGET_CONTEXT=$(kubectl config current-context)
CLUSTER_UID=$(kubectl get namespace kube-system -o jsonpath='{.metadata.uid}')
CLUSTER_ID=$(az aks show --subscription "$AZURE_SUBSCRIPTION_ID" -g "$RESOURCE_GROUP" -n "$AKS" --query id -o tsv)
printf '%s\n' "$TARGET_CONTEXT" "$CLUSTER_UID" "$CLUSTER_ID" | cmp - "$WORK/cluster.txt"
target=(--subscription "$AZURE_SUBSCRIPTION_ID" --cluster-id "$CLUSTER_ID" \
  --kubeconfig "$KUBECONFIG" --context "$TARGET_CONTEXT" --cluster-uid "$CLUSTER_UID")
kubectl get nodes -o wide
kubectl get sites,gatewaypools,sitegatewaypoolassignments,gatewaypoolpeerings -o wide
kubectl -n unbounded-system get deploy,ds,pods -o wide
kubectl -n kube-system get deploy,ds,pods -o wide
```

Check `extgw1` for at least two public members. Check each internal pool separately.
Only workers can have the `cetirun-pool` label. AKS runs `kube-proxy` on its nodes.
Unbounded-Net runs `unbounded-net-kube-proxy` on Flex nodes.

Use fresh [measurements](#collect-the-measurements), including each node's [host identity](#check-reserved-host-addresses). Expect `healthy`.

```bash
python3 -B scripts/flex-cilium.py status "${target[@]}" --measurements-file "$WORK/measurements.json"
```

### Check reserved host addresses

Unbounded-Net assigns the first usable IPv4 address of each node's Pod range to `unbounded0`.
For example, `192.0.2.128/25` reserves `192.0.2.129` for the host.
Cilium 1.20.5 with Kubernetes IPAM includes this address in its [allocation range](https://github.com/cilium/cilium/blob/v1.20.5/pkg/ipam/service/ipallocator/allocator.go).
Installing Unbounded-Net first does not reserve it in Cilium. A Pod that gets the same address can fail its probes.

The `reserve-unbounded-address` init container in the [Cilium settings](/examples/native-sandbox/aks-flex/cilium-values.yaml) prevents this.
It waits for the address on `unbounded0` and makes it the address of the Cilium router interface. Cilium does not assign its own address to a Pod.
If your cluster does not have this init container, [reserve the addresses](#reserve-host-addresses-on-a-running-cluster).

1. List each node's Pod range with `kubectl get nodes -o custom-columns='NODE:.metadata.name,PODS:.spec.podCIDR'`.
   On each host, verify the first usable address as a `/32` with `ip -4 addr show dev unbounded0`.
   Do this before installing Cilium on a new cluster.
2. After Cilium starts, find its Pod on each node with `kubectl -n kube-system get pods -l k8s-app=cilium -o wide`.
   Set `CILIUM_POD` to that Pod's name and check its local IP cache.

   ```bash
   kubectl -n kube-system exec "$CILIUM_POD" -c cilium-agent -- cilium-dbg bpf ipcache list
   ```

   Record `nodeDotOneReservedHost: true` only if both checks pass and the exact local `/32` has `identity=1` (`reserved:host`).
   Repeat both checks even if a replacement reuses a node name.
3. Compare the Cilium router address with the first usable address of each Pod range. They must be the same.

   ```bash
   kubectl get ciliumnodes -o custom-columns='NODE:.metadata.name,PODS:.spec.ipam.podCIDRs[*],ROUTER:.spec.addresses[?(@.type=="CiliumInternalIP")].ip'
   ```

4. Check all Pod addresses against the reserved addresses. Include unready Pods and system workloads.
   Exclude Pods with `hostNetwork: true` and Pods in the `Succeeded` or `Failed` phase.

   ```bash
   kubectl get pods -A -o custom-columns='NS:.metadata.namespace,POD:.metadata.name,NODE:.spec.nodeName,HOST:.spec.hostNetwork,PHASE:.status.phase,IP:.status.podIP,IPS:.status.podIPs[*].ip'
   ```

`probe-environment` and `status` do steps 3 and 4 independently of the host measurements.
They need permission to list `ciliumnodes.cilium.io` and the Pods across all namespaces.
The live `verify-governance` preflight does the same checks before it creates probe resources.

| Reason | Meaning |
| --- | --- |
| `pod-ip-conflicts-with-reserved-host` | A Pod has a reserved address. `details.conflicts` shows the node, namespace, Pod, IP and reserving node. |
| `host-address-not-reserved-by-cilium` | Cilium can assign the address to a Pod. `details.unreserved` shows the node, the address and the router address. If the init container is installed, restart the Cilium Pod on that node. |
| `incomplete-pod-address-inventory` | `details.missingNodes` shows the nodes without a Pod range, router address or Pod data. |

If any check fails or evidence is missing, stop the rollout. Keep disruption budgets in place.
[Reserve the addresses](#reserve-host-addresses-on-a-running-cluster) and repeat the checks.

### Reserve host addresses on a running cluster

When Cilium changes its router address on a node, requests between this node and other nodes can fail for several seconds.
This occurs once per node. Later Cilium restarts keep the address.

Open connections that use the previous address as their source do not recover. The client must connect again:

- Connections from the host to a Pod on the same node stop responding.
- Connections through a NodePort or load balancer with `externalTrafficPolicy: Cluster` are reset if the Pod is on the node that receives them.

A call from the API server to a webhook can also fail.

1. Schedule a maintenance window. Verify that `unbounded-net-node` is ready on each node.
2. Add `extraInitContainers` from the [Cilium settings](/examples/native-sandbox/aks-flex/cilium-values.yaml) to `$WORK/cilium-values.yaml`.
   Use the image of the `cilium-agent` container.
3. Apply the file with the installed chart version. Cilium restarts on each node. Agents keep running.

   ```bash
   helm upgrade cilium cilium --repo https://helm.cilium.io/ -n kube-system \
     --version 1.20.5 -f "$WORK/cilium-values.yaml" --wait --timeout 10m
   ```

4. [Check reserved host addresses](#check-reserved-host-addresses). For each conflict, [replace the Pod](#replace-a-pod-that-has-a-reserved-host-address).
5. Repeat the checks on all nodes.

### Replace a Pod that has a reserved host address

While a Pod has the address, Cilium keeps its previous router address on that node.

1. Repeat the check before each attempt, because the address can move to a different Pod.
   Set `NODE`, `NAMESPACE` and `POD` from `details.conflicts`, and find the owner of the Pod.
   Before the first attempt, also record if the node is already cordoned, for example by a drain.

   ```bash
   kubectl -n "$NAMESPACE" get pod "$POD" -o custom-columns='POD:.metadata.name,IP:.status.podIP,OWNER:.metadata.ownerReferences[*].kind,NAME:.metadata.ownerReferences[*].name'
   kubectl get node "$NODE" -o custom-columns='NODE:.metadata.name,CORDONED:.spec.unschedulable'
   ```

   If `OWNER` is `<none>`, no controller replaces the Pod. In this case, or if you are not sure that the workload can lose the Pod, stop.
   Plan the recovery with the workload owner.
2. Cordon the node and evict the Pod. Do not use `kubectl delete pod`, because it ignores disruption budgets.

   ```bash
   kubectl cordon "$NODE"
   kubectl create --raw "/api/v1/namespaces/$NAMESPACE/pods/$POD/eviction" -f - <<EOF
   {"apiVersion": "policy/v1", "kind": "Eviction", "metadata": {"name": "$POD", "namespace": "$NAMESPACE"}}
   EOF
   ```

   If the API server refuses the eviction, stop and plan the recovery with the workload owner. Do not change the disruption budget.
3. Check the Pod addresses until no Pod on the node has the reserved address. If a different Pod has it, go back to step 1.
4. Set `CILIUM_POD` to the Cilium Pod on the node and restart it.

   ```bash
   kubectl -n kube-system delete pod "$CILIUM_POD"
   kubectl -n kube-system rollout status ds/cilium --timeout=5m
   ```

5. Check the host identity, the router address and the Pod addresses of the node again.
   If they pass and the node was not cordoned before the first attempt, run `kubectl uncordon "$NODE"`. Otherwise, keep the node cordoned.

## Monitor the sites

Check `CetiRunLogs.Platform` for Unbounded-Net, Cilium and CSI logs.
To [count Agents by Sandbox type and pool](observability.md#attribution), run the `SandboxInventoryHistory()` example in `CetiRunLogs`.
Run this query in `CetiRunMetrics` with your cluster name.

```kusto
union withsource=Signal CiliumUnreachableNodes, CiliumUnreachableHealthEndpoints,
    CiliumControllersFailing, KubeletVolumeStatsAvailableBytes
| where Cluster == "example-cluster" and Timestamp > ago(30m)
| summarize arg_max(Timestamp, Value) by Host, Signal
| order by Host asc, Signal asc
```

Check each host. A healthy node can have an unreachable Cilium endpoint.
ADX-Mon uses `https://$(HOSTIP):10250` because Flex host names can fail to resolve behind NAT.

### Diagnose Cilium health endpoint timeouts

A `healthy` result from `flex-cilium.py status` covers only the infrastructure checks that ran.
Check `wireguardAndMTU.unreachableHealthEndpoints` to see whether the report includes endpoint observations.
Verify [Agent requests](aks-flex.md#8-check-the-first-agent) separately.

In the query above, `Host` identifies the reporting node. `CiliumUnreachableNodes` counts unreachable hosts.
`CiliumUnreachableHealthEndpoints` counts unreachable Cilium health endpoints on the Pod network.
The [alert rule](#enable-alerts) checks `CiliumUnreachableNodes` and `CiliumControllersFailing` but does not alert on `CiliumUnreachableHealthEndpoints`.

The query shows only the latest sample per host and signal.
For intermittent failures, inspect the samples around the timeout before aggregation.
For the optional [measurement](#collect-the-measurements) `cilium.unreachableHealthEndpoints`, use the highest of the latest per-host counts.
Enter `0` only if all expected hosts report a fresh zero. Do not sum probe timeouts across protocols or samples.

| Input | Count under `wireguardAndMTU` | Endpoint finding | Exit code |
| --- | --- | --- | --- |
| Omitted | `null` (unobserved) | None | Determined by the other checks |
| `0` | `0` | None | Determined by the other checks |
| Positive integer | The supplied count | `cilium-unreachable-health-endpoints-detected` | 1 (`drifted`) |
| Any other value, including explicit `null` | `null` | `cilium-unreachable-health-endpoints-invalid` | 1 (`drifted`) |

On the reporting node, check `cilium-health status --verbose` in the Cilium Pod for the destination node,
endpoint IP and individual ICMP and HTTP results. If the destination is a gateway, check the route to its
Pod CIDR and the return path for ICMP and TCP 4240. Unbounded-Net probes its tunnels separately over UDP 9997 by default.
Use requests from the affected workload during the same period to determine whether an Agent lost connectivity.

### Check NFS space before restarts

NFS reports free space for the **whole export**. Do not add values across claims.
Before a [platform upgrade](upgrade.md#upgrade-the-platform), check [NFS capacity and throughput](aks-flex.md#5-configure-home-on-nfs) for simultaneous restarts.

During a platform upgrade, Agents keep their pinned chart and OpenClaw image.
With an image of CetiRun 0.2.4 or earlier, the gateway writes about 4 GB of plugin captures to HOME on every start.
[Upgrade the charts](upgrade.md#upgrade-the-agents) of these Agents to get an image without the ACPX plugin. Then the captures contain only the small CetiRun plugins for session logs and Memory, and the plugins that the Agent owner installs.

After a restart, HOME can contain two copies of the captures for about an hour. Each further restart in this time adds a copy.
`supervisord` sends `SIGKILL` if the gateway still runs 10 seconds after `SIGTERM`.
In NFS tests, the gateway needed 1 to 2 minutes to remove its captures.
OpenClaw 2026.9.6 removes unused captures more than an hour old when `doctor` or the gateway starts.
The gateway repeats this check every hour.

Charts with `openclaw-doctor.sh` can skip `doctor` if the image, configuration, extensions and skill selection match the last successful run.
The gateway still writes its captures on every start.

### Enable alerts

1. Configure the receiver and identity under [Alerts](observability.md#alerts).
   With `adxAlerter = true`, use `adxAlerterClientId` for `observability.alerter.clientId`.
2. Verify `Viewer` on both databases. Deploy the updated environment.
3. Set `metadata.namespace`, `targetCluster`, `gatewayNodePrefix` and `spec.destination` in the [alert rule](/examples/native-sandbox/aks-flex/observability-alert-rule.yaml).
4. Wait for the evaluator before you apply the rule.

```bash
kubectl -n cetirun-system rollout status deployment/cetirun-adx-mon-alerter
kubectl apply -f "$WORK/observability-alert-rule.yaml"
```

The rule checks Cilium, unavailable workloads, node conditions and the number of ready AKS gateways.
Confirm actual membership in `GatewayPool.status`.

With its default settings, `kubelet` on a Flex host evicts Pods when less than 15% of the image file system is free.
The default `fullNodeFileSystems` rule sends its alert at the same level.
To get the alert earlier, set `platform.values.cetirun-observability.alerter.rules.fullNodeFileSystems.usedShare` to `0.8`.

The NFS CSI driver caches volume statistics for 10 minutes.
Thus, a `fullVolumes` alert for a Flex claim can come more than 10 minutes after the volume becomes full.

## Diagnose connection and storage failures

| Symptom | Check first |
| --- | --- |
| `cilium-operator` stays `Pending` | Check the [bootstrap tolerations](#network-settings). |
| A Cilium Pod waits in `reserve-unbounded-address` | `unbounded0` has no address on that node. Check its `unbounded-net-node` Pod. |
| An Unbounded-Net replica stays `Pending` | Keep two untainted, trusted AKS nodes outside `extgw1`. |
| Pod probes fail or a node drain stalls | [Check reserved host addresses](#check-reserved-host-addresses) on the old and new nodes, including the system pool. |
| Pods on one site lose connectivity | Restore `node.manageSameSitePodRoutes: true` in `unbounded-net-config`. Restart `unbounded-net-node`. |
| Traffic stops between sites | Nodes and Agents can stay `Ready`, because `kubelet` does not use the tunnel. Check WireGuard in both directions and `unbounded_encap` on `unbounded0`. For large transfers, check ICMP and the path MTU. |
| Existing HOME works but new claims fail | Check the controller route through both pools and the translated LAN address. See [NFS routes](#nfs-routes). |
| HOME mounts fail or startup stalls | Check worker IPs, `share`, ownership and synchronous disk latency. Keep `sync`. Check [disk capacity and concurrent starts](aks-flex.md#5-configure-home-on-nfs). |
| A HOME PV stays `Released` after PVC deletion | [Verify NFS HOME reclamation](#verify-nfs-home-reclamation). |
| An Agent Pod on a stopped host stays in deletion | [Move the Agents of a stopped host](#move-the-agents-of-a-stopped-host). |
| Missing metrics | Check TCP 9090 to the ingestor. Check TCP 10250 to the local kubelet at `status.hostIP` for `/metrics`, `/metrics/cadvisor` and `/metrics/resource`. |
| The Portal rejects a Team with `invalid_team_binding` | If any allowed Sandbox shows **No Team skills**, clear `spec.skills` and remove `spec.skillStorage` from the Team. For Team skills, use a separate Team with only compatible Sandboxes, such as AKS Kata Sandboxes. |
| `proxy_attribution_required` | Check `externalTrafficPolicy: Local` and the registered proxy ranges. |
| Standard creation without Kata | Check `cetirun-portal.features.standardRuntimeEnabled`. Disabling CetiAdmin alone leaves standard creation available. |

### Verify NFS HOME reclamation

`Released` means the claim is gone. The HOME directory can still exist while the CSI controller
removes its contents. With a `sync` export, cross-site round trips can make a HOME with many files
much slower to reclaim than a small test volume.

1. Check the PV's `spec.persistentVolumeReclaimPolicy` for `Delete` and the [StorageClass](/examples/native-sandbox/aks-flex/nfs-storageclasses.yaml) for `onDelete: "delete"`.
   The v4.11.0 driver omits `delete` from the volume handle, so verify that each NFS controller's `--default-ondelete-policy` resolves to `delete`.
2. Identify the export and subdirectory from `spec.csi.volumeHandle`. Check that PV's events and the controller logs for `DeleteVolume` retries or errors.
3. Verify that the PV is gone and the NFS server removed the directory without archiving it.
   Export-wide inode counts alone cannot confirm removal of a specific HOME.

### Move the Agents of a stopped host

If a Flex host stops without a drain, its Agent Pods can remain in deletion.
In the host loss test, this happened after about six minutes.
While the old Pod holds its `ReadWriteOncePod` claim, a replacement cannot mount HOME.

> **Warning:** If the host still runs, two Pods can write to the same HOME. Make sure that the host is off and stays off.

1. Confirm that the VM or physical host is powered off and cannot restart during recovery.
   If you cannot confirm this, stop. A network timeout or `NotReady` status alone is insufficient.
2. Check that a different host in the pool is `Ready` and has sufficient CPU and memory.
3. Set the taint that releases the Pods. Use the Node name of the stopped host for `WORKER`.

   ```bash
   kubectl taint node "$WORKER" node.kubernetes.io/out-of-service=nodeshutdown:NoExecute
   ```

4. Check that each Agent is `Ready` on the other host. This can take about two minutes.
5. Start the host. After its Node is `Ready`, remove the taint:

   ```bash
   kubectl taint node "$WORKER" node.kubernetes.io/out-of-service-
   ```

### Recover the ADX deployment

If `deploy-aks-cluster` and `deploy-adx-ingestor-identity` succeeded, check the failed `deploy-adx` operation.
For an allocation failure, select another available SKU or approved region.
Use a new, unique `ADX_NAME`. These commands apply to the default three databases without optional identities.

```bash
INGESTOR_ID=$(az deployment group show "${rg[@]}" -n deploy-adx-ingestor-identity \
  --query properties.outputs.clientId.value -o tsv)
test -n "$INGESTOR_ID"
az deployment group create "${rg[@]}" -n restore-flex-adx \
  --template-file infra/cluster/modules/adx.bicep \
  --parameters clusterName="$ADX_NAME" location="$ADX_LOCATION" skuName="$ADX_SKU" ingestorClientId="$INGESTOR_ID" \
  --query properties.outputs.clusterUri.value -o tsv
```

Use the returned URI and `INGESTOR_ID` in step 6. The failed parent deployment has no usable outputs.
If the helper stopped before it connected, [connect to the cluster](infrastructure.md#connect-to-the-cluster).
Check the [Container Insights settings](infrastructure.md#helper-side-effects) in `kube-system`.
When AKS reports `Succeeded`, resume at `kubelogin convert-kubeconfig` in step 2. Skip the failed deployment's output query.

### Restore a missing taint

Check the Flex gateway pool, each Azure Machine and its Kubernetes Node.
Unbounded-Net removes `net.unbounded-cloud.io/gateway-node=true:NoSchedule` from a Flex host without a gateway label.
Use `flex-gw` for the taint value, including before you remove a label for maintenance.

A pool update sets the default for new hosts. An existing Machine keeps its own taints.
Both Azure commands replace the list of taints that they manage. Include any other required taints.
The examples assume that the gateway taint is the only one.

```bash
az aks nodepool update "${rg[@]}" --cluster-name "$AKS" -n flexgw \
  --node-taints net.unbounded-cloud.io/gateway-node=flex-gw:NoSchedule
az aks machine list "${rg[@]}" --cluster-name "$AKS" --nodepool-name flexgw \
  --query '[].{Machine:name,Node:properties.kubernetes.nodeName,Taints:properties.kubernetes.nodeTaints}'
```

Correct one gateway at a time. Match `MACHINE` to the Node `FLEX_GATEWAY` in the list.
Stop if the names do not match the recorded pair. Keep the gateway label in place.
Before the first attempt, record the Node UID and if the Node is already cordoned, for example by a drain.

```bash
kubectl get node "$FLEX_GATEWAY" -o custom-columns='UID:.metadata.uid,CORDONED:.spec.unschedulable'
```

Then cordon the Node and correct its Machine:

```bash
kubectl cordon "$FLEX_GATEWAY"
az aks machine update "${rg[@]}" --cluster-name "$AKS" --nodepool-name flexgw \
  --machine-name "$MACHINE" --node-taints net.unbounded-cloud.io/gateway-node=flex-gw:NoSchedule
az aks machine show "${rg[@]}" --cluster-name "$AKS" --nodepool-name flexgw \
  --machine-name "$MACHINE" --query properties.kubernetes.nodeTaints
kubectl get node "$FLEX_GATEWAY" -o jsonpath='{.spec.taints}'
kubectl get pods -A --field-selector "spec.nodeName=$FLEX_GATEWAY" \
  -o custom-columns='NAMESPACE:.metadata.namespace,NAME:.metadata.name,OWNER:.metadata.ownerReferences[*].kind'
```

Require `flex-gw:NoSchedule` on the Machine and the Node. If only the Node differs, run
`kubectl taint node "$FLEX_GATEWAY" net.unbounded-cloud.io/gateway-node=flex-gw:NoSchedule --overwrite` and verify it again.
A live Node edit alone does not update the Machine.

`NoSchedule` does not evict running Pods. Review all Pods, including DaemonSet Pods.
Move unintended workloads with their owners. Check disruption budgets and local data first.
Pods without a controller have no automatic replacement. If the gateway label is missing, verify the host and restore the label.

```bash
kubectl label node "$FLEX_GATEWAY" node-restriction.kubernetes.io/unbounded-gateway-pool=flex-gw-site-a
kubectl get gatewaypools -o wide
kubectl get node "$FLEX_GATEWAY" -o jsonpath='{.spec.taints}'
```

After you confirm the taint, membership and workload placement, compare the Node with your record.
Run `kubectl uncordon "$FLEX_GATEWAY"` only if the UID is the same, the Node was not cordoned before the first attempt and no other maintenance has started since.
Otherwise, leave the cordon as it is.
During the installation, resume with the worker label. Do not label the same gateway again.

## Check the pool

Use `target` from [Check the cluster](#check-the-cluster). The first command reads the cluster.
The loop creates temporary resources. Use a digest-pinned Python image for `PROBE_IMAGE`.

```bash
python3 -B scripts/flex-cilium.py probe-environment "${target[@]}" --measurements-file "$WORK/measurements.json"
for protocol in TCP UDP; do
  python3 -B scripts/sandbox-platform-qualify.py network-smoke \
    --kubeconfig "$KUBECONFIG" --context "$TARGET_CONTEXT" --cluster-uid "$CLUSTER_UID" \
    --runtime-class flex-site-a --runtime-handler runc --storage-class flex-nfs-site-a \
    --probe-image "$PROBE_IMAGE" --network-protocol "$protocol" --server-system-pool --allow-test-resources
done
```

Require `passed` from the first command. Check all network results and `cleanupComplete` for both protocols.
Mount a claim as UID and GID 1024. Write a file, replace the Pod and read the same file.
Check DNS and a Service connection from that worker.

### Run the full check

Use an isolated test environment. The test creates temporary workloads, claims and policies.
Check a ready [Copilot proxy](ai-gateway.md#github-copilot-proxies) on AKS and ADX-Mon collectors on Flex.
Without a proxy, the placement test reports `not-run`.

Record actual observations in both files. In `testedTarget` include `clusterUID`, `runtimeClassName` and `runtimeClassUID`.
For isolation, also include `storageClassName` and `storageClassUID`.

| File | Test and top-level fields |
| --- | --- |
| `isolation.json` | Another pool can reach the server but cannot mount this export. Record `otherPoolWitnessReachable` and `crossPoolDenied`. |
| `recovery.json` | Interrupt a large transfer and check failover. Record `interruptionObserved`, `recovered`, `encryptedVerified`, `gatewayFailoverVerified` and `zeroPolicyLeaks`. |
| Same recovery file | Restart each component separately. Record `ciliumRestartVerified`, `unboundedNodeRestartVerified` and `unboundedEncapPreserved`. |

Use reachable test destinations in `IPv4:port` format. Set `MANAGEMENT` to a management endpoint.
The deny rule covers `RESTRICTED`. Use a different external address for `OUTSIDE`.
For Azure hosts, use `--site-type azure`. If Kata is present, omit `--no-kata-pool`.

```bash
python3 -B scripts/flex-cilium.py verify-governance "${target[@]}" \
  --site-type non-azure --no-kata-pool --runtime-class flex-site-a \
  --storage-class flex-nfs-site-a --probe-image "$PROBE_IMAGE" \
  --management-target "$MANAGEMENT" --cidr-restricted-witness "$RESTRICTED" \
  --cidr-outside-witness "$OUTSIDE" --recovery-evidence-file "$WORK/recovery.json" \
  --isolation-evidence-file "$WORK/isolation.json" > "$WORK/report.json"
```

Require `passed` and verified cleanup. Report missing evidence separately. Keep unverified pools closed to users.
For a draft after verification, run `registration-draft` with one `--report` per tested pair.

```bash
python3 -B scripts/flex-cilium.py registration-draft "${target[@]}" \
  --report "$WORK/report.json" --topology-file "$WORK/topology.json" \
  --output "$WORK/draft.json"
```

Each `topology.json` pool supplies `type`, `runtimeClassName`, `revision`, `adapterRevision`, `allowedHomeStorageClasses` and `topology`.
The local draft keeps `registration.Available: false` and `platform.adapter.qualified: false`.

## Upgrade AKS and the network

1. Keep automatic upgrades disabled. Schedule a maintenance window.
2. Verify `bootstrap-artifacts-k8s-v<patch>.tar.gz` in the installed [Unbounded release](https://github.com/Azure/unbounded/releases).
3. If missing, first install a release that supports both patches with its matching `kubectl-unbounded`.
   Check its effect on the [Cilium settings](#network-settings).
4. Recheck WireGuard, `node.manageSameSitePodRoutes: true` and [reserved host addresses](#check-reserved-host-addresses) on existing nodes.
5. Upgrade the control plane. Then upgrade each AKS pool, one at a time.
   Check each new node as it joins, including temporary nodes in the system pool.
   Before a manual drain, verify both the replacement and the remaining nodes. Check again after Pods move.
6. [Upgrade each Flex host](#upgrade-a-flex-host).
7. Refresh the measurements and repeat [Check the cluster](#check-the-cluster) after each pool.
8. Verify failover on both sides, a new claim, existing HOME data, DNS and a model request.

### Upgrade a Flex host

> **Warning:** An upgrade replaces the Kubernetes Node. The new Node lacks its protected label.
> Until an administrator restores it, new Agents cannot use the worker and a gateway cannot join its pool.
> A pool upgrade can replace the next Node before you restore the first label.

Upgrade one host at a time with the [AKS procedure for one machine](https://learn.microsoft.com/azure/aks/manage-and-remove-flex-nodes#upgrade-one-machine-first).
Verify spare capacity on a `Ready` worker in the same pool or a second healthy gateway on the same site.
If no replacement is available, plan for an outage. Check that the collector has sent its data.
The Flex agent removes the old worker file system, including any remaining local backlog.

1. Set `POOL` to the FlexNodes pool and `K8S_VERSION` to the supported target patch of the upgraded control plane.
   Match the Azure `MACHINE` and Kubernetes `NODE` to the enrollment record. Record the current Node UID.
   Before the first attempt, stop if the Node is already cordoned, for example by a drain. The new Node does not keep the cordon.

   ```bash
   az aks machine list "${rg[@]}" --cluster-name "$AKS" --nodepool-name "$POOL" \
     --query '[].{Machine:name,Node:properties.kubernetes.nodeName,Taints:properties.kubernetes.nodeTaints}'
   kubectl get node "$NODE" -o custom-columns='UID:.metadata.uid,CORDONED:.spec.unschedulable,TAINTS:.spec.taints'
   ```

2. **Gateways only:** [correct the taint](#restore-a-missing-taint) on the pool, Machine and Node first.
   Remove the protected label. Confirm that the gateway has left the pool and traffic still flows through the remaining gateway.

   ```bash
   kubectl label node "$NODE" node-restriction.kubernetes.io/unbounded-gateway-pool-
   kubectl get gatewaypool flex-gw-site-a -o jsonpath='{.status.nodes[*].name}'
   ```

3. Set the Machine target. Check the returned Node name, version and taints. Stop unless the state is `Succeeded` and all three match.

   ```bash
   az aks machine update "${rg[@]}" --cluster-name "$AKS" --nodepool-name "$POOL" \
     --machine-name "$MACHINE" --kubernetes-version "$K8S_VERSION" -o none
   az aks machine show "${rg[@]}" --cluster-name "$AKS" --nodepool-name "$POOL" --machine-name "$MACHINE" \
     --query 'properties.{State:provisioningState,Node:kubernetes.nodeName,Version:kubernetes.orchestratorVersion,Taints:kubernetes.nodeTaints}'
   ```

4. Drain the Node. If the drain fails, stop and review unmanaged Pods, local data and disruption budgets.
   Only a successful drain permits Node deletion. The Flex agent starts the upgrade when the Node disappears.

   ```bash
   kubectl drain "$NODE" --ignore-daemonsets --timeout=10m &&
     kubectl delete node "$NODE" &&
     kubectl wait --for=create "node/$NODE" --timeout=5m &&
     kubectl wait --for=condition=Ready "node/$NODE" --timeout=10m &&
     kubectl get node "$NODE" -o custom-columns='UID:.metadata.uid,VERSION:.status.nodeInfo.kubeletVersion,TAINTS:.spec.taints'
   ```

5. Require the same name, a new UID, `Ready`, the target kubelet version and the role taint.
   Verify the host address and [restore only its role label](aks-flex.md#4-join-the-hosts).
   Before the next host, check gateway membership and traffic, or wait for the Agents to report `Ready`.

After the last host, run `az aks nodepool upgrade` for the pool with the same version.
Verify each Node UID, version, label and taint again. In the patch upgrade test, both gateways kept their new UIDs.

The Flex agent has no automatic rollback. If a host does not return, look at `journalctl -u aks-flex-node-agent` on the host.

## Upgrade the platform registration

> **Warning:** An invalid registration can stop Sandbox Agents.
> Any registration change stops Agents with a [single-start lifetime](../concepts/glossary.md#single-start-lifetime).
> Save the active ConfigMap and [make backups](backup-restore.md) first.

1. Keep `platform.json` v1 and the existing Sandboxes during [the platform upgrade](upgrade.md).
2. Wait for all Operator, admission and Portal replicas to accept v2.
   Earlier versions reject v2 and stop all Sandbox Agents until you restore v1.
3. Test the existing Teams and Agents with v1.
4. Preserve `registrations`, `platforms`, `runtimeClasses` and `storageClasses` when you add `pools` to v2.
5. Check live UIDs and update changed revisions.
   With configuration coordination, suspend the affected Agents that use the common executor first.
6. Update the [platform ConfigMap](policy-teams.md#the-platform-registration) before you use `Sandbox.spec.pool`.
   The common executor keeps existing Agents running when you add only a pool.
   If you also register a StorageClass, it restarts Agents whose default registration allows all HOME StorageClasses.
7. Check existing Agents and [test the new Team](aks-flex.md#8-check-the-first-agent).

For an older v2 file, check Team bindings before you remove `allowedTeams`.
Remove it before installing readers that reject unknown fields.
Before restoring v1 readers, resolve all named pool dependencies and restore compatible resources.
A Helm rollback leaves the registration in place.

## Installation settings

### Register the features

Use the subscription and region from the [installation](aks-flex.md).
Check `AKSFlexNodePreview`, `PutMachinePreview` and `ManagedGatewayAPIPreview`.
For each missing feature, set `FEATURE` to its name. Only the registration commands change the subscription.

```bash
az feature register --subscription "$AZURE_SUBSCRIPTION_ID" --namespace Microsoft.ContainerService --name "$FEATURE"
az feature show --subscription "$AZURE_SUBSCRIPTION_ID" --namespace Microsoft.ContainerService --name "$FEATURE" --query properties.state
```

After all three show `Registered`, run `az provider register --subscription "$AZURE_SUBSCRIPTION_ID" -n Microsoft.ContainerService --wait`.

### Network paths

Allow return traffic on each path. Restrict each rule to the listed peers.
The [network requirements](/examples/native-sandbox/aks-flex/README.md)
give the full port list.

| Path | Protocol and ports |
| --- | --- |
| Flex hosts to the AKS API | TCP 443 |
| Between nodes within each site, including internal gateway addresses | UDP 51820–51899 in both directions |
| Flex gateways to the public addresses of `extgw1` | UDP 51820–51899 |
| Inside the tunnels | UDP 9997 for health checks, TCP 4240 and 10250, and ICMP |
| Each ADX-Mon collector Pod to the kubelet at its own node's IPv4 address (`status.hostIP`) | Allow TCP 10250 on the host firewall |
| Pods to CoreDNS, AI Gateway and ADX-Mon ingestor | TCP and UDP 53, TCP 4000 and TCP 9090 respectively |
| Istio ingress to the registered Agent ports | TCP 18789, 7681, 8642 and 9120. Add 6080 for the desktop. |
| AKS CSI controller through the gateways, and workers directly to NFS | TCP 2049 |

### Network settings

1. In `$WORK/unbounded-net.yaml`, remove site B, its assignments and its peering.
2. Set `Site.spec.nodeCidrs` to the AKS subnet for `cluster` and the LAN range for `flex-site-a`.
   Match `podCidrAssignments` to each site. Keep `manageCniPlugin: false` and `tunnelProtocol: WireGuard`.
3. Assign `cluster` to `extgw1`. Replace any direct assignment from `flex-site-a` to `extgw1` with `flex-site-a` to `flex-gw-site-a`.
4. Peer both pools over WireGuard. Keep the `healthCheckSettings` of the example on both assignments, both gateway pools and their peering.
5. Put the NFS server `/32` in both `GatewayPool.spec.routedCidrs` on `flex-gw-site-a` and `Site.spec.localCidrs` on `flex-site-a`.
6. In `$WORK/cilium-values.yaml`, set `ipv4NativeRoutingCIDR` to the entire Pod range.
   Use these [Cilium settings](/examples/native-sandbox/aks-flex/cilium-values.yaml) for a path MTU of 1500.

The example sets `transmitInterval: 1s`, `receiveInterval: 1s` and `detectMultiplier: 3` for two sites in one Azure region.
The nominal detection interval is 3 seconds. The Unbounded-Net defaults give 45 seconds.
Application recovery can take longer. Packet loss can trigger false alarms.
Test failover and recovery with the delay and loss of your link before you rely on these settings.

Keep `ipam.mode: kubernetes` and `routingMode: native`.
Set `enableIPv4Masquerade`, `kubeProxyReplacement`, `socketLB.enabled` and `encryption.enabled` to `false`.
Use `devices: ["eth+", "en+", "bond+"]` to keep Cilium off tunnel interfaces.
Set `MTU: 1420` or subtract 80 bytes from a smaller path MTU.

Keep `extraInitContainers` to [reserve the host address](#check-reserved-host-addresses) on each node.
If you change the Cilium version, set its image to the new `cilium-agent` image and repeat the check.
Before you upgrade Unbounded-Net, check that the new release still assigns an address to `unbounded0`.
If it does not, remove `extraInitContainers` first. Otherwise, Cilium cannot start.

Retain `operator.tolerations` for `node.kubernetes.io/not-ready` and `node.kubernetes.io/unreachable` with `effect: NoSchedule`.
Keep `node.cilium.io/agent-not-ready` so `cilium-operator` can start before the CNI.

### Host enrollment

Use Linux `7.0` or later with `wireguard`, `xt_owner`, `iptable_nat`, `xt_REDIRECT` and `iptables-nft`.
On the workstation, assign each identity the pool role. Set `POOL` to `flexgw` or `flexa`. Use the identity object ID for `HOST_PRINCIPAL_ID`.

```bash
az role assignment create --subscription "$AZURE_SUBSCRIPTION_ID" --role "Azure Kubernetes Service Flex Node Agent Role" \
  --scope "$CLUSTER_ID/agentPools/$POOL" --assignee-principal-type ServicePrincipal \
  --assignee-object-id "$HOST_PRINCIPAL_ID" -o none
```

On the host, download [bootstrap.sh](https://github.com/Azure/AKSFlexNode/blob/v0.4.0/scripts/bootstrap.sh).
Set `AGENT_SHA256` from the [v0.4.0 checksums](https://github.com/Azure/AKSFlexNode/releases/tag/v0.4.0) for its architecture.
Use the same `CLUSTER_ID` and `POOL`. For Azure Arc, run this command.

```bash
sudo bash bootstrap.sh --auth arc --fetch-bootstrap-data \
  --cluster-resource-id "$CLUSTER_ID" --agent-pool-name "$POOL" \
  --agent-version v0.4.0 --agent-sha256 "$AGENT_SHA256"
```

For an Azure VM with a managed identity, use `--auth msi`.
For a host without Arc or a managed identity, use `--auth service-principal`.
Specify `--sp-tenant-id`, `--sp-client-id` and `--sp-client-certificate-file`.
Keep the certificate and private key in a root-owned file with mode `0600`.
See [Joining nodes](https://github.com/Azure/AKSFlexNode/blob/v0.4.0/docs/usage/joining-nodes.md).

### NFS routes

The controller creates volume directories as root through the gateways. Workers mount them directly.
The kubelet needs `no_root_squash` for `chown`.
Keep the server outside `nonMasqueradeCIDRs`. Use the default IPv4 interface and a reserved port on each Flex gateway.

Use `subDir: "${pv.metadata.name}"` and `nfsvers=4.1,hard,timeo=600,retrans=2`.
Test volume creation and deletion through each standby member. Replies can take a different path.
In v4.11.0, `DeleteVolume` does not inherit the `StorageClass` mount options used by `CreateVolume`.
`flex-cilium.py` rejects unverified overrides for the deletion mount.
The [routing notes](/examples/native-sandbox/aks-flex/README.md#customer-prerequisites-and-firewall-matrix)
link to `Azure/unbounded#1308`.

### Collect the measurements

Use the [measurement examples](/scripts/tests/test_flex_cilium.py)
for the JSON structure. Replace the synthetic records with observations
from your site. Save them as `$WORK/measurements.json`.

| Field | What to measure |
| --- | --- |
| `target.clusterUID` and `target.clusterId` | UID of the `kube-system` namespace and AKS resource ID |
| `networks` | Node, Pod, Service, management and metadata ranges, including all Flex sites |
| `firewall` | Check each path in [Network paths](#network-paths), including return traffic. Record the members, advertised ports, mesh pairs and health sessions. |
| `measuredPathMTU` | The smallest measured path MTU between sites |
| `flexHostReadiness` | For each Flex worker and gateway, check the kernel modules and `iptables-nft` with only `NET_ADMIN`. Record tunnel checks and `nodeDotOneReservedHost`. |
| `cilium` | Record `nodeDotOneReservedHost` under `bpfCoexistence.nodes` by name for every AKS node, including system nodes. Include tunnel checks for AKS gateways. Record `unreachableNodes` and `controllersFailing`. |
| `versions` | Supply the installed versions that the cluster cannot report. Use `aksFlexNodeByNode` for individual hosts. |
