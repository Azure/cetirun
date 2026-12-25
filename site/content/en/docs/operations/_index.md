---
title: "Operations"
description: "Install CetiRun on AKS, configure its shared services, and troubleshoot a deployment."
weight: 60
no_list: true
---

These pages are for platform administrators who install and run CetiRun. To
install, prepare the AKS cluster and the Microsoft Entra ID resources, and then
run `make deploy`. To use policy-bound Teams, also enable Sandbox execution.
For an Agent that does not start, begin with
[Troubleshooting](troubleshooting.md).

Each page tells you which steps run offline, which steps read a live system,
and which steps change resources. Steps that change Azure or cluster resources
need the matching permissions. A local render shows only that the templates
are valid. The deployment helpers check Azure features and the running cluster
later. A helper can create resources before a later check fails, so read its
prerequisites first.

## Install

- [Install CetiRun](../getting-started/platform.md) — prerequisites and
  installation order
- [Infrastructure](infrastructure.md) — AKS, Azure Blob NFS, and the Azure Data
  Explorer resources of the ADX-Mon collection
- [Flex node installation on AKS](aks-flex.md) — from a new cluster to a
  first Agent on a Linux host that you manage
- [Public DNS and TLS](public-ingress.md) — one public hostname and an automatic
  certificate through the platform deployment
- [Policy-bound Teams](policy-teams.md) — the cluster, admission, and platform
  registration that Sandbox Agents need
- [Prepare Agent connections](agent-identity.md) — encryption, workload trust,
  certificates, provider registrations, and rollout
- [Installation checklist](install-checklist.md) — all installation steps in
  their order, with a check for each step
- [Plan capacity and cost](capacity.md) — Agent resources, node counts, and the
  defaults that drive cost
- [Publish images and charts](artifacts.md) — registry access, private
  registries, and restricted networks

## Configuration

- [Configuration and skills](../concepts/configuration.md) — how the operator
  merges Team settings, deployment values, and Agent overrides
- [Configure a team](../guides/teams.md) — team context, Agent Policy and Sandbox
  bindings, smart-routing models, and skills
- [Smart routing](smart-routing.md) — routers, classifiers, and where requests
  went
- [Skill Marketplace](skill-marketplace.md) — approved skills from one Git
  repository for the Agents of policy-bound Teams
- [Monitoring and logs](observability.md) — metrics, logs, and alerts, and their
  collection into Azure Data Explorer with ADX-Mon
- [Flex node operations on AKS](aks-flex-operations.md) — check the network,
  NFS and alerts, and upgrade the cluster and pool registrations
- [Storage](storage.md) — HOME volumes and shared skill storage
- [Istio authentication and egress](istio.md) — sign-in, ownership checks, and
  egress audit logs
- [Managed Agent ingress mTLS](../guides/agent-ingress-mtls.md) — TLS from the
  ingress gateway into the Pod of a Sandbox Agent
- [Prepare Microsoft Entra Agent Identity](entra-agent-identity.md) — Blueprint,
  federation, and Azure and Microsoft authorization
- [Register GitHub and Google providers](identity-providers.md) — GitHub App,
  GitHub OAuth, and Google OAuth
- [CetiAdmin](cetiadmin.md) — the operations Agent that the operator installs by
  default, its access, and how to disable it
- [AI Gateway](ai-gateway.md) — shared models, prices, Copilot proxies,
  credentials, logs, and model troubleshooting
- [Model access](models.md) — which models each Agent gets, and its default model
- [Budgets and spend](budgets.md) — AI Gateway budgets, request limits, and spend
- [Portal administration](portal-administration.md) — the Admin pages of the
  Portal and their limits
- [Upgrade CetiRun](upgrade.md) — upgrade the platform and the Agents, and the
  limits of a rollback
- [Make and restore backups](backup-restore.md) — the data and Secrets that need
  a backup
- [Certificates and credentials](certificates.md) — the source, renewal, and
  checks of each credential
- [Uninstall CetiRun](uninstall.md) — the removal order, and the objects that
  stay
- [Administer Agents](agent-lifecycle.md) — create, inspect, suspend, restart,
  migrate, update, and delete Agents
- [Enable Portal Chat](portal-chat.md) — the private Chat path for Custom Agents

## Troubleshooting

Use [Troubleshooting](troubleshooting.md) to find problems with reconciliation,
storage, routing, and integrations. Find resource fields, Helm values, and
command options in [Reference](../reference/_index.md).

Do not paste full logs, Helm values, Secret output, or browser profiles into
public issues. Refer to [Security](../security/_index.md).
