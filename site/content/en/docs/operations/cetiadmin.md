---
title: "CetiAdmin"
description: "Examine the access of the CetiAdmin operations Agent, configure its inputs, or disable it."
weight: 32
---

CetiAdmin is a Hermes Agent that the operator installs to operate the
platform. It diagnoses the platform and manages Agents with `kubectl` and
`helm`. CetiAdmin uses its own Kubernetes ServiceAccount, its own AI Gateway
key, and its own monthly budget.

The operator chart and `make deploy` enable CetiAdmin by default
(`cetiadmin.enabled: true`). An installation stops with an error until you
supply the inputs of CetiAdmin or disable it.

A [standard Agent](../concepts/glossary.md#standard-agent) is an Agent that
does not select a policy-bound Team or a Sandbox. A
[Sandbox Agent](../concepts/glossary.md#sandbox-agent) runs in a Sandbox of
its policy-bound Team. Refer to
[Policy-bound Teams](policy-teams.md).

> **Warning:** CetiAdmin can read the Secrets of every standard Agent and run
> commands in its Pods. Its owner can tell CetiAdmin to use this access. Before
> you supply the inputs of CetiAdmin, examine its [access](#access) and select
> its owner. If the deployment does not need CetiAdmin,
> [disable it](#disable-cetiadmin).

## How CetiAdmin runs

- The operator creates an Agent and a Team with the name in
  `cetiadmin.instanceName`, `cetiadmin` by default. The Agent runs in the
  namespace `cetirun-<instanceName>`.
- The owner is the user in `cetiadmin.owner`, and must be a Portal
  administrator. The owner opens CetiAdmin in the Portal under
  **Admin → CetiAdmin**. **My Agents** does not list it. The page has the
  **Overview** of the Agent and the buttons **Agent UI**, **Terminal**, and
  **Desktop**.
- **Agent UI** signs the owner in to the Hermes Webapp. If the owner opens the
  Webapp address directly, the Webapp asks for a username and a password. Use
  the username `cetirun` and the **Hermes API / Webapp Key** from the
  **Overview**. Refer to
  [Open a Hermes Agent](../getting-started/first-instance.md#open-a-hermes-agent).
- Other Portal administrators see the status, the conditions, the
  configuration, and the usage of CetiAdmin on the same page. Only the owner
  can open CetiAdmin, and restart, suspend, or resume it.
- The deployment configures CetiAdmin. In the Portal, the owner can restart,
  suspend, and resume CetiAdmin, but cannot edit, upgrade, or delete it. The
  **Admin → Agents** pages do not edit or delete it either. Admission refuses
  these changes also for a cluster administrator.
- To change the model of CetiAdmin, set `cetiadmin.model.default` and run
  `make deploy` again. CetiAdmin then restarts once. To remove CetiAdmin,
  [disable it](#disable-cetiadmin).
- CetiAdmin does not count toward the limit of Agents of its owner
  (`features.maxInstancesPerUser` of the Portal).
- CetiAdmin uses the model in `cetiadmin.model.default`, `auto` by default. Its
  AI Gateway key starts with the budget in
  `cetiadmin.model.initialMonthlyBudgetUSD`. GitHub Copilot is disabled by
  default (`cetiadmin.model.githubCopilot: false`).
- The built-in `cetiadmin` skill gives the model the operations procedures.
- CetiAdmin manages all standard Agents of this operator. There is no Agent or
  Team allowlist.
- The monitor (`cetiadmin.monitor.enabled`) runs scheduled health checks. It is
  on by default and runs every 6 hours (`cetiadmin.monitor.schedule`). It keeps
  the results in CetiAdmin, or it sends them to one Slack channel. A run first
  checks whether the state that it checks changed, and it ends there when the
  state did not change; see [Runs without a change](#runs-without-a-change).
  `cetiadmin.monitor.model` can run it on another model than `model.default`;
  see [Model use and budget](#model-use-and-budget).
- CetiAdmin needs the admission server. While Pods of an earlier admission
  version remain, for example during an upgrade, the operator stops CetiAdmin.
  It starts CetiAdmin again after that. One replaced admission Pod, for example
  during a node drain, does not stop CetiAdmin. While no replica of the admission
  Deployment is available, the cluster rejects the changes that CetiAdmin makes.
  It also rejects the changes that stop CetiAdmin. As a result, CetiAdmin
  continues to run and can read. When a replica is available again, the operator
  stops CetiAdmin and starts it again.

The `cetiadmin` Team supplies only context. Users can select this Team for
their own Agents, but the Team gives these Agents no CetiAdmin access.

## Model use and budget

CetiAdmin uses many tokens. Each request carries the `cetiadmin` skill, its
references, and the output of the earlier commands. These numbers come from one
test installation; yours depend on the number of Agents and on what CetiAdmin
finds:

| Use | Requests | Input tokens |
| --- | --- | --- |
| One interactive request | 1 | About 47,000 |
| One complete monitor run | 12 to 21 | About 0.8 to 1.6 million |
| One complete monitor run that finds no new problem | 14 | About 0.9 million |

A monitor run that ends after its change check sends two requests. Each of them
carries the monitor prompt and the `cetiadmin` skill, like an interactive
request, but no output of earlier commands.

- With the `auto` router as `model.default`, every request of a monitor run
  went to the `REASONING` tier, the most expensive tier of that installation.
  The classifier of the router took the long monitor prompt for a reasoning
  task. Set `cetiadmin.monitor.model` to a fixed model that the key of
  CetiAdmin may use, for example a mid-tier model, and the monitor runs on that
  model. Interactive work keeps `model.default`. The chart has no default for
  `cetiadmin.monitor.model`, because the models differ in each installation.
- The default schedule, `every 6h`, is 4 runs a day. If each of them is
  complete, that is about 4 million input tokens a day, or about 120 million in
  a month of 30 days. For example, at 2 USD for each million input tokens, the
  input of the monitor alone then costs about 240 USD a month, more than a
  monthly budget of 100 USD. Where little changes, most runs end after their
  change check, but at least one run a day is complete. Choose the schedule,
  the model of the monitor, and the budget together. To turn the monitor off,
  set `cetiadmin.monitor.enabled: false`.
- `cetiadmin.model.initialMonthlyBudgetUSD` is the monthly budget of the AI
  Gateway key of CetiAdmin when the operator creates the key. A platform
  administrator can change it later in the AI Gateway console; refer to
  [Budgets](budgets.md). When the key reaches its budget, each model request
  of CetiAdmin fails, also the requests of the monitor. The Portal shows the
  spend and the budget of the key, and **Budget reached**; refer to
  [Read the spend](budgets.md#read-the-spend).

### Runs without a change

Each monitor run starts with a change check, a script that sends no model
request. It reads the state that the monitor checks: the phase, suspension,
maintenance, and conditions of each Agent; the workloads, Pods, PVCs, Services
with their ports and endpoints, routes, and network policies in the Agent
namespaces and in the other namespaces whose Pods CetiAdmin may list, such as
those of `cetiadmin.platformReadNamespaces`; the nodes; the cluster-wide Cilium
policies; and the delivery destination of the monitor. It leaves out CetiAdmin
itself, times, messages, addresses, and the replacement of a clean, healthy
Pod. A Pod that is unhealthy or has restarted counts with its name and UID, as
does each PVC, and a container restart is a change. The labels of a Pod count
only as the network policy selectors that select it. The ready endpoints of
each Service port count by the workload of their Pods and by those selectors:
a DNS Pod that loses the labels of the DNS peers of a policy is a change, also
when a standby Pod outside the Service gets them, and so is an endpoint that
moves to a Pod of another workload. Another label, or a healthy replacement in
the same workload, is not.

The run ends after the check when each read of the check succeeded, the state
is the same as in the last complete run, that run is less than 24 hours old,
the issue state that it saved is unchanged and has no issue with the fault
`Unassessed`, the complete run before it found the same state and the same
issues, and no Slack report waits for its delivery check. Otherwise the run is
complete. At its end, it reads the state again, and it records that state with
the issue state that it saved only when the state is still the one that the
check read. A change that began and ended while the run diagnosed is seen by
neither read, so a complete run alone never lets a later run skip. A check that
fails makes the run complete, and after a complete run that could not record
its state, or that was the first to find its state or its issues, the next run
is complete too.

A read of the check that fails or is denied makes each run complete until it
succeeds, because a complete run can read the same state in another way, for
example a route by its name. A complete run that cannot judge an object of that
state, because a request about it failed or timed out, saves it as an issue
with the fault `Unassessed`, and each run is complete until a run judges it.

So the monitor reports a change of that state at the next run, as before. A
problem that does not change that state waits for the next complete run, within
about a day: for example a full disk, errors in the logs of a Ready Pod, or a
failed request that only CetiAdmin's own requests show. A run that you start
with **Trigger now** in the CetiAdmin Webapp also starts with the check; to
check everything now, ask CetiAdmin for a health check in a chat. The check
keeps `monitor-digest.json` and `monitor-digest-pending.json` in the state
directory of the monitor, `HERMES_HOME/cetiadmin`.

## Access

The operator gives the CetiAdmin ServiceAccount these Kubernetes permissions:

| Scope | Permissions |
| --- | --- |
| Namespace of each standard Agent | Read all Secrets (`get`, `list`, `watch`). Run `kubectl exec` in the Agent Pods. Delete Pods to restart them. Create and change Secrets and ConfigMaps. Change Services, StatefulSets, and Deployments. Write Events. Expand PVCs. Read Pod logs and the diagnostic resources. |
| Namespace of each Sandbox Agent | Read Pod logs and the diagnostic resources. Write Events. Expand PVCs. No Secret access and no `kubectl exec`. |
| Namespace of CetiAdmin, `cetirun-<instanceName>` | Read Pod logs and the diagnostic resources. No Secret access, no `kubectl exec`, and no writes. |
| Namespaces in `cetiadmin.platformReadNamespaces` | Read Pod logs and the diagnostic resources. |
| Cluster | Read the cluster-scoped diagnostic resources. Create, update, and patch Agent resources. |

The diagnostic resources are an explicit list of resource types, with `get`,
`list`, and `watch`. Examples are Pods, Events, ConfigMaps, Nodes, Namespaces,
RBAC objects, CustomResourceDefinitions, admission configuration, and network,
Istio, storage, and CetiRun resources. The list does not include Secrets.

When the environment file does not set `cetiadmin.platformReadNamespaces`,
`make deploy` sets it to the namespaces that it installs or uses. These are the
platform namespace, the Istio namespaces of the environment file, and
`kube-system`.
CetiAdmin can then examine the operator, the AI Gateway, the Portal, the
admission server, Istio, and CoreDNS. To give it no platform namespace, set the
list to `[]`. A chart installation without `make deploy` uses `[]` by default.
A change of the list restarts CetiAdmin once.

Kubernetes RBAC and the CetiAdmin admission webhooks enforce these
permissions. The admission webhooks check writes and `kubectl exec`, for
example the target Pod and the fields that CetiAdmin can change. They do not
check reads. CetiAdmin gets no write access to itself, to the platform
components, to the credential stores, or to a retained migration source.

The admission webhooks allow a PVC change only when it increases the storage
request. They refuse the increase for an Agent in a named pool and for a claim
of an NFS StorageClass (provisioner `nfs.csi.k8s.io`), because there a larger
request does not add space. CetiAdmin escalates these requests to the
administrator of the pool or of the storage.

At least every 30 seconds, the operator checks the registration of these
webhooks, and makes a server-side dry run to check that they answer. When a call
fails before the webhooks answer, for example because the network drops it, the
operator tries two more times. When the check fails, the operator withdraws the
access of CetiAdmin and stops it until the check passes again.

CetiAdmin can create an Agent only for an owner whom the platform already
knows. A live Agent of that owner must have both owner annotations,
`agentidentity.cetirun.microsoft.com/owner-tenant-id` and
`agentidentity.cetirun.microsoft.com/owner-object-id`. The new Agent copies
these annotations, the alias, and the email of that Agent. It also needs a
Team other than the CetiAdmin Team. The Portal records the owner annotations
when it creates an Agent for a verified owner. Older Agents can lack them.

As a result, CetiAdmin can read these Secrets of each standard Agent:

- The AI Gateway key (`ai-gateway-virtual-key`)
- The native authentication Secret, for example `gateway-token`
- The GitHub Copilot token of the owner (`github-copilot-token`)

The operator does not copy registry credentials to a standard Agent that
CetiAdmin can access. CetiAdmin can still read a pull Secret
(`registry-pull-<uid>`) that was copied before CetiAdmin got this access. Refer
to [Permissions](../reference/agent-harness.md#permissions).

With `kubectl exec`, CetiAdmin can also read the files in the HOME of a
standard Agent, for example its sessions and its private memory. The data that
CetiAdmin reads can go into its model context. The AI Gateway sends this
context to the model provider. By default, the AI Gateway also keeps the request
in its spend logs. Refer to
[Data collection](../security/_index.md#data-collection).

Sources: [permissions](/app/cetirun-operator/internal/cetiadmin/permissions.go),
[operator values](/app/cetirun-operator/chart/values.yaml), and
the [cetiadmin skill](/app/cetirun-operator/internal/cetiadmin/assets/skills/cetiadmin/SKILL.md).

### Exec exception

The agent chart of each Agent renders a policy that denies `kubectl exec`
in the Agent namespace. Refer to
[Kubernetes exec restriction](../security/_index.md#kubernetes-exec-restriction). The
chart template has no fixed exception. When CetiAdmin is enabled, the operator
adds a match condition at runtime to the policy of each standard Agent. This
condition exempts the CetiAdmin ServiceAccount. The operator removes the
condition when CetiAdmin loses access to the Agent, for example when you
disable CetiAdmin.

## Confirmation tiers and rate limits

The `cetiadmin` skill sorts the operations of the model into tiers:

- **No confirmation:** health checks, bounded logs, restarts of eligible Pods
  of standard Agents, native authentication rotation, and recovery of failed
  Helm releases. A Pod is eligible when a restart can repair its failure, for
  example a crash loop. A restart does not repair a DNS, network, or route
  failure.
- **Administrator confirmation:** batch creation, planned version upgrades,
  rollback without a fault, changes to resource limits, and PVC expansion.
- **Out of scope:** changes to RBAC, policies, identity, platform
  configuration, and CetiAdmin itself, and the deletion of Agents or data. The
  skill leaves these changes to another authorized principal.

The skill also sets rate limits, for example 30 Kubernetes API writes and 10
`kubectl exec` calls each minute. It tells CetiAdmin to use `kubectl exec` only
in the Agent that it diagnoses, and not to send model requests from an Agent:
such a request adds a conversation to the history of the owner and spends the
budget of the Agent.

> **Warning:** These tiers and rules are instructions to the model. They
> are not an approval service, and the platform does not enforce them. Only
> Kubernetes RBAC and admission limit what CetiAdmin can do. Give the owner role
> only to a person who is permitted to have the [access](#access) of CetiAdmin.

## Configure CetiAdmin

With `make deploy`, configure CetiAdmin under
`platform.values.cetirun-operator.cetiadmin` in the environment file. When
CetiAdmin is enabled, its owner and its initial monthly budget are necessary.
`make deploy` reads the Kubernetes API audience and addresses from the cluster,
unless you set them.
[CetiAdmin values](../reference/helm.md#cetiadmin-values) gives the format and
the default of each value. `make deploy` also examines these rules:

- `owner.alias` is equal to `ownerAlias`.
- `owner.tenantID` is equal to `identity.tenantId`.
- The API server accepts a ServiceAccount token for `kubernetes.apiAudience`.

For a complete example, the monitor, Slack delivery, and the migration from an
older administration Agent, refer to
[Configure CetiAdmin](/app/cetirun-platform/README.md#configure-cetiadmin).

If you install the operator chart without `make deploy`, an enabled CetiAdmin
also needs the admission server, even when `sandboxAdmission.enabled` is
`false`. [CetiAdmin values](../reference/helm.md#cetiadmin-values) lists the
inputs of the admission server. Every CA certificate in
`sandboxAdmission.caBundle` must be within its validity period and include
`basicConstraints CA:TRUE` and `keyUsage` with `keyCertSign`, or the
post-install and post-upgrade CetiAdmin check hook (`cetirun-cetiadmin-check`)
fails. Refer to [The admission certificate](policy-teams.md#the-admission-certificate).

Owner access also needs Portal ID-token verification. For separate chart
installations, configure the Portal's `agentIdentity.tenantId` and
`agentIdentity.portalClientId`, even if Agent Identity and Agent Tools are off.
The tenant must match `cetiadmin.owner.tenantID`. Opening the Agent UI also
requires the Portal's `istio.internalAuthMTLS` and the separate Istio chart's
`portalAuth.mtls` configuration. `make deploy` supplies these settings; the
platform chart rejects an incompatible bundled CetiAdmin/Portal configuration.

The Portal shows CetiAdmin only under **Admin**, so the owner must be a Portal
administrator. `make deploy` adds `owner.objectID` to the Portal's
`admins.objectIDs`. For separate chart installations, add it yourself. The
platform chart refuses a configuration that enables CetiAdmin and the Portal
without it.

The Portal reads `admins.objectIDs` only when it starts. A Helm upgrade that
changes the list, for example the `make deploy` run that enables CetiAdmin,
restarts the Portal Pods. If you change the ConfigMap of the list in another
way, restart the Portal, so that the owner can open the **Admin** pages:

```bash
kubectl rollout restart deployment/cetirun-portal -n cetirun-system
```

The API audience is cluster-specific. When the environment file does not set
`cetiadmin.kubernetes.apiAudience`, `make deploy` uses the service account
issuer that the API server publishes. Before it writes, `make deploy` asks the
API server to review a ten-minute token for the audience. It does so for an
explicit audience too. If the API server refuses the token, `make deploy` stops
and asks for an audience that the API server accepts. For a direct Helm chart
installation without `make deploy`, read the published issuer from the cluster
first (for example, the OIDC issuer URL on an OIDC-enabled AKS cluster):

```bash
kubectl get --raw /.well-known/openid-configuration
```

Use the `issuer` value only if the API server accepts a ServiceAccount token
for it; an API server DNS name such as `https://kubernetes.default.svc` is not
always accepted.

Without `cetiadmin.kubernetes.apiEgressCIDRs`, `make deploy` reads the ready
addresses of the API server from the EndpointSlices of the `default/kubernetes`
Service. It does so only for the default `cetiadmin.kubernetes.apiServer`, the
in-cluster Service. For another API server address, set the addresses that it
resolves to.

While CetiAdmin runs, the operator does the same check about every ten minutes.
When the API server refuses the token, the CetiAdmin Agent is `Failed`. Its
`KubernetesAPIReady` condition gives the audience and the answer of the API
server. If a later check cannot run, or the Pod restarts, the refusal stays
until a review accepts the token. The check of a Helm installation or upgrade
then waits for CetiAdmin, and names the refusal if it times out. The
configuration steps of a chart installation are in the
[platform configuration example](/app/cetirun-platform/README.md#configure-cetiadmin).

## Disable CetiAdmin

For a new installation, disable CetiAdmin in the environment file before the
first `make deploy`:

```yaml
platform:
  values:
    cetirun-operator:
      cetiadmin:
        enabled: false
```

The operator then does not create the CetiAdmin Agent.

For an installation that has CetiAdmin, do these steps:

1. In the environment file, set
   `platform.values.cetirun-operator.cetiadmin.enabled` to `false`. Keep the
   other CetiAdmin fields.
2. Examine the plan. This command does not connect to the cluster:

   ```bash
   make deploy-plan DEPLOY_CONFIG=/absolute/path/environment.yaml
   ```

   The plan shows `"enabled": false` in its `cetiadmin` section.
3. Run the deployment as an admission administrator. While the installation
   has CetiAdmin, only admission administrators can change its configuration, as
   [Before you upgrade](upgrade.md#before-you-upgrade) describes.
   **Connected, mutating:**

   ```bash
   make deploy DEPLOY_CONFIG=/absolute/path/environment.yaml
   ```

The operator removes the access of CetiAdmin and stops its Agent. It keeps the
Agent, its HOME, and its installation records, so that you can enable
CetiAdmin again. The Agent reports `Ready=False` with reason `CetiAdminDisabled`.
After shutdown is confirmed, the Agent and installation controllers stop
periodic retries. Relevant resource changes can still trigger a check, and
Helm's check and stop hooks still verify safe shutdown during upgrades and
removal. Before you remove the operator, disable CetiAdmin. Refer to
[Disable CetiAdmin before removing the Operator](/app/cetirun-platform/README.md#disable-cetiadmin-before-removing-the-operator).

To install the operator chart directly without CetiAdmin, set
`cetiadmin.enabled: false`.
