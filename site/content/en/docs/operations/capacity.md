---
title: "Plan capacity and cost"
description: "Estimate the nodes, disks, and quota that CetiRun Agents need, and find the defaults that drive cost."
weight: 14
---

The default AKS cluster starts with **two system nodes and two Kata nodes**.
Together they provide **24 vCPUs and 96 GiB of memory**. Use this as a
starting point for CetiAdmin and one user Agent at the chart defaults.

## A small test cluster

For `make deploy` with Kata (`aksFlex = false`), the
[cluster template](/infra/cluster/main.bicep) starts two
separate pools. The table shows [VM capacity](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/general-purpose/dasv5-series)
before AKS reservations.

| Pool | VM size | Nodes | Total vCPUs | Total memory |
| --- | --- | --- | --- | --- |
| `system` | `Standard_D4as_v5` | 2 | 8 | 32 GiB |
| `agent` (Kata) | `Standard_D8as_v5` | 2 | 16 | 64 GiB |

[AKS system pools](https://learn.microsoft.com/en-us/azure/aks/use-system-pools#system-and-user-node-pools)
require at least two nodes with at least 4 vCPUs each. The `system` pool
has the `CriticalAddonsOnly` taint. The [Sandbox admission server](policy-teams.md#the-cluster)
does not tolerate that taint. Its Pods use the standard container runtime
and can share the `agent` nodes with Kata workloads.

**Can I start with one Kata node?** Setting `agentNodePoolMinCount = 1`
reduces initial capacity to 16 vCPUs. However, the
[admission chart](/app/cetirun-operator/chart/templates/sandbox-admission.yaml)
spreads two replicas across hostnames. With the default scheduling rules,
the second replica stays pending until the pool grows to two nodes. Keep
`agentNodePoolMaxCount` at least 2 and allow quota for scale-out.
Disabling CetiAdmin leaves the admission requirement in place.

Each [default Agent Pod](#resources-of-one-agent) requests 4.51 CPU on a
single node. CetiAdmin runs as a Hermes Agent. A 4-vCPU node cannot fit it,
and one 8-vCPU node cannot fit both CetiAdmin and another default Agent.
Both nodes in the same pool use the same VM size, so the two-pool
configuration uses 24 vCPUs even if you start with CetiAdmin alone.

Two smaller configurations are possible for specific workloads.

- **Platform only, 16 vCPUs.** If you [disable CetiAdmin](cetiadmin.md#disable-cetiadmin)
  and run no Agents, two 4-vCPU `agent` nodes can host the admission replicas.
- **CetiAdmin only, 20 vCPUs.** Use one 8-vCPU `agent` node and one 4-vCPU
  `agent2` node alongside the two system nodes. Mixing VM sizes requires
  [a third pool](infrastructure.md#node-pools-for-kata).

Actual node requirements can be higher. Check each node's allocatable
resources and allow for AKS add-ons, Istio sidecars, Kata overhead and
[platform workloads](#platform-workloads) that have no resource requests.
Sandbox Agents use the requests in their Sandbox. Plan for
[Azure Data Explorer](infrastructure.md#azure-data-explorer) separately.
Measure actual usage before sizing production.

## Resources of one Agent

An OpenClaw or Hermes Agent runs in one Pod. The
[Agent chart](/app/cetirun-chart/values.yaml) sets the following
requests and limits by default.

| Container | Request | Limit |
| --- | --- | --- |
| Agent | 4 CPU, 8 GiB | 8 CPU, 16 GiB |
| Desktop, on by default | 0.5 CPU, 1 GiB | 2 CPU, 4 GiB |
| Session logger, on by default | 0.01 CPU, 64 MiB | 0.1 CPU, 128 MiB |

The three containers request 4.51 CPU and 9,280 MiB in total. AKS managed
Istio sets the resources for the injected sidecar separately.
Each OpenClaw or Hermes Agent also has a 100 GiB HOME disk of the
`default` StorageClass. Custom Agents use the same default requests. Their HOME
disk has the size and the StorageClass of `customRuntime.storageSize` and
`customRuntime.storageClass`, which `make deploy` requires. A Custom Agent also
has a terminal Deployment with a request of 0.05 CPU and 64 MiB.

To change the resources of all Agents, set `resources` in
`platform.values.cetirun-operator.cetirun.helmValues`. Sandbox Agents use the
resources of their Sandbox instead.

The `kata-vm-isolation` RuntimeClass of AKS can add a fixed overhead to each
Pod. To read it, run this command:

```bash
kubectl get runtimeclass kata-vm-isolation -o jsonpath='{.overhead}'
```

## Agents for each node

The CPU request usually limits the number of Agents on a node:

| Pool | Example VM size | Agents for each node |
| --- | --- | --- |
| `agent` (default) | `Standard_D8as_v5`, 8 vCPUs | At most 1 |
| `agent` | `Standard_D16s_v6`, 16 vCPUs | About 3 |
| `agent2` (optional) | `Standard_D32s_v6`, 32 vCPUs | About 6 |

Count CetiAdmin as one Agent. Platform workloads also use capacity on these
nodes. If quota allows, the autoscaler can add nodes up to the configured
maximum of each pool.

Each HOME disk is an Azure data disk. A VM can attach only a limited number of
data disks, and the limit depends on the VM size. This limit can be lower than
the CPU limit for small VM sizes.

## Check the vCPU quota

For each pool, multiply the initial node count (`minCount`) by the vCPUs per
VM. Add the results for the region and for each VM family you use.

The default pools use **2 × 4 + 2 × 8 = 24 Dasv5 vCPUs** at creation.
The autoscaler can grow the pools to 10 system and 150 Kata nodes. For a
test, use the [example parameter file](infrastructure.md#small-test-environment)
to cap them at two and three nodes respectively, or 32 vCPUs in total.

Use `az vm list-usage` to check the current usage and limits in the target
subscription before deployment.

```bash
az vm list-usage --subscription "<subscription-id>" \
  --location your-approved-region --output table
```

Check both the total regional quota and each VM family quota. To allow the
autoscaler to reach the configured maximums, repeat the calculation with
`maxCount`. Reserve additional quota for
[upgrade surge nodes](infrastructure.md#small-test-environment).

## Platform workloads

On four nodes, the long-running workloads below request **1.47 CPU and
2,624 MiB** in total without the optional alerter. Their persistent volumes
total **117 GiB**. Add the resources and HOME disk of each Agent, including
CetiAdmin. The AI Gateway, PostgreSQL and Valkey still consume CPU and memory
even though their charts leave requests unset.

| Workload | Replicas | Request of each replica |
| --- | --- | --- |
| Operator | 2 | 0.1 CPU, 128 MiB |
| Sandbox admission server | 2 | 0.1 CPU, 128 MiB |
| Portal | 2 | 0.1 CPU, 256 MiB |
| AI Gateway | 2 | None. Set `platform.values.cetirun-ai-gateway.resources` |
| AI Gateway PostgreSQL and Valkey | 1 each | None. PostgreSQL has a 100 GiB disk by default |
| Agent Identity Broker | 2 | 0.1 CPU, 128 MiB, with the Entra auth sidecar |
| Connections MCP | 2 | 0.05 CPU, 64 MiB |
| OAuth2 Proxy, on the `system` pool | 2 | 0.1 CPU, 128 MiB |
| Session store of OAuth2 Proxy, on the `system` pool | 1 | 0.05 CPU, 64 MiB, and a 1 GiB disk |
| ADX-Mon collector | 1 on each node | 0.05 CPU, 128 MiB. It keeps up to 2 GiB of unsent data on the disk of the node |
| ADX-Mon ingestor | 1 | 0.1 CPU, 256 MiB, and a 16 GiB disk |
| ADX-Mon alerter, only with an alert receiver | 1 | 0.01 CPU, 64 MiB |
| Telemetry program and kube-state-metrics of the ADX-Mon collection | 1 each | 0.01 CPU, 64 MiB |

The README of the AI Gateway chart gives measured values and a starting size.
Refer to [Resources](/app/cetirun-ai-gateway/chart/README.md#resources).

## Defaults that drive cost

| Item | Default | Where to change it |
| --- | --- | --- |
| AKS pricing tier | `Premium` | `skuTier` in the cluster parameter file |
| Node pools | 2 system nodes and 2 Kata nodes at creation | VM sizes and counts in the cluster parameter file. Refer to [Infrastructure](infrastructure.md#node-pools-for-kata) |
| Node OS disks | 128 GB for each node | The OS disk parameters of the cluster template |
| HOME disks | 100 GiB for each Agent | For new OpenClaw and Hermes Agents, `persistence.size` in `platform.values.cetirun-operator.cetirun.helmValues`. For Custom Agents, `platform.values.cetirun-operator.customRuntime.storageSize` |
| AI Gateway database | 100 GiB | `postgresql.bundled.persistence.size`. You cannot change it after the first run |
| Azure Data Explorer | A new Kusto cluster of the `Dev(No SLA)_Standard_E2a_v4` SKU (`adxMode: create`). It keeps the logs for 90 days, the metrics for 30 days, and the Agent logs for 14 days | The `adx` parameters. Refer to [Azure Data Explorer](infrastructure.md#azure-data-explorer) |
| Agents of each user | 1 | `platform.values.cetirun-portal.features.maxInstancesPerUser` |
| Monthly model budget of each new Agent key | 10000 USD | `platform.values.cetirun-operator.aiGateway.defaultBudget`. Agent Policies set their own budgets |

Model use is a large variable cost. The Operator sets the default budget when
it creates the key of an Agent. A later change of the default does not change
the keys that exist. Refer to
[Choose a model](../guides/models.md) and
[Policy-bound Teams](policy-teams.md).
