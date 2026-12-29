# AKS Flex Node with Unbounded-Net and Cilium

This directory contains pinned reference configuration and examples for running
CetiRun `container` Sandboxes on customer-provided AKS Flex nodes (including
non-Azure Linux hosts behind corporate NAT) using **Unbounded-Net single-layer
WireGuard tunnels (`manageSameSitePodRoutes: true` + `GatewayPool`)**,
**self-managed Cilium `1.20.5` (`routingMode: native` + `CiliumNetworkPolicy`,
zero VXLAN double-encapsulation)**, and **`csi-driver-nfs v4.11.0`**.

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
not guaranteed. CetiRun v1 uses a **single-encapsulation** split between
**Unbounded-Net** and **Cilium `routingMode: native`** on `networkPlugin: none`
clusters:

- **Transport (Unbounded-Net):** Owns both intra-site
  (`node.manageSameSitePodRoutes: true` + `Site.spec.tunnelProtocol: WireGuard`)
  and cross-site (`extgw1` / `flex-gw-*`) WireGuard Pod tunnels, per-node
  `Node.spec.podCIDR` allocation (`Site` with `manageCniPlugin: false`), Flex
  `unbounded-net-kube-proxy` Service forwarding, and external Flex-LAN NFS
  routing (`flex-gw-*` `routedCidrs` paired with `Site.spec.localCidrs`).
