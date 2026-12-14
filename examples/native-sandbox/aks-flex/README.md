# AKS Flex Node with Cilium (v1)

This directory contains pinned reference configuration and examples for running
CetiRun `container` Sandboxes on customer-provided AKS Flex nodes using
self-managed upstream Cilium and `csi-driver-nfs`.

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

The AKS support policy excludes CNI troubleshooting on `networkPlugin: none`
clusters. In Profile A (direct private L3) and Profile B (customer-managed
boundary VPN), self-managed Cilium carries the entire cluster, including AKS
system and Kata nodes.

- The customer or a Cilium support vendor owns Cilium installation, upgrades,
  and CNI troubleshooting.
- CetiRun owns only these pinned reference values, this guide, and the
  verification helper (`scripts/flex-cilium.py`). CetiRun does **not** ship a
  CNI installer, upgrader, or uninstaller.

## Pinned v1 version matrix

| Component | Pinned v1 version / setting |
| --- | --- |
| AKS Kubernetes | `1.37` (`autoUpgradeProfile.upgradeChannel`: `none` or `patch`) |
| AKS network settings | `networkPlugin: none`, `localDNSProfile.mode: Disabled`, `networkProfile.podCidr` == Cilium `cluster-pool` CIDR |
| AKS managed Istio | `asm-1-31` (`asm-1-30+`), explicit `proxyRedirectionMechanism: InitContainers` (never `CNIChaining`) |
| AKS Flex Node agent | `AKSFlexNode v0.4.0` |
| Cilium | `1.20.5` (`cluster-pool`, VXLAN, `kubeProxyReplacement: true`, `socketLB.hostNamespaceOnly: true`, WireGuard strict mode egress + ingress) |
| NFS CSI driver | `csi-driver-nfs v4.11.0` (`nfs.csi.k8s.io`, NFSv4.1/4.2) |
| Flex host kernel / iptables | Linux `7.0+` with `wireguard`, `vxlan`, `xt_owner`, `iptable_nat`, `xt_REDIRECT`, and `NET_ADMIN`-only `iptables-nft` |

## Prerequisites and firewall matrix

Ensure zero CIDR overlap across all five networks (`aksNodeCIDRs`,
`flexNodeCIDRs`, `podCIDRs`, `serviceCIDRs`, `managementCIDRs`) and allow:

| Path | Protocol / port | Purpose |
| --- | --- | --- |
| Flex nodes -> AKS API server | `TCP 443` | Kubelet, Cilium, and CSI API communication |
| AKS nodes <-> Flex nodes | `UDP 8472`, `UDP 51871`, `TCP 4240`, `ICMP` | Cilium VXLAN, WireGuard, `cilium-health`, and PMTUD |
| AKS nodes -> Flex nodes | `TCP 10250` | AKS `konnectivity-agent` callbacks |
| Flex nodes -> pool NFS server | `TCP 2049` | `csi-nfs-node` HOME mounts |
| AKS `csi-nfs-controller` source IPs -> pool NFS server | `TCP 2049` | Dynamic `CreateVolume` and `DeleteVolume` base-export mounts |

Enroll non-Azure Flex hosts with Azure Arc managed identity or a root-owned
(`0600`) Service Principal certificate file. Apply a dedicated `NoSchedule`
taint (for example `cetirun.microsoft.com/flex=flex-site-a:NoSchedule`) before
joining nodes, then apply a `node-restriction.kubernetes.io/` eligibility label
as cluster administrator:

```bash
kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
  label node <flex-node> node-restriction.kubernetes.io/cetirun-pool=flex-site-a
```

## Install Cilium 1.20.5 and csi-driver-nfs v4.11.0

Review and customize [`cilium-values.yaml`](cilium-values.yaml) (replace
`k8sServiceHost`, Pod CIDR, and `MTU` with the measured underlay Path MTU; do
**not** subtract VXLAN or WireGuard overhead manually) and
[`csi-driver-nfs-values.yaml`](csi-driver-nfs-values.yaml):

