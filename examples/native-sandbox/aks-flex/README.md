# AKS Flex Node with Unbounded-Net and Cilium

This directory contains pinned reference configuration and examples for running
CetiRun `container` Sandboxes on customer-provided AKS Flex nodes (including
non-Azure Linux hosts behind corporate NAT) using **Unbounded-Net `GatewayPool`
(External WireGuard underlay)**, **self-managed Cilium `1.20.5` (VXLAN +
`CiliumNetworkPolicy`)**, and **`csi-driver-nfs v4.11.0`**.

> **Warning: Shared kernel and v1 workload-placement boundary**
>
> Ordinary `container` Sandboxes share the host Linux kernel on customer-managed
> Flex nodes. A container escape exposes credentials of every Agent on that
> node, including each Agent's AI Gateway key (and any owner GitHub Copilot
> routes) and the Pod-bound proof accepted by Connections MCP.
>
> In addition, the CetiRun Portal currently allows any signed-in user to select
> any Team without verifying Team membership. In v1, named pools
> (`Sandbox.spec.pool`) and node taints enforce **workload placement**, not
> **Portal user isolation**. Use shared-kernel Flex pools in v1 only when all
> signed-in Portal users share one trust domain, or create Agents strictly
> through direct Kubernetes API writes enforced by admission Team assignments.

## Support boundary

Direct Layer 3 node-to-node reachability between AKS and customer Flex sites is
not guaranteed. CetiRun v1 uses **Unbounded-Net `GatewayPool` + Cilium VXLAN**
on `networkPlugin: none` clusters:

- **Underlay (Unbounded-Net):** Owns cross-site WireGuard tunnels (`extgw1`),
  per-node `Node.spec.podCIDR` allocation (`Site`), Flex `unbounded-net-kube-proxy`
  Service forwarding, and external Flex-LAN NFS routing (`flex-gw-*` `routedCidrs`
  paired with `Site.spec.localCidrs`).
- **Overlay (Cilium `1.20.5`):** Owns Pod VXLAN encapsulation (`MTU: 1350`,
  `ipam.mode: kubernetes`) and `CiliumNetworkPolicy` enforcement on physical/VM
  NICs (`devices: "{eth+,en+,bond+}"`), with `kubeProxyReplacement: false`,
  `socketLB.enabled: false`, and `encryption.enabled: false`.
- **Operations ownership:** The AKS support policy excludes CNI troubleshooting
  on `networkPlugin: none` clusters, and Unbounded-Net / AKS Flex Node are in
  public preview. The customer or a CNI support vendor owns Unbounded-Net and
  Cilium installation, upgrades, and dataplane troubleshooting. CetiRun ships
  only these pinned reference manifests, values, and the non-mutating
  verification helper (`scripts/flex-cilium.py`).

## Pinned v1 version matrix

| Component | Pinned v1 version / setting |
| --- | --- |
| AKS Kubernetes | `1.37` with `autoUpgradeProfile.upgradeChannel: none` (upgrade manually only after verifying the target Kubernetes patch exists in the installed Unbounded release bootstrap artifacts; Unbounded `v0.27.0` ends at `1.37.1`, `v0.30.0` covers `1.37.3`) |
| AKS network settings | `networkPlugin: none`, `localDNSProfile.mode: Disabled` on all AKS pools |
| AKS managed Istio | `asm-1-31` (`asm-1-30+`), explicit `proxyRedirectionMechanism: InitContainers` (never `CNIChaining`) |
| AKS Flex Node agent | `AKSFlexNode v0.4.0` |
| Unbounded-Net | `v0.27.0` or `v0.30.0` (`kubectl-unbounded` matching operator release; `>= 2` public-IP `extgw1` gateway nodes with `healthCheckSettings.enabled: true`) |
| Cilium | `1.20.5` (`ipam.mode: kubernetes`, VXLAN, `devices: "{eth+,en+,bond+}"`, `kubeProxyReplacement: false`, `socketLB.enabled: false`, `encryption.enabled: false`, `MTU: 1350`) |
| NFS CSI driver | `csi-driver-nfs v4.11.0` (`nfs.csi.k8s.io`, NFSv4.1) |
| Flex host kernel / iptables | Linux `7.0+` with `wireguard`, `vxlan`, `xt_owner`, `iptable_nat`, `xt_REDIRECT`, and `NET_ADMIN`-only `iptables-nft` |

