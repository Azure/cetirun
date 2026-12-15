# Remediation playbooks

Diagnose a failure before changing its target. Use the current Agent UID,
namespace UID, runtime, release, and resource binding. Apply
[operational constraints](operational-constraints.md) to every attempt.
Forbidden, conflict, changed identity, and unknown write outcomes stop automatic
retries. Record evidence without complete Secrets, user logs, or credentials.

## Agents on Flex pools or NFS HOME

The storage and network steps of these playbooks assume AKS nodes and Azure
Disk HOME volumes. Before you run such a step, read the Sandbox of the Agent
and the StorageClass of its HOME PVC:

```sh
kubectl --context cetiadmin get agents.cetirun.microsoft.com "$CETIADMIN_TARGET_NAME" -o jsonpath='sandboxUID={.status.sandbox.sandboxUID} sandboxRef={.spec.sandboxRef} team={.spec.team}{"\n"}'
kubectl --context cetiadmin get sandboxes.cetirun.microsoft.com -o custom-columns=NAME:.metadata.name,UID:.metadata.uid,TYPE:.spec.type,POOL:.spec.pool
kubectl --context cetiadmin -n "$CETIADMIN_TARGET_NAMESPACE" get pvc -o custom-columns=NAME:.metadata.name,STORAGECLASS:.spec.storageClassName
kubectl --context cetiadmin get storageclasses -o custom-columns=NAME:.metadata.name,PROVISIONER:.provisioner,SERVER:.parameters.server,SHARE:.parameters.share
```

The Sandbox of the Agent has the UID in `status.sandbox.sandboxUID`. Before the
Operator records it, use `spec.sandboxRef`, or the `spec.defaultSandboxRef` of
the Agent's Team. An ordinary Agent has no Sandbox. Use the PVC that the
running Pod mounts as HOME: `home` for a Sandbox Agent, and usually
`data-cetirun-<instance>-0` for an ordinary Agent.

- When the Sandbox sets `spec.pool`, the Agent runs in a named pool, for
  example on AKS Flex nodes outside the AKS node pools. The administrator of
  the pool operates its nodes, network, and storage.
- When the StorageClass of the HOME PVC has the provisioner `nfs.csi.k8s.io`,
  HOME is a directory of an NFS export. `df` and the kubelet volume metrics
  show the whole export, which other Agents can share. The size of the PVC
  does not limit HOME, and a larger PVC adds no space.

For such an Agent, diagnose and report the symptom with its evidence, then
escalate to the administrator. Name the pool and the StorageClass, and for NFS
its server and share. Do not grow the PVC or raise `persistence.size`. A DNS,
route, or AI Gateway failure of an Agent in a named pool can come from the
network between the pool and AKS: report the pool with it. Do not change the
nodes, network, or storage of the pool.

## CrashLoopBackOff

Detect `status.containerStatuses[].state.waiting.reason=CrashLoopBackOff` in
the actual failing container. Read bounded current and previous logs and its
last termination reason:

```sh
kubectl --context cetiadmin -n "$CETIADMIN_TARGET_NAMESPACE" logs "$CETIADMIN_TARGET_POD" -c "$CETIADMIN_TARGET_CONTAINER" --since=15m --tail=200
kubectl --context cetiadmin -n "$CETIADMIN_TARGET_NAMESPACE" logs "$CETIADMIN_TARGET_POD" -c "$CETIADMIN_TARGET_CONTAINER" --previous --tail=200
kubectl --context cetiadmin -n "$CETIADMIN_TARGET_NAMESPACE" get pod "$CETIADMIN_TARGET_POD" -o json
```

- For `OOMKilled`, follow the OOM branch below.
- For invalid configuration, correct only already-authorized intent. A new
  configuration/resource decision requires confirmation. Missing managed
  authentication belongs to the Operator's reconstruction path below; do not
  create a substitute Secret.
