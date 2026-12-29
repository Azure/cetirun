---
title: "Monitoring and logs"
description: "The metrics, logs, and alerts of CetiRun, and their collection into Azure Data Explorer with ADX-Mon."
weight: 29
---

The CetiRun components write their logs to standard output, and the Operator,
the Sandbox admission server, and the AI Gateway serve Prometheus metrics. The
`cetirun-observability` chart sends these logs and metrics to Azure Data
Explorer (ADX). It also sends the output of the Agents, the Kubernetes events,
the node journal of the kubelet and containerd, and the metrics of the
cluster. It runs [ADX-Mon](https://github.com/Azure/adx-mon) from its images on
MCR, pinned by digest. It is CetiRun's collection of logs and metrics:
`make deploy` installs it with the platform. In the platform chart, it is off
by default.

ADX-Mon is in active development upstream, and its releases are 0.x versions.
Treat this collection as a preview.

## Signals of CetiRun

| Component | Signal | ADX-Mon writes it to |
| --- | --- | --- |
| Operator | Metrics on port 8080: `cetirun_sandbox_agents{runtime,status,reason}` and `cetirun_sandbox_metrics_collection_success` | `CetiRunMetrics` |
| Sandbox admission server | Metrics on port 8080: `cetirun_sandbox_admission_decisions_total`, `cetirun_sandbox_admission_request_duration_seconds`, `cetirun_sandbox_pod_admission_denials_total`, and `cetirun_sandbox_admission_certificate_not_after_seconds` | `CetiRunMetrics` |
| Skill Marketplace worker | One JSON line each time the current release of the skills of a Team changes, with the `log_type` `cetirun.skillmarketplace.release`. The line has the selection digest, the repository commit, and the version of each skill | The `Platform` table of `CetiRunLogs`. `SkillReleases()` reads it |
| AI Gateway | LiteLLM metrics on the port named `metrics` | `CetiRunMetrics` |
| AI Gateway | One JSON line for each model call, with the `log_type` `cetirun.ai_gateway.request`. The line has the model, the tokens, the spend, the timing, the Agent, the Team, and the outcome. It has no prompt or response content | The `Gateway` table of `CetiRunLogs`. `GatewayRequests()` reads it |
| AI Gateway | A heartbeat line every 5 minutes, with the `log_type` `cetirun.ai_gateway.heartbeat` | The `Gateway` table of `CetiRunLogs`. `GatewayCoverage` counts the heartbeats |
| Portal | One JSON line for each change made through the Portal, with the `log_type` `cetirun.portal.audit`. The line names the user and the changed fields, not their values | The `Platform` table of `CetiRunLogs`. `PortalChanges()` reads it |
| Other platform components | Logs on standard output | The `Platform` table of `CetiRunLogs` |

The metrics ports of the Operator, the admission server, and the AI Gateway use
plain HTTP without authentication. Allow only your metrics scrapers to connect
to these ports, for example with a NetworkPolicy. The
[Operator README](/app/cetirun-operator/README.md#sandbox-reported-status-metrics)
describes the labels and the values of the Sandbox metrics.

## What the chart runs

| Workload | Kind | Purpose |
|---|---|---|
| `cetirun-adx-mon-collector` | DaemonSet, every node | Reads the container log files and the kubelet and containerd journal of the node, and scrapes the kubelet and the annotated platform Pods of the node |
| `cetirun-adx-mon-ingestor` | StatefulSet with a volume | Receives the collectors' data over TLS and uploads it to ADX with its workload identity |
| `cetirun-adx-mon-alerter` | Deployment, only with an alert receiver | Runs the query of each `AlertRule` and sends the result rows to the receiver |
| `cetirun-telemetry` | Deployment | Writes the Agent inventory and the Kubernetes events as JSON lines |
| `cetirun-kube-state-metrics` | Deployment | Reports the state of Pods, workloads, nodes and claims |

The collector reads the files that the container runtime writes on the node.
Agents in Kata VM-isolated Pods write their output to the same files, so the
collector needs no access to the Agent Pods. The collector runs as root,
because the log files belong to root. It has no Linux capabilities and a
read-only root file system. It mounts `/var/log`, `/run/log`, and
`/etc/machine-id` read-only; the last two are for the journal. It also mounts
the host directory `collector.hostPath` with write access, for its write-ahead
log and its read positions.

The collector accepts no data from other Pods: it has no OTLP or Prometheus
remote write receiver, and its listener binds the Pod's loopback address.

The chart also installs the ADX-Mon custom resource definitions `Function`,
`ManagementCommand`, `SummaryRule`, and `AlertRule`. The ingestor runs the Kusto
commands of the first three with its own identity, and this identity can read
the Agent logs. The alerter runs the query of every `AlertRule`, in any
namespace, with its own identity. Allow only cluster administrators to create
these objects.

## Where the data goes

The chart uses three databases. Grant each one separately.

| Database | Tables | Content |
|---|---|---|
| `CetiRunLogs` | `Platform`, `Gateway`, `Ingress`, `Telemetry`, `Kubelet`, `Containerd` | Logs of the platform namespaces, the AI Gateway, the ingress gateway, and the telemetry program; the node journal of the kubelet and containerd |
| `CetiRunMetrics` | One table for each metric | Kubelet, kube-state-metrics, AI Gateway (LiteLLM), CetiRun operator and admission, ADX-Mon, and a Cilium agent with ADX-Mon annotations |
| `CetiRunAgents` | `AgentLogs`, `CopilotProxy` | Output of every container of the Agent Pods, Custom terminals and GitHub Copilot proxies |

Agent output contains conversation content. The session logger of the agent
chart prints one JSON record for each user input, assistant output, tool call,
and tool result of an Agent. The collector parses each record into `Body`.
`Body.kind` is `user`, `assistant`, `tool_call`, or `tool_result`.
`Body.content` holds the text, and `Body.sessionId`, `Body.ts`, `Body.model`,
and `Body.tool` describe it.

By default, OpenClaw runs most of its tools through its Tool Search tool
`tool_call`. For these tools, `Body.tool` is the name of the tool that ran, and
`Body.via` is `tool_call`. Two kinds of records keep the name `tool_call`. One is
a call that only OpenClaw's tool catalog can match to a tool. Its result record
names the tool, and `Body.toolCallId` links the two records. The other is the
result of a call that matched no tool.

An Agent command can also print any text. Give `CetiRunAgents` a smaller group
of readers and a shorter retention than the other databases.

In a new Agent Pod, the logger prints the records that HOME keeps again. The
`id` of a record identifies the repeats. For example, the conversations of the
last day, each record once:

```kusto
AgentLogs
| where Timestamp > ago(1d) and Container == "logger" and isnotempty(Body.id)
| summarize arg_min(Timestamp, Body) by Cluster, Namespace, Id = tostring(Body.id)
| project Time = todatetime(Body.ts), Namespace, Session = tostring(Body.sessionId),
    Kind = tostring(Body.kind), Content = tostring(Body.content)
| order by Namespace asc, Time asc
```

A Sandbox Agent whose Agent Policy blocks host names, in `network.blockedFQDNs`,
has an egress proxy in the `ingress-mtls` container of its Pod. When the proxy
refuses a connection to one of these names, it writes one JSON line with the
`log_type` `cetirun.sandbox.egress_refused`. Its fields `time`, `server_name`,
`destination`, and `details` hold the start of the connection, the name, the
destination address and port, and the reason. The proxy writes a line for each
refused connection and does not combine repeats. It writes nothing for the
connections that it allows.

The proxy connects to the destination before it reads the name. When the
destination does not accept the connection, the connection fails first and has
no line. Connections that the network policy drops, for example to a blocked
address or port, have no line either.

`SandboxEgressRefusals()` reads only the lines of the `ingress-mtls` container,
because an Agent can print lines of the same form in its own containers. It
names the Agent that had the namespace at the time of the connection. An Agent
has the namespace from its creation until its delete record, the first complete
snapshot without it, or the next Agent of the namespace. A connection when no
Agent that the inventory knows had the namespace keeps the Agent, the owner and
the Team empty.

The owner and the Team are those of the latest inventory record of the Agent
before the connection. Before the first record of the Agent, they stay empty,
because they can change before that record. For example, the refused names of
the last day:

```kusto
SandboxEgressRefusals()
| where Timestamp > ago(1d)
| summarize Connections = count(), Last = max(Timestamp) by Cluster, Agent, Owner, ServerName
| order by Connections desc
```

When its value `content.enabled` is `true`, the AI Gateway writes the prompt and
the response of each call to a separate database, by default `CetiRunContent`.
It uses its own identity, and ADX-Mon has no access to this database. With
`make deploy`, the `content` block of `observability` sets it. Refer to
[Content in Azure Data Explorer](/app/cetirun-ai-gateway/chart/README.md#content-in-azure-data-explorer).

The routes of the chart select a Pod by its labels and namespace. The routes of
Agent Pods come first, so an Agent's output does not reach the platform tables.
When `logs.agents.enabled` is `false`, these routes stay first without a
destination, and the collector reads nothing from Agent Pods.

The Agent routes recognize an Agent Pod by the label
`app.kubernetes.io/name: cetirun`, and a Custom terminal or a GitHub Copilot
proxy by its own name. A standalone Agent release that `nameOverride` renames
does not have this label. The routes of the platform namespaces and of the
ingress namespace collect every Pod of their namespace that no earlier route
selects. They copy the output of such a release, conversations included, into
the `Platform` or `Ingress` table, also when `logs.agents.enabled` is `false`.
Keep these releases out of the platform namespaces and the ingress namespace.

By default, the chart does not collect the logs of Pods in `kube-system` and in
the namespaces that it does not list. The kubelet metrics, kube-state-metrics,
and Warning events cover all namespaces.

The platform namespaces of the chart are its release namespace and, by
default, `cetirun-credentials`, `cetirun-istio`, and `aks-istio-system`. The
access log comes from `aks-istio-ingress`. `make deploy` does not pass the
namespaces of the environment file to the chart. If you use other namespaces,
set `logs.platformNamespaces` and `logs.ingressNamespace` under
`platform.values.cetirun-observability`.

The logs of `kube-system` help to find the cause of a cluster problem. They
include the logs of CoreDNS, the CSI drivers, Cilium, and the konnectivity
agent. The chart leaves them out, as Container Insights does by default. To
collect them, add `kube-system` to the platform namespaces. A list replaces the
default list, so repeat the default namespaces:

```yaml
platform:
  values:
    cetirun-observability:
      logs:
        platformNamespaces:
          - cetirun-credentials
          - cetirun-istio
          - aks-istio-system
          - kube-system
```

Their logs then go to the `Platform` table. On a test cluster with five nodes,
`kube-system` wrote about 600,000 lines and 73 MB a day. The konnectivity
agent wrote most of them. When the route starts, the collector also reads what
the current log file of each `kube-system` container already holds. On that
cluster, these were about 470,000 lines and 100 MB from the two days before,
and they reached ADX within two minutes.

To collect the logs of only some Pods of a namespace, select the Pods by their
labels in `logs.platformPods`. Each entry has a namespace and labels. It selects
the Pods of that namespace that have all these labels, and their logs go to the
`Platform` table. For example, these entries select the Cilium agent, the Cilium
operator, and the controller and node Pods of csi-driver-nfs in `kube-system`:

```yaml
platform:
  values:
    cetirun-observability:
      logs:
        platformPods:
          - namespace: kube-system
            labels:
              k8s-app: cilium
          - namespace: kube-system
            labels:
              io.cilium/app: operator
          - namespace: kube-system
            labels:
              app: csi-nfs-controller
          - namespace: kube-system
            labels:
              app: csi-nfs-node
```

AKS and the Cilium Helm chart give the Cilium agent and operator the same
labels. To see the labels of the Pods, run
`kubectl get pods -n kube-system --show-labels`.

Each entry needs at least one label that Agent Pods do not have. An Agent of
the agent chart can have any `app.kubernetes.io/name`, so the chart refuses an
entry whose labels are all of these kinds:

- Labels under `app.kubernetes.io/`, `helm.sh/`, or `topology.kubernetes.io/`.
- Labels of CetiRun, Azure workload identity, or Istio.
- Labels that Kubernetes adds to the Pods of a StatefulSet.

Such an entry could select the Pods of an Agent, whose output holds
conversation content.

The routes of Agents, of the ingress gateway, and of the platform namespaces
come first. A Pod that one of them selects keeps that route. As with a
namespace, the collector also reads what the current log file of each selected
container already holds when the route starts.

ADX-Mon also reads `adx-mon/` annotations on a Pod. An Agent's values cannot
set Pod annotations that start with `adx-mon/`. The operator refuses them for
built-in, Custom and Sandbox Agents.

The `Kubelet` and `Containerd` tables have a row for each journal entry of the
kubelet and of containerd, on every node. They show why a Pod does not start,
for example an image that cannot be pulled or a Kata VM that fails to start.
`Body.message` holds the line, and `Resource._HOSTNAME` names the node. A
kubelet line keeps its klog header, whose first letter is the severity: `I`,
`W`, `E` or `F`. For example, the errors of the last hour:

```kusto
Kubelet
| where Timestamp > ago(1h) and tostring(Body.message) startswith "E"
| project Timestamp, Node = tostring(Resource._HOSTNAME), Line = tostring(Body.message)
```

A containerd line has `key=value` fields, such as `level` and `msg`. The
`parse-kv` operator of Kusto splits them. Set `logs.node.enabled` to `false`
to leave both journals out.

The kubelet's metrics include the file systems and the disks of each node, in
the series of its root cgroup:

| Table | Content |
| --- | --- |
| `ContainerFsUsageBytes`, `ContainerFsLimitBytes` | The use and the size of each file system, in bytes |
| `ContainerFsInodesFree`, `ContainerFsInodesTotal` | The free and the total inodes of each file system |
| `ContainerFsIoTimeSecondsTotal` | A counter of the IO time of each partition. On Kubernetes 1.37, the kubelet divides its milliseconds by 1,000,000,000, so the counter is 1,000,000 times too low. There, 1,000,000 times its rate is the share of busy time. It stays at 0 for an NVMe partition, as below |
| `ContainerFsSectorReadsTotal`, `ContainerFsSectorWritesTotal` | Counters of the 512-byte sectors that each partition read and wrote. They stay at 0 for an NVMe partition, as below |

On Kubernetes 1.37, the kubelet reads the IO time and the sectors only of the
partitions whose names start with `sd`, `vd`, `xvd` or `dm-`. For an NVMe
partition, such as `nvme0n1p1`, the three counters stay at 0, also when the
disk is busy. A 0 does not mean that the disk is idle. The size and the use
of its file system are correct. This limitation applies to node sizes that
attach disks through NVMe, such as `Standard_D16s_v6`.

`Host` names the node, and `Labels.device` the file system or the partition.
The kubelet evicts Pods from a node when one of its file systems is nearly
full. For example, the fullest file systems of the last 10 minutes:

```kusto
ContainerFsUsageBytes
| where Timestamp > ago(10m)
| summarize arg_max(Timestamp, Value) by Cluster, Host, Device = tostring(Labels.device)
| join kind=inner (ContainerFsLimitBytes
    | where Timestamp > ago(10m)
    | summarize arg_max(Timestamp, Value) by Cluster, Host, Device = tostring(Labels.device)
    | project Cluster, Host, Device, Size = Value) on Cluster, Host, Device
| where Size > 0
| project Cluster, Host, Device, UsedPercent = round(100 * Value / Size, 1)
| order by UsedPercent desc
```

The chart leaves out the network metrics of the kubelet. They repeat every
interface of the node for each Pod on the host network, and the node reports
the interface of every Pod.

The chart also keeps five health metrics of the Cilium agent:
`cilium_drop_count_total`, `cilium_endpoint_state`,
`cilium_unreachable_nodes`, `cilium_unreachable_health_endpoints`, and
`cilium_controllers_failing`. The collector scrapes only the Pods that have the
annotation `adx-mon/scrape: "true"`. The Cilium that AKS manages for Azure CNI
powered by Cilium does not have it, so its metrics are not collected. When you
install Cilium with its Helm chart, for example on AKS Flex nodes, set these
values of the Cilium chart:

```yaml
prometheus:
  enabled: true
podAnnotations:
  adx-mon/scrape: "true"
  adx-mon/port: "9962"
```

The agent then serves its metrics on port 9962 of each node, and the collector
of the node scrapes them. For example, the nodes whose agent cannot reach other
nodes:

```kusto
CiliumUnreachableNodes
| where Timestamp > ago(10m)
| summarize arg_max(Timestamp, Value) by Cluster, Host
| where Value > 0
```

## Attribution

Every row has the columns `Cluster`, `Namespace`, `Pod` and `Container`. A
metric row also has `Host`, the node whose collector scraped it. Each
Agent has its own namespace, `cetirun-<agent>`. The owner and the Team of an
Agent are not on its Pods. The telemetry program writes them from the Agent
resources, with read-only access, whenever an Agent changes, and in a snapshot
when it starts and every hour.

`AgentLogsWithOwner()` in `CetiRunAgents` gives each line of Agent output the
Agent, owner and Team that had its namespace when the line was written. A
deleted Agent's lines keep their owner when a later Agent of the same name
gets the namespace. Readers of `AgentLogsWithOwner()` also need the `Viewer`
role on `CetiRunLogs`.

`AgentInventory()` lists the current Agents: those in the latest complete
snapshot of each cluster, and those created or changed after that snapshot
started. A snapshot is complete once the telemetry program has written every
object of a kind. It counts once all of its entries have reached ADX: the
collector uploads batches in parallel, so the record that marks a snapshot
complete can arrive before some of its entries. Until then, the previous
snapshot counts. An Agent that was deleted while the program was not running
drops out with the snapshot it takes when it starts again. An Agent with a
delete record is never current.

A snapshot entry of an object repeats the record that the program wrote last
for it. An object that the program has not recorded yet, such as one created
just before the snapshot, gets no entry. Its own record comes after the
snapshot started, and counts as a change after it. A snapshot also waits until
the program has recorded the objects that it found when it started. So the
records of an object never go back to an older state, and a query of changes
sees only real changes.

A record also names the chart version and the image of the Agent. They are the
values of its spec, which the operator pins when it first reconciles the
Agent, so they change when the Agent is upgraded. Records from a telemetry
program of CetiRun v0.2.2 or earlier have neither. For example, the versions
of the current Agents:

```kusto
AgentInventory()
| summarize Agents = count(), Names = make_set(AgentName, 10)
    by Cluster, AgentType, ChartVersion, Image
| order by Cluster asc, AgentType asc, ChartVersion asc
```

A record also names the monthly budget of the Agent's AI Gateway key.
`KeyBlocked` says whether the AI Gateway blocks the key, as the operator last
read it back. This covers a block for a suspension or for a policy without
models, and a block outside CetiRun. While a block waits to be applied or
changes its reason, or a read of the key fails, the record keeps its earlier
value. It is empty while the operator knows of no key. The spend is not in the
inventory: `GatewayRequests()` has it.

`AgentPolicyInventoryHistory()` has each record of an Agent Policy with the AI
Gateway access of its Agents. It names their default and maximum monthly
budget, GitHub Copilot, the shared models, and the request limits of each key.
Records from a telemetry program of CetiRun v0.2.2 or earlier have none of
these fields. `Accepted` is the condition of the recorded generation, and is
empty until the operator has assessed that generation. For example, each change
of the budget of an Agent:

```kusto
AgentInventoryHistory()
| where isnotnull(BudgetUSD)
| order by Cluster asc, AgentUid asc, RecordTime asc
| extend Changed = Cluster != prev(Cluster) or AgentUid != prev(AgentUid) or BudgetUSD != prev(BudgetUSD)
| where Changed
| project RecordTime, Cluster, AgentName, Owner, Policy, BudgetUSD
```

Treat the content of Agent output as untrusted: an Agent can print any text.
The columns above come from the collector and the API server.

The telemetry program also writes a record of each Team with its skill
entries. The Skill Marketplace worker writes a line each time the current
release of the skills of a Team changes. The line names the repository commit
and the version of each skill of the release. `TeamInventoryHistory()` and
`SkillReleases()` read these records and lines. For example, the releases of
the skills of each Team, newest first:

```kusto
SkillReleases()
| project Timestamp, Cluster, TeamName, Release, Commit, Published, MissingSkills
| order by Cluster asc, TeamName asc, Timestamp desc
```

The telemetry program also writes a record of each Sandbox. The record has the
type, the named pool and the generation of the Sandbox, and the status of its
`Ready` condition. This condition says if the prerequisites of the Sandbox,
such as its runtime and its HOME StorageClass, are ready.
`SandboxInventoryHistory()` reads these records.

`Pool` is empty for a Sandbox that uses the default registration of its type.
Records from a telemetry program of CetiRun v0.2.3 or earlier have no pool. The
`Sandbox` column of `AgentInventory()` names the Sandbox of each Agent. For
example, the current Agents of each Sandbox type and pool:

```kusto
let sandboxes = SandboxInventoryHistory()
    | summarize arg_max(RecordTime, Action, SandboxType, Pool) by Cluster, SandboxName
    | where Action != "delete";
AgentInventory()
| where isnotempty(Sandbox)
| join kind=leftouter sandboxes on $left.Cluster == $right.Cluster, $left.Sandbox == $right.SandboxName
| summarize Agents = count() by Cluster, SandboxType, Pool
| order by Cluster asc, SandboxType asc, Pool asc
```

## Query functions

The cluster template creates these functions:

| Database | Function | Rows |
|---|---|---|
| `CetiRunLogs` | `GatewayRequests()` | One AI Gateway call with its Agent, owner, Team, model, tokens, spend, routing and outcome. No request or response content. `CallOrigin` is `health_check` for LiteLLM's own probes, the origin of the classifier for the classifier call of a router, and empty for a client's call. `CopilotRoute` is `true` when a GitHub Copilot route of the owner answered the call |
| `CetiRunLogs` | `GatewayDailyUsageV2`, a materialized view | The AI Gateway calls, failed calls, tokens and spend of one day per cluster, Agent, AI Gateway user, owner, Team, model, provider and provider model, GitHub Copilot route and call origin, from the creation of the view. It keeps 400 days by default, longer than the request log |
| `CetiRunLogs` | `GatewayCoverage`, a materialized view | The number of AI Gateway heartbeats, and of request lines at the completion time of their calls, in 5 minutes per cluster and Pod, from the creation of the view, with the time when the first line of each row arrived. Each Pod writes one heartbeat in each interval. It keeps its rows as long as `GatewayDailyUsageV2` |
| `CetiRunLogs` | `GatewayCoverageGaps(cluster, fromTime, toTime)` | One 5-minute interval of the period whose AI Gateway request lines can be missing, with the reason |
| `CetiRunLogs` | `PortalChanges()` | One change made through the Portal: the user, the action, the object, the names of the changed fields, and the outcome. No field values |
| `CetiRunLogs` | `KubeEvents()` | One Kubernetes event version |
| `CetiRunLogs` | `AgentInventoryHistory()`, `AgentInventory()` | Each record of an Agent's namespace, owner, Team, Agent Policy, chart version, image and key budget; the current Agents |
| `CetiRunLogs` | `AgentPolicyInventoryHistory()` | Each record of an Agent Policy, with the budget, the model access and the request limits that it gives its Agents |
| `CetiRunLogs` | `SandboxInventoryHistory()` | Each record of a Sandbox's type, named pool, generation and `Ready` status |
| `CetiRunLogs` | `InventorySnapshots()` | One complete inventory snapshot of a kind, per cluster |
| `CetiRunLogs` | `TeamInventoryHistory()` | Each record of a Team's Agent Policy, role and skill entries, with the digest of its Skill Marketplace selection |
| `CetiRunLogs` | `SkillReleases()` | One release of the skills of a Team that became current: its selection digest, the repository commit, each skill as `name@version`, and the selected skills that the worker could not publish. A release that becomes current again, for example after a revert, gets another row |
| `CetiRunAgents` | `AgentLogsWithOwner()` | Agent output with the Agent, owner and Team that had the namespace at the time |
| `CetiRunAgents` | `SandboxEgressRefusals()` | One connection that the egress proxy of a Sandbox Agent refused for a blocked host name, with the Agent, owner and Team at the time, the name and the destination address |
| `CetiRunMetrics` | `CollectionHealth(window)` | One check of the collection per cluster, with `Status` `OK`, `Warning` or `Failed` |
| `CetiRunAudit` | `AuditEvents()` | One audit event of the AKS API server: user, source address, verb, object, and answer. Only with the [audit events](infrastructure.md#kubernetes-audit-events) of the cluster template |

The template also creates the tables that these functions read, so that the
functions work before the first rows arrive. For example, the spend of each
Agent today:

```kusto
GatewayRequests()
| where Timestamp > startofday(now()) and CallOrigin != "health_check"
| summarize Calls = count(), Spend = sum(Spend) by Agent, Owner, Team, Model
```

And the spend of each Team by month, also for months before the retention of
the request log:

```kusto
GatewayDailyUsageV2
| where CallOrigin != "health_check"
| summarize Spend = sum(Spend) by Month = startofmonth(Day), Team
```

The name of an Agent and the alias of an owner can repeat. A new Agent can get
the name of a deleted Agent, and users from two domains can have the same
alias. To count each Agent or user once, group by `AgentUid` or `UserId`.
`UserId` is the AI Gateway user of the key:

- Since CetiRun v0.2.0, the owner's Entra tenant and object IDs, as
  `<tenant>/<object>`. An Agent without them has `agent:<Agent UID>`.
- Before v0.2.0, the owner's alias. The rows of these calls keep it.

`CopilotRoute` separates the calls that the owner's GitHub Copilot
subscription paid for. Their `Spend` is the list price that the AI Gateway
charges to the budget. Refer to
[What the budget counts](budgets.md#what-the-budget-counts). For example, the
spend of the shared models for each user by month:

```kusto
GatewayDailyUsageV2
| where CallOrigin != "health_check" and not(CopilotRoute)
| summarize Spend = sum(Spend), Owners = make_set(Owner) by Month = startofmonth(Day), UserId
```

Earlier cluster templates created the view `GatewayDailyUsage`, without these
columns. Refer to [Azure Data Explorer](infrastructure.md#azure-data-explorer).

A time without rows of `GatewayRequests()` can be a time without calls. It can
also be a time whose request lines did not reach the database, for example
because the collection stopped. With the request log, each AI Gateway Pod
writes a heartbeat line every 5 minutes. The heartbeats take the same way as
the request lines.

`GatewayCoverage` counts the heartbeats in intervals of 5 minutes, so a Pod
has one heartbeat in each interval. It also counts the request lines, at the
completion time of each call like `GatewayRequests()`. It keeps the time when
the first line of each row arrived.

The heartbeats sample the collection. `GatewayCoverageGaps()` lists the
intervals of a period whose request lines can be missing, with one of these
reasons:

| Reason | Meaning |
| --- | --- |
| `collection not observed` | No Pod has heartbeats in the interval and in the intervals before and after it. The collection stopped, or it stopped or started again in the interval, or the AI Gateway did not run. The current interval has this reason until the heartbeats of the next interval arrive. The interval in which the view started, and the intervals before it, always have this reason: they can have lines that arrived before the view. |
| `missed heartbeat` | A Pod that ran in the interval lacks its heartbeat in it, in the interval before it, or in the interval after it. A Pod runs from its first heartbeat to its last in the whole view, also through days without its heartbeats. The collection can have lost lines of that Pod. A Pod needs no heartbeat before its first interval or after its last. |
| `request lines removed` | The `Gateway` table holds fewer request lines of the interval than `GatewayCoverage` counted, both at the completion time of the calls. The retention of the logs database removed them, which counts from the ingestion of a line, or a deletion did. A higher retention does not restore them. `GatewayRequests()` lacks calls of the interval. |

In an interval without a reason, a usage of zero means that no calls were
recorded and no heartbeat gap was detected. For example, the gaps of the last
day:

```kusto
GatewayCoverageGaps("example-cluster", ago(1d), now())
```

Use the name of the cluster that the `Cluster` column shows. The daily totals
of `GatewayDailyUsageV2` stay after the request lines expire. For them, only
the reasons `collection not observed` and `missed heartbeat` count. The times
before the AI Gateway image that writes heartbeats, and the times up to the
interval in which the view started, have no coverage.

The heartbeats show the collection at the times when the Pods wrote them. Lines
that are lost between two heartbeats that arrived leave no gap. The same is
true for lines that a Pod writes after its last heartbeat, for example before
its node fails. `CollectionHealth()` reports the lines that the collector
dropped.

`CollectionHealth()` checks the last 15 minutes by default:

- Platform or AI Gateway logs still arrive, and the metrics of the collector
  still arrive.
- Each ready node that sent metrics in the last day still sends them. If a node
  does not, the check gives `Failed` and names it. A node without a connection
  cannot report its unsent data. Thus, only this check shows the failure while
  the tunnel to an AKS Flex site is down.
- The collector dropped no log lines, and no backlog was refused: no data was
  refused because a write-ahead log was full. ADX-Mon also measures a budget
  for each table, but the chart does not enforce these budgets, so they refuse
  no data.
- The oldest unsent data is not older than 10 minutes. Older data gives
  `Warning`, and data older than 30 minutes gives `Failed`.
- The uploads of the ingestor to ADX succeed. A failed upload gives `Warning`:
  the ingestor tries it again.
- The ingestor reports healthy. When it does not, the check shows the reason,
  for example `MaxDiskUsageExceeded` for a full write-ahead log. Before
  ADX-Mon v0.4, the ingestor reports no reason.
- No container in `cetirun-system`, `cetirun-credentials`, or `cetirun-istio`
  restarted more than three times in an hour.

The `Platform and Gateway logs arrive` check looks at rows ADX ingested from
either table in the last day. If it finds any, `Value` gives the seconds
since the last ingestion. The check stays `OK` while rows arrive within the
window, even when ADX is catching up on old logs.

`Detail` shows both the time since the last ingestion and the age of the
newest event (`Timestamp`). These can come from different rows. It marks the
event as stale if it is older than the window and reports an unknown event
time if no timestamp is available. `Metrics arrive` uses the sample time of
the collector's latest heartbeat.

A counter that has not counted yet counts as zero, and a metric table that
does not exist yet reads as empty. The function does not read the Agent logs
database. To see warnings and failures:

```kusto
CollectionHealth() | where Status != "OK"
```

A cluster that stops sending stays `Failed` until its newest row is a day
old. After that, the cluster is not in the result. The chart's alerter can
send an alert for each failed check. Refer to [Alerts](#alerts).

### Verify log arrival and event age in ADX

Use three synthetic rows that a test ADX deployment ingested into `Platform`
or `Gateway` in the last five minutes. For each run, use three distinct
`Cluster` IDs that appear in no other rows ingested into either table in the
last day. Another row could mask a null `Timestamp`.

| Example `Cluster` | `Timestamp` at query time | Expected event detail |
| --- | --- | --- |
| `check-fresh` | 5 to 10 minutes ago | Event age of 5 to 10 minutes, without `stale` |
| `check-old` | 1 to 2 hours ago | Event age of 1 to 2 hours, marked `stale` |
| `check-null` | `datetime(null)` | `event time unknown` |

Run the installed function in `CetiRunMetrics` with a 15-minute window.
Replace the example IDs with those of the test rows.

```kusto
CollectionHealth(15m)
| where Check == "Platform and Gateway logs arrive"
| where Cluster in ("check-fresh", "check-old", "check-null")
| project Cluster, Status, Value, Detail
```

Fail the check if any ID is missing or appears more than once. All three
rows must have `Status` set to `OK` and `Value` between 0 and 300 seconds.
`Detail` must show the time since ingestion and the event detail above.

### Changes made through the Portal

The Portal writes Agents, Teams, Agent Policies, Sandboxes, and Secrets with
its own service account. So the
[audit events](infrastructure.md#kubernetes-audit-events) of the AKS API
server name the Portal, not the user. For each change made through the Portal,
the Portal writes an audit line that names the user. `PortalChanges()` reads
these lines and keeps each line once. For example, who changed Agent Policies
in the last 7 days:

```kusto
PortalChanges()
| where Timestamp > ago(7d) and Action startswith "admin.policy."
    and Outcome in ("succeeded", "unknown")
| project Timestamp, ActorAlias, ActorObjectId, Action, TargetName, Fields, Outcome
| order by Timestamp desc
```

`ActorObjectId` and `ActorTenantId` identify a user also when aliases repeat.
They are empty when the Portal does not verify the user's token. `Fields` names
the changed fields, never their values. When a request failed after part of its
change took effect, `AppliedFields` names the fields, or the parts of the
change, whose writes took effect.

A refused change has the outcome `rejected` and its `ErrorCode`. A request that
only confirmed the same change of another administrator has the outcome
`observed`. For the actions and the outcomes, refer to
[Audit lines](../reference/portal-api.md#audit-lines).

## Dashboard

`app/cetirun-observability/dashboards/cetirun.json` is an Azure Data Explorer
dashboard with two pages:

- **AI Gateway**: calls, failures, spend and tokens by Agent, owner and Team;
  calls over time; tokens by model; failed calls by error; latency by model.
  LiteLLM's health check probes are left out.
- **Platform health**: `CollectionHealth()`, container restarts, Warning
  events with CetiRun's namespaces first, the current Agents, and the node
  file systems, the fullest first.

To use it:

1. In the file, replace both `clusterUri` values with your Kusto cluster's
   query URI. The two data sources are the logs and metrics databases; change
   their `database` values if you renamed them.
2. Open [Azure Data Explorer dashboards](https://dataexplorer.azure.com/dashboards)
   in the tenant of the Kusto cluster. Choose **New dashboard**, then
   **File** > **Replace dashboard with file**, and save it.
3. Choose your clusters in the **Cluster** parameter, and save that as the
   default.

Readers of the dashboard need the `Viewer` role on the logs and metrics
databases. It does not read the Agent logs database.

## Alerts

The chart runs the ADX-Mon alerter when you name a service that receives the
alerts. With `make deploy`, add the `alerter` block to `observability`:

```yaml
observability:
  # clusterName, adx and ingestorClientId, as in "Set it up with make deploy"
  alerter:
    endpoint: https://alerts.example.com
    clientId: <alerter-client-id>
    destination: example-team
```

The chart then creates these `AlertRule` objects. Each one queries this
cluster at its interval, 5 minutes by default, and sends an alert for each row
that it finds:

| Rule | An alert for each | Values under `alerter.rules` |
| --- | --- | --- |
| `cetirun-collection-health` | Check of `CollectionHealth()` with the status `Failed` | `collectionHealth` |
| `cetirun-gateway-failures` | Cluster where more than 25% of the AI Gateway calls of clients failed in 15 minutes, with at least 20 calls. Calls that the AI Gateway refuses itself before it calls a provider, for a key, a model, a budget, or a request limit, do not count. An outage of its database counts. A call that LiteLLM sent on after a failed attempt counts once, with the outcome of its last attempt. Its attempts share the AI Gateway's ID of the request, which a client cannot choose | `gatewayFailures`: `failedShare`, `minimumCalls` |
| `cetirun-failed-agents` | Agent in the phase `Failed`, from the inventory | `failedAgents` |
| `cetirun-full-volumes` | Volume claim with less than 10% free space, such as the HOME volume of an Agent | `fullVolumes`: `usedShare` |
| `cetirun-full-node-file-systems` | File system of a node, of 1 GiB or more, that is more than 85% full | `fullNodeFileSystems`: `usedShare` |
| `cetirun-budget-refusals` | AI Gateway key whose calls the AI Gateway refused for a budget, among the refusals that reached ADX in the two intervals before the run. The key of an Agent goes by the Agent, another key by its hash. Off by default | `budgetRefusals` |

Each rule also has the values `enabled` and `interval`. The chart creates the
rules on volumes and on node file systems only while the collector keeps their
metrics. These are `kubelet_volume_stats_available_bytes` and
`kubelet_volume_stats_capacity_bytes`, and `container_fs_usage_bytes` and
`container_fs_limit_bytes`.

A record or a sample can take a few minutes to reach ADX. The rules on failed
Agents, volumes, and node file systems use the newest record or sample of each
object. They skip one that is older than two snapshot or scrape intervals and
`alerter.ingestionDelay`. The delay is 10 minutes by default.

The alerter sends an alert again on each run while its condition holds, with
the same `CorrelationID`. It sends nothing when the condition ends: a receiver
can resolve an alert that stops arriving.

ADX-Mon gives each run of a rule the interval before the time that the run
starts. It keeps the schedule of the rule while a run starts less than an
interval late. A run that starts late leaves out what arrived between the
previous run and the start of its own interval. The rule on budgets therefore
reads the refusals of two intervals. A refusal can then be in two runs, and
their alerts for its key have the same `CorrelationID`. A refusal can still be
missed when no run of the rule succeeds for more than two intervals, for
example while the alerter is down.

With `make deploy`, set the values of the rules under
`platform.values.cetirun-observability.alerter.rules`. For example, to also
alert on budgets:

```yaml
platform:
  values:
    cetirun-observability:
      alerter:
        rules:
          budgetRefusals:
            enabled: true
```

The alerter keeps running a rule as it first read it until the generation of
the rule changes. Helm creates the rules again at each upgrade, and a new rule
starts at the same generation. After you change the values of a rule, restart
the alerter:
`kubectl rollout restart deployment cetirun-adx-mon-alerter --namespace <platform namespace>`.

The alerter posts each alert as JSON to `<endpoint>/alerts`. It counts only
`201 Created` as delivered. When you remove the `alerter` block, `make deploy`
removes the alerter but keeps the `AlertRule` objects, because Helm does not
delete the resources of its hooks. A rule that you disable stays too. Delete
them with
`kubectl delete alertrules --namespace <platform namespace> --selector app.kubernetes.io/name=cetirun-adx-mon-alerter`,
or one rule by its name.

| Field | Content |
| --- | --- |
| `Destination` | `destination` of the `alerter` block |
| `Title` | What is wrong, and where |
| `Severity` | `3`, and `4` for the budget refusals |
| `Summary` | The detail, and links that run the query in Azure Data Explorer |
| `Description` | Where to see more |
| `Source` | The namespace and the name of the `AlertRule` |
| `CorrelationID` | `<platform namespace>/<rule>://<rule>/<cluster>`, followed by the check, the Agent UID, the volume claim, the node and the device, or the hash of a key without an Agent |
| `CustomFields` | The cluster, and what the alert is about: the check, the Agent with its UID, owner alias, and Team, the volume claim, the node and the device, the key alias and the hash of a key without an Agent, or the counts of calls |

When a query fails, the alerter sends an alert with the title
`Alert <namespace>/<rule> has query errors on <Kusto endpoint>`. The alerter
uses its own managed identity, with the `Viewer` role on the logs and metrics
databases only.

To alert on more, create `AlertRule` objects with a
`database`, an `interval` of at least `30s`, and a `query`. The alerter reads
the rules of all namespaces every minute. It skips a rule with a shorter
interval and logs `Skipping invalid AlertRule`; the status of that rule keeps
its last result. The query must project `Title` and `Severity`, and can
project `Summary`, `Description`, and `CorrelationId`. The alerter puts
`<namespace>/<rule>://` in front of each correlation ID, and sends the other
columns as custom fields.

The directory
[`app/cetirun-operator/observability`](/app/cetirun-operator/observability/README.md)
has example Prometheus rules for the Sandbox status metrics of the Operator,
with `promtool` tests. Adapt the rules as their README shows, then load them
into your own Prometheus that scrapes the Operator. The rules alert when a
scrape target is missing or down, when the collection of the metrics fails, and
when an Agent reports `EnforcementLost`.

Also watch these signals of the platform:

- The ready replicas of the Sandbox admission server. Its webhooks refuse
  writes when it is not available.
- The `Ready` and `IngressReady` conditions of the Agents.
- The errors and the spend of the AI Gateway.
- The expiry of the certificates. Refer to
  [Certificates and credentials](certificates.md).
- The use of the HOME volumes and of the AI Gateway database.
- The use of the node file systems.
- The node counts of the node pools, compared with their maximum counts.

## Prerequisites

- A Kusto cluster. By default, the
  [cluster template](infrastructure.md#azure-data-explorer) creates one, with
  the three databases, their query functions, and the ingestor's managed
  identity.
- A user-assigned managed identity for the ingestor, with a federated
  credential for the subject
  `system:serviceaccount:<platform namespace>:cetirun-adx-mon-ingestor` and
  the cluster's OIDC issuer. The `observabilityNamespace` parameter of the
  cluster template sets this namespace. Keep it equal to `platform.namespace`.
- The roles `User` and `Ingestor` for that identity on each of the three
  databases. The ingestor creates the tables and its own functions when data
  first arrives. It needs no `Admin` role.
- The `admins` role of that identity on the functions `prom_increase`,
  `prom_rate` and `prom_delta` of the metrics database. The ingestor alters
  them each time it starts, and Kusto lets only a function's creator or an
  admin alter it. The cluster template creates the functions and grants the
  role. If you prepare the databases yourself, run for each function:
  `.add function prom_increase admins ('aadapp=<ingestor-client-id>;<tenant-id>')`.
  Without the role, only the first CetiRun cluster's ingestor starts.
- If you prepare the databases yourself, also run the scripts in
  `infra/cluster/modules/adx/`, each in its database:
  - `cetirun-logs.kql`, then `cetirun-gateway-usage.kql` and
    `cetirun-gateway-coverage.kql`, in the logs database
  - `cetirun-metrics.kql`, `cetirun-health.kql`, and `adxmon-functions.kql` in
    the metrics database
  - `cetirun-agents.kql` in the Agent logs database
  - `cetirun-content.kql` in `CetiRunContent`, if the AI Gateway keeps its
    content in Azure Data Explorer

  Before you run them, replace `__LOGS_DATABASE__` in `cetirun-health.kql`
  and `cetirun-agents.kql` with the name of the logs database. Replace
  `__RETENTION_DAYS__` in `cetirun-gateway-usage.kql` and
  `cetirun-gateway-coverage.kql` with the days that the views keep. Also set the
  ingestion batching policy of each database. The template sets 30 seconds.
- For the alerter, a user-assigned managed identity with a federated
  credential for
  `system:serviceaccount:<platform namespace>:cetirun-adx-mon-alerter`, and
  the `Viewer` role on the logs and metrics databases. The cluster template
  creates it with `adxAlerter: true`.
- For the Portal's usage report, a user-assigned managed identity with a
  federated credential for
  `system:serviceaccount:<platform namespace>:cetirun-portal`, and the
  `Viewer` role on the logs database. While the identity has the role, the
  database holds the data of this CetiRun cluster alone. Refer to
  [The Portal's usage identity](#the-portals-usage-identity).
- Outbound HTTPS from the platform namespace to the Kusto cluster, its
  `ingest-` endpoint, the Azure Storage endpoints of ADX ingestion, and Entra
  ID. With the alerter, also to the alert receiver.
- Pods can reach port 10250 of the IPv4 address of their node. The collector
  scrapes the kubelet at the address in its Pod's `status.hostIP`, on AKS nodes
  and on AKS Flex nodes behind NAT alike.

## Set it up with make deploy

`make deploy` requires the `observability` block of the environment file:

```yaml
observability:
  clusterName: example
  adx:
    endpoint: https://<kusto-cluster>.<region>.kusto.windows.net
    databases:
      logs: CetiRunLogs
      metrics: CetiRunMetrics
      agentLogs: CetiRunAgents
  ingestorClientId: <ingestor-client-id>
```

The outputs `adxClusterUri` and `adxIngestorClientId` of the cluster template
are its `adx.endpoint` and `ingestorClientId`. The optional `alerter` block
turns the alerter on; refer to [Alerts](#alerts). The optional `portal` block
lets the Portal read the AI Gateway usage; refer to
[The Portal's usage identity](#the-portals-usage-identity).

The optional `content` block sends the prompts and responses of the AI Gateway
to a database of their own. The spend log in PostgreSQL then keeps none:

```yaml
observability:
  # clusterName, adx and ingestorClientId, as above
  content:
    clientId: <content-client-id>
    database: CetiRunContent    # The default
```

It sets the AI Gateway's `content` values with the `clusterName` and the Kusto
cluster above. With `adxContent`, the cluster template creates the database
and the identity; its outputs `adxContentDatabase` and `adxContentClientId` are
`database` and `clientId`. Without the block, the spend log keeps prompts and
responses for seven days.

`clusterName` names this CetiRun cluster in every row. Several CetiRun clusters
can share one Kusto cluster. `make deploy` does not call Azure: it does not
examine the Kusto cluster or the roles of the identity. The ingestor examines
them when it starts, and stops if a database is missing.

To use the chart without `make deploy`, set `cetirun-observability.enabled:
true` in the platform values. Also set `clusterName`, `adx.endpoint`,
`adx.databases`, and `ingestor.clientId` under `cetirun-observability`. You can
also install `app/cetirun-observability/chart` in the platform namespace.

The chart generates the TLS certificate of the ingestor with a Helm `lookup`,
and it keeps that certificate. A tool that renders without access to the
cluster, for example `helm template`, generates a new certificate each time.
The collectors then refuse the ingestor until they restart. With such a tool,
set `ingestor.tls.secretName` to a Secret that you supply.

## The Portal's usage identity

With the optional `portal` block, the Portal reads the AI Gateway usage of this
cluster from the logs database. It reads with a managed identity of its own:

```yaml
observability:
  # clusterName, adx and ingestorClientId, as above
  portal:
    clientId: <portal-usage-client-id>
```

The block sets the Portal's `usage` values with the `clusterName`, the Kusto
cluster, and the logs database above. The identity needs a federated
credential for `system:serviceaccount:<platform namespace>:cetirun-portal`
and the `Viewer` role on the logs database. With `adxMode: create` and
`adxPortalUsage: true`, the cluster template creates it. Its output
`adxPortalUsageClientId` is `clientId`.

Kusto grants a role on a whole database, not on the rows of one cluster. With
the `Viewer` role, the identity can read every table of the logs database.
These tables include the platform logs, the ingress access log, and the
inventory.

So the role has a prerequisite: the logs database holds the data of this
CetiRun cluster alone. No other cluster writes to it while the identity has the
role. It also keeps no data that another cluster wrote earlier. The daily usage
views and `GatewayCoverage` keep their rows for 400 days by default, longer
than the request lines.
`adxMode: create` makes new databases for this cluster, but another
installation can still use them, for example with `adxMode: existing`. If you
do not know the history of a logs database, use a new one for this cluster.

A role stays with an identity when the Portal changes to another identity. To
change the identity, do these steps:

1. Give the new identity its federated credential and the `Viewer` role.
2. Set its client ID in the `portal` block, and run `make deploy`. The Portal
   Pods restart with the new identity.
3. If the cluster template created the old identity, set `adxPortalUsage` to
   `false` in the saved parameters of the cluster template. Otherwise, its next
   deployment gives the old identity the role again.
4. Remove the role of the old identity, and make sure that it has no role left.
   Use the `.drop` and `.show` commands below, with the old client ID.

A role also stays on its database when the collection moves to another logs
database or Kusto cluster. To move it, do these steps:

1. Before you change `observability.adx`, record the endpoint and the logs
   database that the Portal reads. Its Deployment shows them:

   ```bash
   kubectl -n <platform-namespace> set env deployment/cetirun-portal --list | grep '^USAGE_ADX_'
   ```

2. Give the Portal's identity the `Viewer` role on the new logs database. The
   prerequisite above applies to that database too.
3. Change the values of `observability.adx`, and run `make deploy`.
4. The identity keeps its role on the recorded database. Before another
   CetiRun cluster writes to that database, do the next steps there.

Before another CetiRun cluster writes to a logs database that the Portal read,
do these steps. `<logs-database>` is that database, and you run the commands on
its Kusto cluster. Without a move, that is the database of
`observability.adx.databases.logs`, by default `CetiRunLogs`, at
`observability.adx.endpoint`. After a move, use the endpoint and the database
that you recorded. The principals of the new database say nothing about the
earlier one.

1. If the Portal still reads this database, remove the `portal` block from the
   environment file, and run `make deploy`. The Portal stops reading the usage.
2. If the cluster template created the identity, set `adxPortalUsage` to
   `false` in its parameters. Otherwise, its next deployment gives the role
   again.
3. Remove the role of the identity, and of every identity that the Portal used
   before. Step 2 does not remove a role. As an admin of this database, on its
   Kusto cluster, run this command for each client ID:

   ```kusto
   .drop database <logs-database> viewers ('aadapp=<portal-usage-client-id>;<tenant-id>')
   ```

4. Make sure that no identity of the Portal, current or earlier, has a role on
   this database. For each client ID, this command returns no rows:

   ```kusto
   .show database <logs-database> principals
   | where PrincipalFQN startswith "aadapp=<portal-usage-client-id>"
   ```

   If you do not know every client ID that the Portal used, list all principals
   of the database. Check that none of them is an identity of the Portal:

   ```kusto
   .show database <logs-database> principals
   | project Role, PrincipalDisplayName, PrincipalFQN
   ```

You can also delete the identities that the Portal no longer uses, for example
`<clusterName>-portal-usage` once the Portal stops reading the usage.

When the Portal starts, it looks for AI Gateway rows of another cluster in the
logs database. It reads the `Gateway` table, the daily usage views, and
`GatewayCoverage`. The views keep their rows longer than the table: when the
lines of an AI Gateway without calls expired, only `GatewayCoverage` holds its
heartbeats. If the Portal finds such a row, it turns the usage report off. This
check finds a configuration error. It does not limit the identity, and it does
not remove the role.

If the Portal cannot read the database, for example before the role exists, it
checks again after 30 seconds. It then doubles the wait, up to 10 minutes. The
Portal log shows the result:

| Log message | Meaning |
| --- | --- |
| `Usage report reads the AI Gateway usage from Azure Data Explorer` | The check passed. |
| `Usage report is off` | The database also holds rows of another cluster, or the configuration is incomplete. For example, the workload identity webhook did not set the variables of the Pod. The log names the reason. For rows of another cluster, remove the role with the steps above. |
| `Usage report: cannot check the logs database yet` | The Portal could not read the database. The error names the cause, for example a missing role or federated credential. |

With the role, the Portal reads the usage from the daily usage view
`GatewayDailyUsageV2`, and the coverage from `GatewayCoverageGaps()`. Each user
sees the usage of the user's Agents, and Portal administrators see the usage of
the cluster. Refer to
[AI Gateway usage](../reference/portal-api.md#ai-gateway-usage).

To use the Portal chart without `make deploy`, set `usage.enabled`,
`usage.clusterName`, `usage.adx.endpoint`, `usage.adx.database`, and
`usage.adx.clientId` under `cetirun-portal` in the platform values. The cluster
needs workload identity.

## Data loss and limits

- The collector keeps a write-ahead log of at most `collector.maxDiskUsage`
  bytes on the node. If the ingestor or ADX is unavailable for longer than
  that log holds, the collector drops new data. It never stops a workload.
- The ingestor keeps at most 1 GiB of the data that it receives in memory.
  Above that, it asks the collectors to send again later, and they keep the
  data in their write-ahead logs. ADX-Mon also sets the memory limit of Go in
  the ingestor to 90% of the memory limit of its container. The chart gives
  the ingestor a memory limit of 2Gi (`ingestor.resources`), which leaves room
  for both. A limit near 1 GiB can stop the ingestor for lack of memory.
- Delivery is at least once: a row can appear twice.
- ADX replaces a dynamic value larger than 1 MB with null. A very long log
  line can lose its body.
- Data reaches ADX some time after the log line or the scrape. The collector,
  the ingestor, and ADX each collect data for up to 30 seconds before they
  send it.
- When the collector first starts on a node, it also reads the container log
  files that the node already has. It reads back to the oldest file that the
  node keeps. It records its position in `collector.hostPath`, so a new collector
  Pod continues from there.
- In the same way, it reads the kubelet and containerd journal from the oldest
  entry that the node keeps. The first upload of each node can be large.
- ADX-Mon does not collect Kubernetes events itself. The telemetry program
  writes them; by default, warnings and events about CetiRun resources and
  namespaces.
- The log of the Skill Marketplace worker keeps the first 100 lines with the
  same message in each second, and then one line in 100. When the releases of
  more than 100 Teams change in one second, `SkillReleases()` can lack some of
  them.

## Size Azure Data Explorer

On a test cluster with four nodes and two Agents, the collection wrote these
amounts each day:

| Database | Rows | Data before compression |
|---|---|---|
| Metrics | About 13 million | About 5.6 GB. The container metrics of the kubelet and the Pod state of kube-state-metrics are the largest tables |
| Logs | About 200,000 | About 190 MB. The AI Gateway, with LiteLLM's health check probes, the platform, and the node journal write most of it |
| Agent logs | Some hundreds | Less than 1 MB. It grows with what the Agents print |

Kusto compresses this data about ten times. The metrics grow with the number
of containers, and the logs with the use of the AI Gateway and the Agents. The
file systems of a node add about 42 series, or 60,000 rows a day. When
the collection starts on a node, it also sends the kubelet and containerd
journal that the node keeps. On the test cluster, this was about 350,000 rows
and 125 MB for four nodes.

The default SKU of the cluster template, `Dev(No SLA)_Standard_E2a_v4`, has one
engine node, no SLA, and one ingestion slot. Use it for evaluation, and give each
CetiRun cluster in testing a Dev cluster of its own. With one CetiRun cluster, a
log line reached ADX in about 80 seconds. With two CetiRun clusters on one Dev
cluster, it took 12 to 20 minutes while one of them sent its nodes' old log
files.

For production data, use the Standard tier with at least two instances. For
example, set these parameters of the cluster template with `adxMode: create`:

```bicep
param adxSkuName = 'Standard_E2ads_v5'
param adxSkuTier = 'Standard'
param adxSkuCapacity = 2
```

A Standard cluster costs more than a Dev cluster: Azure Data Explorer also
charges for each of its vCores. Select the size for your ingestion and queries,
as
[Choose an optimal compute SKU](https://learn.microsoft.com/azure/data-explorer/manage-cluster-choose-sku)
describes.

## When data is late or missing

When logs are late, check both ages in `Detail` even if the arrival check is
`OK`. A recent ingestion with a stale event can indicate a backlog.

```kusto
CollectionHealth() | where Check == "Platform and Gateway logs arrive"
```

1. **Logs or metrics stop arriving.** Check that the ingestor Pod is ready,
   and read its log. A missing database or a missing role stops the ingestor
   when it starts.
2. **The ingestor backlog grows, or its uploads fail.** ADX takes the data more
   slowly than it arrives, or refuses it. Run
   `.show ingestion failures | where FailedOn > ago(1h)` in each database. In
   the Azure portal, read the metric *Ingestion utilization* of the Kusto
   cluster. A cluster that is too small needs a larger SKU or more instances.
3. **Only the collector backlog grows.** The collectors lose their connection
   to the ingestor. Check its Service, its NetworkPolicy, and the
   `cetirun-adx-mon-ingestor-tls` Secret. The `Host` column of
   `AdxmonCollectorWalSegmentsMaxAgeSeconds` names the nodes whose collectors
   fall behind.
4. **The collector drops log lines, or a backlog is refused.** One source writes
   more than the collection can send. Find the table that grows fastest:

   ```kusto
   union withsource = Table Platform, Gateway, Ingress, Telemetry, Kubelet, Containerd
   | where ingestion_time() > ago(1h)
   | summarize Rows = count() by Table, Namespace, Pod
   | top 10 by Rows
   ```

   Run the same query in the Agent logs database on `AgentLogs`. Stop the
   source, for example by suspending its Agent. Or leave it out:
   `logs.agents.enabled`, `logs.node.enabled`, and `metrics.drop` do that for a
   whole class of data. For more room on the node, raise
   `collector.maxDiskUsage`.

## Azure Monitor

CetiRun does not use Container Insights or Azure Monitor managed Prometheus.
The cluster template turns both off, also on a cluster that an earlier
template created with them. [Infrastructure](infrastructure.md#identity-images-and-collection)
lists the workspaces and data collection rules of an earlier template, which a
deployment does not delete. It also shows how to upgrade a platform whose
installed release still holds the AI Gateway's PodMonitor of managed
Prometheus.

On Kata node pools with the node image `AKSAzureLinux-V3katagen2-202610.30.1`
or later, Container Insights and managed Prometheus collect nothing from those
nodes. Their `addon-token-adapter` container needs the legacy iptables `nat`
table, which the kernel of these images does not provide, so it restarts in a
loop. The CetiRun platform and its Agents run on those nodes. The ADX-Mon
collector does not depend on that container. On a cluster that still runs the
add-on, to find the affected pods:

```bash
kubectl get pods -n kube-system -o wide | grep -E 'ama-(logs|metrics-node)-' | grep -v Running
```