```bash
helm repo add cilium https://helm.cilium.io/
helm repo add csi-driver-nfs https://raw.githubusercontent.com/kubernetes-csi/csi-driver-nfs/master/charts
helm repo update

helm upgrade --install cilium cilium/cilium \
  --version 1.20.5 \
  --namespace kube-system \
  --kubeconfig "$TARGET_KUBECONFIG" --kube-context "$TARGET_CONTEXT" \
  -f examples/native-sandbox/aks-flex/cilium-values.yaml \
  --set k8sServiceHost="$AKS_API_HOST" \
  --set ipam.operator.clusterPoolIPv4PodCIDRList[0]="$POD_CIDR" \
  --set encryption.strictMode.egress.cidr="$POD_CIDR" \
  --set MTU="$MEASURED_PATH_MTU"

helm upgrade --install csi-driver-nfs csi-driver-nfs/csi-driver-nfs \
  --version 4.11.0 \
  --namespace kube-system \
  --kubeconfig "$TARGET_KUBECONFIG" --kube-context "$TARGET_CONTEXT" \
  -f examples/native-sandbox/aks-flex/csi-driver-nfs-values.yaml
```

### NFS export ACLs and `no_root_squash`

`csi-driver-nfs v4.11.0` uses `fsGroupPolicy: File`, where `csi-nfs-controller`
creates volume directories as root and kubelet applies `fsGroup` via `chown` as
root. Pool exports therefore require root directory creation and ownership
changes (normally `no_root_squash`).

- Keep `csi-nfs-controller` on trusted AKS system nodes only (never on
  shared-kernel Flex workers).
- Provision one dedicated NFSv4.1/4.2 export per Flex pool whose IP ACL allows
  **only** that pool's Flex node IPs **plus** the AKS `csi-nfs-controller`
  source IPs. Never include another Flex pool's node IPs in that export ACL.
- `csi-driver-nfs` does not enforce `Sandbox.spec.storage.home.size` and reports
  whole-export capacity in `kubelet_volume_stats_*`. Use server-side quotas if
  per-volume capacity isolation is required.
- Hermes renders `database.journal_mode: delete` on `nfs.csi.k8s.io` HOME
  volumes because SQLite WAL is unsafe on Linux NFS.

## Stage 1 -> Stage 2 -> Handover workflow

Keep kubeconfigs, contexts, cluster UIDs, and live pins in a private directory
outside this repository.