- **CNI and policy (Cilium `1.20.5`):** Owns Pod veth/IPAM
  (`ipam.mode: kubernetes`) and eBPF `CiliumNetworkPolicy` enforcement in
  `routingMode: native` (`ipv4NativeRoutingCIDR`, `enableIPv4Masquerade: false`,
  `MTU: 1420`) confined to physical/VM NICs (`devices: ["eth+", "en+", "bond+"]`),
  with `kubeProxyReplacement: false`, `socketLB.enabled: false`, and
  `encryption.enabled: false`. Avoiding Cilium VXLAN tunnel mode eliminates
  VXLAN-in-WireGuard double encapsulation
  ([`Azure/unbounded#1308`](https://github.com/Azure/unbounded/issues/1308)) and
  bypasses [`cilium/cilium#50366`](https://github.com/cilium/cilium/issues/50366)
  (where 24-bit VXLAN VNI truncation of node-local CIDR identity `16777217` to
  `1` / `HOST_ID` causes `cil_from_overlay` on AKS nodes to drop NFS SYN-ACKs).
- **Operations ownership:** The AKS support policy excludes CNI troubleshooting
  on `networkPlugin: none` clusters, and Unbounded-Net / AKS Flex Node are in
  public preview. The customer or a CNI support vendor owns Unbounded-Net and
  Cilium installation, upgrades, and dataplane troubleshooting. CetiRun ships
  only these pinned reference manifests and values (plus `scripts/flex-cilium.py`,
  whose `probe-environment` and `status` subcommands are read-only while
  `verify-governance` creates temporary probe namespaces, PVCs, Pods, Services,
  and policy objects and requires explicit cluster write authorization).

## Pinned v1 version matrix

| Component | Pinned v1 version / setting |
| --- | --- |
| AKS Kubernetes | `1.37` with `autoUpgradeProfile.upgradeChannel: none` (upgrade manually only after verifying the target Kubernetes patch exists in the installed Unbounded release bootstrap artifacts; Unbounded `v0.27.0` ends at `1.37.1`, `v0.30.0` covers `1.37.3`) |
| AKS network settings | `networkPlugin: none`, `localDNSProfile.mode: Disabled` on all AKS pools |
| AKS managed Istio | `asm-1-31` (`asm-1-30+`), explicit `proxyRedirectionMechanism: InitContainers` (never `CNIChaining`), `externalTrafficPolicy: Local` on `svc/aks-istio-ingressgateway-external` |
| AKS Flex Node agent | `AKSFlexNode v0.4.0` |
| Unbounded-Net | `v0.27.0` or `v0.30.0` (`kubectl-unbounded` matching operator release; `node.manageSameSitePodRoutes: true` in `cm/unbounded-net-config`; `Site.spec.tunnelProtocol: WireGuard`; `>= 2` public-IP `extgw1` User-pool gateway nodes; `healthCheckSettings` with `enabled: true`, `transmitInterval: 1s`, `receiveInterval: 1s` and `detectMultiplier: 3` on the assignments, gateway pools and peerings) |
| Cilium | `1.20.5` (`ipam.mode: kubernetes`, `routingMode: native`, `ipv4NativeRoutingCIDR: "10.83.0.0/16"`, `enableIPv4Masquerade: false`, `devices: ["eth+", "en+", "bond+"]`, `kubeProxyReplacement: false`, `socketLB.enabled: false`, `encryption.enabled: false`, `MTU: 1420`) |
| NFS CSI driver | `csi-driver-nfs v4.11.0` (`nfs.csi.k8s.io`, NFSv4.1) |
| Flex host kernel / iptables | Linux `7.0+` with `wireguard`, `xt_owner`, `iptable_nat`, `xt_REDIRECT`, and `NET_ADMIN`-only `iptables-nft` |

## Customer prerequisites and firewall matrix

1. **Disjoint CIDRs across all five networks:** Ensure zero overlap across
   `aksNodeCIDRs`, `flexNodeCIDRs` (every site), `podCIDRs`, `serviceCIDRs`, and
   `managementCIDRs`. Use one Unbounded `Site` per L3-isolated Flex site or
   region.
2. **Lock AKS `autoUpgradeChannel: none`:** Coordinate manual AKS patch upgrades
   with the installed Unbounded release's `bootstrap-artifacts-k8s-v*.tar.gz` so
   AKS never drifts ahead of Flex bootstrap artifacts.
3. **At least 2 public-IP AKS gateway nodes (`extgw1`) in a dedicated `User` pool, plus untainted trusted AKS capacity:**
   Keep `extgw1` on a dedicated `User` node pool (`--enable-node-public-ip`,
   `--allowed-host-ports 51820-51899/udp`,
   `--labels net.unbounded-cloud.io/gateway=aks-public`) separate from `system`,
   **and ensure enough trusted AKS hosts remain schedulable after `GatewayPool`
   tainting (`>= 2` eligible untainted trusted AKS hosts for Unbounded `v0.30.0`,
   whose two stock `unbounded-operator` replicas bind the same `hostNetwork`
   ports and cannot share one node; `>= 1` host for the `v0.27.0` singleton)** —
   either keep the AKS `System` pool untainted (do **not** set
   `CriticalAddonsOnly=true:NoSchedule`) or run a separate untainted trusted AKS
   `User` node pool alongside `extgw1`. Unbounded adds
   `net.unbounded-cloud.io/gateway-node=true:NoSchedule` to AKS gateways.
   Flex gateways use the value `flex-gw`. Workers have a pool-specific
   `cetirun.microsoft.com/flex` `NoSchedule` taint. Unbounded's
   control-plane Deployments (`unbounded-operator`, `unbounded-net-controller`,
   `machina-controller`) tolerate none of those taints: if `system` carries
   `CriticalAddonsOnly`, `extgw1` is the only AKS `User` pool, and Flex nodes are
   tainted, an initially running `unbounded-operator` Pod on `extgw1` survives
   gateway tainting (`NoSchedule`), but its replacement (or `v0.30.0`'s second
   host-network replica) stays `Pending`, stalling rollouts or reconciliation.
4. **Dedicated Flex gateway nodes outside worker pools:** When `csi-nfs-controller`
   routes to an external Flex-LAN NFS server via `flex-gw-*` (`type: Internal`,
   `routedCidrs`), dedicate separate Flex gateway host(s) outside every Agent
   worker pool:
   - Register each Flex gateway host with the `net.unbounded-cloud.io/gateway-node=flex-gw:NoSchedule`
     taint already set. Do not use the value `true`: Unbounded removes it from a
     host without the gateway label. Verify the taint, and apply the `NodeRestriction`-protected
     gateway selector label `node-restriction.kubernetes.io/unbounded-gateway-pool=flex-gw-site-a`
     (or `flex-gw-site-b`) as cluster administrator so `GatewayPool/flex-gw-*` has
     non-empty membership and Flex worker kubelets cannot self-label into it. Never
     apply `node-restriction.kubernetes.io/cetirun-pool` to a gateway node.
   - Pair `routedCidrs` with matching `Site.spec.localCidrs` so traffic exits the
     LAN NIC rather than looping into `unbounded0`, and replace any direct
     `flex-site -> extgw1` `SiteGatewayPoolAssignment` with `flex-site -> flex-gw-*`
     (`tunnelProtocol: WireGuard`) plus `GatewayPoolPeering` to `extgw1`.
   - With Unbounded `node.manageSameSitePodRoutes: true` and Cilium
     `routingMode: native` (no `cilium_vxlan` interface), `flex-gw-*` routes
     replies from `<NFS_IP>/32` to `<AKS_POD_CIDR>` directly over `unbounded0`
     with no `flex-gw-*` policy-route workaround needed. Note upstream
     multi-gateway `routedCidrs` return-path symmetry tracking in
     [`Azure/unbounded#1308`](https://github.com/Azure/unbounded/issues/1308)
     (alongside [`Azure/unbounded#930`](https://github.com/Azure/unbounded/pull/930)).
     Flex workers mount HOME over the local LAN. Test `CreateVolume` and
     [HOME reclamation](../../../site/content/en/docs/operations/aks-flex-operations.md#verify-nfs-home-reclamation)
     separately through the gateways. `DeleteVolume` does not inherit `StorageClass` mount options.
   - Verify `GatewayPool` active/standby failover (`>= 2` `extgw1` nodes and any
     standby `flex-gw-*` nodes) and independent Unbounded/Cilium component
     restarts as separate operational prerequisites from single-gateway
     tunnel-interruption recovery.
5. **Preserve client source IP on the Istio ingress Service:** Set
   `spec.externalTrafficPolicy: Local` on `svc/aks-istio-ingressgateway-external`
   in `aks-istio-ingress` so cross-node requests are not SNATed to a `cilium_host`
   IP inside `trustedProxyCIDRs` (which would fail OpenClaw Agent UI proxy
   attribution with `403 proxy_attribution_required`).
6. **Allow required network paths (including site-local internal WireGuard hops and return traffic):**

   | Path | Protocol / port | Purpose |
   | --- | --- | --- |
   | Flex nodes -> AKS API server | `TCP 443` | Kubelet, Unbounded, Cilium, and CSI API communication |
   | All AKS nodes (`system`, Kata, `User`, and `extgw1`) <-> all AKS nodes **internal VNet IPs** (bidirectional intra-site mesh + `extgw1` <-> `extgw1` same-pool gateway links) | `UDP 51820-51899` (configured node WireGuard mesh port, default `51820`, plus `extgw1` same-pool gateway-to-gateway port) | Direct intra-site Unbounded WireGuard Pod-to-Pod mesh (`node.manageSameSitePodRoutes: true`) and same-pool `extgw1` gateway-to-gateway WireGuard links |
   | All same-site Flex nodes (workers and `flex-gw-*`) <-> same-site Flex nodes **internal LAN IPs** (bidirectional intra-site mesh + `flex-gw-*` <-> `flex-gw-*` same-pool gateway links) | `UDP 51820-51899` (configured node WireGuard mesh port, default `51820`, plus `flex-gw-*` same-pool gateway-to-gateway port) | Direct intra-site Unbounded WireGuard Pod-to-Pod mesh (`node.manageSameSitePodRoutes: true`) and same-pool `flex-gw-*` gateway-to-gateway WireGuard links |
   | Ordinary AKS nodes <-> AKS `extgw1` **internal VNet IPs** (bidirectional / return traffic) | `UDP 51820-51899` (each `extgw1` member's advertised `gatewayWireguardPort`) | First-hop site-local Unbounded WireGuard gateway transit between AKS nodes and `extgw1` members |
   | Flex worker nodes <-> site `flex-gw-*` **internal LAN IPs** (bidirectional / return traffic) | `UDP 51820-51899` (each `flex-gw-*` member's advertised `gatewayWireguardPort`) | First-hop site-local Unbounded WireGuard gateway transit between Flex workers and their site's `flex-gw-*` members |
   | Site `flex-gw-*` (or Flex nodes when assigned directly to `extgw1`) <-> AKS `extgw1` **public IPs** (outbound + return traffic) | `UDP 51820-51899` (each `extgw1` member's advertised `gatewayWireguardPort`) | Cross-site Unbounded WireGuard peering / site-to-gateway tunnels from NAT-isolated Flex sites |
   | Inside Unbounded WireGuard tunnels (tunnel-internal health endpoints for enabled node-to-gateway, same-site mesh, and gateway peering checks, bidirectional / return traffic) | `UDP 9997` (default `node.healthCheckPort` and `healthCheckSettings` port, or configured value; no public ingress rule required) | Unbounded node-to-gateway (`SiteGatewayPoolAssignment`), same-site mesh (`manageSameSitePodRoutes`), and `GatewayPool` / `GatewayPoolPeering` tunnel health probes and replies |
   | Inside Unbounded WireGuard tunnels (AKS <-> Flex platform/node control) | `TCP 4240`, `TCP 10250`, `ICMP` | `cilium-health`, `konnectivity-agent` kubelet callbacks, PMTUD (native-routed inside Unbounded WireGuard without VXLAN encapsulation) |
   | Inside Unbounded WireGuard tunnels (approved Pod-to-Pod workload paths, with return replies scoped to registered `platform.json` peers) | `UDP/TCP 53` (Flex Pods -> CoreDNS), `TCP 4000` or registered AI Gateway port (Flex Pods -> AI Gateway), `TCP 18789, 7681, 8642, 9120` (+ `6080` if desktop enabled) (authenticated Istio ingress -> Flex Agent Pods) | Native-routed Agent DNS resolution, AI Gateway model calls, and authenticated ingress reverse-proxy traffic across sites |
   | Inside Unbounded WireGuard tunnels (Flex `cetirun-adx-mon-collector` Pods -> AKS `cetirun-adx-mon-ingestor` Service / selected backend Pod, with return traffic scoped to those collector and ingestor peers) | `TCP 9090` | Native-routed TLS WAL segment uploads from Flex collectors to the ADX-Mon ingestor when `cetirun-observability` is installed |
   | Inside Unbounded WireGuard tunnel (approved AKS `csi-nfs-controller` sources -> intended pool export via `flex-gw-*` `routedCidrs`) | `TCP 2049` | Pre-SNAT controller `CreateVolume` / `DeleteVolume` transit to that pool's NFS export (keep each export ACL scoped strictly to its own pool) |
   | Dedicated `flex-gw-*` LAN IPs -> site NFS server | `TCP 2049` | `UNBOUNDED-MASQUERADE` translated controller mounts on the site LAN |
   | Flex worker nodes -> site NFS server | `TCP 2049` | Local-LAN `csi-nfs-node` HOME mounts |

Enroll non-Azure Flex hosts with Azure Arc managed identity or a root-owned
(`0600`) Service Principal certificate file. **Register every Flex worker and
gateway node with its `NoSchedule` taint already set at join time** (for example
via `--node-taints cetirun.microsoft.com/flex=flex-site-a:NoSchedule` on the
`FlexNodes` pool or kubelet `--register-with-taints`) so ordinary pending Pods
cannot bind before tainting. Verify the `NoSchedule` taint on each joined Node
before adding its `node-restriction.kubernetes.io/` label as cluster
administrator:

```bash
# Verify NoSchedule taints are already present before labeling:
kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
  get node <flex-worker-node> <flex-gateway-node> \
  -o custom-columns='NAME:.metadata.name,TAINTS:.spec.taints'

# Dedicated Flex gateway nodes (repeat for each site, e.g. flex-gw-site-a and flex-gw-site-b):
# apply positive GatewayPool selector ONLY (never cetirun-pool), then verify membership:
kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
  label node <flex-gateway-site-a-node> \
  node-restriction.kubernetes.io/unbounded-gateway-pool=flex-gw-site-a
kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
  label node <flex-gateway-site-b-node> \
  node-restriction.kubernetes.io/unbounded-gateway-pool=flex-gw-site-b
kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
  get nodes -l node-restriction.kubernetes.io/unbounded-gateway-pool -L node-restriction.kubernetes.io/unbounded-gateway-pool

# Flex worker node: pool eligibility label ONLY (after verifying cetirun.microsoft.com/flex NoSchedule taint):
kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
  label node <flex-worker-node> \
  node-restriction.kubernetes.io/cetirun-pool=flex-site-a
```

## Install order: Unbounded-Net -> Cilium 1.20.5 -> csi-driver-nfs v4.11.0

1. **Install Unbounded-Net first** using a temporary single-context kubeconfig
   isolated to `$TARGET_CONTEXT` (`kubectl-unbounded` reads `current-context` and
   does not accept `--context`), apply customized
   [`unbounded-net.yaml`](unbounded-net.yaml), enable
   `node.manageSameSitePodRoutes: true` in `unbounded-system/unbounded-net-config`
   (re-verify this setting after any `kubectl-unbounded` upgrade), and verify
   Unbounded control-plane rollouts on untainted AKS capacity, `GatewayPool.status`
   membership (`extgw1` `>= 2` registered members and each `flex-gw-*` `>= 1`
   registered member), and `Node.spec.podCIDR` allocation on every node before
   installing Cilium (fresh `networkPlugin: none` nodes remain `NotReady` with
   `manageCniPlugin: false` until Cilium installs its CNI configuration in step 2):

   ```bash
   (
     set -euo pipefail
     TMP_UNBOUNDED_KUBECONFIG="$(mktemp)"
     [[ -n "$TMP_UNBOUNDED_KUBECONFIG" && -f "$TMP_UNBOUNDED_KUBECONFIG" ]]
     trap 'rm -f "$TMP_UNBOUNDED_KUBECONFIG"' EXIT
     chmod 0600 "$TMP_UNBOUNDED_KUBECONFIG"
     kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
       config view --minify --flatten > "$TMP_UNBOUNDED_KUBECONFIG"
     [[ -s "$TMP_UNBOUNDED_KUBECONFIG" ]]
     [[ "$(kubectl --kubeconfig "$TMP_UNBOUNDED_KUBECONFIG" config current-context)" == "$TARGET_CONTEXT" ]]
     KUBECONFIG="$TMP_UNBOUNDED_KUBECONFIG" kubectl-unbounded install --timeout 5m

     kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
       apply -f examples/native-sandbox/aks-flex/unbounded-net.yaml

     # Wait for unbounded-operator to reconcile Sites and create cm/unbounded-net-config:
     CM_READY=false
     for _ in $(seq 1 60); do
       if kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
         -n unbounded-system get cm unbounded-net-config >/dev/null 2>&1; then
         CM_READY=true
         break
       fi
       sleep 3
     done
     [[ "$CM_READY" == "true" ]]

     # Enable intra-site PodCIDR tunneling on the parsed node.manageSameSitePodRoutes
     # field (requires PyYAML / python3-yaml), verify the stored YAML field, and
     # wait for node-agent rollout before installing Cilium:
     kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
       -n unbounded-system get cm unbounded-net-config -o json \
       | python3 -c '
   import json, sys, yaml
   cm = json.load(sys.stdin)
   doc = yaml.safe_load(cm["data"]["config.yaml"]) or {}
   assert isinstance(doc, dict), "config.yaml root must be a mapping"
   node_cfg = doc.setdefault("node", {})
   assert isinstance(node_cfg, dict), "config.yaml node section must be a mapping"
   node_cfg["manageSameSitePodRoutes"] = True
   cm["data"]["config.yaml"] = yaml.safe_dump(doc, sort_keys=False)
   json.dump(cm, sys.stdout)
   ' | kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" apply -f -

     kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
       -n unbounded-system get cm unbounded-net-config -o jsonpath='{.data.config\.yaml}' \
       | python3 -c '
   import sys, yaml
   doc = yaml.safe_load(sys.stdin) or {}
   assert isinstance(doc, dict) and isinstance(doc.get("node"), dict)
   assert doc["node"].get("manageSameSitePodRoutes") is True, "node.manageSameSitePodRoutes is not true"
   '

     kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
       -n unbounded-system rollout restart ds/unbounded-net-node
     kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
       -n unbounded-system rollout status deploy/unbounded-operator --timeout=5m
     kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
       -n unbounded-system rollout status deploy/unbounded-net-controller --timeout=5m
     kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
       -n unbounded-system rollout status ds/unbounded-net-node --timeout=5m
     kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
       get sites,gatewaypools,sitegatewaypoolassignments,gatewaypoolpeerings -o wide
     kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
       get nodes -o custom-columns='NAME:.metadata.name,POD_CIDR:.spec.podCIDR'
   )
   ```

   Verify the [first usable IPv4 address](../../../site/content/en/docs/operations/aks-flex-operations.md#check-reserved-host-addresses)
   of each node's Pod range on its `unbounded0` interface before installing Cilium.

2. **Install Cilium `1.20.5` second** with customized
   [`cilium-values.yaml`](cilium-values.yaml) (`routingMode: native` with
   `ipv4NativeRoutingCIDR` matching your cluster Pod CIDR supernet,
   `enableIPv4Masquerade: false`, `devices: ["eth+", "en+", "bond+"]` preserving
   `unbounded_encap` on `unbounded0` with zero `cilium_vxlan` interface,
   `MTU: 1420`, and `operator.tolerations` retaining `not-ready` /
   `agent-not-ready` so CRD bootstrap succeeds on `networkPlugin: none`), then
   verify all AKS and Flex nodes reach `Ready` alongside `unbounded-net-node` and
   Flex `unbounded-net-kube-proxy-*` Pods:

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

   kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
     wait --for=condition=Ready nodes --all --timeout=5m
   kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
     -n unbounded-system rollout status ds/unbounded-net-node --timeout=5m
   ```

   Unbounded-Net uses the first address of each node's Pod range on `unbounded0`, and
   Cilium's Kubernetes IPAM does not exclude it. The `reserve-unbounded-address` init
   container makes Cilium keep this address, so that no Pod can get it.
   [Check router addresses, Pod addresses and local host identities](../../../site/content/en/docs/operations/aks-flex-operations.md#check-reserved-host-addresses)
   on every node, including AKS system nodes. Repeat for new and existing nodes
   during replacement, before a manual drain and after Pods move.
   Stop on a conflict or missing evidence.

3. **Install `csi-driver-nfs v4.11.0`, per-pool `StorageClass` manifests, and multi-pool `RuntimeClass` manifests** with
   [`csi-driver-nfs-values.yaml`](csi-driver-nfs-values.yaml), customized
   [`nfs-storageclasses.yaml`](nfs-storageclasses.yaml), and
   [`runtimeclasses.yaml`](runtimeclasses.yaml).
   The two controller Pods need separate AKS system nodes. Both use the
   host network and listen on `localhost:29652`. With only one eligible
   system node, the second Pod stays `Pending`.

   ```bash
   helm upgrade --install csi-driver-nfs csi-driver-nfs/csi-driver-nfs \
     --version 4.11.0 \
     --namespace kube-system \
     --kubeconfig "$TARGET_KUBECONFIG" --kube-context "$TARGET_CONTEXT" \
     -f examples/native-sandbox/aks-flex/csi-driver-nfs-values.yaml \
     --wait --timeout 5m

   kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
     -n kube-system rollout status deployment/csi-nfs-controller --timeout=5m
   kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
     -n kube-system get pods -l app=csi-nfs-controller -o wide
   ```

   Verify that both controller Pods are `Ready` on different system nodes before you create the classes.

   ```bash
   kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
     apply -f examples/native-sandbox/aks-flex/nfs-storageclasses.yaml
   kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
     apply -f examples/native-sandbox/aks-flex/runtimeclasses.yaml
   ```

### NFS export ACLs (`nfs-exports.example`), `routedCidrs` + `localCidrs`, and `no_root_squash`

`csi-driver-nfs v4.11.0` uses `fsGroupPolicy: File`, where `csi-nfs-controller`
creates volume directories as root and kubelet applies `fsGroup` via `chown` as
root. Pool exports therefore require `no_root_squash` (see
[`nfs-exports.example`](nfs-exports.example)):

- Keep `csi-nfs-controller` strictly on trusted AKS system nodes (never on
  shared-kernel Flex workers or Flex gateway nodes).
- Pair every external Flex-LAN NFS server `/32` in the dedicated `flex-gw-*`
  `Internal` `GatewayPool` `spec.routedCidrs` with matching `Site.spec.localCidrs`
  (omitting `localCidrs` loops NFS packets back into `unbounded0`), and keep
  `flex-gw-*` nodes outside all Agent worker pools.
- Provision one dedicated NFSv4.1 export and `StorageClass`
  (`reclaimPolicy: Delete`, `onDelete: "delete"`, `subDir: "${pv.metadata.name}"`,
  `nfsvers=4.1,hard,timeo=600,retrans=2`) per Flex pool whose IP ACL allows
  **only** that pool's Flex worker node IPs **plus** that site's dedicated
  `flex-gw-*` LAN IPs (`UNBOUNDED-MASQUERADE` preserves privileged source ports
  `< 1024`, so standard Linux `secure` exports work without `insecure` as long
  as `noresvport` is not set and the NFS IP is not in `nonMasqueradeCIDRs`).
  Never include another Flex pool's worker IPs or share one export directory
  across pools.
- Keep `sync` and use a **dedicated data disk with host caching `None`**.
  In [the NFS tests](https://github.com/Azure/cetirun/issues/814), commits took
  2–3 ms on Premium SSD v2 with `--caching None` and 17–19 ms on the cached OS disk.
  Slow storage delays both initialization and gateway startup.
  The gateway startup probe does not include `init-home-data` or `doctor`.
- Ubuntu 24.04 `nfs-kernel-server` defaults to `manage-gids=y`; custom test Pods
  mounting an export should set `runAsGroup: 1024` alongside `runAsUser: 1024`
  and `fsGroup: 1024` (matching CetiRun Agent containers).
- `csi-driver-nfs` does not enforce `Sandbox.spec.storage.home.size` and reports
  whole-export capacity in `kubelet_volume_stats_*`.
- For a Hermes Sandbox on `nfs.csi.k8s.io`, use an Operator, Agent chart and
  image with NFS support. The Operator selects `database.journal_mode: delete`.
  Do not remove SQLite recovery files (`-journal`, `-wal` or `-shm`) to force a start.
- Stock `UNBOUNDED-MASQUERADE` applies on each gateway host's default IPv4
  interface: ensure every eligible `flex-gw-*` member (including any standby)
  routes the pool's NFS export out that masqueraded interface, or configure
  equivalent scoped SNAT on a separate storage NIC so the export ACL stays
  narrow to the pool's worker IPs and dedicated `flex-gw-*` IPs.

### Check NFS capacity before restarts

The OpenClaw images of CetiRun 0.2.4 and earlier contain the ACPX plugin. Allow
about 4 GB for each running Agent with such an image in addition to user data.
The gateway writes plugin captures at every start. If shutdown interrupts
cleanup, the old captures can overlap with the new ones. Allow space for
both. Repeated restarts can leave more copies. Check free space once per
export, not once per PVC. With later images, OpenClaw copies only the small
CetiRun plugins for session logs and Memory, and the plugins that the Agent
owner installs. Allow space for five copies of each of these plugins.

Check both server and disk throughput before a platform upgrade.
In [a six-Pod test](https://github.com/Azure/cetirun/issues/814#issuecomment-7933598996),
the disk reached its 125 MB/s limit for 7–10 minutes. All six gateways
passed their startup probes. This result is not a limit on Agent count.

A platform upgrade can restart many Agents without changing their pinned
Agent charts. Charts with `openclaw-doctor.sh` can skip `doctor` when the
inputs match the last successful run. This does not skip the gateway's writes.
Create Agents and [upgrade their charts](../../../site/content/en/docs/operations/agent-lifecycle.md#pin-and-update-a-chart)
in batches. Wait for each batch to become ready before starting the next.

### Check the pool before starting Agents

The deployment [storage checks](../../../site/content/en/docs/operations/troubleshooting.md#preflight-messages)
do not mount a volume. A ready NFS DaemonSet replica does not prove that each
eligible worker has registered the driver.

After you create the example Sandbox, check its current `Ready` condition.
Replace `flex-site-a` with your Sandbox name.

```bash
kubectl --kubeconfig "$TARGET_KUBECONFIG" --context "$TARGET_CONTEXT" \
  get sandboxes.cetirun.microsoft.com flex-site-a \
  -o jsonpath='{.metadata.generation}{"\n"}{range .status.conditions[?(@.type=="Ready")]}{.observedGeneration}{" "}{.status}{" "}{.reason}{"\n"}{end}'
```

Wait for matching generations and `True`. If the condition is missing or
out of date, check the Operator.

- For `False` with `RuntimeUnavailable`, first check the registration in
  `platform.json` for the pool in `Sandbox.spec.pool`.
  [The example](platform-v2.json.example) sets
  `pools.flex-site-a.registration.Available` to `false`.
  The Portal omits disabled pools from the choices for a new Sandbox.
- For `Unknown` with `PrerequisitesUnavailable`, check all RuntimeClass and
  StorageClass pins in `platform.json`, including those for other pools.

Use the [pool diagnostics](../../../site/content/en/docs/operations/portal-administration.md#check-a-named-pool)
to investigate pool warnings.
Still verify the mount and policy on the intended workers.

## Observability (`cetirun-observability` values overlay and `AlertRule`)

- **Metrics and Flex kubelet scraping:** `cetirun-observability` already keeps
  the five Cilium health metrics in its default `metrics.keep` list and scrapes
  kubelets via `https://$(HOSTIP):10250` so NAT-isolated Flex nodes whose
  hostnames do not resolve in CoreDNS still report container, volume, and
  filesystem metrics. Do not override `metrics.keep` with a copied list. If the
  site filters inner-tunnel traffic, allow `TCP 9090` from Flex
  `cetirun-adx-mon-collector` Pods to the AKS `cetirun-adx-mon-ingestor` Service
  (or its selected backend Pod), with return traffic scoped to those collector
  and ingestor peers, so collectors can upload TLS WAL segments before their
  local buffers fill.
- **Platform log routing (`observability-values-overlay.yaml`):** Pass
  [`observability-values-overlay.yaml`](observability-values-overlay.yaml) to
  `cetirun-observability`. It adds `unbounded-system` to
  `logs.platformNamespaces` (repeating the chart's default platform namespaces so
  they are not dropped; do **not** place Unbounded Pods in `logs.platformPods`
  because their labels are under `app.kubernetes.io/` only) and keeps
  `logs.platformPods` strictly for `kube-system` Cilium and `csi-driver-nfs` Pods.
- **Unbounded and Cilium `AlertRule` (`observability-alert-rule.yaml`):** First
  enable the ADX-Mon alerter and configure its alert receiver in
  `cetirun-observability` (`alerter.endpoint` and `alerter.clientId` with Kusto
  `Viewer` permissions on `CetiRunLogs` and `CetiRunMetrics`, and verify
  `deploy/cetirun-adx-mon-alerter` is running; see
  [`site/content/en/docs/operations/observability.md`](../../../site/content/en/docs/operations/observability.md)
  and
  [`app/cetirun-observability/chart/values.yaml`](../../../app/cetirun-observability/chart/values.yaml)).
  On a collection-only install (`alerter.endpoint: ""`), Kubernetes accepts the
  `AlertRule` object, but no evaluator runs and `spec.destination` neither starts
  the alerter nor configures a receiver. Once the alerter is active, apply
  [`observability-alert-rule.yaml`](observability-alert-rule.yaml) after
  replacing `targetCluster`, `gatewayNodePrefix`, `namespace`, and `destination`.
  It alerts on cross-tunnel `CiliumUnreachableNodes`, `CiliumControllersFailing`,
  unavailable `kube-system/cilium` or `unbounded-system` DaemonSets/Deployments,
  unhealthy node conditions, and `< 2` (including `0`) `Ready` nodes matching
  `gatewayNodePrefix` using existing `CetiRunMetrics` tables (pair this gateway
  node-readiness signal with `GatewayPool.status` membership checks via
  `kubectl get gatewaypools` or `scripts/flex-cilium.py status`).

## Verification workflow (`scripts/flex-cilium.py`)

`probe-environment` and `status` are strictly read-only, whereas
`verify-governance` creates temporary probe namespaces, PVCs, Pods, Services,
and policy objects (requiring cluster write permissions) before cleaning them up:

1. **Stage 1 read-only preflight (`probe-environment`) and ongoing drift status (`status`):**

   Use fresh [measurements](../../../site/content/en/docs/operations/aks-flex-operations.md#collect-the-measurements).
   Both commands list `ciliumnodes.cilium.io` and Pods across all namespaces.
   With `--snapshot-file`, include `podAddresses` on every node, for example
   `[{"namespace":"example","pod":"worker","ip":"192.0.2.130"}]`.
   Use `[]` only when the node has no active Pod IPv4 addresses outside the host network.
   Also include `routerAddresses`, the `CiliumInternalIP` addresses of the node's
   `CiliumNode`, for example `["192.0.2.129"]`.

   ```bash
   python3 -B scripts/flex-cilium.py probe-environment \
     --subscription "$SUBSCRIPTION_ID" \
     --cluster-id "$CLUSTER_RESOURCE_ID" \
     --kubeconfig "$TARGET_KUBECONFIG" \
     --context "$TARGET_CONTEXT" \
     --cluster-uid "$CLUSTER_UID" \
     --measurements-file "$MEASUREMENTS_JSON"

   python3 -B scripts/flex-cilium.py status \
     --subscription "$SUBSCRIPTION_ID" \
     --cluster-id "$CLUSTER_RESOURCE_ID" \
     --kubeconfig "$TARGET_KUBECONFIG" \
     --context "$TARGET_CONTEXT" \
     --cluster-uid "$CLUSTER_UID" \
     --measurements-file "$MEASUREMENTS_JSON"
   ```

   If measured, include `cilium.unreachableHealthEndpoints` for `status`. If omitted, the report
   shows `null` (unobserved) and preserves the exit code from the other checks.
   Check [gateway health endpoints](../../../site/content/en/docs/operations/aks-flex-operations.md#diagnose-cilium-health-endpoint-timeouts)
   and Agent requests separately.

2. **Stage 2 active governance verification (`verify-governance`) and `registration-draft`:**
   Use `--recovery-evidence-file` to report recovery after an interrupted
   large transfer across the tunnel. Include the results of `GatewayPool`
   failover and separate restarts of Unbounded-Net and Cilium.

   ```bash
   python3 -B scripts/flex-cilium.py verify-governance \
     --subscription "$SUBSCRIPTION_ID" \
     --cluster-id "$CLUSTER_RESOURCE_ID" \
     --kubeconfig "$TARGET_KUBECONFIG" \
     --context "$TARGET_CONTEXT" \
     --cluster-uid "$CLUSTER_UID" \
     --runtime-class flex-site-a \
     --storage-class flex-nfs-site-a \
     --probe-image "$DIGEST_PINNED_PROBE_IMAGE" \
     --recovery-evidence-file "$RECOVERY_EVIDENCE_JSON" \
     --isolation-evidence-file "$ISOLATION_EVIDENCE_JSON"
   ```

   `registration-draft` leaves `registration.Available` set to `false`.
   After you verify the controls and the cluster pins, set
   `registration.Available: true` only for the approved pool.
   Keep `platform.adapter.qualified: false`. The Operator rejects `true`
   for the `native-single-start` profile.

## Rolling upgrade order (`platform.json` v1 -> v2) and Kata-less clusters

- **Upgrade readers before writing v2:** Upgrade Operator, all Sandbox admission
  replicas, and Portal to v2-capable releases before applying a `version: "v2"`
  `platform.json` ConfigMap (modeled on [`platform-v2.json.example`](platform-v2.json.example))
  or `Sandbox.spec.pool` manifests ([`sandbox-and-team.yaml`](sandbox-and-team.yaml)).
- **Kata-less Flex-only clusters:** Before the first `make deploy`, set
  `cetirun-operator.cetiadmin.enabled: false`, set
  `cetirun-portal.features.standardRuntimeEnabled: false` so Portal Agent creation
  requires a Sandbox Team, and omit the top-level `sharedSkills` block when Blob
  NFS is not used.

## Files in this directory

| File | Purpose |
| --- | --- |
| [`unbounded-net.yaml`](unbounded-net.yaml) | Pinned Unbounded-Net `Site` (`tunnelProtocol: WireGuard`), `GatewayPool` (`extgw1` + `flex-gw-*`), `SiteGatewayPoolAssignment`, and `GatewayPoolPeering` manifests |
| [`cilium-values.yaml`](cilium-values.yaml) | Pinned Cilium `1.20.5` values (`ipam.mode: kubernetes`, `routingMode: native`, `ipv4NativeRoutingCIDR`, `enableIPv4Masquerade: false`, `devices` list, `kubeProxyReplacement: false`, `socketLB.enabled: false`, `MTU: 1420`, `extraInitContainers` that reserve the `unbounded0` address, bootstrap `operator.tolerations`) |
| [`csi-driver-nfs-values.yaml`](csi-driver-nfs-values.yaml) | Pinned `csi-driver-nfs v4.11.0` values (controller on AKS system pool, node tolerating Flex taints) |
| [`nfs-storageclasses.yaml`](nfs-storageclasses.yaml) | Per-pool `nfs.csi.k8s.io` `StorageClass` manifests (`Delete`, `onDelete: delete`, `${pv.metadata.name}`, `nfsvers=4.1`) |
| [`nfs-exports.example`](nfs-exports.example) | Per-pool `/etc/exports` ACL template (pool worker IPs + dedicated `flex-gw-*` LAN IPs, standard `secure` ports) |
| [`runtimeclasses.yaml`](runtimeclasses.yaml) | Multi-pool `RuntimeClass` examples with `node-restriction.kubernetes.io/` selectors and `operator: Equal` tolerations |
| [`platform-v2.json.example`](platform-v2.json.example) | Multi-pool `platform.json` v2 example with synthetic placeholder pins and `Available: false` |
| [`sandbox-and-team.yaml`](sandbox-and-team.yaml) | `Sandbox` (`type: container`, `pool: flex-site-a`), `AgentPolicy`, and `Team` (empty skills) |
| [`observability-values-overlay.yaml`](observability-values-overlay.yaml) | `cetirun-observability` Helm values overlay (`unbounded-system` in `logs.platformNamespaces` + Cilium/CSI in `logs.platformPods`) |
| [`observability-alert-rule.yaml`](observability-alert-rule.yaml) | Companion ADX-Mon `AlertRule` for Unbounded-Net gateway/workload health and Cilium cross-tunnel readiness |