- For a transient failure with no persistent configuration cause, an ordinary
  bound Pod on a healthy source can use a normal, graceful Pod deletion and
  controller recreation. Verify the exact Pod UID immediately before the
  operation, its controller ownership, current target binding, node health,
  HOME writer identity, and absence of suspension, migration, or maintenance.
  Set both the Pod UID and its current resourceVersion as deletion
  preconditions. On conflict, observe the workload again; do not retry by
  name, force-delete, or set a zero grace period.
- If the source/writer is unknown, or the target is protected, use its existing
  supported recovery path or escalate. Do not weaken exec or admission rules.

After an eligible restart, observe the replacement identity and require Running
and Ready continuously for 60 seconds. If the crash recurs, escalate instead
of restarting indefinitely. The normal Ready-only retained restart API is not
assumed to work for CrashLoopBackOff.

## OOMKilled

Read the named container's memory limits, recent termination reasons, restart
counts, and workload Events. Do not assume a counter from another container
or a replaced Pod belongs to the same failure series. An eligible ordinary Pod
can receive one autonomous restart using the checks above.

If OOM occurs more than three times in one hour, escalate. Propose a justified
limit increase, obtain confirmation, and update permitted Agent intent rather
than patching an arbitrary live workload. Verify the effective Pod limits and
stability after reconciliation. Do not silently change global resource defaults.

If Helm reports the correction as deployed but the old Pod still has the
failed limits, compare its `controller-revision-hash` with the StatefulSet's
`status.updateRevision`. An ordinary single-replica built-in Agent can wait
for the Operator to gracefully replace that stale, unready Pod. Look for the
`StalledRolloutPodReplaced` event, then verify the replacement's revision,
limits, readiness and original HOME claim. Do not race the Operator with a
second deletion. If it cannot establish ownership or node health, escalate;
never force-delete the Pod or recreate the StatefulSet or PVC.

## ImagePullBackOff

Inspect the exact image reference, image pull Events, and the current
registry-binding status. Distinguish unavailable images, denied pulls,
bad coordinates, and scheduling problems. Report the failing image and
sanitized error to the administrator. Do not read registry credential stores,
copy another imagePullSecret, log in to a registry, or change repository access.

## Helm maintenance handoff

Use native read commands for the exact bound release:

```sh
helm status "$CETIADMIN_TARGET_RELEASE" --namespace "$CETIADMIN_TARGET_NAMESPACE" --kube-context cetiadmin
helm history "$CETIADMIN_TARGET_RELEASE" --namespace "$CETIADMIN_TARGET_NAMESPACE" --kube-context cetiadmin
```

`helm get`, including values, manifest, and hooks, can contain sensitive data.
Inspect only necessary fields locally and keep recovery material private.
Never include complete release Secrets or values in an Event or report.

For a stuck release, complete this sequence for one ordinary target:

1. Determine the current Agent UID/RV, latest release revision, and supported
   object set. Exclude CetiAdmin, platform releases, protected Sandbox,
   deleting targets, and active migration. Prove that an old Helm writer or
   hook is no longer running; a fixed delay is not that proof.
2. Conditionally submit `spec.suspended=true` and `spec.helm.maintenance`
   containing a stable `requestID` and `expectedRevision`, without other
   changes of the Agent intent. Save the previous suspension state. Suspension
   alone is not permission to run Helm writes.
3. Wait for matching `status.helmMaintenance` phase `Held`, request ID, observed
   generation, and revision. Verify that the Operator stopped normal release
   writes, confirmed all HOME writers and old hooks stopped, and installed
   startup blocking for every workload creator. Do not rely only on an old
   `HelmMaintenanceReady=True` condition.
4. Do not run `helm rollback` or `helm upgrade` on the Agent release. A native
   action also patches release objects that CetiAdmin cannot write, for example
   the Istio `Sidecar` and the Agent's `ValidatingAdmissionPolicy`, so it fails
   part way. The Operator applies its own release when the handoff ends, so the
   result of a native action would not remain anyway.
5. If the latest revision is `pending-install`, `pending-upgrade`, or
   `pending-rollback`, mark it `failed` with the repair helper of the stuck
   release branch. This is the only Helm write of CetiAdmin in `Held`.