1. **Stage 1 preflight (`probe-environment`, read-only):** collects live AKS,
   Cilium, RuntimeClass, Node, and CSI state and merges explicit out-of-band
   network/host measurements (`firewall`, `connectivity`, `measuredPathMTU`,
   `flexHostReadiness`, `networks`) from `--measurements-file`:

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
   `scripts/sandbox-platform-qualify.py` (TCP and UDP smoke with
   `--server-system-pool`) plus pool/runtime-scoped Flex CIDR, DNS, mTLS,
   tunnel, and NFS probes on the target `--runtime-class`, and optional
   capability probes (`blockedFQDNs`, `mutualTLS`, `homeAccessModes`). Every
   receipt keeps `qualifiesExecution: false`.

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

   Use `--site-type azure` when Flex hosts run on Azure VMs (requiring IMDS and
   WireServer positive controls + denials) or `--site-type non-azure` (with
   optional `--metadata-target <IPv4:PORT>`) for on-premises hosts where Azure
   fabric endpoints do not exist. Pass `--cidr-restricted-witness` and
   `--cidr-outside-witness` pointing to two distinct reachable **non-endpoint,
   non-node** IPv4:PORT targets (Cilium 1.20.5 excludes Pod and Node identities
   from CIDR selectors by default unless `policyCIDRMatchMode` is altered). Pass
   `--management-target`, `--recovery-evidence-file`, and
   `--isolation-evidence-file` (each pinned to the live `clusterUID`,
   `runtimeClassName`, `runtimeClassUID`, and when applicable `storageClassName`
   and `storageClassUID`) to complete management denial, WireGuard recovery, and
   cross-pool NFS isolation evidence; omitting any leaves that check honestly
   `not-run`.

   On mixed clusters with a Kata pool, you may additionally supply all four
   phase reports from `scripts/native-network-check.py` (Kata comparison does
   not substitute for the Flex pool's own CIDR probes):

   ```bash
   python3 -B scripts/flex-cilium.py verify-governance \
     ... \
     --network-check-plan "$PRIVATE_DIR/network-plan.json" \
     --network-check-result "$PRIVATE_DIR/control-before.json" \
     --network-check-result "$PRIVATE_DIR/cidr.json" \
     --network-check-result "$PRIVATE_DIR/ports.json" \
     --network-check-result "$PRIVATE_DIR/control-after.json"
   ```

4. **Generate `platform.json` v2 draft (`registration-draft`):** builds a
   fail-closed v2 draft matching [`platform-v2.json.example`](platform-v2.json.example)
   with live RuntimeClass/StorageClass UID pins (including default registrations),
   per-pool report identity binding, only passed optional capabilities enabled,
   `skillsStorage: false`, and `Available: false`. Repeat `--report` once for
   each tested pool/storage pair:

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

## Rolling upgrade order (`platform.json` v1 -> v2) and CetiAdmin

- **Upgrade readers before writing v2:** Older Operator, Sandbox admission, and
  Portal versions reject `platform.json` v2 fail-closed. Upgrade the Operator,
  all Sandbox admission replicas, and the Portal to v2-capable releases before
  applying a `version: "v2"` `platform.json` ConfigMap or `Sandbox.spec.pool`
  manifests ([`sandbox-and-team.yaml`](sandbox-and-team.yaml)).
- **Kata-less clusters, CetiAdmin, and Portal:** By default, CetiAdmin stays on
  an AKS Kata pool (`kata-vm-isolation`) and the Portal permits standard
  (non-Sandbox) Agent creation whose Pods also request `kata-vm-isolation`. On
  clusters without a Kata pool, set both `cetiadmin.enabled: false` (under
  `cetirun-operator`, **before the first `make deploy`** — disabling CetiAdmin
  later leaves retained resources behind) and
  `cetirun-portal.features.standardRuntimeEnabled: false` so Portal Agent
  creation is limited to Teams configured with a Sandbox.
- **Observability:** The `cetirun-observability` chart defaults already keep the
  five verified Cilium metrics (`#763`), so the `adx-mon/scrape: "true"`
  annotations in [`cilium-values.yaml`](cilium-values.yaml) are sufficient — do
  not override `metrics.keep` with a copied list. Apply
  [`observability-values-overlay.yaml`](observability-values-overlay.yaml) as a
  companion `adx-mon.azure.com/v1` `AlertRule` (`flex-cilium-unhealthy`, 12m
  window matching two scrape intervals plus default `alerter.ingestionDelay`).
  For label-scoped `kube-system` log collection (`#753`, in review as `#761`),
  configure `logs.platformPods` once available (and add `{k8s-app: cilium-envoy}`
  if Cilium Envoy logs are also desired):

  ```yaml
  logs:
    platformPods:
      - {namespace: kube-system, labels: {k8s-app: cilium}}
      - {namespace: kube-system, labels: {io.cilium/app: operator}}
      - {namespace: kube-system, labels: {app: csi-nfs-controller}}
      - {namespace: kube-system, labels: {app: csi-nfs-node}}
  ```
- **Ongoing drift checks (`status`, read-only):**

  ```bash
  python3 -B scripts/flex-cilium.py status \
    --subscription "$SUBSCRIPTION_ID" \
    --cluster-id "$AKS_CLUSTER_ID" \
    --kubeconfig "$TARGET_KUBECONFIG" \
    --context "$TARGET_CONTEXT" \
    --cluster-uid "$CLUSTER_UID" \
    --measurements-file "$PRIVATE_DIR/measurements.json"
  ```

## Files in this directory

| File | Purpose |
| --- | --- |
| [`cilium-values.yaml`](cilium-values.yaml) | Pinned Cilium `1.20.5` values (`cluster-pool`, VXLAN, `socketLB.hostNamespaceOnly`, WireGuard strict mode, ADX-Mon scrape) |
| [`csi-driver-nfs-values.yaml`](csi-driver-nfs-values.yaml) | Pinned `csi-driver-nfs v4.11.0` values (controller on AKS, node tolerating Flex taints) |
| [`runtimeclasses.yaml`](runtimeclasses.yaml) | Multi-pool `RuntimeClass` examples with `node-restriction.kubernetes.io/` selectors and `operator: Equal` tolerations |
| [`platform-v2.json.example`](platform-v2.json.example) | Multi-pool `platform.json` v2 example with synthetic placeholder pins and `Available: false` |
| [`sandbox-and-team.yaml`](sandbox-and-team.yaml) | `Sandbox` (`type: container`, `pool: flex-site-a`), `AgentPolicy`, and `Team` (empty skills) |
| [`observability-values-overlay.yaml`](observability-values-overlay.yaml) | ADX-Mon Cilium `metrics.keep` overlay and companion `AlertRule` manifest |
