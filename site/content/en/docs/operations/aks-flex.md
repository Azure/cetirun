---
title: "Flex node installation on AKS"
description: "Create a cluster, attach a Linux site and run a first Agent on an AKS Flex worker."
weight: 11
legacyAnchors:
  5-configure-home-on-nfs: configure-home-on-nfs
  7-register-the-pool: register-the-pool
  8-check-the-first-agent: check-the-first-agent
---

AKS runs CetiRun and the network controllers. At the remote site, Flex workers
run Container Sandboxes and mount HOME from a local NFS server.
Deploy the services first. Register their live addresses, then deploy again to enable Sandbox execution.
This example uses one site and no Kata nodes.

> **Warning:** Agents on one worker share its kernel. A host compromise can expose their credentials.
> Any signed-in Portal user can select any Team. Use one trust domain for all Portal users.

Pool labels control placement. If users need separate access, restrict creation to the
Kubernetes API with admission controls for Team assignment. Review [Roles](../security/_index.md#roles).

## 1. Select the target and versions

Use a **new** cluster. Read [Permissions and quota](../getting-started/platform.md#permissions-and-quota)
and [Select the Azure target](infrastructure.md#select-the-azure-target).
Start in the CetiRun repository. Install the
[deployment tools](../getting-started/platform.md#tools) and verify release checksums.

Use one Bash session. Stop at the first error. Run host commands only on the designated host.

```bash
set -euo pipefail
umask 077
export WORK=/absolute/private/flex RESOURCE_GROUP=example-rg LOCATION="<region>" AKS=example-aks
mkdir -m 700 "$WORK"
export KUBECONFIG="$WORK/kubeconfig" PARAM_FILE="$WORK/cluster.bicepparam"
export DEPLOY_CONFIG="$WORK/environment.yaml" DEPLOYMENT_NAME=flex-cluster
cp examples/native-sandbox/aks-flex/* "$WORK/"
cp app/cetirun-platform/ci/deployment-example.yaml "$DEPLOY_CONFIG"
sub=(--subscription "$AZURE_SUBSCRIPTION_ID")
rg=("${sub[@]}" -g "$RESOURCE_GROUP")
aks=("${rg[@]}" -n "$AKS")
ISTIO_REVISION=asm-1-31
az aks get-versions "${sub[@]}" -l "$LOCATION" -o table
az aks mesh get-revisions "${sub[@]}" -l "$LOCATION" -o table
```

| Check before creation | Required result |
| --- | --- |
| AKS | Select a regional 1.37 patch with a matching `bootstrap-artifacts-k8s-v<patch>.tar.gz` in [Unbounded v0.30.0](https://github.com/Azure/unbounded/releases/tag/v0.30.0). Use the same `kubectl-unbounded` version. |
| Capacity | Two untainted `Standard_D8s_v6` system nodes and two `Standard_D4ds_v6` public nodes for `extgw1`. Allow for growth and public IPs. |
| Istio | `flex-cilium.py status` requires `asm-1-31`. If the region does not list `$ISTIO_REVISION` for the selected AKS version, select another region. |
| Subscription | [Register the features](aks-flex-operations.md#register-the-features). Check the [ADX SKU](infrastructure.md#azure-data-explorer). |
| Remote site | Use separate workers and dedicated Flex gateways. Keep the NFS server outside Kubernetes. |
| High availability | Use at least two gateways per site. With two gateways on each side, new connections from the AKS CSI controller to NFS can time out. Test the [NFS routes](aks-flex-operations.md#nfs-routes). |
| Routing | Reserve disjoint node, Pod, Service and management ranges. Allow the [network paths](aks-flex-operations.md#network-paths) and replies. |

## 2. Create AKS and Azure Data Explorer

`aksFlex = true` selects `networkPlugin: none`, disables LocalDNS and stops automatic upgrades.
The customer or CNI provider maintains Unbounded-Net and Cilium. AKS Flex nodes and Unbounded-Net are preview features.

> **Warning:** The initial template disables managed Istio. After you enable Istio, use the
> [upgrade procedure](aks-flex-operations.md#upgrade-aks-and-the-network). Do not reapply the initial template.

Select a patch and an ADX region with capacity for your SKU.
For production, also set `adxSkuTier` and `adxSkuCapacity`.
The last command compiles the file offline.

```bash
export K8S_VERSION=1.37.2 ADX_LOCATION="$LOCATION" ADX_SKU='Dev(No SLA)_Standard_E2a_v4'
TEMPLATE=$(python3 -c 'import os; print(os.path.relpath("infra/cluster/main.bicep", os.environ["WORK"]))')
cat > "$PARAM_FILE" <<EOF
using '$TEMPLATE'
param resourceGroupName = '$RESOURCE_GROUP'
param location = '$LOCATION'
param clusterName = '$AKS'
param dnsPrefix = '$AKS'
param nodeResourceGroup = '$RESOURCE_GROUP-nodes'
param aksFlex = true
param kubernetesVersion = '$K8S_VERSION'
param podCidr = '10.83.0.0/16'
param serviceCidr = '10.84.0.0/16'
param dnsServiceIP = '10.84.0.10'
param adxLocation = '$ADX_LOCATION'
param adxSkuName = '$ADX_SKU'
EOF
python3 -B scripts/validate-cluster-kubernetes.py --template infra/cluster/main.bicep --parameters "$PARAM_FILE"
```

Create a dedicated group. The helper needs Kubernetes access to write to `kube-system`.

```bash
ADMIN_ID=$(az ad signed-in-user show --query id -o tsv)
RG_ID=$(az group create "${sub[@]}" -n "$RESOURCE_GROUP" -l "$LOCATION" --query id -o tsv)
az role assignment create "${sub[@]}" --scope "$RG_ID" --assignee-object-id "$ADMIN_ID" \
  --role 'Azure Kubernetes Service RBAC Cluster Admin' --assignee-principal-type User -o none
```

Wait for the role assignment. Run the helper once to create AKS and ADX.
If only ADX fails, [recover the ADX deployment](aks-flex-operations.md#recover-the-adx-deployment).
Keep only this cluster in the private kubeconfig.

```bash
bash infra/cluster/deploy.sh
kubelogin convert-kubeconfig -l azurecli
TARGET_CONTEXT=$(kubectl config current-context)
CLUSTER_UID=$(kubectl get ns kube-system -o jsonpath='{.metadata.uid}')
CLUSTER_ID=$(az aks show "${aks[@]}" --query id -o tsv)
printf '%s\n' "$TARGET_CONTEXT" "$CLUSTER_UID" "$CLUSTER_ID" > "$WORK/cluster.txt"
kubectl get nodes -o wide
az aks show "${aks[@]}" --query '[networkProfile.networkPlugin,autoUpgradeProfile]'
az network vnet list "${sub[@]}" -g "$RESOURCE_GROUP-nodes" --query '[].subnets[].{prefix:addressPrefix,prefixes:addressPrefixes}'
az deployment group show "${rg[@]}" -n "$DEPLOYMENT_NAME" \
  --query 'properties.outputs.{adx:adxClusterUri.value,ingestor:adxIngestorClientId.value}'
```

Expect `networkPlugin: none` and `autoUpgradeProfile.upgradeChannel: none`.
Match the node addresses to the subnet list. Expect `NotReady` until Cilium starts.

## 3. Connect the sites

Unbounded-Net carries Pod traffic within and between sites over WireGuard.
Cilium supplies the CNI and network policies. Apply the [network settings](aks-flex-operations.md#network-settings)
to the copies in `$WORK`. The installer uses the current context.

```bash
test "$(kubectl config current-context)" = "$TARGET_CONTEXT"
kubectl-unbounded install --timeout 5m
kubectl apply -f "$WORK/unbounded-net.yaml"
kubectl -n unbounded-system wait --for=create cm/unbounded-net-config --timeout=3m
kubectl -n unbounded-system get cm unbounded-net-config -o json | python3 -c '
import json, sys, yaml
cm = json.load(sys.stdin)
config = yaml.safe_load(cm["data"]["config.yaml"])
config.setdefault("node", {})["manageSameSitePodRoutes"] = True
cm["data"]["config.yaml"] = yaml.safe_dump(config)
json.dump(cm, sys.stdout)' | kubectl replace -f -
kubectl -n unbounded-system rollout restart ds/unbounded-net-node
kubectl -n unbounded-system get deploy,ds
kubectl get gatewaypools -o wide
kubectl get nodes -o custom-columns='NODE:.metadata.name,PODS:.spec.podCIDR'
```

Wait for two members of `extgw1` and a Pod range on each AKS node.
The internal pool stays empty until its hosts join.
Before you install Cilium, verify that `unbounded0` has the [first usable address](aks-flex-operations.md#check-reserved-host-addresses) of each node's Pod range.

```bash
helm upgrade --install cilium cilium --repo https://helm.cilium.io/ -n kube-system \
  --version 1.20.5 -f "$WORK/cilium-values.yaml" --wait --timeout 10m
kubectl wait --for=condition=Ready nodes --all --timeout=5m
kubectl -n unbounded-system rollout status ds/unbounded-net-node
```

[Check the host identities and Pod addresses](aks-flex-operations.md#check-reserved-host-addresses) on all AKS nodes before you enable managed Istio.

```bash
az aks update "${aks[@]}" --enable-gateway-api --yes
az aks mesh enable "${aks[@]}" --revision "$ISTIO_REVISION" --proxy-redirection-mechanism InitContainers
test "$(az aks show "${aks[@]}" --query serviceMeshProfile.istio.components.proxyRedirectionMechanism -o tsv)" = InitContainers
az aks mesh enable-ingress-gateway "${aks[@]}" --ingress-gateway-type external
kubectl -n aks-istio-ingress wait --for=create svc/aks-istio-ingressgateway-external --timeout=5m
kubectl -n aks-istio-ingress patch svc aks-istio-ingressgateway-external \
  --type merge -p '{"spec":{"externalTrafficPolicy":"Local"}}'
```

## 4. Join the hosts

Use `aks-preview` with `FlexNodes` support for the pool commands.
The help commands below check extension loading. Stop if the second command does not list `FlexNodes`.
Wait for each AKS operation to succeed before you start the next one.

```bash
az aks nodepool get-bootstrap-data -h >/dev/null
az aks nodepool add -h 2>&1 | grep FlexNodes
pool=("${rg[@]}" --cluster-name "$AKS" --mode User --vm-set-type FlexNodes \
  --kubernetes-version "$K8S_VERSION" --max-pods 250 --max-unavailable 1)
az aks nodepool add "${pool[@]}" -n flexgw --node-taints net.unbounded-cloud.io/gateway-node=flex-gw:NoSchedule
az aks nodepool add "${pool[@]}" -n flexa --node-taints cetirun.microsoft.com/flex=flex-site-a:NoSchedule
```

Keep the value `flex-gw`. A new host has no gateway label. Until you set the label, Unbounded-Net removes a gateway taint with the value `true`, and other Pods can start on the host.

Follow [Host enrollment](aks-flex-operations.md#host-enrollment) for each host.
Verify each address and taint on the Node. Use its name for `FLEX_GATEWAY` or `WORKER`.

```bash
kubectl get nodes -o custom-columns='NAME:.metadata.name,ADDRESS:.status.addresses,TAINTS:.spec.taints'
```

If the gateway taint is missing or has the value `true`, [restore it](aks-flex-operations.md#restore-a-missing-taint) before you continue.
As a cluster administrator, apply only the label for each role.

```bash
kubectl label node "$FLEX_GATEWAY" node-restriction.kubernetes.io/unbounded-gateway-pool=flex-gw-site-a
kubectl label node "$WORKER" node-restriction.kubernetes.io/cetirun-pool=flex-site-a
kubectl wait --for=condition=Ready nodes --all --timeout=5m
kubectl get gatewaypools -o wide
```

[Repeat the address check](aks-flex-operations.md#check-reserved-host-addresses) on both sites, including the new gateways and workers.

## 5. Configure HOME on NFS

> **Warning:** With `no_root_squash`, each permitted host has root access.
> Allow only this pool's worker IPs and dedicated Flex gateway LAN IPs, including standby members.

The OpenClaw images of CetiRun 0.2.4 and earlier contain the ACPX plugin. OpenClaw copies it to `~/.openclaw/tmp/plugin-captures` on every start.
For each running Agent with such an image, reserve **about 4 GB** on the export in addition to user data.
Allow space for a second copy per Agent during restarts. [Old captures](aks-flex-operations.md#check-nfs-space-before-restarts) can remain for about an hour.

With later images, OpenClaw copies only the small CetiRun plugins for session logs and Memory, and the plugins that the Agent owner installs. Allow space for five copies of each of these plugins.
[Upgrade the charts](upgrade.md#upgrade-the-agents) of existing Agents to get such an image.
`Sandbox.spec.storage.home.size` does not enforce a quota on NFS.

A [platform upgrade](upgrade.md#upgrade-the-platform) restarts running Agents. All Agents that share an export can restart at about the same time.
Size the data disk and the NFS VM for this load. Check the VM's uncached disk throughput.
For Premium SSD v2, the VM limits are 124 MB/s for `Standard_D2s_v6` and 248 MB/s for `Standard_D4s_v6`.
If the disk limits throughput, use `az disk update` with `--disk-mbps-read-write` to increase the disk limit.

| AKS Flex test with OpenClaw 2026.9.6 | Observed result |
| --- | --- |
| Agent start without the ACPX plugin and without message channels | `doctor` and the gateway together took about 30 seconds. |
| Agent start on a dedicated data disk | The Agent wrote about 4 GB, created about 40,000 files and reached `Ready` in about 6 minutes. |
| Agent start on the OS disk with host caching | The gateway exceeded the 10-minute startup probe limit. |
| Six simultaneous restarts in test Pods | The Premium SSD v2 disk sustained its 125 MB/s limit for 7 to 10 minutes. Each gateway passed the startup probe within about 4 minutes. |

The startup probe covers only the gateway. The `doctor` init container runs before the probe starts.
Create Agents and [upgrade their charts](upgrade.md#upgrade-the-agents) in batches.
Wait for each batch to report `Ready` before you start the next one.

1. Mount a dedicated data disk at `/srv/nfs`. For `sync` exports on Azure VMs, use `--caching None`.
2. Create one [export](/examples/native-sandbox/aks-flex/nfs-exports.example) per pool with `sync`, `secure` and `no_root_squash`.
   On Linux, create `/etc/exports.d` if necessary. Save the rules in a `.exports` file and run `exportfs -ra`.
3. Check the [NFS routes](aks-flex-operations.md#nfs-routes) and `exportfs -v`.
4. Remove site B from `nfs-storageclasses.yaml` and `runtimeclasses.yaml` in `$WORK`.
   Match `server` and `share` to the export. Deleting a claim can remove its directory.

```bash
helm upgrade --install csi-driver-nfs csi-driver-nfs \
  --repo https://raw.githubusercontent.com/kubernetes-csi/csi-driver-nfs/master/charts \
  -n kube-system --version 4.11.0 -f "$WORK/csi-driver-nfs-values.yaml" --wait
kubectl -n kube-system rollout status deployment/csi-nfs-controller --timeout=5m
kubectl -n kube-system get pods -l app=csi-nfs-controller -o wide
```

Verify that both controller Pods are `Ready` on different AKS system nodes.
Both use the host network and listen on `localhost:29652`.
If one Pod stays `Pending`, check for a second eligible system node.

```bash
kubectl apply -f "$WORK/nfs-storageclasses.yaml" -f "$WORK/runtimeclasses.yaml"
kubectl -n kube-system get pods -o wide
```

Verify `csi-nfs-node` on every worker.

## 6. Deploy the services

Complete these steps before the first deployment. Keep credentials outside the environment file.

| Step | Procedure | Result |
| --- | --- | --- |
| 1 | [Prepare identity, DNS, and TLS](istio.md#prepare-identity-dns-and-tls) | The ingress address, DNS record, TLS Secret, Portal application, allowed groups and federated credential |
| 2 | [Prepare Agent connections](agent-identity.md), steps 1 to 4 | The encryption identity, Key Vault key, namespaces and TLS Secrets for the Broker and Connections MCP |
| 3 | [Prepare Microsoft Entra Agent Identity](entra-agent-identity.md) | The Blueprint, Authorization application and federated credentials for the workloads |
| 4 | [The admission certificate](policy-teams.md#the-admission-certificate) | The TLS Secret, CA bundle and admission administrators from `kubectl auth whoami` |
| 5 | [Select the release artifacts](../getting-started/platform.md#4-select-the-release-artifacts) | Matching registry, version, commit and approved image digests |
| 6 | [Create the AI Gateway Secrets](../getting-started/platform.md#5-create-the-ai-gateway-secrets) | Provider credentials, AI Gateway keys and Valkey password |
| 7 | [Write the environment file](../getting-started/platform.md#6-write-the-environment-file) | Replace every example value in `$WORK/environment.yaml`. Set `istio.revision` to the value of `$ISTIO_REVISION`. Use the actual resource names. |

Set `observability.adx.endpoint` and `observability.ingestorClientId` from `adx` and `ingestor` in step 2.
Read the [target values](infrastructure.md#connect-to-the-cluster) from `$KUBECONFIG`. Set `target.kubeconfig` to its absolute path.
Keep `platform.namespace: cetirun-system`. Use AKS storage for PostgreSQL and the default Custom runtime.

Flex hosts do not have the image pull permissions of the AKS nodes.
If an Agent image is private, set `registrySecretRef` on the Agent.
The Pod of the Custom terminal gets no pull credentials. Use a public terminal image, or put the image on each host in the pool.

Without Kata, merge these settings under `platform.values` **before the first deployment**.

| Setting | Value |
| --- | --- |
| `cetirun-operator.cetiadmin.enabled` | `false` |
| `cetirun-operator.sandboxSources.enabled` | `false` for the first deployment |
| `cetirun-portal.features.standardRuntimeEnabled` | `false`. New Agents require a Team with a Sandbox. |
| `cetirun-portal.admins.objectIDs` | Verified Entra object IDs of the Portal administrators |

If the cluster also has Kata nodes, you can keep [CetiAdmin](cetiadmin.md#access) enabled.
For Flex Agents, CetiAdmin reports network and storage problems to the pool or storage administrator.
Admission blocks PVC expansion by CetiAdmin for Agents in named pools and for claims that use `nfs.csi.k8s.io`.

Omit the optional `sharedSkills` block without shared Blob NFS. It supplies standard Agents.
Each Flex pool uses `skillsStorage: false`. If a Team allows a Flex Sandbox, leave `Team.spec.skills` empty and omit `Team.spec.skillStorage`.
For its Agents, omit `Agent.spec.skillOverrides.add`.

Merge the [log settings](/examples/native-sandbox/aks-flex/observability-values-overlay.yaml) under `platform.values.cetirun-observability`.
Keep the default namespaces and add `unbounded-system` to `logs.platformNamespaces`.
Use `logs.platformPods` for Cilium and NFS CSI in `kube-system`. Keep `metrics.keep` and the Cilium scrape annotations.

Run the offline plan. Check the target and the three releases. Without Kata, check that you disabled CetiAdmin.

```bash
make deploy-plan DEPLOY_CONFIG="$DEPLOY_CONFIG"
make deploy DEPLOY_CONFIG="$DEPLOY_CONFIG"
helm list -A
kubectl -n cetirun-system get pods,svc
```

Check that all three releases show `deployed`. Verify a [model request](../getting-started/platform.md#8-verify-the-deployment).
Keep Sandbox execution disabled until you register the pool.

## 7. Register the pool

Run the [pool checks](aks-flex-operations.md#check-the-pool) and validate the [capabilities](policy-teams.md#capabilities-of-the-registration).
Restrict initial access to the test administrators. Keep the pool closed to users until the full check passes.

Start with `$WORK/platform-v2.json.example`. Save your copy as `$WORK/platform.json`.
Keep `registrations`, `platforms`, `runtimeClasses` and `storageClasses`. Remove site B. Read the actual resources.

```bash
kubectl get runtimeclass flex-site-a -o json
kubectl get storageclass flex-nfs-site-a -o json
kubectl -n kube-system get svc kube-dns -o json
kubectl -n cetirun-system get svc cetirun-ai-gateway -o json
kubectl -n aks-istio-ingress get deploy -l app=aks-istio-ingressgateway-external -o json
kubectl -n default get endpointslices -l kubernetes.io/service-name=kubernetes -o wide
```

| Field | Value for this site |
| --- | --- |
| `runtimeClasses` and `storageClasses` | Set each `UID` from `metadata.uid`. Match `Handler` to `runc` and `Provisioner` to `nfs.csi.k8s.io`. |
| `pools.flex-site-a` | Set `allowedHomeStorageClasses` to `["flex-nfs-site-a"]`. Keep only tested `homeAccessModes`, such as `ReadWriteOnce`. Omit `allowedTeams`. |
| `platform.topology` in this pool | Use the live DNS and AI Gateway namespaces, UIDs, IPs and selectors. Keep `sandbox.cetirun.microsoft.com/peer: ai-gateway` in the AI Gateway selector. Use the ingress Deployment UID and its Pod labels. |
| Network ranges | Include each site and the actual Pod and Service ranges. Limit `trustedProxyCIDRs` to the ingress Pod range. Include API endpoints and site management and metadata addresses. |

[Protect the selected peers](policy-teams.md#protect-the-selected-peers).
After you verify the controls, set `registration.Available: true` for the approved pool.
Keep `platform.adapter.qualified: false`. The `native-single-start` profile rejects `true`.

Restrict ConfigMap writes to trusted administrators. Create the ConfigMap before the second deployment.

```bash
kubectl -n cetirun-system create configmap sandbox-platform --from-file="$WORK/platform.json"
```

Merge these settings under `platform.values`. Keep the admission certificate, administrators and both settings for clusters without Kata.

```yaml
cetirun-operator:
  sandboxAdmission: {podsEnabled: true}
  sandboxSources:
    enabled: true
    nativeExecution: true
    bootstrapOwnedPrerequisites: true
    platformConfigMapName: sandbox-platform
cetirun-portal:
  sandboxRuntimeDefaultsFromController: true
```

Run `make deploy-plan DEPLOY_CONFIG="$DEPLOY_CONFIG"`. Then run `make deploy DEPLOY_CONFIG="$DEPLOY_CONFIG"`.
Verify the same ConfigMap name in the Operator, admission and Portal settings.

## 8. Check the first Agent

In `$WORK/sandbox-and-team.yaml`, replace `example-model` with a shared model from the AI Gateway.
The Container Sandbox selects `spec.pool: flex-site-a`. The Team uses `spec.sandboxRefs` and `spec.defaultSandboxRef`.

```bash
kubectl apply -f "$WORK/sandbox-and-team.yaml"
kubectl wait --for=condition=Ready sandbox/flex-site-a --timeout=150s
kubectl wait --for=condition=Accepted agentpolicy/flex-site-a-policy --timeout=90s
kubectl get team team-site-a -o jsonpath='{.status.compatibility}'
```

1. Check that the Team reports `Compatible`.
2. Create an OpenClaw Agent for `team-site-a` in the Portal or [with Kubernetes](agent-lifecycle.md#create-an-agent-with-kubernetes).
   For automation, copy [`agent.yaml`](/examples/native-sandbox/agent.yaml).
   Set `spec.team: team-site-a` and `spec.sandboxRef: flex-site-a`.
   Replace the name, owner, model, image and chart version. Check admission with `kubectl create --dry-run=server` first.
3. Check the Agent and its worker. Use the Agent resource name for `AGENT`.

   ```bash
   kubectl wait --for=condition=Ready "agent/$AGENT" --timeout=15m
   kubectl get agent "$AGENT" -o jsonpath='{range .status.conditions[*]}{.type}={.status}{"\n"}{end}'
   kubectl -n "cetirun-$AGENT" get pods,pvc -o wide
   ```

4. Verify `Ready`, `IngressReady`, `SandboxReady` and `PolicyApplied` are `True`.
   Check the worker label and the bound `flex-nfs-site-a` claim.
5. Follow [Restart an Agent](agent-lifecycle.md#restart-an-agent). Verify a new Pod and the same HOME claim.
6. With two Portal accounts, run [Test a first Agent](../getting-started/platform.md#test-a-first-agent).
7. Verify [monitoring](aks-flex-operations.md#monitor-the-sites) and the [full check](aks-flex-operations.md#run-the-full-check) before you give users access.