6. Clear only this maintenance request conditionally while preserving
   `suspended=true`. The Operator enters `Reapplying`, rejects further
   CetiAdmin Helm writes, invalidates stale configuration, and reapplies
   authoritative Agent intent with `DisableHooks=true`. `Wait=false` is not a
   substitute for no hooks. If the held revision is still pending then, the
   Operator marks it `failed` itself before it reapplies.
7. Wait for this request's `Released` state, current intended configuration,
   and zero runtime replicas. Startup remains blocked. Only then submit a
   separate authorized resume and verify this generation's Ready state. Do not
   resume a previously user-suspended target or clear an external key block.
   If the resume shows `Blocked`, for example with `MaintenanceResumeBlocked`
   while the AI Gateway is unavailable, do not suspend the target again: the
   Operator retries the checks of the same resume.

If the handoff is absent or fails, do not issue native writes. A timeout,
disconnect, unknown command result, incomplete old writer, revision conflict,
or incompatible immutable field leaves the target stopped for inspection.
`Blocked` records missing or conflicting completion evidence. It does not permit
aborting a handoff that reached `Held`. The Operator retries a failed preflight
only when no write was submitted. Before its first write, the restoration also
checks that the quotas of the namespace have room for all the objects that it
creates, and sends each create as a dry run, which admission must accept and
keep as the release has it. Admission may not give such an object another
owner or make a ConfigMap immutable either, since the Operator could then not
confirm the object. A first write that Kubernetes refused, for example for an
expired token, a quota, or a revision that another writer created first, or
throttled, or that the Operator stopped before it sent it or could not send
without a connection, submitted nothing either, unless an earlier send of it
got no definite answer. In these cases the request shows `Blocked` with
`MaintenanceApplyUnconfirmed` until a retry succeeds, for example once a quota
has room, or once a webhook that cannot run a dry run declares
`sideEffects: None` or `NoneOnDryRun`.
Do not clear the request or resume merely
because a timeout elapsed. Another administrator can continue the same request
after it reaches `Held`. A request that stays `Blocked` before `Held`, for
example with `MaintenanceWriterUnconfirmed` or `MaintenanceRevisionChanged`, can
be withdrawn after the requester confirms and `status.helmMaintenance` names
the request: clear only this request conditionally while preserving
`suspended=true`. If the status never showed the request `Held`, the Operator
confirms that its earlier Helm write finished, stops the Agent's workloads, and
blocks its AI Gateway key, then removes its markers and record and clears
`status.helmMaintenance`; until then the request stays `Blocked`, for example
with `MaintenanceWriterUnconfirmed`. If an earlier released handoff of the
Agent has not resumed, the Operator first checks that its release and live
objects still match; otherwise the request stays `Blocked` with
`MaintenancePreviousReleaseUnconfirmed` for an administrator. If the status
showed it `Held`, the Operator releases it as usual, also when a failed check
shows it as `Blocked` now. The target stays suspended until a separate
authorized resume. No running model is required.
While a released target stays suspended, submit configuration changes with a
fresh maintenance request, or resume first.

The handoff does not add a human approval to an already-authorized autonomous
fault repair. Planned upgrades, proactive rollback, and new choices still
require confirmation. Never reuse one request ID for a different recovery target.

## Release stuck in pending-upgrade or pending-install

Read native status, history, revision metadata, and old-operation evidence.
Do not read every Secret by prefix. Use the maintenance handoff. The Operator
remains the chart writer.

The Operator's restoration renders the current Agent intent with zero replicas
and must match both the pending revision and the last deployed one. Keep the
Agent intent in the request; do not put another image or Chart in it. The hook
Job of the Agent chart runs the Agent image, and the restoration cannot change
hooks. A recovery that needs another image or Chart is a planned change; report
it.