## Customer prerequisites and firewall matrix

1. **Disjoint CIDRs across all five networks:** Ensure zero overlap across
   `aksNodeCIDRs`, `flexNodeCIDRs` (every site), `podCIDRs`, `serviceCIDRs`, and
   `managementCIDRs`. Use one Unbounded `Site` per L3-isolated Flex site or
   region.
2. **Lock AKS `autoUpgradeChannel: none`:** Coordinate manual AKS patch upgrades
   with the installed Unbounded release's `bootstrap-artifacts-k8s-v*.tar.gz` so
   AKS never drifts ahead of Flex bootstrap artifacts.
3. **At least 2 public-IP AKS gateway nodes (`extgw1`):** Keep `extgw1` on a
   dedicated `User` node pool (`--enable-node-public-ip`,
   `--allowed-host-ports 51820-51899/udp`,
   `--labels net.unbounded-cloud.io/gateway=aks-public`). Never merge `extgw1`
   into `system` because Unbounded taints gateway nodes with
   `net.unbounded-cloud.io/gateway-node=true:NoSchedule`.
4. **Dedicated Flex gateway nodes outside worker pools:** When `csi-nfs-controller`
   routes to an external Flex-LAN NFS server via `flex-gw-*` (`type: Internal`,
   `routedCidrs`), keep Flex gateway nodes outside every Agent worker pool (no
   `node-restriction.kubernetes.io/cetirun-pool` label) and pair `routedCidrs`
   with matching `Site.spec.localCidrs` so traffic exits the LAN NIC rather than
   looping into `unbounded0`. Replace any direct `flex-site -> extgw1`
   `SiteGatewayPoolAssignment` with `flex-site -> flex-gw-*` plus
   `GatewayPoolPeering` to `extgw1`. Note upstream multi-gateway `routedCidrs`
   return-path symmetry tracking in
   [`Azure/unbounded#1308`](https://github.com/Azure/unbounded/issues/1308)
   (alongside [`Azure/unbounded#930`](https://github.com/Azure/unbounded/pull/930));
   `csi-driver-nfs` control-plane mounts recover via NFS retries (`hard,timeo=600,retrans=2`),
   while Flex worker Pod NFS I/O stays local-LAN direct.
5. **Allow required network paths:**

   | Path | Protocol / port | Purpose |
   | --- | --- | --- |
   | Flex nodes -> AKS API server | `TCP 443` | Kubelet, Unbounded, Cilium, and CSI API communication |
   | Flex nodes / `flex-gw-*` -> AKS `extgw1` public IPs | `UDP 51820-51899` | Outbound Unbounded WireGuard tunnels from NAT-isolated Flex sites |
   | Inside Unbounded WireGuard tunnel (AKS <-> Flex) | `UDP 8472`, `TCP 4240`, `TCP 10250`, `ICMP` | Cilium VXLAN, `cilium-health`, `konnectivity-agent` kubelet callbacks, PMTUD |
   | Flex worker nodes -> site NFS server | `TCP 2049` | Local-LAN `csi-nfs-node` HOME mounts |
   | Dedicated `flex-gw-*` LAN IPs -> site NFS server | `TCP 2049` | `UNBOUNDED-MASQUERADE` `csi-nfs-controller` dynamic `CreateVolume` / `DeleteVolume` |

Enroll non-Azure Flex hosts with Azure Arc managed identity or a root-owned
(`0600`) Service Principal certificate file. Apply a pool-scoped `NoSchedule`
taint (for example `cetirun.microsoft.com/flex=flex-site-a:NoSchedule`) and
`node-restriction.kubernetes.io/` eligibility label to Flex **worker** nodes only
(never to `flex-gw-*` gateway nodes):

```bash
kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
  label node <flex-worker-node> node-restriction.kubernetes.io/cetirun-pool=flex-site-a
kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
  taint node <flex-worker-node> cetirun.microsoft.com/flex=flex-site-a:NoSchedule --overwrite
```

## Install order: Unbounded-Net -> Cilium 1.20.5 -> csi-driver-nfs v4.11.0

1. **Install Unbounded-Net first** and apply customized
   [`unbounded-net.yaml`](unbounded-net.yaml). Wait until
   `unbounded-net-controller` and `unbounded-net-node` are Ready in
   `unbounded-system`, every AKS and Flex node has a `Node.spec.podCIDR` from its
   `Site`, and `unbounded-net-kube-proxy-*` is running on Flex nodes:

   ```bash
   KUBECONFIG="$TARGET_KUBECONFIG" kubectl-unbounded install --timeout 5m
   kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
     apply -f examples/native-sandbox/aks-flex/unbounded-net.yaml
   kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
     -n unbounded-system rollout status deploy/unbounded-net-controller --timeout=5m
   kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
     -n unbounded-system rollout status ds/unbounded-net-node --timeout=5m
   ```

2. **Install Cilium `1.20.5` second** with [`cilium-values.yaml`](cilium-values.yaml)
   (`devices: "{eth+,en+,bond+}"` preserves `unbounded_encap` on `unbounded0`,
   `MTU: 1350`, and `operator.tolerations` retains `not-ready` /
   `agent-not-ready` so CRD bootstrap succeeds on `networkPlugin: none`):

   ```bash
   helm repo add cilium https://helm.cilium.io/
   helm repo add csi-driver-nfs https://raw.githubusercontent.com/kubernetes-csi/csi-driver-nfs/master/charts
   helm repo update

   helm upgrade --install cilium cilium/cilium \
     --version 1.20.5 \
     --namespace kube-system \
     --kubeconfig "$TARGET_KUBECONFIG" --kube-context "$TARGET_CONTEXT" \
     -f examples/native-sandbox/aks-flex/cilium-values.yaml \
     --wait --timeout 10m
   ```

3. **Install `csi-driver-nfs v4.11.0`** with
   [`csi-driver-nfs-values.yaml`](csi-driver-nfs-values.yaml):

   ```bash
   helm upgrade --install csi-driver-nfs csi-driver-nfs/csi-driver-nfs \
     --version 4.11.0 \
     --namespace kube-system \
     --kubeconfig "$TARGET_KUBECONFIG" --kube-context "$TARGET_CONTEXT" \
     -f examples/native-sandbox/aks-flex/csi-driver-nfs-values.yaml \
     --wait --timeout 5m
   ```

### NFS export ACLs and `no_root_squash`

`csi-driver-nfs v4.11.0` uses `fsGroupPolicy: File`, where `csi-nfs-controller`
creates volume directories as root and kubelet applies `fsGroup` via `chown` as
root. Pool exports therefore require `no_root_squash`:

- Keep `csi-nfs-controller` strictly on trusted AKS system nodes (never on
  shared-kernel Flex workers).
- Provision one dedicated NFSv4.1 export per Flex pool whose IP ACL allows
  **only** that pool's Flex worker node IPs **plus** that site's dedicated
  `flex-gw-*` LAN IPs (`UNBOUNDED-MASQUERADE` preserves privileged source ports
  `< 1024`, so standard Linux `secure` exports work without `insecure`). Never
  include another Flex pool's worker IPs.
- `csi-driver-nfs` does not enforce `Sandbox.spec.storage.home.size` and reports
  whole-export capacity in `kubelet_volume_stats_*`.
- Hermes renders `database.journal_mode: delete` on `nfs.csi.k8s.io` HOME
  volumes because SQLite WAL is unsafe on Linux NFS.

## Observability (`cetirun-observability` values overlay and `AlertRule`)

- **Metrics and Flex kubelet scraping:** `cetirun-observability` already keeps
  the five Cilium health metrics in its default `metrics.keep` list and scrapes
  kubelets via `https://$(HOSTIP):10250` so NAT-isolated Flex nodes whose
  hostnames do not resolve in CoreDNS still report container, volume, and
  filesystem metrics. Do not override `metrics.keep` with a copied list.
- **Platform log routing (`observability-values-overlay.yaml`):** Pass
  [`observability-values-overlay.yaml`](observability-values-overlay.yaml) to
  `cetirun-observability`. It adds `unbounded-system` to
  `logs.platformNamespaces` (repeating the chart's default platform namespaces so
  they are not dropped; do **not** place Unbounded Pods in `logs.platformPods`
  because their labels are under `app.kubernetes.io/` only) and keeps
  `logs.platformPods` strictly for `kube-system` Cilium and `csi-driver-nfs` Pods.
- **Unbounded and Cilium `AlertRule` (`observability-alert-rule.yaml`):** Apply
  [`observability-alert-rule.yaml`](observability-alert-rule.yaml) after
  replacing `targetCluster`, `gatewayNodePrefix`, `namespace`, and `destination`.
  It alerts on cross-tunnel `CiliumUnreachableNodes`, `CiliumControllersFailing`,
  unavailable `kube-system/cilium` or `unbounded-system` DaemonSets/Deployments,
  unhealthy node conditions, and `< 2` Ready `GatewayPool` nodes using existing
  `CetiRunMetrics` tables.

## Stage 1 -> Stage 2 -> Handover workflow

Keep kubeconfigs, contexts, cluster UIDs, and live pins in a private directory
outside this repository:

1. **Stage 1 preflight (`probe-environment`, read-only):**

   ```bash
   python3 -B scripts/flex-cilium.py probe-environment \
     --subscription "$SUBSCRIPTION_ID" \
     --cluster-id "$AKS_CLUSTER_ID" \
     --kubeconfig "$TARGET_KUBECONFIG" \
     --context "$TARGET_CONTEXT" \
     --cluster-uid "$CLUSTER_UID" \
     --measurements-file "$PRIVATE_DIR/measurements.json"
   ```

2. **Create multi-pool RuntimeClasses:** review and apply
   [`runtimeclasses.yaml`](runtimeclasses.yaml) together with your per-pool
   `nfs.csi.k8s.io` `StorageClass` objects.

3. **Stage 2 governance verification (`verify-governance`):** orchestrates
   `scripts/sandbox-platform-qualify.py` plus pool/runtime-scoped Flex CIDR, DNS,
   mTLS, cross-tunnel `fromEndpoints`, GatewayPool failover/restart recovery, and
   NFS probes on `--runtime-class`, keeping `qualifiesExecution: false` on every
   receipt:

   ```bash
   python3 -B scripts/flex-cilium.py verify-governance \
     --subscription "$SUBSCRIPTION_ID" \
     --cluster-id "$AKS_CLUSTER_ID" \
     --kubeconfig "$TARGET_KUBECONFIG" \
     --context "$TARGET_CONTEXT" \
     --cluster-uid "$CLUSTER_UID" \
     --runtime-class flex-site-a \
     --runtime-handler runc \
     --storage-class flex-nfs-site-a \
     --probe-image "$PINNED_PYTHON_IMAGE" \
     --site-type non-azure \
     --cidr-restricted-witness "$CIDR_RESTRICTED_IP_PORT" \
     --cidr-outside-witness "$CIDR_OUTSIDE_IP_PORT" \
     --management-target "$MANAGEMENT_IP_PORT" \
     --recovery-evidence-file "$PRIVATE_DIR/wireguard-recovery.json" \
     --isolation-evidence-file "$PRIVATE_DIR/nfs-isolation.json"
   ```

4. **Generate `platform.json` v2 draft (`registration-draft`):** builds a
   fail-closed v2 draft matching [`platform-v2.json.example`](platform-v2.json.example)
   with live RuntimeClass/StorageClass UID pins, `skillsStorage: false`, and
   `Available: false`:

   ```bash
   python3 -B scripts/flex-cilium.py registration-draft \
     --report "$PRIVATE_DIR/governance-report.json" \
     --topology-file "$PRIVATE_DIR/pool-topology.json" \
     --subscription "$SUBSCRIPTION_ID" \
     --cluster-id "$AKS_CLUSTER_ID" \
     --kubeconfig "$TARGET_KUBECONFIG" \
     --context "$TARGET_CONTEXT" \
     --cluster-uid "$CLUSTER_UID" \
     --output "$PRIVATE_DIR/platform.json"
   ```

5. **Ongoing drift checks (`status`, read-only):**

   ```bash
   python3 -B scripts/flex-cilium.py status \
     --subscription "$SUBSCRIPTION_ID" \
     --cluster-id "$AKS_CLUSTER_ID" \
     --kubeconfig "$TARGET_KUBECONFIG" \
     --context "$TARGET_CONTEXT" \
     --cluster-uid "$CLUSTER_UID" \
     --measurements-file "$PRIVATE_DIR/measurements.json"
   ```

## Rolling upgrade order (`platform.json` v1 -> v2) and Kata-less clusters

- **Upgrade readers before writing v2:** Upgrade Operator, all Sandbox admission
  replicas, and Portal to v2-capable releases before applying a `version: "v2"`
  `platform.json` ConfigMap or `Sandbox.spec.pool` manifests
  ([`sandbox-and-team.yaml`](sandbox-and-team.yaml)).
- **Kata-less Flex-only clusters:** Before the first `make deploy`, set
  `cetirun-operator.cetiadmin.enabled: false`, set
  `cetirun-portal.features.standardRuntimeEnabled: false` so Portal Agent creation
  requires a Sandbox Team, and omit the top-level `sharedSkills` block when Blob
  NFS is not used.

## Files in this directory

| File | Purpose |
| --- | --- |
| [`unbounded-net.yaml`](unbounded-net.yaml) | Pinned Unbounded-Net `Site`, `GatewayPool` (`extgw1` + `flex-gw-*`), `SiteGatewayPoolAssignment`, and `GatewayPoolPeering` manifests |
| [`cilium-values.yaml`](cilium-values.yaml) | Pinned Cilium `1.20.5` values (`ipam.mode: kubernetes`, VXLAN, `devices`, `kubeProxyReplacement: false`, `socketLB.enabled: false`, `MTU: 1350`, bootstrap `operator.tolerations`) |
| [`csi-driver-nfs-values.yaml`](csi-driver-nfs-values.yaml) | Pinned `csi-driver-nfs v4.11.0` values (controller on AKS system pool, node tolerating Flex taints) |
| [`runtimeclasses.yaml`](runtimeclasses.yaml) | Multi-pool `RuntimeClass` examples with `node-restriction.kubernetes.io/` selectors and `operator: Equal` tolerations |
| [`platform-v2.json.example`](platform-v2.json.example) | Multi-pool `platform.json` v2 example with synthetic placeholder pins and `Available: false` |
| [`sandbox-and-team.yaml`](sandbox-and-team.yaml) | `Sandbox` (`type: container`, `pool: flex-site-a`), `AgentPolicy`, and `Team` (empty skills) |
| [`observability-values-overlay.yaml`](observability-values-overlay.yaml) | `cetirun-observability` Helm values overlay (`unbounded-system` in `logs.platformNamespaces` + Cilium/CSI in `logs.platformPods`) |
| [`observability-alert-rule.yaml`](observability-alert-rule.yaml) | Companion ADX-Mon `AlertRule` for Unbounded-Net gateway/workload health and Cilium cross-tunnel readiness |
