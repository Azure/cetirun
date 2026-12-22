---
title: "Portal administration"
description: "Find the pages of the Portal Admin area, the resources that each page changes, and the settings that only kubectl can change."
weight: 12
---

The **Admin** area of the Portal is for Portal administrators. Its pages
create and change Teams, Agent Policies, and Sandboxes. They also show all
Agents of the installation. This page lists the Admin pages and their limits.

## Portal administrators

With verified Entra identity, a user is a Portal administrator when their
object ID is in `cetirun-portal.admins.objectIDs` and their token belongs to
the configured `agentIdentity.tenantId`. `make deploy` adds the object ID of
the CetiAdmin owner when CetiAdmin is enabled. To add other administrators,
or to configure them without CetiAdmin, list their object IDs under
`platform.values.cetirun-portal.admins.objectIDs`. The component deploy helper
accepts the same list as comma-separated `ADMIN_OBJECT_IDS`.

The Portal reads the allowlist at startup. On upgrade, replace admin aliases
with verified object IDs and restart the Portal. It ignores `admins.aliases`
when token verification is enabled; an empty object-ID list grants no admin
access. Only installations without a token verifier retain legacy alias-based
administration. For the identity and ownership rules, refer to
[Security](../../security/).

Two other administrator roles are separate:

- **Admission administrators** write policy-bound configuration with
  `kubectl`, and they reauthorize Agents. The Operator values
  `sandboxAdmission.adminUsers` and `sandboxAdmission.adminGroups` name them.
  Refer to [the admission certificate](../policy-teams/#the-admission-certificate).
- **Platform administrators** sign in to the console of the AI Gateway with its
  console password. Refer to [Open the console](../ai-gateway/#open-the-console).

The Portal writes the changes of the Admin pages with its own ServiceAccount.
The Sandbox admission webhook accepts this ServiceAccount as an admission
administrator. As a result, a Portal administrator does not have to be an
admission administrator to use the Admin pages.

## Admin pages

| Page | Path | What it changes | Resource |
| --- | --- | --- | --- |
| **Teams** | `/admin/teams` | The Agent Policy, the allowed Sandboxes, and the default Sandbox of each Team. Also the member context, the skills, and the smart-routing models. **Details** shows the compatibility report of the Team | `Team` |
| **Agent policies** | `/admin/policies` | The allowed agent types, skills, shared models, GitHub Copilot, budget, request limits, identity, Sandbox selection, security, network, and ingress mode of each Agent Policy | `AgentPolicy` |
| **Sandboxes** | `/admin/sandboxes` | The isolation type (**Runtime**), the **Pool**, the resources of the Agent and its helpers, the HOME StorageClass and size, and the scratch size | `Sandbox` |
| **Skills** | `/admin/skills` | Nothing. It shows the state of the Skill Marketplace. It appears only when the Skill Marketplace is enabled | None |
| **Agents** | `/admin/instances` | The display name, image, Web UI, and model of each Agent. It also deletes Agents, and it shows their status, their events, and the spend and budget of their AI Gateway keys. Its page title is **All agents** | `Agent` |
| **Usage** | `/admin/usage` | Nothing. It shows the AI Gateway usage of the cluster by Team, user, Agent, model, or day. It appears only when the Portal reads the usage report | None |

The navigation also shows **Settings**. This entry is not available.

For the tasks that use these pages, refer to:

- [Policy-bound Teams](../policy-teams/#check-the-setup) for the first
  Sandbox, Agent Policy, and Team
- [Configure a team](../../guides/teams/) for the settings of a Team
- [Smart routing](../smart-routing/) for routers
- [Skill Marketplace](../skill-marketplace/#select-the-skills-of-a-team) for
  Team skills
- [Administer Agents](../agent-lifecycle/#manage-agents-in-the-portal) for the
  Agents of other users

## Check a named pool

For AKS Flex, open the Sandbox editor in **Admin** > **Sandboxes**.
If the Sandbox reports `RuntimeUnavailable`, first check the
[platform registration](../policy-teams/#the-platform-registration).
The Portal omits pools with `registration.Available: false` from the choices
for a new Sandbox. For an existing Sandbox, **Pool** can show **(not registered)**.

For an enabled pool with a current report, **Pool** shows a ready node
count or **(not ready)**. Select the pool to read its warning.
The report covers all approved HOME StorageClasses for that pool.

If the list shows neither a count nor a warning, do not assume the pool is ready.
The Portal ignores reports older than three minutes. The source ConfigMap
name, UID and `platform.json` content hash must also match.
Check the Operator and its `cetirun-sandbox-pool-status` ConfigMap in the
platform namespace. Do not edit this report.

If Agent creation reports `sandbox_not_ready`, check **Ready** for the
Team's default Sandbox. The Portal blocks creation when this condition
is `False` or `Unknown` for the current generation.

For Sandbox readiness, the Operator first verifies all RuntimeClass and
StorageClass pins in `platform.json`. It then checks the pool with only
the [HOME class you selected](../storage/#sandbox-home-class-selection).

A stale StorageClass UID in pool B can make a Sandbox in pool A report
`Unknown` (`PrerequisitesUnavailable`) even when pool A looks ready.
Compare each RuntimeClass `UID` and `Handler` with the live object.
Compare each StorageClass `UID` and `Provisioner` with the live object.

For a pool warning, use the reason in the report:

| Reason | What to check |
| --- | --- |
| `RuntimeClassMissing`, `RuntimeClassTerminating` | Check that the registered RuntimeClass exists and is not terminating. |
| `InvalidRuntimeScheduling`, `PoolIsolationInvalid` | Check the RuntimeClass selector, the Flex taint and its `Equal` toleration. Keep gateway nodes out of the worker pool. |
| `PoolNodesUnavailable` | At least one matching worker must be `Ready` and schedulable. Check for cordoned workers and `NoSchedule` or `NoExecute` taints that the Pod does not tolerate. |
| `StorageUnavailable`, `InvalidStorageConfiguration` | Check the StorageClass, NFS server address, export path and mount options. |
| `StorageDriverUnavailable` | Check the CSIDriver and the NFS controller. Check the driver registration on each eligible worker's CSINode. |
| `CNIUnavailable`, `CNIConfigurationInvalid` | Check the Cilium Pods, native routing and physical interfaces in `cilium-config`. |
| `UnderlayUnavailable`, `UnderlayConfigurationInvalid` | Check `node.manageSameSitePodRoutes` and the Unbounded-Net node and service proxy Pods on each eligible worker. |

After you correct the cause, check the Sandbox again. A ready pool does not
prove that the Agent can mount HOME or that its network policy works.
Run the [Flex checks]({{< repo "examples/native-sandbox/aks-flex/README.md" >}}) before use.

## Settings that only kubectl can change

The Agent Policy editor shows these settings, but you cannot change them in
the Portal. When you save other settings, the Portal keeps them:

| Setting in the editor | Field of the Agent Policy |
| --- | --- |
| Kubernetes API access | `spec.kubernetesAccess` |
| Blocked FQDNs | `spec.network.blockedFQDNs` |
| Ingress mTLS required | `spec.network.ingress.requireMTLS` |

To change them, apply the Agent Policy with `kubectl` as an admission
administrator. The registration of the platform must also support each
setting. Refer to
[Agent Policy settings and registration capabilities](../policy-teams/#policy-settings-and-registration-capabilities).

## Save changes

The Portal saves a resource only if nobody changed it after you opened it. If
the save reports a version conflict, reload the editor. Then apply your change
again.

For a Team, only a change to its configuration counts, not a status update. If
the configuration of the Team changes while you edit it, the editor keeps your
draft and asks you to reload. The reload discards the draft. The deletion
dialog of a Team shows its errors in the dialog. After a conflict, reload the
Team and examine it before you delete it.

When the cluster refuses a change, the editor shows the known field paths and
the validation reasons. Correct these fields before you save again. For other
errors, the Portal shows a general message. Examine the Portal logs for
details. For an HTTP 403 from the Sandbox admission webhook, refer to
[Team operations rejected by admission](../policy-teams/#team-operations-rejected-by-admission).

Sources: [Admin routes]({{< repo "app/cetirun-portal/web/src/App.tsx" >}}),
[Admin navigation]({{< repo "app/cetirun-portal/web/src/pages/admin/AdminLayout.tsx" >}}),
[Agent Policy editor]({{< repo "app/cetirun-portal/web/src/pages/admin/PolicyEditPage.tsx" >}}),
and [Portal values]({{< repo "app/cetirun-portal/chart/values.yaml" >}}).