Before it grants `Held`, the Operator prepares that stopped release from the
current Agent intent and platform settings, plans it against the held revision
as the restoration will once that revision is marked `failed`, and runs the
checks of the restoration: the objects and hooks of the release, the fields
that it may change, the live objects that it binds, the live state of the
objects that it does not write, such as NetworkPolicies, which must already
match the release, and the objects that it writes, as the update of Helm writes
them, which Kubernetes must accept and keep as the release has them; the
Operator sends each such update as a dry run first. The update keeps the fields
that only the live object has, such as a key of a ConfigMap or a Service port
with another number, so it may not change the data of an immutable ConfigMap,
put a key in both the data and the binary data of a ConfigMap, or leave two
Service ports with one name. Admission may not change such an update either,
for example to another image pull policy, since the restoration then could not
confirm its readback. An update whose dry run admission cannot run stays
unvalidated, with `MaintenanceRestorationUnvalidated`: a webhook that is
called for it must declare `sideEffects: None` or `NoneOnDryRun`. If the
restoration could not release the handoff, the request stays `Blocked` before
`Held`, for example with `MaintenanceRestorationIncompatible`,
`MaintenanceRestorationUnvalidated`, `MaintenanceManifestUnbound`, or
`MaintenanceConfigurationUnavailable`.
Withdraw it as described above. The Operator marks a pending revision `failed`
in the next ordinary upgrade of the Agent once the Operator Pod that wrote it
has ended. Report anything else to an administrator.

Within matching `Held`, use the shipped
`/opt/cetirun/cetiadmin/scripts/repair_helm_release.py` integration for the
latest revision when it is `pending-install`, `pending-upgrade`, or
`pending-rollback`. Its job is to verify the exact latest revision Secret
UID/RV, fixed Helm 3.22 encoding, pending status, a finished history, and the
ended old operation, then mark both label and encoded status `failed`. Before a
`pending-install` revision, every revision must be `failed`. Before a
`pending-upgrade` or `pending-rollback` revision, no other revision may be
pending, and the history must be contiguous, except for the last deployed
revision, which Helm keeps when it prunes the failed revisions after it; a
success that stopped between its two status writes leaves that revision
`superseded`. The helper preserves values and history and never fabricates
`deployed`. Save the original object only as a private, sensitive recovery
artifact through that helper's supported interface. Then clear the request,
and the Operator's restoration applies the release.

The helper is supplied by the runtime integration, not by this Markdown skill.
Read its shipped `--help` for finalized flags and supported input files. Do not
invent a shell replacement, delete revision Secrets, or use `helm uninstall`
when the helper is absent, incompatible, or cannot prove its preconditions.
Finish with the handoff's Reapplying, Released, and separate resume checks.

If the request stays `Blocked` with `MaintenanceWriterUnconfirmed`, the Operator
cannot yet confirm that the writer of the pending revision has ended. A revision
that the Operator writes names the Operator Pod that wrote it. Once that Pod no
longer exists or has terminated, the handoff reaches `Held`, and an ordinary
upgrade of the Agent also recovers the revision by itself. The age of a
revision is no such evidence, and a revision that names no Operator Pod, for
example one written with the Helm CLI, stays pending. The request also waits
while another Operator Pod cleans up after a failed or abandoned revision of
the release, until that Pod has finished or ended. It also waits while a Job in
the Agent's namespace has not finished, also a suspended Job that never
started, because the restoration and the repair helper require every Job there
to have finished. Do not run Helm writes outside the handoff; report a request
that stays `Blocked` to an administrator.

## Release failed

Record the failed revision, sanitized Helm error, relevant Pod/Events, and
Agent conditions. Report the cause and recovery choices. A failed revision is
not permission to retry indefinitely or uninstall. Use a separately justified
fault recovery through the same handoff when the stuck-release branch applies;
otherwise escalate, as in the original failed-release procedure.

## Standard route failure

Inspect `status.accessUrl`, the bound Service and endpoints, actual runtime
profile, current routes, and ingress conditions. A missing route, failed
upstream, authentication denial, and mTLS failure are different causes.
Read the current endpoint and TLS binding rather than assuming a 302 response,
an alias subdomain, or port 18789.

