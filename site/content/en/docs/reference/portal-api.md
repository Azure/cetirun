---
title: "Portal API"
description: "The administration pages and HTTP endpoints of the Portal for Teams, Sandboxes, Agents, Agent Policies, the AI Gateway usage, the Skill Marketplace, and Agent creation."
weight: 30
legacyAnchors:
  agent-policy-administration: agentpolicy-administration
---

The Portal writes Teams, Sandboxes, Agent Policies, and Agents through the same
[custom resources](crds.md) that `kubectl` uses. Its backend serves the HTTP
endpoints in this page, and the Portal web application calls them. Kubernetes
admission examines each write again, and the operator decides if an Agent can
run. A successful Portal save does not prove that the operator applied the
change.

For the private registry endpoints and the Custom self-service request, see
[Private registries](agent-harness.md#private-registries) and
[Portal self-service](agent-harness.md#portal-self-service).

## Version preconditions

Each update or delete of a Team, a Sandbox, or an Agent Policy sends the `uid`
and the `resourceVersion` that a previous read returned. The responses are
these:

| Request | Response |
| --- | --- |
| Without the version fields | `428 Precondition Required` with the code `version_required` |
| A Team or Sandbox request without a body, for example a `DELETE` | `400 Bad Request` with the code `invalid_body`. With a body of `{}`, the response is `428`. An Agent Policy `DELETE` without a body gets `428` |
| With a stale version | `409 Conflict` |
| Rejected because of a known compatibility problem | `422 configuration_incompatible`, with an optional `error.details` list of field and combination diagnostics |

A Team request should also send the generation that the user reviewed, in
the `X-CetiRun-Team-Generation` header. The API also accepts a JSON
`generation` field. If a request sends both, they must match. These rules
apply:

- With a generation, a status-only update of the Team does not invalidate the
  request. A changed configuration or a replacement Team returns
  `409 Conflict`.
- Without a generation, the exact resource version is necessary, as for older
  clients.
- A header that is not one positive integer, or a header that is different
  from the JSON `generation`, returns `400 Bad Request` with the code
  `invalid_generation`.
- A JSON `generation` that is not a positive integer returns `400 Bad Request`
  with the code `invalid_body`.

The Portal web application sends the header and keeps the JSON body shape.
During a rolling upgrade, older Portal replicas ignore the header and apply the
exact resource-version check. Older replicas reject the JSON `generation`
field, because they reject unknown body fields.

After the Portal checks the reviewed configuration, it uses the latest
resource version for the conditional write. A race during the submission can
still cause a conflict. Uncertain coordinated writes keep their recovery
requirements.

A successful save does not mean that the operator examined the new version.

## Agent initialization

`POST /api/v1/instances` and `POST /api/v1/instance` create the Agent before
writing supplied gateway or Tailscale credentials. A name conflict writes no
credentials. When credentials are supplied, the operator waits for initialization
to finish before it provisions the runtime.

These responses describe initialization and namespace ownership conflicts:

| HTTP status | `error.code` | Meaning |
| --- | --- | --- |
| `500` | `initialization_failed` | The Agent was created, but a later initialization step failed. Read the recovery guidance in the response |
| `500` | `initialization_unconfirmed` | The Agent CREATE outcome is uncertain. The Agent may exist; do not assume that repeating the request is safe |
| `409` | `initialization_pending` | Initialization has not completed. The requested operation did not proceed |
| `409` | `namespace_retained` | The namespace was retained after orphan deletion. Creation or credential editing cannot reuse it |
| `409` | `instance_changed` | An edit's Agent or namespace identity, ownership, or version could not be confirmed |

After authorization and version checks, pending initialization blocks owner and
administrator edits, registry credential changes, GitHub Copilot sign-in
operations, and namespace status requests. An idempotent create retry also
returns `initialization_pending` before it saves registry credentials. Agent
metadata reads and deletion requests remain available.

A failed initialization can leave an Agent in `Pending`. When the response says
that initialization writes are drained, delete the Agent and wait for deletion
to finish before creating it again. When a write outcome is unconfirmed,
deletion alone cannot release the protection: a platform administrator must
first establish that the original writer and every submitted request have
finished. Do not remove finalizers or reuse the name based on elapsed time or
the absence of resources.

Ordinary credential edits use an existing namespace bound to the Agent UID;
they never create a namespace. Each edit pins the verified namespace UID for that
request. A fresh edit can use a namespace that the operator recreated for the
same Agent. It does not change the original namespace receipt used for
initialization cleanup. A missing, deleting, ownerless, or foreign namespace,
or a namespace replaced during the request, returns `instance_changed`.
Metadata-only edits do not require a namespace. A retained namespace and its
contents require an explicit administrator decision before removal or name reuse.

A replacement Agent that never provisioned can still be deleted without removing
the retained namespace. The operator first completes cleanup for the replacement
UID. Failed or unconfirmed cleanup delays finalization; it does not authorize
access to the previous Agent's retained contents.
`Suspended` or a hold before execution starts does not by itself prove a prior
runtime. After verifying that no execution lifetime exists and completing
UID-scoped cleanup, the operator releases its ordinary and pre-execution hold
finalizers. Unrelated finalizers remain for their owning controllers.

When policy denies a suspended Agent before bootstrap, `observedGeneration` can
acknowledge the suspension rather than a running workload. That acknowledgement
alone does not block deletion of a replacement that never ran. The operator still
verifies identity, execution records and cleanup for the replacement UID.

## Audit lines

The Portal writes Agents, Teams, Sandboxes, Agent Policies, and Secrets with
its own service account. So the Kubernetes audit events name the Portal, not
the user. For each change that a signed-in user makes through the Portal, the
Portal writes one JSON line to its standard output. A refused change also gets
a line. The line names the user, the object, and the changed fields, but never
the values of the fields.

The changes are the `POST`, `PUT`, `PATCH`, and `DELETE` requests of the Portal
API. They include the private registry credentials, the GitHub Copilot sign-in,
and the connections. A chat message is not a change. Requests without a
signed-in user get no line.

A GitHub Copilot sign-in completes in the `GET` request that polls it, and that
request writes the line of the completion. Another poll, a cancel, or a new
start that replaces the sign-in can find the same completion. Each then writes
its line, with the same `audit_id`.

| Key | Content |
| --- | --- |
| `msg` | `Portal change` |
| `log_type` | `cetirun.portal.audit` |
| `audit_id` | The ID of the line, random but for the completion of a GitHub Copilot sign-in, whose ID comes from the Agent, the sign-in, and the outcome. The log store can receive a line twice, with the same ID |
| `actor` | `alias`, `tenant_id`, `object_id`, and `admin` of the user. The tenant and object IDs are empty when the Portal does not verify the user's ID token |
| `action` | The change, for example `agent.update` or `admin.policy.update` |
| `route` | The route of the request, for example `PATCH /api/v1/instances/{name}` |
| `target` | `kind`, `name`, `namespace`, and `uid` of the object, when the request names them. For an Agent, `namespace` is the namespace of its workload, `cetirun-<name>` |
| `fields` | The names of the fields that the request sets or changes |
| `applied_fields` | The names of the fields, or of the parts of the change, whose writes took effect before the request failed, when only part of its change took effect. Empty otherwise |
| `status` | The HTTP status of the response |
| `outcome` | `succeeded` for a `2xx` status, `rejected` for `4xx`, `failed` for `5xx`, or `unknown`. A change that took effect before a later step failed has `succeeded`, with the status and the error code of that step. `observed` when another request wrote the same change, and this request only confirmed it |
| `error_code` | The `error.code` of an error response. The line never has the message |

These are the actions:

- Agents: `agent.create`, `agent.create.retry`, `agent.update`, `agent.delete`,
  `agent.upgrade`, `agent.restart`, `agent.suspend`, `agent.resume`,
  `agent.registry_auth.put`, and `agent.registry_auth.delete`.
- GitHub Copilot sign-in: `agent.copilot_signin.start`,
  `agent.copilot_signin.cancel`, and `agent.copilot_signin.complete`.
- Connections of an Agent: `agent.tool_identity.create`,
  `agent.connection_binding.create`, `agent.connection_binding.update`, and
  `agent.connection_binding.delete`.
- Connections of a user: `connection.start`, `connection.github_installation`,
  `connection.reconnect`, and `connection.delete`.
- Administration: `admin.agent.update`, `admin.agent.delete`,
  `admin.sandbox.create`, `admin.sandbox.update`, `admin.sandbox.delete`,
  `admin.team.create`, `admin.team.update`, `admin.team.delete`,
  `admin.policy.create`, `admin.policy.update`, and `admin.policy.delete`.

A step can fail after the change of a request took effect. The answer is then
an error, and the line has the outcome `succeeded` with the status and the
error code of that answer. These are the cases:

- An Agent create made the Agent, and then could not complete credential
  initialization or save its private registry credentials.
- The API server accepted an update or a deletion of a Team, a Sandbox, or an
  Agent Policy, or the coordination confirmed it. Then the observation of its
  outcome, the release of its reservation, or the read of the updated object
  failed.
- A `PUT` of registry credentials or a create retry saved the credentials, and
  then found that the Agent changed meanwhile.

A create with private registry credentials can be sent again with the same
`Idempotency-Key`. The retry checks the Agent and the original request identity.
While initialization is pending, it returns `409 initialization_pending`
without saving credentials. After initialization completes, it can resume the
registry credential save. Its line has the action `agent.create.retry`, so it
does not count as another creation.

An Agent create reserves the Agent first. If the Agent CREATE fails, no
credential Secret is written and `applied_fields` is empty. If a later
initialization step fails, the answer is `initialization_failed`; the audit line
records the creation with the Agent UID, `outcome: succeeded`, and the error
status and code of the answer.

An Agent update writes requested gateway and Tailscale credentials to Secrets
before it updates the Agent. When the Agent update fails after those writes,
the line keeps the outcome of the answer, and `applied_fields` names the fields
whose Secrets were written.

Registry credentials and GitHub Copilot sign-ins have parts that can take
effect alone too. The answer is then the error, and the line keeps its
outcome:

- A `PUT` of registry credentials first records a new registry operation on
  the Agent. The earlier credentials do not match that operation. When the save
  of the new credentials fails after it, `applied_fields` names
  `registryOperation`.
- A start of a GitHub Copilot sign-in ends the sign-in that it replaces, and
  saves the new one. Then it fences the completions of earlier sign-ins. A
  cancel clears or ends the sign-in, and then fences its completion. When a
  later step fails after such a write, `applied_fields` names `signIn`. A poll
  can then complete a saved sign-in.

For an Agent create or update, `fields` names the top-level fields of the
request. The administrator update names `agent.image`, `agent.port`,
`agent.webUI`, and `agent.contextMountPath` separately. For a Team, Sandbox, or Agent Policy create, it names
the spec fields that the create sets. For their update, it names the spec
fields whose values change. Other changes have no fields.

Two administrators can save the same edit of a Team, a Sandbox, or an Agent
Policy at the same time, or delete the same one. When one request finds that
the other one already wrote the same update or deletion, it only confirms it,
and writes nothing. Its answer is a success, and its line has the outcome
`observed`, so the change does not count for it. The request that wrote the
change has `succeeded`, also when the other request completed the
coordinated change before it could. Its answer is then `503`, and the line
keeps that status and the error code.

The outcome is `unknown` for a `503` answer with the code
`configuration_change_unavailable` or `policy_change_unavailable`. It is also
`unknown` when the request stopped before it completed, with the status `0` if
no response was sent. A `failed` change can still have taken effect, for
example when the answer of the Kubernetes API was lost. The function
`PortalChanges()` reads these lines in Azure Data Explorer. Refer to
[Monitoring and logs](../operations/observability.md#changes-made-through-the-portal).

## Team and Sandbox administration

Portal administrators can create and edit Teams with `agentPolicyRef`,
`sandboxRefs`, and `defaultSandboxRef`. The Portal accepts only complete
bindings and validates the referenced resources. It also makes sure that the
default is in the allowed Sandbox set and that the Agent Policy allows the
Team skills. The Team DTO returns these fields together with `uid`,
`resourceVersion`, and `generation`. The Teams pages use these admin-only
endpoints:

- `GET` and `POST /api/v1/admin/teams`
- `GET`, `PUT`, and `DELETE /api/v1/admin/teams/{name}`

The Teams list shows the compatibility of the saved Agent Policy and of each
selected Sandbox. Expand a Team to see its overall compatibility, the labeled
Agent Policy and Sandbox references, the reasons, and the check time. Multiple
Sandboxes appear in a table with a separate result for each Agent Policy and
Sandbox combination. For the report fields, the states, and the issue codes,
see [Team compatibility](crds.md#team-compatibility).

The Agent Policy and Sandbox lists also show the Teams that refer to them. The
Sandbox view shows the overall Team result separately from the result of that
Sandbox. The configuration acceptance of an Agent Policy and the prerequisites
of a Sandbox are separate from Team compatibility. None of these observations
proves that an Agent applied its Agent Policy or is ready to run.

The admin Team API includes the compatibility report, the Team generation, and
the deletion state. The Sandbox API also returns the generation, the observed
generation, and the conditions.

The Team editor keeps unsaved input across background refreshes. If the saved
configuration changes, it keeps the draft and asks you to discard it and
reload before you save. A status-only refresh does not replace the draft. The
Team deletion dialog shows its errors inside the dialog. After a configuration
conflict, reload and review the current Team before you confirm the deletion
again.

Edit pages show field validation and the errors of the current save. They do
not examine unsaved drafts or show the saved status as a draft result.
Kubernetes admission examines the submitted configuration before it stores it.
For a known compatibility rejection, the editor keeps the unsaved input.
Version, permission, and coordination errors stay separate.

The **Admin → Sandboxes** pages manage the complete Sandbox configuration. This
configuration is the runtime type, the resources of the Agent and its helpers,
the HOME storage, and the scratch size. The pages use these admin-only
endpoints:

- `GET` and `POST /api/v1/admin/sandboxes`
- `GET`, `PUT`, and `DELETE /api/v1/admin/sandboxes/{name}`
- `GET /api/v1/admin/sandbox-storage-options`

The storage options are the choices of the Sandbox form. The response lists
the approved StorageClasses with `name`, `provisioner`, and
`allowVolumeExpansion`. It also gives the HOME access modes of each Sandbox
type, any optional per-type `allowedHomeStorageClasses` allowlist from
`platform.json` v2, any registered named `pools`, and `defaultStorageClassName`,
with `Cache-Control: no-store`. Optional `type` and `pool` query parameters
filter the returned StorageClasses, HOME access modes, and default choice to
that exact `(type, pool)` target. If `sandboxStorage.platformNamespace` or
`sandboxStorage.platformConfigMapName` of the Portal chart is empty, the
response is `503` with the code `sandbox_storage_not_configured`. These options
do not qualify CSI support.

The Sandbox request contains `name`, an optional `type`, `resources`, and
`storage`, with the same structure as the CRD spec. If `type` is omitted or
`null`, the value is `kata` on both create and full-spec update. This agrees
with how Kubernetes applies defaults. An explicit value that is not valid, for
example an empty string, is rejected and not replaced by the default. The
resource and storage fields are necessary.

The response reports `ready` only from a condition for the current
generation. A save of a Sandbox does not install a runtime or establish runtime
readiness.

When configuration coordination is configured, Team and Sandbox changes use
the coordination client. This includes conditional writes, uncertain outcomes
that the Portal keeps, and background deletion. Admission continues to check
platform compatibility and the current consumers. The editor shows Kubernetes
validation and admission rejections. Transport failures stay in the logs.

## Agent administration

The **Admin → Agents** pages use these admin-only endpoints. The responses use
`Cache-Control: no-store`.

- `GET /api/v1/admin/instances` lists all Agents with the owner, the Team, the
  Agent type, the phase, and the readiness.
- `GET /api/v1/admin/instances/{name}` returns one Agent with its resource
  version, its generations, its Sandbox reference, and its conditions.
- `GET /api/v1/admin/instances/{name}/status` returns the conditions, the
  events of the Agent and of its namespace, and the Pods. An `errors` list
  names each part that the Portal cannot read.
- `PATCH /api/v1/admin/instances/{name}` changes `displayName`, `model`, and
  `agent.image`. For a Custom Agent, it also changes `agent.port`,
  `agent.webUI`, and [`agent.contextMountPath`](agent-harness.md#custom-context-directory).
  A null context path restores the default mount. A new image must be one of the approved digests, as for
  [Agent creation](#agent-creation-options). It cannot change the owner, the
  credentials, or the lifecycle controls.
- `DELETE /api/v1/admin/instances/{name}` returns `202 Accepted`. The operator
  then removes the resources of the Agent.

`PATCH` and `DELETE` need the `uid` and the `resourceVersion` that a previous
read returned. Without them, the response is `428`. A stale version gets
`409`. As for every change, the Portal writes an
[audit line](#audit-lines) for each of these requests.

The deployment configures the CetiAdmin Agent, and admission refuses the
Portal's changes to it. So for this Agent, these requests return `403` with the
code `cetiadmin_managed`, also with a stale version:

- the `PATCH` and `DELETE` requests of a Portal administrator and of the owner
- the owner's upgrade request

The owner can still restart, suspend, and resume it. The owner's
`GET /api/v1/instances` and `GET /api/v1/instances/{name}`, and the
administrator's `GET /api/v1/admin/instances` and
`GET /api/v1/admin/instances/{name}`, mark it with `cetiAdmin: true`. The
per-user limit of Agents (`features.maxInstancesPerUser`) does not count it.
The Portal does not show it in **My Agents**, but under **Admin → CetiAdmin**.
Refer to [CetiAdmin](../operations/cetiadmin.md).

The Agent responses also report the budget of the AI Gateway key of the Agent.
The numbers are the ones that the operator last read from the AI Gateway:

- The owner's `GET /api/v1/instances` and `GET /api/v1/instances/{name}`
  return them in `aiGateway.budget`.
- The administrator's `GET /api/v1/admin/instances` and
  `GET /api/v1/admin/instances/{name}` return them in `aiGatewayBudget`.

The object has `budgetUSD` and `spendUSD` as decimal strings, `duration`,
`resetAt`, `checkedAt`, and `state`. The `state` is `active`, `budgetReached`,
`suspended`, `noModelAccess`, `blockPending`, `blocked`, or
`recoveryRequired`. The object is absent until the operator reads the key. The
Portal does not calculate a remaining amount.

`blockPending` means that the operator is blocking the key and that the AI
Gateway has not confirmed the block: the key can still be accepted.
`recoveryRequired` means that the AI Gateway lost the record of the key. The
other fields keep the last numbers that the operator read, and a budget reset
does not restore the key.

## AI Gateway usage

With the usage report, the Portal reads the AI Gateway usage of its cluster
from the logs database in Azure Data Explorer. Refer to
[The Portal's usage identity](../operations/observability.md#the-portals-usage-identity).
These endpoints return the usage. The responses use `Cache-Control: no-store`.

| Endpoint | Caller | Rows |
| --- | --- | --- |
| `GET /api/v1/instances/{name}/usage` | The owner of the Agent | The rows of the Agent |
| `GET /api/v1/admin/instances/{name}/usage` | A Portal administrator | The rows of the Agent |
| `GET /api/v1/usage` | A signed-in user | The rows of the caller's AI Gateway user and of the caller's current Agents |
| `GET /api/v1/admin/usage` | A Portal administrator | The rows of the cluster |

The Portal gets the rows of a user from the verified sign-in, and a request
cannot name another user. The AI Gateway user of a caller has the caller's
verified tenant and object IDs. A Portal without a token verifier has no
verified IDs, so a user then sees the rows of the user's current Agents only.
The rows of the current Agents include their rows from before CetiRun v0.2.0.

The endpoints take these query parameters:

| Parameter | Endpoints | Value |
| --- | --- | --- |
| `days` | The Agent endpoints | The last days, today included, from 1 to 400. The default is 30 |
| `fromDay`, `toDay` | The other endpoints | The first and the last day, as `YYYY-MM-DD` in UTC. The default is the current month up to today. The period has at most 400 days, all of them in the last 400 days |
| `groupBy` | The other endpoints | `agent`, `model`, or `day`, and for administrators also `team` or `user`. The default is `agent` |
| `agent`, `model` | The other endpoints | Keep the rows of this Agent UID or model |
| `copilot` | The other endpoints | `true` keeps the rows of the owners' GitHub Copilot routes, and `false` the other rows |
| `team`, `user` | `GET /api/v1/admin/usage` | Keep the rows of this Team or AI Gateway user ID |
| `page` | The other endpoints | The page of groups, from 1 |

The filters combine. A drill-down is a filter: for example, the users of a Team
are `groupBy=user&team=<Team>`, and the days of a model's GitHub Copilot group
are `groupBy=day&model=<model>&copilot=true`. The groups are in order of spend,
100 to a page. The groups after the 1,000th have no page, and `truncated` is
then `true`. A grouping by day has one page with all days, in order of day. An
unknown parameter, or a parameter given twice, gets `400` with the code
`invalid_parameter`.

A response with the usage has `available: true`, the `period` with `fromDay`
and `toDay`, and these fields:

- `totals`: the usage of all matching rows, also of the groups after the last
  page.
- `groupBy`, `groupCount`, `page`, `pageSize`, `truncated`, and `groups`: in
  the responses of `GET /api/v1/usage` and `GET /api/v1/admin/usage`.
- `models` and `days`: in the Agent responses, the usage of each model and of
  each day with rows.
- `coverage`: the covered time of the period. It is absent when the Portal
  cannot read it, for example from a logs database without the coverage view.
  Then no zero is confirmed.

The usage of a group, of a model, of a day, and the totals have these fields:
`answered`, `failedAttempts`, `inputTokens`, `outputTokens`, `cachedTokens`,
`spendUSD`, and `copilotSpendUSD`. The request log writes a line for each
attempt of a call. So `answered` is the number of attempts minus the failed
attempts. `spendUSD` is the spend that the AI Gateway counted for the budgets.
`copilotSpendUSD` is the part of it on the owners' GitHub Copilot routes: the
budget counts the list price, and the owner's Copilot subscription pays.

Each group has a `key`: the Agent UID, the model, the day, the Team, or the AI
Gateway user ID. An empty key groups the rows without one, for example the
calls of keys that belong to no Agent. A group can also have these fields:

| Grouping | Fields |
| --- | --- |
| `agent` | `agent`, the name of the Agent in its rows, and `current`: whether the Agent exists. A current Agent also has its `displayName` |
| `model` | `copilot`: whether the calls used the owners' GitHub Copilot routes. A model has a group for each value, with the same key |
| `user` | `aliases`, at most three owner aliases from the rows, and the `displayName` of the owner of a current Agent |

The numbers come from the AI Gateway request log, without the health check
calls of the AI Gateway. They can be a minute late, and they are not an invoice.
In the covered time, a usage of zero means that no calls were recorded and no
heartbeat gap was detected. A request line can still be lost between two
heartbeats that arrived. The `coverage` has these fields:

- `coveredUntil`: the end of the covered time, or `null` when no time of the
  period is covered. The last minutes have no coverage yet.
- `gaps`: the times before `coveredUntil` without coverage, with their
  reasons. The list has at most 100 gaps, the earliest, and `gapCount` counts
  all of them.
- `incompleteDays`: the days whose usage may be incomplete. Today is in the
  list with a gap, without covered time, or when its covered time ends more
  than 20 minutes before the request.

The times before the coverage view started have no coverage. Refer to
[Query functions](../operations/observability.md#query-functions).

Without the usage, a response has `available: false`, the status `200`, and a
`state`. A Portal administrator also gets the `reason`:

| State | Meaning |
| --- | --- |
| `disabled` | The Portal does not read the usage |
| `checking` | The Portal cannot read the logs database yet, so it has not made sure that the database holds the rows of this cluster alone |
| `off` | The logs database also holds AI Gateway rows of another cluster, or the configuration of the usage report is not usable |

A failed query gets `502` with the code `usage_query_failed`. Only a Portal
administrator gets the error of the query in the message. For each scope,
filter, and page, the Portal keeps a result in memory for at most 5 minutes. A
query can take at most 30 seconds. `GET /api/features` returns
`usageReportEnabled`, the configuration of the usage report.

## Skill Marketplace administration

The Portal chart's `skillMarketplace.enabled` enables these Portal API
behaviors. Keep it equal to the operator's `skillMarketplace.enabled`.

- `GET /api/features` returns `skillMarketplaceEnabled`.
- `GET /api/v1/admin/skill-marketplace` is for Portal administrators only. It
  returns `enabled`, `known`, and `catalog`, with `Cache-Control: no-store`.
  `enabled` is `false` when the Portal setting is off. `known` is `false` until
  the Skill Marketplace writes its catalog, and `catalog` is then `null`.
- The catalog is the `catalog.json` document of the ConfigMap
  `cetirun-skill-marketplace` in the operator namespace. The Portal accepts
  only the document version `v1`, without duplicate fields, and at most 1 MiB.
  If it cannot read or decode the document, the response is
  `503 Service Unavailable` with the code `skill_marketplace_unavailable`.
- Team creation and update examine `skills`. Each entry without the `npm:`
  prefix must be a valid marketplace skill name. Otherwise, the response is
  `422` with the code `invalid_team`. Each entry must be in the `skills.allowed`
  of the Agent Policy (`400`, `invalid_team_binding`).
- Each marketplace skill that the stored Team does not select yet must be in
  the catalog (`422`, `invalid_team`). When the Skill Marketplace rejected the
  copy of the repository, the message gives the reason. Before the catalog
  exists, the response is `422` with `invalid_team`. If the Portal cannot read
  the catalog, the response is `503` with `skill_marketplace_unavailable`. A
  skill that the Team already selects can stay after it leaves the repository.
- An Agent Policy update cannot remove a marketplace skill from
  `skills.allowed` while a Team of the Agent Policy selects it. The response is
  `422` with the code `invalid_policy`, and the message names the Team.
- `GET /api/v1/instances/{name}` returns `teamSkills` for an Agent whose Team
  has an Agent Policy and selects marketplace skills. The field is absent when
  the Portal cannot read the Team or the catalog.
- Each entry of `teamSkills` has `name`, `description`, `version`, and `state`.
  The version is the one in the release of the Team. The state is `published`,
  `updating`, `pending`, `retained`, or `missing`. `updating` means that the
  repository has another version, which the entry gives as
  `repositoryVersion`. Without a catalog, each skill is `pending`.
- The same response has `teamSkillsPublicationFailed: true` when the catalog
  has a publication error for the Team. The response does not include the
  error. Portal administrators see it on **Admin → Skills**.
- The same response has `teamSkillsRestartNeeded: true` when the newest Pod
  of the Agent copied an earlier Team release. Both releases are of the current
  Team selection. The Portal reads the copied release ID from the termination
  message of the `init-home-data` container. Without that ID, the field is
  absent.

See [Skill Marketplace](../operations/skill-marketplace.md) for the catalog
fields and the states.

## Agent Policy administration

The admin Portal shows the complete `AgentPolicy` configuration. Portal
administrators can edit the allowed agent types and skills, Copilot and shared
model access, the monthly USD budgets, and the per-Agent rate limits. They can
also edit multiple-Sandbox selection, the read-only root filesystem, network
CIDR and port rules, the ingress mode, Agent Identity, and Entra workload
identity. With the Skill Marketplace, the editor also lists the skills of its
catalog, so that Portal administrators can select the allowed skills.

The **Identity** section has two independent controls:

- **Agent Identity** selects `Disabled`, `Optional`, or `Required` for an
  independent Microsoft Entra directory identity that the Agent Identity Broker
  and Connections use. `Optional` lets the user choose during Agent creation.
  `Required` selects it automatically. Both enabled modes set the
  credential-service entitlement `azure-resource-manager`. `Disabled` clears
  that entitlement. Prepare the platform as
  [Prepare Agent connections](../operations/agent-identity.md) describes.
- **Entra workload identity** controls `entraID.enabled`.

Neither control enables the other. New Agent Policies have both controls
disabled.

The Portal shows Kubernetes API access under **Read-only policy
capabilities**. The summary shows the ServiceAccount and the namespace or
cluster-wide permissions that the Agent Policy requests. Platform
administrators manage this configuration outside the Portal. If you save other
fields of the Agent Policy, the save keeps the Kubernetes access configuration.

The **Internal network access** editor puts each destination CIDR and its
complete port list into one rule card. Each card matches one
`allowedInternalCIDRs` entry. **Edit rule** opens the entire rule. **Update
rule** replaces its destination and ports together. **Cancel** discards the
draft. **Delete rule** removes the entire entry.

In the editor, ports are comma-separated, for example `443, 5432, 53/UDP`. A
port uses TCP unless it has `/UDP` or `/SCTP`. The editor submits rule changes
when you save the Agent Policy.

Blocked FQDNs and ingress mTLS are read-only in this editor. The values that
exist stay visible, and the editor keeps them when you save other fields. For
the effect of each control, see [AgentPolicy](crds.md#agentpolicy).

The Portal list shows the `Accepted` condition of the Agent Policy for the
current generation. The editor shows only field validation and save errors. If
you edit an Agent Policy that is already bound, the edit can affect the Agents
of its Teams.

### HTTP API

These admin-only endpoints manage `AgentPolicy` resources:

- `GET` and `POST /api/v1/admin/policies`
- `GET`, `PUT`, and `DELETE /api/v1/admin/policies/{name}`

Update and delete requests include the UID and the resource version that a
previous read returned. See [Version preconditions](#version-preconditions).
Responses include all configuration groups of the Agent Policy, `generation`,
`observedGeneration`, `conditions`, and `deleting`. These status fields are
read-only.

Each create or update replaces `agentIdentity` and `entraID` as complete
objects. If a request omits a group or sends `null`, the group is disabled. An
empty object also uses the disabled defaults. The Portal always sends both
groups.

`agentIdentity.required` needs `allowed: true`. An allowed identity
must include `azure-resource-manager` in `credentialServices`. A disabled
identity has no credential services. Unknown and duplicate services are
rejected. There is no dependency between `agentIdentity` and
`entraID.enabled`.

For Sandbox selection, root filesystem security, and the editable network
fields, an omitted field keeps the stored value. Explicit empty arrays clear
the editable lists. This API cannot change Kubernetes access, blocked FQDNs, or
mTLS. A request that tries to change or clear Kubernetes access is rejected. If
a request omits it, the configuration stays. Updates keep the metadata, the
status, and the coordinated mutation and optimistic concurrency protections.

The API validates model access and budgets as one unit. For Copilot or shared
model access, a positive default and maximum monthly USD budget are necessary.
The default cannot be more than the maximum. The API applies the rate-limit
minimums of the schema before it writes.

`modelAccess.rateLimits` in an update replaces the stored limits. An update
without it removes them. As a result, a client saves the limits that it read.
The Portal editor treats an empty input as no limit and never sends zero.

### Coordinated changes

When strict Sandbox admission uses a UID-pinned configuration authority, set
the Portal chart's `configurationCoordination.namespace`, `name`, and `uid`.
Set them to the same authority that the operator uses. The platform chart
rejects values that do not match.

The Portal then reserves the exact whole-resource mutation. It records
`Changing` before it submits one conditional Update or background Delete, and
then it observes the result. It releases only an operation whose outcome is
confirmed. Its namespaced Role allows access only to the named authority
ConfigMap. The UID and resource-version checks protect against concurrent
requests. They do not replace this admission contract.

A reservation conflict returns `409 Conflict`. An unavailable authority or an
uncertain API write returns `503 Service Unavailable`. In that case, the Portal
keeps the reservation. Do not repeat the mutation. Recover the recorded
operation with the operator's configuration-change procedure.

Update reservations record the digests of the complete writable content before
and after the change. Before a save, the Portal looks for a recorded update,
also after a restart. A read of the same live UID at a different
resourceVersion allows recovery when the content matches the proposed
configuration (applied). It also allows recovery when the content matches the
original configuration (superseded). A status-only refresh can cause a
superseded result, and then the requested edit is not applied.

Other configuration changes or an unknown outcome keep the reservation.
Recovery never submits the old update again, and it never relaxes the version
checks of the caller. A stale edit must get a new read before a save.

CLI update recovery uses the exact original `--before` and `--after` files.
`--action observe` is read-only. It reports
`update-superseded-reservation-retained` when a newer version has only the
original writable content. Explicit `--action update` then releases the old
reservation and reports `update-superseded`. It does not write the
configuration.

New deletion reservations record the content digest that recovery needs. An
administrator can use the operation ID from the pinned authority journal with
`--action observe-delete --operation-id ID`, also after the Agent Policy and
the Portal request are gone. Observation keeps the reservation. Explicit
`--action delete --operation-id ID` releases it only after it makes sure that
the original UID is absent or in termination. It does not submit a Delete
again.

For older deletion reservations, the original `--before` input is necessary.
Before you issue reservations with the recovery metadata, upgrade all
coordination readers. Configuration coordination protects updates and
deletions, not creation.

### Agent creation options

The creation form selects a Team before it offers agent type and model choices.
For `GET /api/v1/instance/create-options?team=<name>`, a signed-in user is
necessary. This endpoint returns the selected Team, the Agent Policy name when
the Team is bound, the allowed Agent types, and the effective AI Gateway
catalog. It also shows if Agent Identity is available and if it is necessary.
It also returns the per-Agent rate limits of the Agent Policy and any
configuration blocker. Responses use `Cache-Control: no-store`.

This endpoint does not expose other administrative fields of the Agent Policy
or grant runtime authorization. The form and the Agent details page show the
rate limits read-only. The details page reads them from the Agent Policy of
the Team of the Agent.

Agent type choices are the deployment settings that `harnesses.allowed` also
contains. Shared models are the AI Gateway catalog entries that
`modelAccess.sharedModels.allowed` also contains. For Copilot, both deployment
availability and the permission of the Agent Policy are necessary.

The AI Gateway catalog also lists the approved Custom image digests in
`customImages`. The list is `null` until the operator publishes its approvals.
A new Custom Agent must use one of these images. Otherwise, creation returns
`409` with the code `custom_image_not_approved`, or `503` with
`custom_images_unknown` while the list is `null`.

If Agent Identity is necessary, the form selects it, and the user cannot clear
it. Agent Identity also needs the deployment feature, a confirmed owner, and a
credential-service entitlement of the Agent Policy. It does not need the
`entraID.enabled` workload projection. If a prerequisite is not met, creation
is blocked.

Both Agent creation endpoints read the same constraints again before they
write an Agent or credentials. This also applies to a private-registry creation
retry. Explicitly forbidden choices are rejected. If a request omits the
model-source switches, the Portal uses the sources that are available and
stores them as explicit booleans. The default model must belong to an enabled,
authorized source.

The default skills of the Team must satisfy the Agent Policy. The runtime
applies its default AI Gateway budget. The Agent form has no skills or budget
editor.

An incomplete Team binding cannot fall back to unrestricted creation. The same
is true for an Agent Policy that is absent or in deletion, and for dependencies
that the Portal cannot read. It is also true when no agent type or model source
is available. A Team without Agent Policy or Sandbox settings keeps optional
Agent Policy assignment.

Sandbox Agents need the AI Gateway. Configuration admission
and runtime enforcement make the final authorization and execution decisions.
The choices in the form do not establish Sandbox readiness.

### Activation boundary

The Team editor manages `agentPolicyRef`, `sandboxRefs`, and
`defaultSandboxRef`. For multiple allowed Sandboxes, the
`sandboxSelection.allowMultiple` of the selected Agent Policy is necessary.
When you switch to a restrictive Agent Policy, the selections stay visible, and
you must correct them before you save. The Portal does not remove the bindings.
The backend reads the Agent Policy again before it accepts the Team request,
and admission makes the final decision.

The configuration controls do not establish runtime readiness. See the
[operator notes](/app/cetirun-operator/README.md)
for the execution hold, the authority, and the validation boundaries.
