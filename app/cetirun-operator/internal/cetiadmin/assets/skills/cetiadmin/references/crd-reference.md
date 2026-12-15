# CRD and platform topology reference

`Agent` is a cluster-scoped, long-lived runtime resource in
`cetirun.microsoft.com/v1alpha1`. The Operator creates its namespace, normal
runtime release, authentication, routing, and storage bindings. The `cetirun-`
resource prefix is shared by all runtime types and does not identify the runtime.

These fields follow the current `api/v1alpha1/agent_types.go` and
`harness_types.go` contracts. The installed CRD, bound target, and resolved
runtime profile are authoritative. An optional API that is absent is not the
same as a Forbidden response or a failed observation.

## Agent input fields

This minimal example shows the shape for a requested ordinary Hermes instance.
`example-agent` and `example-team` are synthetic names, not approved identities.
Creation requires trusted owner input, which CetiAdmin copies from an existing
Agent of the same owner; see [Owner input for creation](#owner-input-for-creation).
Do not invent owner claims or copy another user's.

```yaml
apiVersion: cetirun.microsoft.com/v1alpha1
kind: Agent
metadata:
  name: example-agent
spec:
  agent:
    type: hermes
  user:
    alias: example-agent
    displayName: Example agent
  team: example-team
  model: auto
  modelAccess:
    sharedModels: true
    githubCopilot: false
  gatewayTokenSecretRef: gateway-token
```

| Field | Contract |
| --- | --- |
| `metadata.name`, `spec.user.alias` | Use the approved instance name and alias consistently. Alias follows `^[a-z][a-z0-9-]{0,62}$`; check collisions before creation. |
| `spec.user.displayName`, `spec.user.email` | Required display name and optional contact email. Email is not a verified owner identity. |
| `spec.team` | The actual `Team` assignment used for configuration, policy, skills, and model accounting. |
| `spec.user.team` | Deprecated display context, not a Team assignment. Do not use it to select policy or authority. |
| `spec.agent.type` | `hermes` by default; `openclaw` and `custom` are explicit choices. Immutable after creation. |
| `spec.agent.image` | Native runtime image pin. Required for Custom; built-ins resolve and pin their defaults. Once pinned, it cannot be removed. |
| `spec.agent.username` | Existing non-root image user, default `vibe`, with HOME `/home/<username>`. Immutable; Kubernetes does not create that user. |
| `spec.agent.port` | Resolved native HTTP port for built-ins. For Custom, an optional Chat HTTP port, or a Web UI port when `webUI=true`; omission means headless. |
| `spec.agent.webUI` | Custom-only browser application mode; requires `port`. |
| `spec.agent.registrySecretRef.name` | A Portal-managed, UID-bound credential reference. Not an inline credential or permission to read the credential store. |
| `spec.gatewayTokenSecretRef` | Required native-auth Secret name for Hermes and OpenClaw; forbidden for Custom. Not the model-access key. |
| `spec.model` | Preferred model already authorized by the AI Gateway. An existing selection is preserved during migration. |
| `spec.modelAccess` | Requested `sharedModels`, `githubCopilot`, and optional `monthlyBudgetUSD` within current policy. Does not create models or grant owner OAuth consent. |
| `spec.sandboxRef` | A Team-permitted Sandbox selection. CetiAdmin must not remove it to bypass protected execution. |
| `spec.skillOverrides.add`, `.remove` | Per-instance deltas against Team skills. Not an operations permission or an instruction to overwrite the built-in CetiAdmin skill. |
| `spec.agentIdentity.enabled` | Existing Entra Agent Identity integration. It is separate from optional Azure Workload Identity. Identity values and owner claims are platform-managed. |
| `spec.tailscale.authKeySecretRef` | Optional reference with key `TAILSCALE_AUTH_KEY`. Identity or credential changes require the responsible administrator. |
| `spec.helm.version` | Pinned runtime Chart version. A normal upgrade pairs this with the matching `spec.agent.image` and profile. |
| `spec.helm.values` | Runtime configuration accepted by the platform. The API map does not grant CetiAdmin arbitrary overrides, mounts, identity, RBAC, or model credentials. |
| `spec.suspended` | Retained suspension intent; stops the workload and routes through the existing lifecycle. Does not authorize direct Helm writes. |
| `spec.restartRequestID` | A retained restart ID, 16–128 ASCII letters, digits, `_`, or `-`. Reusing the current ID does not restart again. A suspended Agent cannot request a new restart. |
| `spec.plannedMigration` | Existing healthy-source cold-move contract. Not force deletion, failover, or a way around an unfinished move. |

The trusted owner annotations are
`agentidentity.cetirun.microsoft.com/owner-tenant-id` and
`agentidentity.cetirun.microsoft.com/owner-object-id`. Trusted platform code
writes them from verified owner claims. CetiAdmin cannot change an existing
owner or Team assignment; it cannot infer those claims from a display name.

### Owner input for creation

CetiAdmin admission creates an Agent only for an owner whom the platform
already knows: a live Agent of that owner has both owner annotations. The
Portal records them when it creates an Agent for a verified owner. The new
Agent must have:

- Both owner annotations, copied from such an Agent.
- The same `spec.user.alias` and `spec.user.email` as that Agent. An empty
  email matches only an empty one. The CetiAdmin Agent has the owner
  annotations of its owner and usually no email: for that owner, copy its
  alias, email, and annotations.
- A `spec.team` that names a live Team other than the CetiAdmin Team. A Team
  is optional elsewhere, but CetiAdmin creation requires one.

Read these fields from one Agent of the owner, by its name. Ask the requester
for the name of such an Agent; the owner sees the names of their Agents in the
Portal. For the owner of CetiAdmin, the CetiAdmin Agent has them:

```sh
kubectl --context cetiadmin get agents.cetirun.microsoft.com <source-agent> -o 'custom-columns=NAME:.metadata.name,ALIAS:.spec.user.alias,EMAIL:.spec.user.email,TEAM:.spec.team,TENANT:.metadata.annotations.agentidentity\.cetirun\.microsoft\.com/owner-tenant-id,OBJECT:.metadata.annotations.agentidentity\.cetirun\.microsoft\.com/owner-object-id'
```

Do not print these fields for all Agents. The aliases, email addresses, and IDs
of other owners would enter the conversation, the next model request, and the
logs of the AI Gateway.

When no live Agent of the owner has the annotations, CetiAdmin cannot create
the Agent. Report it, so that the owner creates one in the Portal or an
administrator creates it. A refusal names the condition that failed: correct
that input instead of trying variants.

`cetiadmin.model.initialMonthlyBudgetUSD` is installation input for the first
Virtual Key of that CetiAdmin UID. It is not a replacement for Agent policy
budget fields, a global Gateway default, or a per-restart budget reset. Keep
existing spend, budget periods, administrator adjustments, and key blocks.

The CetiAdmin Helm-maintenance extension uses
`spec.helm.maintenance.requestID` and `.expectedRevision`.
`status.helmMaintenance` reports the matching request, observed generation,
revision, and phase. The only Helm write of CetiAdmin, the repair of a pending
revision, requires current `Held` evidence, not an old `HelmMaintenanceReady`
condition. If the installed schema or controller does not provide the handoff,
Helm writes are unavailable. See
[the maintenance procedure](remediation-playbooks.md#helm-maintenance-handoff).

## Observed status and readiness

| Status | Interpretation |
| --- | --- |
| `status.phase` | `Pending`, `Provisioning`, `Ready`, `Failed`, `Deleting`, or `Suspended`. Do not restart a deliberately suspended instance. |
| `status.namespace`, `status.helmReleaseName` | Actual runtime locations. Check their ownership and UIDs rather than deriving authorization from names. |
| `status.accessUrl` | Actual published access URL, commonly `https://example.com/ui/<alias>/`. Do not guess a per-alias subdomain. |
| `status.observedGeneration` | Generation the Operator observed. A stale Ready phase does not qualify a new configuration. |
| `status.observedRestartRequestID` | Restart request observed on the current Ready Pod; match the request and generation before claiming restart completion. |
| `status.observedOperatorHash`, `status.lastReconcileTime` | Reconciliation observations, not standalone runtime health evidence. |
| `status.aiGateway` | This instance's key identity, models, budget, spend, reset time, block state, and readiness. Not permission to manage keys globally. |
| `status.policy`, `status.sandbox`, `status.registryCredentials`, `status.plannedMigration` | Applicable policy, execution, credential-binding, and migration observations. Missing or stale evidence is not success. |

Core conditions include `Ready`, `HelmDeployed`, `IngressReady`, `PodReady`,
`AgentConfigReady`, and `AIGatewayReady`. Read applicable
`TailscaleReady`, `AgentIdentityReady`, `RegistryCredentialsReady`,
`SandboxReady`, `PolicyResolved`, `PolicyApplied`, `DesktopConfigured`, and
`TerminalConfigured` conditions too. A deliberately disabled optional feature
need not be True. Judge readiness against the current requested configuration
and generation, not "every stored condition is True."

`AIGatewayBudgetAvailable` is `False` when the spend of the Agent's AI Gateway
key reached its budget. The Agent can stay `Ready` while the AI Gateway refuses
its model requests; refer to
[AI Gateway budget spent](remediation-playbooks.md#ai-gateway-budget-spent).

Normal creation progresses from Pending through Provisioning to Ready or
Failed. Retained suspension reports Suspended. Deleting is a separate,
potentially destructive lifecycle; it is not suspension or guaranteed retention.

## Runtime resources, ports, and credentials

The namespace, Helm release, Service, and StatefulSet are named
`cetirun-<instance>`, derived from the Agent's `metadata.name`. A dedicated
workload ServiceAccount, when enabled, uses that name too.
The main Pod is `cetirun-<instance>-0`, regardless of runtime type. Ordinary
Agents use the HOME PVC `data-cetirun-<instance>-0`; Sandbox Agents use `home`.
The Operator also manages the namespace role/binding, native authentication
Secret, configuration, NetworkPolicy, PVC, and standard routes. Read the
actual bound resources, selectors, owner references, and UIDs before acting.

| Runtime endpoint | Current native port | Meaning |
| --- | --- | --- |
| Hermes API | 8642 | Native API; health path `/health` |
| Hermes Webapp | 9120 | Native browser UI; not a public unauthenticated endpoint |
| OpenClaw Gateway | 18789 | Ordinary OpenClaw only; `/healthz`, `/readyz`, `/startupz` |
| ttyd | 7681 | Optional native web terminal |
| noVNC | 6080 | Optional desktop browser endpoint |
| x11vnc | 5900 | Desktop-internal VNC listener, not a public route |
| Chrome CDP | 18800 | Desktop browser control, not a public route |
| Managed ingress mTLS | 15443 / 15444 / 15445 / 15446 | API / Webapp / terminal / desktop proxy listeners when that target has the approved mTLS binding |

Use the selected profile's resolved port and the actual Service/route. Do not
replace a bound TLS destination with the table's plaintext backend, or route
every runtime to 18789. Current profiles are Hermes 0.22.7 and OpenClaw 2026.9.6;
the paired image/Chart qualification determines their use in an installed
release. Custom ports and endpoint modes come from that target's explicit spec.

| Purpose | Source and boundary |
| --- | --- |
| CetiAdmin Kubernetes CLI | `/var/run/cetirun/kubernetes/config`, context `cetiadmin`, API-audience `tokenFile` at `/var/run/cetirun/kubernetes/token`, and `ca.crt` beside it |
| Connections MCP | Existing projection under `/var/run/cetirun/connections` and its CA binding; different audience, never substituted for the API token |
| Hermes native authentication | `API_SERVER_KEY`, matching `hermes.env`, and the separate `CETIRUN_AUTH_KEY` in the referenced native-auth Secret |
| Ordinary OpenClaw authentication | `OPENCLAW_GATEWAY_TOKEN`, corresponding native configuration, and separate `CETIRUN_AUTH_KEY` |
| Model access | Operator-managed per-Agent Virtual Key supplied as `CETIRUN_GATEWAY_API_KEY`; not the native UI key or a Gateway master key |
| Optional Azure Workload Identity | Existing managed identity, dedicated SA federation, and separate Azure projection supplied by deployment administrators |
| Optional Slack | `monitor.slackSecretName` in this instance's namespace, injecting `SLACK_BOT_TOKEN` and `SLACK_APP_TOKEN` into native Hermes; contents never enter monitor JSON |

## Diagnostic coverage and write boundaries

The bound installation selects managed Agent namespaces, your own namespace,
and explicit `platformReadNamespaces`. Unless the environment file sets that
list, `make deploy` fills it with the platform namespace, the Istio namespaces,
and `kube-system`. A chart installation without `make deploy` grants none.
Platform components can live in differently named namespaces; examples such as
`cetirun-system`, `cetirun-portal`, `aks-istio-system`, `aks-istio-ingress`, and
`kube-system` are not implicit grants.

| Diagnostic purpose | Read-only resource domains |
| --- | --- |
| Workload health | Explicit core, apps, batch, autoscaling, and policy resources; Pod logs and Events in approved namespaces |
| Routes and networking | Services, EndpointSlices, NetworkPolicy, Istio networking/security/telemetry, Gateway API, and relevant Cilium state |
| Storage | PV, PVC, StorageClass, CSI resources, and volume snapshot status |
| Security/configuration audit | Role/Binding, ClusterRole/Binding, CRD, APIService, admission configuration, certificate-request status, and relevant Gatekeeper state |
| AKS and monitoring | Installed diagnostic resources in `acn.azure.com`, `aks.clusterconfig.azure.com`, `clusterconfig.azure.com`, and `azmonitoring.coreos.com` |
| Scheduling and API health | Node, Namespace, RuntimeClass, PriorityClass, Lease, API flow-control resources, and GET `/healthz`, `/readyz`, `/livez`, `/metrics`, `/version` |
| CetiRun ownership and intent | Agent, Team, Sandbox, and AgentPolicy observations; reading them does not grant mutation authority |

Bindings grant specific resources, not the old wildcard API rules. Optional
CRD absence is not applicable; an installed but unreadable API is a permission
gap. Do not describe that gap as a healthy empty result. A component whose
Pods or endpoints you cannot read, or whose logs your access does not let you
read, is `unknown`, even when its configuration objects exist: a webhook
configuration that points to a Service does not show that the server behind it
is ready. Name the missing access, for example `list pods` in its namespace,
and that `platformReadNamespaces` grants it. A container that never started has
no logs, and that is not a permission gap: when a Deployment has no available
replicas and the Pod status gives the reason, for example `ImagePullBackOff`,
the component is degraded. Report that reason, and list the missing logs
separately.

If every request of your `cetiadmin` context fails with `Unauthorized`, the API
server refuses your token. That is not a permission gap. The Operator reports it
in the `KubernetesAPIReady` condition of your Agent, and an administrator must
set `cetiadmin.kubernetes.apiAudience` to an audience that the API server
accepts.

Allowed writes are limited to admitted Agent creation/updates, eligible ordinary
Pod restart/exec, exact native-auth fields, confirmed PVC growth outside named
pools and NFS HOME, target Events, and the selected release's supported objects
during `Held`. Standard routes are recovered by the Operator, not arbitrary
VirtualService edits. Team, Sandbox, AgentPolicy, RBAC, SA, NetworkPolicy,
admission, Node, namespace/PVC deletion, finalizers, protected bindings,
platform, and self-modification are outside CetiAdmin's write authority.

Helm reads include unchanged supported manifest objects such as SA, Role,
RoleBinding, NetworkPolicy, Sidecar, admission policies/bindings, PVC, PV,
Ingress, HPA, and PDB. Read access does not allow writing them. Namespace-level
Secret list access can expose more than the release's Secrets; never interpret
Helm labels as an RBAC-enforced content filter.