A route that differs from the Agent's Service, for example a VirtualService
destination port that the Service does not have, can come from a write outside
the Operator. A route can also fail with the right destination: its `hosts` or
`gateways` no longer bind it to the host and the ingress Gateway of the
platform, its `exportTo` hides it from the ingress gateway, or a rule matches
other requests or does something else with them. The standard route of an
Agent is the VirtualService `cetirun-<Agent name>` in the namespace of the
Agent. Read only its hosts, gateways, `exportTo`, the match and the action of
each HTTP rule, and its managed-field entries. Do not print other routes or the
rest of this one: headers and annotations can hold values that must not reach
the model and, by default, the spend logs of the AI Gateway.

```sh
kubectl --context cetiadmin -n "$CETIADMIN_TARGET_NAMESPACE" get virtualservice "cetirun-$CETIADMIN_TARGET_NAME" --show-managed-fields -o jsonpath='hosts={.spec.hosts} gateways={.spec.gateways} exportTo={.spec.exportTo}{"\n"}{range .spec.http[*]}match={.match[*].uri} upgrade={.match[*].headers.upgrade} rewrite={.rewrite.uri} redirect={.redirect.uri} {.redirect.redirectCode} route={.route[*].destination.host}:{.route[*].destination.port.number}{"\n"}{end}{range .metadata.managedFields[*]}{.manager} {.operation} {.time} {.fieldsV1}{"\n"}{end}'
```

Each rule prints its URI match with its type, `exact` or `prefix`, and its path;
the `upgrade` header match, which only the WebSocket rule of an OpenClaw Agent
has; and its action: a rewrite URI, a redirect URI and code, or a destination.
Several rules can match the same path. For example, the WebSocket rule and the
301 redirect of an OpenClaw Agent both match `/ui/<Agent name>` exactly: when the
match of the WebSocket rule drifts, its requests reach the redirect, and only
the match type, the path, or the action shows it. The command prints no other
header matches and no header operations of a rule.

Each managed-field entry names a manager and, in `fieldsV1`, the fields that
this manager owns now. The HTTP routes are one field, `f:http` under `f:spec`,
so their owner is the last manager that wrote any part of them, for example a
path, and not necessarily the one that set the wrong match, action, or
destination. Report that owner as the last writer of the HTTP routes; the same
holds for `f:hosts`, `f:gateways`, and `f:exportTo`. A manager whose name starts
with `kubectl`, for example `kubectl-patch`, used kubectl, which the Operator
does not use. The `time` of an entry is the last write of its manager to any of
its fields, so it does not date the wrong value either. Leave who introduced
the wrong value, and when, unknown, unless a record of that change shows it.

Report the outage when you observe it. When the Operator checks the standard
route of a Ready Agent, about every 10 minutes, it writes the hosts, the
gateways, and the HTTP routes again, but not every field: for example, it does
not restore `exportTo` of an ordinary built-in Agent. The check can also fail,
with `IngressReady` `False` and the reason `VirtualServiceFailed`. So read the
route again after a later check with the same command, compare the affected
field in both reads, and report whether it was restored and which entry owns it
now. Do not infer an Operator defect from the time that passed.

For a standard route that drifted, correct only permitted authoritative Agent
intent and let the Operator regenerate the route. Observe a current
reconciliation and the resulting Service/destination/port. A same-value patch
does not prove a new reconciliation occurred. If no supported reconciliation
path is available, report the gap; do not manufacture spec drift or patch an
arbitrary VirtualService. Nonstandard routes, Gateway, Istio control-plane,
NetworkPolicy, CA, or external DNS changes belong to the administrator.

## DNS failure

Check the actual published host, Service endpoints, DNS Events, and CoreDNS
status only in authorized read namespaces. Do not assume every alias uses a
separate subdomain. Report missing discovery permissions distinctly from a DNS
failure. DNS infrastructure repair is always escalated; do not modify CoreDNS,
Istio, node networking, or cluster policies.

When names do not resolve inside one Agent, read every policy that can block its
egress: the Kubernetes NetworkPolicies and the CiliumNetworkPolicies of its
namespace, and the CiliumClusterwideNetworkPolicies of the cluster. A Cilium
policy can deny egress with `egressDeny`, which no Kubernetes NetworkPolicy
shows. Report a policy that you cannot read as missing access.

Test resolution with an actual lookup in the target, for example
`getent hosts <name>`. A TCP connection from the target to the DNS Service
proves nothing: the Istio sidecar of the Pod accepts outbound TCP connections
itself. Do not run commands in another Agent to compare; compare with the state
of CoreDNS and its endpoints instead.

Do not restart the Agent or delete its Pod for a DNS or network failure: the
new Pod has the same failure. A retained restart also upgrades the Helm
release, and the Pod of the chart's pre-upgrade hook needs DNS and istiod too:
the hook times out while the cause lasts, and the Agent then also shows
`Provisioning` with `HelmInstallFailed`.

## Disk usage above 85 percent

Use authorized exec only on a confirmed ordinary target, with the real image
user's HOME. Read `df` for the mounted filesystem, then a bounded `du` listing
to identify where space is used. The usual `/home/vibe` is not universal.
Never infer fullness from PVC capacity.

With an `nfs.csi.k8s.io` HOME, `df` shows the use of the whole NFS export, not
of this HOME. Report it with the bounded `du` total of HOME, and escalate as
[Agents on Flex pools or NFS HOME](#agents-on-flex-pools-or-nfs-home)
describes. The expansion steps below do not apply.

Autonomous cleanup is limited to exact, verified disposable temporary files
or logs in an approved temporary directory. Inspect paths, owners, use, and
size before removal; retain recovery copies when needed. Do not delete a HOME
tree, user sessions, native output/notepad, a PVC, or all files under `/tmp`.
Do not follow symlinks or use recursive wildcards. Age alone does not make
every `*.log` under HOME disposable. If no safe files exist, skip cleanup.

Measure again after cleanup. If use remains above 85% or is above 95%, recommend
expansion and obtain confirmation. Check the actual StorageClass's expansion
support and current PVC ownership. Resolve the HOME mount of the running Pod to
its bound PVC. Increase that PVC's request first, using observed identities and
conditional writes. Never shrink or change reclaim policy, existingClaim, mount
ownership, or volume binding.

For an ordinary target, then raise the capacity intent
`spec.helm.values.persistence.size` to the same size when the chart creates
that PVC. The chart's own claim, `cetirun-<name>-data`, takes its request from
`persistence.size` when `persistence.useStatefulSetVolumeClaim` is false. With
the old size, the next Helm upgrade asks to shrink that PVC, which Kubernetes
refuses. Leave the size of a claim that `persistence.existingClaim` names.

Raise the size for the claim of the StatefulSet's claim template only when the
target's `spec.helm.version` is later than 0.2.2. Charts 0.2.2 and earlier
cannot replace the StatefulSet template. A larger size then makes every later
Helm upgrade of the target fail with an immutable `volumeClaimTemplates` error.
There, keep the size and report that the template keeps the old size. If such a
target already fails that way, confirm and set `persistence.size` back to the
size in its `volumeClaimTemplates`. The PVC and the file system keep their
larger size, so this is not a shrink.

Observe the PVC's resize conditions and the mounted filesystem capacity.
Record a partial or failed expansion rather than assuming the second write or
filesystem resize succeeded. Protected targets without a supported file/resize
interface remain protected; escalate without an exec exception.

## PVC or workload stuck Pending

Read the exact PVC and Pod Events, StorageClass binding mode, capacity,
selected-node/scheduling observations, and applicable CSI/attachment/snapshot
status. A WaitForFirstConsumer PVC can legitimately be Pending before its first
consumer. A StatefulSet or Pod Pending for more than five minutes needs
diagnosis, not blind restart.

Report provisioning errors, exhausted capacity, scheduling constraints,
unavailable nodes, or missing read permissions. Do not alter StorageClass,
PV, node scheduling, volume ownership, or storage infrastructure. Escalate an
unresolved storage/capacity cause to the administrator.

For an Agent in a named pool, the nodes and taints of the pool decide where its
Pod can run. For an `nfs.csi.k8s.io` PVC, the NFS CSI controller creates the
directory of the PVC on the NFS server, for a Flex pool across the network
between AKS and the pool. Escalate with the PVC and Pod Events, as
[Agents on Flex pools or NFS HOME](#agents-on-flex-pools-or-nfs-home) describes.

## Native authentication expired, missing, or inconsistent

First distinguish native UI/API authentication from model access, ingress mTLS,
MCP, Copilot, and provider authorization. Read only the required status and
native-auth metadata for the exact target. Do not print key values or put them
in command arguments. An authentication symptom is not proof that rotating
every key will fix it.

If the referenced native-auth Secret or a managed required field is absent,
let the Operator's authentication reconciliation reconstruct it. Observe its
current result and target restart/readiness. CetiAdmin does not create an
arbitrary Secret or adopt a same-name foreign object.

For an existing Secret that needs an allowed autonomous native-auth rotation,
use `/opt/cetirun/cetiadmin/scripts/rotate_native_auth.py`. The runtime-owned
helper verifies target type, Secret UID/RV, and admitted fields. Hermes uses
`API_SERVER_KEY` and consistent `hermes.env`; ordinary OpenClaw uses
`OPENCLAW_GATEWAY_TOKEN` and its native configuration. Handle the separate
`CETIRUN_AUTH_KEY` according to that helper's current contract, while preserving
all other Secret fields and ownership metadata. Never copy the native key into
the auth key or model key slot as a shortcut.

Read the helper's shipped `--help`; its flags are an integration dependency.
Do not replace it with `openssl` output, `--from-literal`, a whole-Secret apply,
or credentials in a pipeline. On a conflict or unknown rotation result, stop
and inspect before retrying. Finish with the target's supported coordinated
restart, native config/readiness verification, and appropriately authorized
access check. A new Secret resourceVersion alone is not successful recovery.

Do not rotate `CETIRUN_GATEWAY_API_KEY`, another Agent's Virtual Key, Gateway
master/provider keys, Copilot tokens, or Azure/MCP workload identity. Escalate
unavailable model authorization without switching providers or resetting spend.

## Namespace stuck Terminating

After five minutes of unexplained termination, inspect the exact namespace
UID, deletion conditions, finalizers, remaining admitted resource kinds, and
the responsible controllers. Use discovery to bound the list; do not run an
unfiltered all-API/all-namespace loop or dump Secrets. Identify unreadable
resource domains as gaps, not absent blockers.

Report each blocker, who owns it, the affected data, and recovery/backup status.
Another authorized administrator decides the controller-specific cleanup or
finalization procedure. CetiAdmin cannot patch/finalize namespaces, remove
Agent/PVC finalizers, force-delete resources, or supply blanket empty-finalizer
instructions. Observe the administrator's outcome without claiming execution
or data retention that was not verified.

## Platform component failure

If Operator replicas are unavailable, Portal is unhealthy, or Istio ingress
Pods are not Ready, collect bounded status/Events/logs within configured read
namespaces and alert the administrator. Include relevant node, API health,
route, certificate, and DNS observations. Do not restart, scale, or edit the
platform, its permissions, or CetiAdmin itself.

Base each component's verdict on its rollout state, ready replicas, endpoints,
Events, and bounded logs. Keep every failed request from your own Pod, as
`SKILL.md` describes: you do not know which egress rules apply to it, and with
the default settings they block requests to platform Services other than the
AI Gateway and Connections MCP, and to the public host name. A request that got
no answer, because its connection timed out, was refused or reset, its TLS
handshake failed, or the Istio proxy in your Pod answered `upstream connect
error or disconnect/reset before headers` or `upstream request timeout`, was
either blocked by those rules or not answered by its destination, for example a
DNS lookup to the cluster resolver on port 53 that times out. Report the missed
answer and its destination with the component's verdict, and say that its cause
is unknown. It does not contradict Ready Pods with ready endpoints and clean
logs, and it does not confirm them. An error answer, such as a 503 that an AI
Gateway route returns with the AI Gateway's own error, shows a failure: report
the destination, the status, and the start of the body.

A component is `unknown` when your access is missing: you cannot read its
Pods, endpoints, or logs. A container that never started has no logs, and that
is not missing access. When a Deployment has no available replicas and the Pod
status gives the reason, for example `ImagePullBackOff`, report the component
as degraded with that reason, and list the missing logs separately.

## AI Gateway budget spent

`AIGatewayBudgetAvailable=False` with the reason `BudgetExceeded` means that the
spend of the Agent's AI Gateway key in the current period reached its budget.
The AI Gateway refuses each model request of the key until the budget resets.
The key is not blocked, so the Agent can stay `Ready` and `AIGatewayReady` stays
`True`. Read the spend, the budget, and the reset time in `status.aiGateway`
and in the message of the condition. The condition is `Unknown` while the key
is refused for another reason that it names, for example `KeyRecordLost` or
`KeyBlocked`: follow that reason, not the budget.

Report the spent budget as a finding, with these numbers and the reset time.
Do not restart, suspend, or resume the Agent, and do not retry its requests:
none of them restores model access before the reset. Only a larger budget does,
and you cannot set it. Name the setting that decides the budget of this key:

- For a standard Agent, whose Team names no Agent Policy
  (`spec.agentPolicyRef`), and for CetiAdmin: the budget of the key, which a
  platform administrator raises in the AI Gateway console.
- For an Agent of a policy-bound Team without
  `spec.modelAccess.monthlyBudgetUSD`: the default budget of the Agent Policy,
  `spec.modelAccess.gatewayBudget.defaultMonthlyUSD`. A change restarts the
  running Agents of the Agent Policy one time.
- For an Agent with `spec.modelAccess.monthlyBudgetUSD`: that budget, up to
  `maxMonthlyUSD` of the Agent Policy. A higher default of the Agent Policy
  does not change it. An admission administrator changes it while the Agent is
  suspended, as the CetiRun budget documentation describes.

The operator writes the budget from the Agent Policy to the key of a policy-bound
Agent again at its next check, so a change of such a key in the console does not
last. The condition reports only the budget of the key. When model requests fail
with the AI Gateway's budget error while the condition is `True`, the budget of
the AI Gateway team of the Agent can be spent.

## Failure branch index

| Failure | Autonomous scope | Escalation |
| --- | --- | --- |
| Agent in a named pool or with NFS HOME | Read its Sandbox, HOME PVC, and StorageClass; diagnose and report | PVC growth and every node, network, or storage repair of the pool |
| CrashLoopBackOff | Diagnose; one eligible ordinary-target restart | Persistent failure, config decision, unknown source, protected target |
| OOMKilled | Diagnose; eligible restart | More than 3 in 1 hour or any limit change |
| ImagePullBackOff | Read image and Events | Image or registry repair |
| pending-upgrade or pending-rollback | Held, fixed-format status repair without history deletion, then Operator restoration | Unknown writer, conflict, unsupported history, a change that the restoration cannot match, or no compatible helper |
| pending-install | Held, fixed-format status repair without history deletion, then Operator restoration | No compatible helper or uncertain preconditions |
| failed release | Inspect and report | Recovery decision outside the stuck-release branch |
| Standard route drift | Recover through Operator intent/reconciliation | Nonstandard routing or infrastructure fault |
| DNS failure | Read authorized DNS, endpoint, and network policy state; no restart | Infrastructure or policy repair |
| Disk above 85% | Exact disposable-file cleanup | Still above 85%, above 95%, or no safe files; expansion needs confirmation |
| PVC/workload Pending | Diagnose binding, CSI, capacity, and scheduling | Persistent provisioning or scheduling failure |
| Native auth failure | Operator reconstruction or allowed helper rotation | Wrong auth domain, conflict, unsupported/protected target |
| Namespace Terminating | Diagnose exact blockers | All destructive cleanup/finalization |
| Operator, Portal, or Istio failure | Read and alert | All platform mutations |
| AI Gateway budget spent | Report spend, budget, and reset; no restart | Budget change by a platform administrator |
