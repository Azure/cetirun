---
title: "Helm configuration"
description: "Effects, defaults, and rules of the important values of the CetiRun agent, platform, AI Gateway, operator, Portal, Skill Marketplace, and observability Helm charts."
weight: 20
---

CetiRun has a chart for each component: the agent runtime, the operator, the
Portal, the AI Gateway, observability, Connections MCP, and the Agent Identity
Broker. The operator also runs the optional Skill Marketplace, which has no
chart of its own. The shared Istio chart is in `infra/istio`. The platform
chart packages the operator, the Portal, the AI Gateway, Connections MCP, and
observability.

The tables in this page give the effect of the important values and the rules
that connect them. For every value of the agent, platform, operator, and Portal
charts and its default, see [Chart values](../chart-values/). The defaults come
from the `values.yaml` file of each chart. `values.schema.json` only validates
the values. The `default` notes in a schema are not used, and some of them are
different from `values.yaml`. A chart render does not prove that the images,
storage, RuntimeClass, or identity integrations are available.

The defaults in this page are the defaults of the charts. `make deploy` sets
some values to fixed values, for example the Sandbox admission, Agent Identity,
Connections, Custom Agent, Memory, and Portal Chat settings. If the
environment file sets a different value, `make deploy` stops with an error. For
the values that `make deploy` sets, see
[Values that make deploy sets](../../getting-started/platform/#values-that-make-deploy-sets).

For the Connections MCP, Broker, and Istio charts, see the
[Connections MCP chart]({{< repo "app/cetirun-connections-mcp/chart/values.yaml" >}}),
the [Agent Identity Broker README]({{< repo "app/cetirun-agent-broker/README.md" >}}),
and [Istio operations](../../operations/istio/).

## Offline rendering

If Helm is already installed, this loop examines both agent templates from the
repository root. It uses synthetic models, credentials, AI Gateway values, and
image repositories:

```bash
for agent in openclaw hermes; do
  helm template example-runtime app/cetirun-chart \
    --namespace cetirun-example --set-string agentType="$agent" \
    --set-string secrets.model=example-model \
    --set-string secrets.openclawGatewayToken=example-token \
    --set-string aiGateway.keySecretName=example-gateway-key \
    --set-string secrets.apiBase=http://ai-gateway.example.com/v1 \
    --set-string hermes.env.HERMES_WEBAPP_PUBLIC_URL=https://example.com/ui/example-runtime \
    --set-string openclaw.image.repository=registry.example.com/openclaw-gateway \
    --set-string hermes.image.repository=registry.example.com/hermes-gateway \
    --set-string desktop.image.repository=registry.example.com/cetirun-desktop \
    > /dev/null
done
```

Do not deploy these placeholders. The chart refuses to render without
`aiGateway.keySecretName`. Hermes also must have `secrets.apiBase` and
`hermes.env.HERMES_WEBAPP_PUBLIC_URL`. For the Agents that the operator
manages, the operator supplies these values.

A local render does not pull images, query Secrets that already exist, run init
containers or hooks, or examine cluster APIs. The `version` and `appVersion`
metadata of a chart are not evidence of published artifacts. The connected admission and registry checks
and the Helm installation that mutates the cluster are separate steps. Refer to
[Deployment commands](../../getting-started/platform/#deployment-commands).

## Agent chart

Source: [app/cetirun-chart/values.yaml]({{< repo "app/cetirun-chart/values.yaml" >}}).
The tables that follow cover the main configuration areas. For all values and
their defaults, see [Agent chart values](../chart-values/#agent-chart).
[values.schema.json]({{< repo "app/cetirun-chart/values.schema.json" >}})
validates the values.

### Runtime and images

| Value | Source default / meaning |
| --- | --- |
| `agentType` | `hermes`. You can also set `openclaw` explicitly. |
| `replicaCount` | `1`. The schema accepts only `0` or `1`. |
| `runtimeClassName` | `kata-vm-isolation` |
| `global.registry`, `global.version` | Empty. A registry replaces the repository of the OpenClaw, Hermes, and desktop images with `<registry>/<image name>`, also when a repository is set. The tag of these images is `global.version`, then the tag of the image, then the `appVersion` of the chart. When `memoryContext.image` is empty, the Memory image is `<registry>/cetirun-memory-context` with the same version. A `memoryContext.image` that you set is used as it is. |
| `openclaw.image`, `hermes.image`, `desktop.image` | The repository, pull policy, tag, and digest for each image |
| `imagePullSecrets` | `[]`. Namespace-local Secrets that already exist, for standalone Agent releases only |
| `nameOverride`, `fullnameOverride` | Empty |
| `serviceAccount.create` | `false` |
| `serviceAccount.name`, `serviceAccount.role` | Empty. Examine any token mount or ClusterRole binding. |
| `serviceAccount.automountToken` | `null`. `true` or `false` sets the Kubernetes API token mount explicitly. `null` keeps the rules below. The operator sets `false` for Agent Identity workloads. |
| `azureWorkloadIdentity.enabled` | `false`. Cluster and federated trust configuration is necessary. |
| `azureWorkloadIdentity.clientId` | Empty |

For standalone Helm, the Agent image pull policy is `Always`. Empty tags
resolve from the chart `appVersion`. Use the per-agent image objects, not the
generic OpenClaw `image` alias. The non-empty fields of this alias take
precedence.

For operator-managed Agents, use a qualified `spec.agent.image` override, or
leave it unset. If it is unset, the default of the selected chart profile
applies. Generic `image` and selected-native image objects in deployment or
per-Agent Helm overrides are rejected. The operator gets the default Agent
repositories from its chart registry host. It pins the resolved image on the
Agent.

The desktop image is still a separate Helm setting. Its repository defaults to
`<chart-registry>/cetirun-desktop`. Per-Agent `desktop.image` overrides are
still available. Configure accessible artifacts and pin their versions. The
repository defaults are not a public release guarantee.

Standalone Agent releases only refer to `imagePullSecrets`. The chart does not
create or copy these Secrets. Operator-managed Agents use
[Portal-managed registry credentials](../agent-harness/#private-registries)
instead.

Raw `imagePullSecrets` in deployment or per-Agent Helm overrides are rejected.
Even empty lists are rejected. These values are not appended to the managed
pull binding. Before you upgrade an installation that used this override, read
the [registry upgrade steps](../../getting-started/platform/#upgrading-runtime-registry-configuration).
The Operator's `acrDockerSecret` is for OCI chart pulls. It is not a pull Secret
for runtime images.

For operator-managed Agents, do not change the chart name overrides unless
the controller is changed with them. The readiness checks and routes of the
controller expect the standard StatefulSet and Service names. The
`fullnameOverride` of a standalone chart is not an operator-wide name override.

`runtimeClassName` selects a RuntimeClass that already exists. The chart does
not create a sandbox runtime. Workload Identity must use federated trust. It
must also use a chart-created service account, or a pre-annotated service
account that already exists. A role, an explicit service account name, or
Workload Identity enables service-account token automount in the StatefulSet.
Do not expect a named service account to be token-free.

On AKS Pod Sandboxing (`runtimeClassName: kata-vm-isolation`, the default),
`kubectl port-forward` cannot reach the agent's Pod. As a result, the install
notes do not print port-forward commands for that runtime class.

### Services and interfaces

| Value | Source default / meaning |
| --- | --- |
| `service.type` | `ClusterIP` |
| `service.port`, `service.targetPort` | `18789` for OpenClaw |
| `service.nodePort`, `service.annotations` | `null`, `{}` |
| `ingress.enabled` | `false`. The operator creates Istio routes separately. |
| `ingress.className`, `ingress.tls` | Empty, `[]` |
| `ingress.hosts`, `ingress.annotations` | An example host and WebSocket timeout annotations. Set them for your ingress controller. |
| `ttyd.enabled`, `ttyd.port` | `true`, `7681` |
| `ttyd.shell`, `ttyd.basePath` | `/bin/zsh`, `/term` |
| `ttyd.sessionSeconds` | `1800`. The longest time, in seconds, before the Custom terminal must authenticate again. The ttyd of OpenClaw and Hermes does not use it. The schema accepts 60 to 3600. |
| `ttyd.image.repository`, `ttyd.image.tag`, `ttyd.image.digest` | The `cetirun-terminal` image of the Custom terminal and of the static probe helper. Custom Agents in a Sandbox need this image in the Operator's `cetirun.helmValues`, with an immutable digest. `make deploy` does not set it. See [Custom terminal image](#custom-terminal-image). |
| `desktop.enabled` | `true`. The Chrome debug port is `18800`, and the noVNC port is `6080`. |
| `desktop.screenResolution` | `1920x1080x24` |
| `desktop.logging` | `false` |
| `hermes.env.API_SERVER_PORT` | `8642` |
| `hermes.gateway.enabled` | `true` |

Agents sign in to model sources through the Portal and the AI Gateway. Hermes
exposes its native Webapp on `9120`. The operator routes Agent UI requests
to the Webapp; native API paths use the configured API port, which defaults to
8642. These ports are defined in
[agent helpers]({{< repo "app/cetirun-chart/templates/agents/hermes/_runtime.tpl" >}})
and [controller routing]({{< repo "app/cetirun-operator/internal/controller/helpers.go" >}}).

For operator-managed Agents, use `spec.agent.port`. The operator applies the
resolved primary port to the runtime and to its primary Istio routes.
Primary-port overrides through `service.port`, `service.targetPort`, or native
Helm settings are rejected. Standalone Helm still uses the settings in this
table. Native helper and Webapp ports are still part of the qualified
integration profile.

The desktop runs Chrome, Xvfb, Fluxbox, x11vnc, and websockify in a separate
container. OpenClaw attaches to Chrome. The configured browser is headed and
no-sandbox. The gateway and the desktop share the persistent home.

ttyd uses an origin check. Template validation rejects known port collisions.
The entrypoint validates the port and the shell. Neither is a replacement for
authenticated ingress. Do not expose terminal, noVNC, or Chrome debug ports
directly to an untrusted network.

If you set `desktop.enabled=false`, OpenClaw browser `attachOnly` automatically
defaults to `false`, and `headless` defaults to `true`. This removes the
dependency on the CDP endpoint of the desktop. When the desktop is enabled,
these defaults are `true` and `false`. Explicit boolean values under
`openclaw.config.browser` override these defaults. Omitted or null values use
the desktop-dependent defaults.

When the desktop is disabled, template validation still rejects an enabled
browser with an explicit `attachOnly=true`. To disable browser use, set
`openclaw.config.browser.enabled=false`. For browser automation without the
desktop, the Agent image must contain a compatible Chrome or Chromium
executable. If you disable the desktop, this does not install one.

### Custom terminal image

A Custom Agent in a Sandbox takes the terminal image only from the Operator's
`cetirun.helmValues`. The image needs an immutable `sha256:` digest in
`ttyd.image.digest`, and a repository in `ttyd.image.repository` or
`global.registry`. The terminal is on by default, so each Custom Agent in a
Sandbox needs the image, also a headless Agent. Without the image, the Agent
reports `PolicyResolved=False` with the reason `PolicyDenied`, and the
operator holds it.

`make deploy` does not set these values. Set them under
`platform.values.cetirun-operator.cetirun.helmValues.ttyd.image` in the
environment file. To run without the terminal, set `ttyd.enabled: false` in
the Operator's `cetirun.helmValues` or in the `spec.helm.values` of the Agent.
Without the terminal, the probe helper still needs the image for HTTP Chat, a
Web UI, or an Agent Policy with `blockedFQDNs`.

### Resources and availability

| Value | Source default |
| --- | --- |
| `resources.requests` | CPU `4000m`, memory `8Gi` |
| `resources.limits` | CPU `8000m`, memory `16Gi` |
| `desktop.resources.requests` | CPU `500m`, memory `1Gi` |
| `desktop.resources.limits` | CPU `2000m`, memory `4Gi` |
| `nodeSelector`, `affinity` | `{}` |
| `tolerations`, `topologySpreadConstraints` | `[]` |
| `autoscaling.enabled` | `false` |
| `autoscaling.minReplicas`, `autoscaling.maxReplicas` | `1`, `3` |
| `autoscaling.targetCPUUtilizationPercentage` | `80` |
| `autoscaling.targetMemoryUtilizationPercentage` | `80` |
| `podDisruptionBudget.enabled`, `podDisruptionBudget.minAvailable` | `false`, `1` |

The HPA defaults list `maxReplicas: 3`, but if you enable autoscaling with that
value, the render fails. In the
[validation helpers]({{< repo "app/cetirun-chart/templates/_helpers.tpl" >}}),
**both** `minReplicas` and `maxReplicas` must be `1`. The schema rejects
`replicaCount` above `1`. These fields do not give horizontal agent scaling.
Examine the desktop, logger, injected proxy, and init-container resources in
addition to the main agent. The default agent request alone is 4 CPU and 8 GiB.

### Persistence

| Value | Standalone chart default |
| --- | --- |
| `persistence.enabled` | `true` |
| `persistence.storageClass` | `default` (Azure Disk on AKS) |
| `persistence.accessMode` | `ReadWriteOnce` |
| `persistence.size` | `100Gi` |
| `persistence.existingClaim` | Empty |
| `persistence.annotations` | `{}` |
| `persistence.retainPolicy` | `Retain` |
| `persistence.useStatefulSetVolumeClaim` | `true` |

The operator and Custom Agents use the same HOME defaults:
`default`, `ReadWriteOnce`, and `100Gi`. An empty `persistence.storageClass`
selects the default class of the cluster, not the class with the name
`default`. For shared skills and recovery, see [storage](../../operations/storage/).
Custom uses its approved HOME claim template, not `persistence.*` overrides.
For Custom, the operator ignores a deployment-wide `persistence` setting in
`CETIRUN_HELM_VALUES`, which configures built-in agents, and rejects
`persistence` in the `spec.helm.values` of the Agent.

For standalone and built-in agents, a claim that already exists must be in the
runtime namespace. If you disable persistence, `emptyDir` is used unless you
supply a claim that already exists. `Retain` controls StatefulSet claim
retention. It does not control namespace deletion or the reclaim policy of the
bound PV.

### Models and Secrets

| Value | Source default / meaning |
| --- | --- |
| `secrets.existingSecret` | Empty. Otherwise, use a Secret that already exists. |
| `secrets.annotations` | `{}` |
| `secrets.provider` | `openai`. This is the AI Gateway wire protocol. |
| `secrets.model` | Must be set. There is no standalone default. |
| `secrets.apiKey` | The removed direct credential input. It must stay empty. |
| `secrets.apiBase`, `secrets.authMode` | The AI Gateway endpoint and authentication that the operator selects |
| `aiGateway.enabled`, `aiGateway.keySecretName` | AI Gateway access is necessary. The Operator supplies the Agent virtual-key Secret. |
| `secrets.openclawGatewayToken` | Empty. Must be set for standalone OpenClaw without `existingSecret`. |
| `secrets.braveApiKey`, `secrets.perplexityApiKey` | Optional credentials for web search providers |

Use approved secret delivery. Do not put real keys in CLI flags. For its
Agents, the operator creates the Secret that `gatewayTokenSecretRef` names. If
the Secret exists, the operator adds the keys that are missing.

`existingSecret` skips [chart-managed Secret creation]({{< repo "app/cetirun-chart/templates/secret.yaml" >}}).
`secrets.apiKey` must be empty: configure provider credentials in the AI
Gateway. OpenClaw must have
`OPENCLAW_GATEWAY_TOKEN` and `CETIRUN_AUTH_KEY`. Hermes must have
`API_SERVER_KEY` and `CETIRUN_AUTH_KEY`, and also its initialization
environment.

The operator creates these runtime keys and Hermes `hermes.env`, or adds to
them, but it does not authenticate the user to a model provider. If a
standalone release uses a Secret that already exists, supply the necessary keys
yourself. A successful render does not make sure that they are present.

Hermes 0.22.7 must have an authentication provider when its Webapp binds to
a non-loopback address. CetiRun enables Hermes' built-in password provider. The
username is `cetirun`, and `API_SERVER_KEY` is the Webapp password.
`CETIRUN_AUTH_KEY` independently signs Webapp sessions. Both keys are retained
across gateway restarts, Pod replacement and suspend/resume. The persistent
`$HERMES_HOME/webapp/session-token` is an internal browser credential and is
not the user login key. The outer Istio OAuth2 Proxy still
controls access to the Agent route. The Hermes login is another gate, at the
application level.

Chart-generated auth keys use a live Secret lookup, so that an upgrade can
reuse them. An offline render cannot keep the live keys. Do not use an offline
render to rotate them. [Model selection](../../guides/models/) explains AI
Gateway model selection. Configure upstream providers and credentials in the AI
Gateway.

### Agent configuration and health

`openclaw.config` supplies the native configuration. Browser support is enabled,
and logging is `info`. When the desktop is enabled (the default), the gateway
attaches to its headed CDP browser. Without the desktop, the gateway defaults to
headless browser mode.

The OpenClaw doctor init container requires both `openclaw.doctor.enabled` and
its alias `doctor.enabled`. On the first start, it runs
`openclaw doctor --fix --non-interactive --yes`. This command can change the
persistent HOME. Hermes does not run this init container.

After a successful run, the container writes `~/.openclaw/.cetirun-doctor-stamp`.
It records the image reference, hashes of the configuration and extension
listing, and the Marketplace selection digest.
If these inputs match on restart, the container skips the command.
To force another run, delete `~/.openclaw/.cetirun-doctor-stamp` before the next Pod initialization.

The HOME initializer records the permissions, plugin switches and search provider
that the chart controls in `~/.openclaw/.cetirun-plugins.json`. It stores names
and hashes, not keys. If you remove an integration, the initializer keeps
permissions that the owner granted before the chart selected it.

When you select an integration again, the initializer can enable a plugin
that it disabled. Changes to other plugin settings do not affect this check.
Plugins that the owner disabled or denied stay off. The initializer keeps
the browser permission that doctor adds unless you disable or deny the browser plugin.

With `secrets.existingSecret`, select `brave` or `perplexity` in
`openclaw.config.tools.web.search.provider`. The initializer also recognizes
a configured search key in `plugins.entries.<provider>.config.webSearch`
or a channel in `channels` under `openclaw.config`. It uses the current
chart settings, not old selections in HOME.

When you remove a chart selection, the initializer restores the previous HOME
provider or clears the selection for automatic detection. It keeps a provider
that the owner selected instead. If an older record does not identify the
chart selection, the initializer keeps the HOME selection.

After withdrawal, the owner can select a provider in HOME, including one
that uses a key from `secrets.existingSecret`. A temporary denial keeps the
choice but prevents activation.

If you add a search key in HOME during a denial, it can activate the
plugin when the denial ends. If the chart replaces that key, the replacement
does not inherit your permission after withdrawal.

An old chart key does not enable the plugin. To replace a retained key,
remove it from HOME and restart once without it. Then add the new key in HOME.
Explicit opt-outs and denials still apply.

After the chart removes Telegram, Slack, Discord or Feishu, you can configure
the channel in HOME. Set `channels.<channel>.enabled` to `true` and supply
your own channel credentials. The initializer recognizes a newly enabled
channel. If doctor already enabled the channel without storing credentials,
the initializer also recognizes the first channel credential you add in HOME.

Replacing retained credentials alone does not select the plugin.
In that case, or if an older record lacks this information, also set
`plugins.entries.<channel>.enabled: true` in HOME. Include the channel in
`plugins.allow`. Explicit opt-outs and denials still apply.

`openclaw.acpx` configures the installed agent communication plugin (ACPX).
The plugin is enabled by default:

| Value | Default |
| --- | --- |
| `openclaw.acpx.enabled` | `true` |
| `openclaw.acpx.dispatch.enabled` | `true` |
| `openclaw.acpx.allowedAgents` | `claude`, `codex`, and `opencode` |
| `openclaw.acpx.permissionMode` | `approve-all` |

With these defaults, OpenClaw can start sessions of the `claude`, `codex`, and
`opencode` adapters through ACP. `approve-all` approves the tool requests of
these sessions without a prompt. To change this behavior, set one of these
values:

- `openclaw.acpx.permissionMode: approve-reads` approves only read requests.
- `openclaw.acpx.permissionMode: deny-all` refuses all tool requests.
- `openclaw.acpx.enabled: false` stops the chart from enabling the plugin.

An older HOME has no plugin record. The initializer treats its existing
entries and permissions as the owner's. In this case, `openclaw.acpx.enabled: false`
alone can leave ACPX enabled. To disable ACPX, set both
`openclaw.acpx.enabled: false` and `openclaw.config.plugins.entries.acpx.enabled: false`.

For the Agents that the operator manages, set these values in the operator's
deployment-wide `cetirun.helmValues`. Before you use the plugin, also examine
its optional command overrides in `openclaw.acpx.agents`.

`openclaw.git.azureDevOps.enabled` is also `true` by default. At
initialization, it installs a Git credential helper that gets Azure DevOps
tokens through `az account get-access-token`. Refer to
[Skills](../../concepts/configuration/#skills).

`hermes.config`, `hermes.env`, and `hermes.gateway` configure Hermes. Model and
provider values are rendered into the native format of the selected agent.

The main container of each built-in Agent uses these probe defaults:

| Probe | Enabled | Initial delay | Period | Timeout | Failure threshold |
| --- | --- | --- | --- | --- | --- |
| Liveness | `true` | 30s | 180s | 180s | 3 |
| Readiness | `true` | 3s or 30s (see below) | 30s | 10s | 6 |
| Startup | `true` | 10s | 10s | 5s | `null`: 60 for common-executor OpenClaw Sandboxes, 30 for other Agents |

An explicit positive `startupProbe.failureThreshold` keeps its value.

With `readinessProbe.initialDelaySeconds` unset or `null`, an ordinary Hermes
Agent uses 3 seconds when `runtimeClassName: ""` and the startup probe is
enabled. Other built-in profiles use 30 seconds, including the chart's default
Kata RuntimeClass, Sandbox Agents and CetiAdmin. Set the delay to `30` to keep
the previous timing, or to any other nonnegative integer, including `0`.
The readiness command and its 30-second default period do not change.

OpenClaw uses these paths on the gateway port: `/startupz` for startup,
`/healthz` for liveness, and `/readyz` for readiness. The readiness probe
ignores message channels that a service refuses. The Hermes startup and
liveness probes run a lightweight check of `/health` on the API port. The
Hermes readiness probe also checks the Webapp state, the password provider,
and the prebuilt assets. These probes do not examine model entitlement or
complete a browser login.
Sources: [OpenClaw helpers]({{< repo "app/cetirun-chart/templates/agents/openclaw/_runtime.tpl" >}}),
[Hermes helpers]({{< repo "app/cetirun-chart/templates/agents/hermes/_runtime.tpl" >}}), and
[StatefulSet]({{< repo "app/cetirun-chart/templates/statefulset.yaml" >}}).

### Network, logging, and extensions

| Value | Source default / meaning |
| --- | --- |
| `networkPolicy.enabled` | `true` |
| `networkPolicy.istioNamespace` | `istio-system`. The operator sets `aks-istio-system`. |
| `networkPolicy.istioIngressNamespace` | Uses the Istio namespace as a fallback. The operator sets `aks-istio-ingress`. |
| `networkPolicy.dnsNamespace` | `kube-system` |
| `networkPolicy.dnsPodLabels` | `k8s-app: kube-dns`. Only the Pods in `dnsNamespace` that have these labels get DNS traffic. The chart ignores labels with an empty value, and without labels every Pod in `dnsNamespace` gets DNS traffic. Helm merges maps, so to drop the default label, set `k8s-app` to `""`. The operator refuses a `null` label: Helm merges the values again after the operator does, which would restore the default. |
| `networkPolicy.blockedCIDRs` | `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `100.64.0.0/10`, `169.254.0.0/16` (includes Azure IMDS), and `168.63.129.16/32` |
| `networkPolicy.allowedInternalCIDRs` | `[]`. Each entry allows one internal CIDR on the listed ports. |
| `sidecarScope.enabled` | `true`. It limits the scope of service discovery. |
| `logger.enabled`, `logger.scanInterval` | `true`, 30 seconds |
| `skills.shared` | `false`. An optional static Blob CSI PV and PVC. `make deploy` sets `true` when the environment file has the `sharedSkills` block, and `false` without the block. |
| `skills.protocol`, `skills.mountPath` | `nfs`, `/home/vibe/.aks/skills`. Native Agents mount shared skills directly, read-only. Custom exposes a read-only alias to its composed context view. |
| `skills.secretName`, `skills.mountOptions` | Empty, `[]`. Non-NFS protocols must have a namespace-local staging Secret. |
| `skills.npm`, `skills.clawHub` | Empty lists. The ClawHub installer is not implemented. |
| `skills.npmRegistry` | `https://registry.npmjs.org/`, the public npm registry. If the cluster cannot reach it, set an approved mirror. With `make deploy`, set `sharedSkills.npmRegistry` in the environment file. |
| `execRestriction.enabled` | `true`. It renders a cluster-scoped policy that denies `pods/exec` in this namespace. |
| `tailscale.hostname`, `tailscale.serve` | `cetirun`, `false`. The operator enables Serve for Agents that use Tailscale. |

NetworkPolicy allows traffic from the ingress gateway. It selects the ingress
gateway by namespace, not by an individual Pod. By default, inside the cluster,
the Agent reaches only the DNS Pods, istiod on port 15012, and the platform
services that it uses. This relies on the Pod, Service, and node
ranges of the cluster being inside `blockedCIDRs`, as in the infrastructure
template. Other egress can go to any IPv4 address outside `blockedCIDRs`, on
any port. The policy is not HTTPS-only.

Each `allowedInternalCIDRs` entry is a separate allow rule, so it opens its
CIDR on the listed ports even inside `blockedCIDRs`. Add an entry only for an
internal destination that you approve.

With `make deploy`, set `dnsPodLabels`, `allowedInternalCIDRs`, and
`blockedCIDRs` in the environment file under
`platform.values.cetirun-operator.cetirun.helmValues.networkPolicy`. The two
CIDR values are lists, so a value that you set replaces the full default list.
When you change `blockedCIDRs`, keep the default ranges in it.

A node-local DNS cache receives the DNS queries of the Agent in place of the
CoreDNS Pods. If the cache runs as Pods in `dnsNamespace`, for example behind a
Cilium Local Redirect Policy, set `k8s-app` to `""` in `dnsPodLabels`.

If the cache listens on a link-local node address, add an
`allowedInternalCIDRs` entry for it with UDP and TCP port 53, because
`blockedCIDRs` contains `169.254.0.0/16`. With Azure CNI Powered by Cilium, an
`ipBlock` cannot select node addresses. There, add a Cilium policy that allows
UDP and TCP port 53 to the `host` entity. For an example, see
[Is AKS Local DNS supported with Azure CNI Powered by Cilium?](https://learn.microsoft.com/azure/aks/azure-cni-powered-by-cilium#is-aks-local-dns-supported-with-azure-cni-powered-by-cilium).

The operator does not reuse the values of an Agent release. A release that you
upgrade with `--reuse-values` keeps the network defaults of its older chart.

`execRestriction` renders `admissionregistration.k8s.io/v1` policy and binding
resources. It does not examine the availability of the cluster API.

The [policy template]({{< repo "app/cetirun-chart/templates/deny-exec-policy.yaml" >}})
has no fixed service-account exception. When CetiAdmin is enabled, the operator
adds an exception for the CetiAdmin service account at runtime, as
[CetiAdmin](../../operations/cetiadmin/#exec-exception) describes. The policy
covers only `pods/exec`. Before installation, examine the access that
platform administrators need. Do not disable the exec restriction as a
troubleshooting shortcut.

The [session logger]({{< repo "app/cetirun-chart/configs/session-logger.mjs" >}})
copies the records of the runtime's session log plugin to stdout. These are
the user input, assistant output, tool calls, and tool results of the Agent's
sessions. The plugin masks the secrets that the runtime recognizes.
`logger.enabled` turns both on or off. When it turns them off, the next start
of the Agent deletes the plugin's files in HOME. For what they collect and where
the data goes, read [PRIVACY.md]({{< repo "PRIVACY.md" >}}).

Extension surfaces include `extraEnv`, `extraEnvFrom`, `extraVolumeMounts`,
`extraVolumes`, `initContainers`, `sidecars`, `podAnnotations`, and security
contexts. Changes can expand privileges and data access. Before you use them,
see [security](../../security/).

The main container of a built-in Agent defaults to
`readOnlyRootFilesystem: false` and `allowPrivilegeEscalation: true`. Do not
describe all containers as read-only or privilege-escalation-disabled. Custom
Agents use other security settings. See the
[Custom image contract](../agent-harness/#custom-image-contract).

## Platform chart

Source: [platform values]({{< repo "app/cetirun-platform/values.yaml" >}}).
The umbrella chart packages the operator, the Portal, the AI Gateway,
Connections MCP, and observability. Their values are below `cetirun-operator`,
`cetirun-portal`, `cetirun-ai-gateway`, `cetirun-connections-mcp`, and
`cetirun-observability`. The operator runs the optional Skill Marketplace.
Agent chart values are below `cetirun-operator.cetirun.helmValues`. For all
values of the chart, see [Platform chart values](../chart-values/#platform-chart).

| Value | Purpose / default |
| --- | --- |
| `istio.enabled` | `false`. It must be `true` to acknowledge the separately installed Istio prerequisites. It does not install Istio. |
| `global.registry`, `global.version` | Empty. The chart passes them to all CetiRun subcharts. A registry replaces the registry of their images and charts. A version replaces their image and chart versions. |
| `global.registryCredentialNamespace` | `cetirun-registry-credentials`. The namespace of the registry source Secrets for the Portal and the operator. It must be different from the namespace of the Broker. |
| `global.memoryContext.image` | Empty. An optional full Memory Context image for all Agents whose charts support Memory. Empty follows the registry and the version. |
| `global.portalChat.enabled`, `global.portalChat.identityRealm` | `false`, empty. Enables Portal Chat for Custom Agents and its private runtime caller. `make deploy` sets `enabled: true`. See [Custom Chat](../../guides/custom-chat/). |
| `publicTLS.enabled` | `false`. Prepares public HTTP-01 certificates on the managed Istio ingress listener. cert-manager is a separate installation. See [Public ingress](../../operations/public-ingress/). |
| `cetirun-connections-mcp.enabled` | `false`. `make deploy` sets `true`. Installs Connections MCP. The subchart has its own necessary values below `cetirun-connections-mcp`, for example its TLS Secret names, its Istio settings, and an HTTPS `broker.baseURL`. The platform chart also needs `cetirun-operator.connectionsMCP.url` and `cetirun-portal.features.agentToolsEnabled: true`. |
| `cetirun-agent-broker.enabled` | `false`. The platform chart does not include the Broker. If you set `true`, the render fails. Install the Broker as a separate release in its own credential namespace. |
| `cetirun-observability.enabled` | `false`. Installs the ADX-Mon collection. `make deploy` sets `true` and needs the `observability` block of the environment file. See [Observability chart](#observability-chart). |
| `istio.oauth2Proxy.name`, `istio.oauth2Proxy.namespace` | `oauth2-proxy`, `cetirun-istio`. `make deploy` sets `namespace` to the namespace of the CetiRun Istio release. |
| `cetirun-operator.enabled`, `cetirun-portal.enabled` | `true`. You can disable each component. |
| `cetirun-operator.cetiadmin` | CetiAdmin. `enabled` is `true`, and an enabled CetiAdmin needs inputs. See [CetiAdmin values](#cetiadmin-values). The Portal shows CetiAdmin only under **Admin**, so with the Portal enabled, `cetirun-portal.admins.objectIDs` must contain `cetiadmin.owner.objectID`. `make deploy` adds it. |
| `cetirun-operator.namespace` | `cetirun-system`. Align it with the Helm release namespace. This is necessary for the bundled AI Gateway. |
| `cetirun-portal.aiGateway.catalogNamespace` | `cetirun-system`. It must equal `cetirun-operator.namespace`, where the operator publishes the shared models. `make deploy` sets both from `platform.namespace`. A standalone portal keeps its own value. |
| `cetirun-ai-gateway.enabled` | `true`. Disable it only when an AI Gateway is installed separately in the operator namespace. `make deploy` refuses `false`. |
| `cetirun-ai-gateway.operatorIntegration` | `true`. It is necessary while the AI Gateway is installed. It reserves `copilot/` model names. Team routers use this name form for GitHub Copilot models. It also validates router fallback targets against the caller's key. Also set it on an AI Gateway that is installed separately for CetiRun. |
| `cetirun-ai-gateway.tpmReservation` | `false`. Tokens-per-minute limits, for example an Agent Policy's `rateLimits.tpm`, count the tokens of finished requests. `true` first reserves the input of each request plus its maximum output. Under a small limit, this refuses long OpenClaw conversations. See [AgentPolicy rate limits](../crds/#agentpolicy-rate-limits). |
| `cetirun-ai-gateway.models` | `[]`. Shared models for OpenClaw and Hermes Agents. While the AI Gateway blocks unpriced models, each model has a price. The chart gives each model a deployment ID and an access group derived from its name. Standard Agents are offered all of them. Sandbox Agents are offered the models that their Agent Policy grants. If you edit the settings of a model, it keeps its access group. An empty list is valid for a direct install of the chart. In that case, OpenClaw and Hermes Agents use their owners' GitHub Copilot. With the default `modelRouting.mode: auto`, `make deploy` requires the models `auto` and `decision-1`. With `modelRouting.mode: direct`, it refuses these two entries, every other `auto_router/` entry, and models that are not conversation models. |
| `cetirun-ai-gateway.priceTable` | `remote`. When an AI Gateway Pod starts, LiteLLM downloads the current price table from GitHub. It uses the copy in the image as a fallback. `bundled` uses only the copy in the image. This is for a cluster without internet access, or for prices pinned to the image. New models and price changes then arrive only with a new image. While the AI Gateway blocks unpriced models, these limits apply. A shared model that is not in that copy must have a declared price. A GitHub Copilot model that is newer than the image is not offered. See the [AI Gateway chart README]({{< repo "app/cetirun-ai-gateway/chart/README.md" >}}#known-gaps). |
| `cetirun-ai-gateway.requestLog.enabled` | `true`. One JSON line for each model call on the AI Gateway's stdout, for the cluster's log collection. The line has the caller, model, tokens, spend, and time data. It carries no request or response content. |
| `cetirun-ai-gateway.spendLogs.enabled`, `cetirun-ai-gateway.spendLogs.storePrompts`, `cetirun-ai-gateway.spendLogs.retention` | `true`, `true`, and `7d`. LiteLLM writes a row for each call to `LiteLLM_SpendLogs`. With `storePrompts`, the row also holds the prompt and the response of the call. Set `storePrompts: false` to keep only the metadata of the call. The request log pages of the LiteLLM console read this table. Every hour, each AI Gateway Pod deletes rows older than the retention, together with the stored health check results. The first time is an hour after the pod starts. Spend, budgets, and daily usage totals are kept longer than the retention. It is disabled only together with the request log. With `cetirun-ai-gateway.content.enabled`, the AI Gateway keeps prompts and responses in Azure Data Explorer instead, and `storePrompts` has no effect. See the [AI Gateway chart README]({{< repo "app/cetirun-ai-gateway/chart/README.md" >}}#litellms-spend-log). |
| `cetirun-ai-gateway.metrics.enabled` | `true` in the platform. The AI Gateway chart defaults to `false`. It serves LiteLLM's Prometheus metrics on port 9090 of each AI Gateway Pod, without authentication. If the AI Gateway itself listens on 9090, it uses port 9091. The pods carry the annotations with which the ADX-Mon collection scrapes that port. |
| `cetirun-ai-gateway.router.routingStrategy` | `simple-shuffle`. This sets how one deployment of a model is selected. You can also use `least-busy`, `latency-based-routing`, `usage-based-routing-v2`, or `cost-based-routing`. See the [AI Gateway chart README]({{< repo "app/cetirun-ai-gateway/chart/README.md" >}}#choosing-a-deployment). |
| `cetirun-ai-gateway.router.failover`, `cetirun-ai-gateway.router.continuationAffinity` | `true`. If several deployments are behind one model name, a request that failed on one is sent one more time to another. This is not a retry, and it works with `simple-shuffle` only. In that case, a Responses API continuation goes to the deployment that stored the earlier response. See the [AI Gateway chart README]({{< repo "app/cetirun-ai-gateway/chart/README.md" >}}#routing). |
| `cetirun-ai-gateway.router.encryptedContentAffinity`, `cetirun-ai-gateway.router.deploymentAffinity` | `true`. It keeps each Responses API conversation on the deployment that encrypted its reasoning. It also keeps each key on the deployment that served it last. This is for the provider's prompt cache. When that deployment fails, the conversation's requests fail with it. This continues until the deployment is in cooldown or the health checks mark it unhealthy. The conversation moves only at that time, without its encrypted reasoning. Keep health checks enabled. A cooldown lasts five seconds. Deployment affinity is off for models with deployments that set `order`. See the [AI Gateway chart README]({{< repo "app/cetirun-ai-gateway/chart/README.md" >}}#encrypted-reasoning-stays-with-its-resource). |
| `cetirun-ai-gateway.router.healthChecks.enabled`, `cetirun-ai-gateway.router.healthChecks.intervalSeconds`, `cetirun-ai-gateway.router.healthChecks.concurrency` | `true`, `300`, and `8`. It probes every deployment, at most eight at a time, and routes only to the deployments that answered. With Redis, one replica probes for all. Each Agent's GitHub Copilot routes are probed only with `cetirun-operator.aiGateway.copilotProxy.healthChecks.enabled`. |
| `cetirun-ai-gateway.budgetExceededStatusCode` | `402`. The status of a request that is refused because a key or team budget is exhausted. With this status, OpenClaw and Hermes stop and report exhausted credits. `422` makes them report a malformed request. `429` makes them report a rate limit that they retry. See the [AI Gateway chart README]({{< repo "app/cetirun-ai-gateway/chart/README.md" >}}#when-a-budget-runs-out). |
| `cetirun-ai-gateway.podDisruptionBudget.enabled` | `true`. With more than one AI Gateway replica, a PodDisruptionBudget with `maxUnavailable: 1`, so that a node drain evicts one replica at a time. |
| `cetirun-ai-gateway.router.fallbacks`, `cetirun-ai-gateway.router.contextWindowFallbacks` | `[]`. The models to try when a model fails, or when a request is too long for it. Each target is validated against the Agent's key. |
| `cetirun-operator.aiGateway.enabled`, `cetirun-portal.features.aiGatewayEnabled` | `true`. Necessary. The chart refuses to install if either value is off. |
| `cetirun-operator.aiGateway.copilotProxy.healthChecks.enabled` | `false`. The AI Gateway's health checks skip each Agent's GitHub Copilot routes, because every probe is a real call on the owner's Copilot allowance. `true` probes them like the other deployments, without retries. Then, a route that shares a model's name with shared deployments leaves rotation at the next probe when its proxy cannot be reached. A change registers each Agent's routes again within about ten minutes, without a restart of the Agents. See [Choose a model](../../guides/models/#models-through-the-ai-gateway). |
| `cetirun-operator.domainSuffix`, `cetirun-portal.istio.host` | The deployment domain for enabled components. You must set it. |
| `cetirun-operator.istioGateway`, `cetirun-portal.istio.gateway` | The Istio `Gateway` resource that matches, in `namespace/name` form |
| `cetirun-operator.cetirun.helmValues.networkPolicy.istioIngressNamespace` | The namespace that contains the ingress gateway workload that is allowed to reach Agents |
| `cetirun-portal.istio.gatewayNamespace`, `cetirun-portal.istio.gatewayServiceAccount` | The identity of the ingress gateway workload that the access controls of the Portal use |
| `cetirun-operator.sandboxAdmission.portalServiceAccount` | `cetirun-portal` in the platform. The operator chart defaults to empty. When Sandbox admission is enabled, this value adds the Portal's service account in the release namespace to the admission administrators. The Portal must have this access to write to Sandbox Agents. Keep it equal to `cetirun-portal.serviceAccount.name`. If the Portal is disabled, clear it. See the [platform chart README]({{< repo "app/cetirun-platform/README.md" >}}). |
| `cetirun-operator.skillMarketplace.enabled`, `cetirun-portal.skillMarketplace.enabled` | `false`. Enable both for the optional [Skill Marketplace](#skill-marketplace-values). The chart refuses one without the other while the bundled Operator and Portal are installed, and a Portal `skillMarketplace.catalogNamespace` other than `cetirun-operator.namespace`. `make deploy` sets these values from the `skillMarketplace` block of its environment file. |

The chart does not own managed Istio, the independent CetiRun Istio release,
certificates, credentials, agent instances, or agent data that is kept. If you
set `istio.enabled`, this does not prove that those prerequisites run. Before
it writes, `make deploy` does connected checks. It also creates and labels the
namespaces, and it installs the CetiRun Istio and Broker releases with the
platform. See [Install CetiRun](../../getting-started/platform/#platform-chart).

For direct Helm use, build the locked local dependencies. Also label the target
namespace for the installed Istio revision separately. Configure the ownership
endpoint of the independent Istio chart for the actual namespace of the portal.
Do not install the umbrella chart over resources that standalone releases own.
See the platform chart README's
[Use the component chart directly]({{< repo "app/cetirun-platform/README.md" >}}#use-the-component-chart-directly).

## AI Gateway chart

Source: [AI Gateway values]({{< repo "app/cetirun-ai-gateway/chart/values.yaml" >}}).
You can install the AI Gateway chart without the rest of CetiRun. The platform
chart installs it with the `cetirun-ai-gateway` values of
[Platform chart](#platform-chart). The
[AI Gateway chart README]({{< repo "app/cetirun-ai-gateway/chart/README.md" >}})
describes each value and the measurements behind its default. These values
are important when you install the chart alone:

| Value | Source default |
| --- | --- |
| `global.registry`, `global.version` | Empty. With a registry, the image is `<registry>/cetirun-ai-gateway`. Without one, it is `image.repository`, `mcr.microsoft.com/aks/ai-runtime/cetirun/cetirun-ai-gateway`. The tag is `global.version`, then `image.tag`, then the `appVersion` of the chart. |
| `imagePullSecrets` | `[]`. Set it when the cluster cannot pull from the registry without credentials. |
| `replicaCount` | `2`. Redis or Valkey is necessary for more than one replica. The bundled Valkey supplies it. |
| `operatorIntegration` | `false`. The platform chart sets `true`. Keep `false` for an AI Gateway that does not serve CetiRun Agents. |
| `models` | `[]`. LiteLLM model entries. An empty list is valid, and models can also be added in the console. |
| `blockUnpricedModels` | `true`. The AI Gateway refuses a model that has no price. |
| `providerCredentials.existingSecret` | Empty. A Secret whose keys become environment variables of the AI Gateway, for `api_key: os.environ/<key>`. |
| `auth.masterKey`, `auth.saltKey`, `auth.adminUI.passwordSecret` | Each has `existingSecret`, empty, and `key`. Without a Secret, the chart generates the value and keeps it in its `-auth` Secret. Do not change the salt key after the installation. |
| `postgresql.bundled.enabled`, `postgresql.urlSecret.existingSecret` | `true`, empty. To use your own PostgreSQL, set `false` and a Secret with the `database-url` key. `make deploy` refuses `false`. |
| `postgresql.bundled.persistence.size`, `postgresql.bundled.persistence.storageClass` | `100Gi`, empty for the default class of the cluster. Both are fixed at the installation. |
| `redis.bundled.enabled`, `redis.host`, `redis.passwordSecret.existingSecret` | `true`, empty, empty. To use your own Redis or Valkey, set `false` and a host. The connection does not use TLS. `make deploy` refuses `false`. |
| `service.type`, `service.port` | `ClusterIP`, `4000`. The chart creates no Ingress. |
| `resources`, `postgresql.bundled.resources`, `redis.bundled.resources` | `{}`. Nothing is reserved. See [Resources]({{< repo "app/cetirun-ai-gateway/chart/README.md" >}}#resources). |
| `metrics.enabled`, `metrics.podMonitor.enabled` | `false`, `false`. The platform chart sets `metrics.enabled` to `true`. `podMonitor.enabled` adds a PodMonitor of the Prometheus Operator (`monitoring.coreos.com/v1`) when the cluster serves its API. |
| `content.enabled`, `content.clusterName`, `content.clientId`, `content.adx.endpoint`, `content.adx.database` | `false`, empty, empty, empty, `CetiRunContent`. With `content.enabled`, the AI Gateway writes the prompt and the response of each call to an Azure Data Explorer database of its own, with a workload identity. The spend log then stores no prompts, and `spendLogs.storePrompts` has no effect. `make deploy` does not set these values. See [Content in Azure Data Explorer]({{< repo "app/cetirun-ai-gateway/chart/README.md" >}}#content-in-azure-data-explorer). |

The other values, for example `priceTable`, `spendLogs`, `router`, and
`budgetExceededStatusCode`, have the defaults that the `cetirun-ai-gateway`
rows of [Platform chart](#platform-chart) give.

## Operator chart

Source: [operator values]({{< repo "app/cetirun-operator/chart/values.yaml" >}}).
For all values and their defaults, see
[Operator chart values](../chart-values/#operator-chart).

| Value | Purpose / default |
| --- | --- |
| `replicaCount`, `leaderElection` | `2`, `true` |
| `domainSuffix` | The deployment domain. It is necessary. |
| `cetiadmin` | CetiAdmin. `enabled` is `true`, and an enabled CetiAdmin needs inputs and admission prerequisites. See [CetiAdmin values](#cetiadmin-values). |
| `namespace` | `cetirun-system`. The operator resource templates use it directly. |
| `istioRevision` | Empty. The operator then detects the revision automatically. |
| `istioGateway` | `aks-istio-ingress/cetirun-gateway`. Agent VirtualServices use it. |
| `cetirun.chart.repoURL`, `cetirun.chart.version` | The OCI repository of the agent chart and its default version for new Agents. The defaults point to the release registry. |
| `cetirun.defaultModel` | `gpt-6-astra`. The operator writes it to `secrets.model`, but the AI Gateway projection replaces that value. To select the default model of Agents, use `aiGateway.defaultModel`. |
| `cetirun.helmValues` | Deployment-wide agent values. Custom Agents in a Sandbox take the terminal image only from these values. See [Custom terminal image](#custom-terminal-image). |
| `aiGateway.defaultBudget` | `10000`. The monthly budget in USD that the operator writes when it creates the AI Gateway key of a standard Agent. Later changes in the AI Gateway are kept. Sandbox Agents use the budget of their Agent Policy, and CetiAdmin uses `cetiadmin.model.initialMonthlyBudgetUSD`. |
| `acrDockerSecret` | The registry Secret in the operator namespace, for the Helm client of the operator |
| `image` | The operator image pin. The pull policy is `IfNotPresent`. An empty tag uses `appVersion`. |
| `imagePullSecrets` | `[]`. The Sandbox admission Deployment and the CetiAdmin hook Jobs use it. The operator Deployment and the Skill Marketplace worker do not use it. |
| `registryCredentials.namespace`, `registryCredentials.createNamespace` | `cetirun-registry-credentials`, `true`. The operator chart creates and keeps the namespace of the registry source Secrets. The Portal must use the same namespace. Do not use the namespace of the Broker. |
| `aiGateway.enabled` | `true`. Every Agent takes its models from the platform AI Gateway. If you disable it, Agent execution is held. There is no direct-provider fallback. |
| `aiGateway.url` | Empty: the AI Gateway `cetirun-ai-gateway` in the operator namespace. Otherwise, `http://<service>.<namespace>.svc.cluster.local:<port>`. |
| `aiGateway.masterKeySecret.name`, `aiGateway.masterKeySecret.key` | `cetirun-ai-gateway-auth`, `master-key`. The Secret in the operator namespace that holds the master key of the AI Gateway. |
| `aiGateway.defaultModel` | Empty. The preferred default model of Agents that name none. If it is not available, an Agent uses a shared model, then a GitHub Copilot model, and a router of the AI Gateway only when nothing else is available. Refer to [Default model](../../operations/models/#default-model). |
| `aiGateway.copilotProxy.enabled` | `true`. A GitHub Copilot proxy for each Agent whose owner keeps GitHub Copilot on. If you disable it, OpenClaw Agents use only shared models. |
| `aiGateway.copilotProxy.healthChecks.enabled` | `false`. See the `cetirun-operator.aiGateway.copilotProxy.healthChecks.enabled` row of [Platform chart](#platform-chart). |
| `customRuntime.enabled` | `true`, and `make deploy` also sets `true`. The provider of Custom Agents. It runs no Custom image until a platform administrator approves the image in `approvedImages`. To disable Custom Agents in the operator, set `false`. |
| `customRuntime.approvedImages` | `[]`. The approved Custom images, at most 64. Each entry is an exact `repository@sha256:<digest>` reference. |
| `customRuntime.imageUsers` | `{}`. The numeric UID and GID of each approved image that uses observed-SNI capture (`blockedFQDNs`). Each key must be in `approvedImages`. UID 1337 is reserved for the proxy. |
| `customRuntime.storageClass`, `customRuntime.storageSize`, `customRuntime.accessMode`, `customRuntime.fsGroup` | `default`, `100Gi`, `ReadWriteOnce`, `1024`. The HOME claim template and the volume group of Custom Agents without a Sandbox. |
| `customRuntime.context` | The read-only context files of Custom Agents. It must contain `AGENTS.md` and `skills/cetirun-memory/SKILL.md`. The JSON form of the whole `customRuntime` value, these files included, must be at most 64 KiB. |
| `memoryContext.enabled`, `memoryContext.image` | `true`, empty. `make deploy` sets `enabled: true`, and it sets the platform value `global.memoryContext.image` to the Memory image of the release. See [Private Memory Context](../agent-harness/#private-memory-context). |
| `sandboxAdmission.teamAssignments` | `[]`. Trusted assignments of Kubernetes users or groups to Teams for Agents that a user writes directly. Conflicting memberships are rejected. Portal roles or Team names from the caller are not proof. |
| `sandboxAdmission.timeoutSeconds` | `10`. The timeout of each webhook call, from 1 to 30 when `enforce` is `true`. |
| `azure.clientId` | Empty. The Workload Identity client ID in the annotation of the operator ServiceAccount. If it is empty and Agent Identity is enabled, the annotation uses `agentIdentity.blueprintClientId`. The Agent Identity lifecycle authenticates as the Blueprint in both cases. `make deploy` stops if it is empty. With `make deploy`, use the Blueprint client ID, unless another operator integration must use a different identity. |
| `sandboxAdmission.enabled`, `sandboxAdmission.podsEnabled` | `false`. They run the Sandbox admission webhook for configuration and Agent writes, and for Sandbox Pods. Kubernetes 1.37 or later, `tlsSecretName`, and an admission administrator are necessary. `make deploy` sets `enabled`. See [Policy-bound Teams](../../operations/policy-teams/) |
| `sandboxAdmission.tlsSecretName` | Empty. A `kubernetes.io/tls` Secret that already exists, for `cetirun-sandbox-admission.<namespace>.svc`. The chart issues no certificate. |
| `sandboxAdmission.chartPullSecretName` | Empty. Optional chart-read-only registry Secret for checking explicit image changes to native Sandbox Hermes or OpenClaw Agents. |
| `sandboxAdmission.enforce`, `sandboxAdmission.caBundle` | `false` and empty. They make the refusals of the webhook binding, with the base64 PEM bundle of the CA that issued its certificate. `make deploy` sets `enforce`, and `caBundle` is necessary for its first run. On a new installation, it starts the admission server without enforcement first. For a direct Helm install, do not enable enforcement on the first install. Enable it after the webhook answers. |
| `sandboxAdmission.adminUsers`, `sandboxAdmission.adminGroups` | `[]`. The identities that can write policy-bound configuration directly and reauthorize Agents. At least one identity is necessary. Blanket groups such as `system:authenticated` are refused. A later `make deploy` stops if they change. |
| `sandboxSources.enabled` | `false`. It opts in to Kubernetes capability declarations for configuration admission, and to sources for held native Sandbox preparation. |
| `sandboxSources.nativeExecution` | `false`. It selects the common OpenClaw/Hermes reconciliation for new lifetimes, with owned bootstrap, enforced admission, and the AI Gateway. |
| `sandboxSources.plannedMigration` | `false`. It allows new moves from a healthy source that a platform administrator requests, with one CSI/RWOP HOME. It must have `nativeExecution` and upgraded CRD/Operator/admission/Portal readers. When it is disabled, the current checkpoints and cleanup permissions stay. |
| `sandboxSources.bootstrapOwnedPrerequisites` | `false`. It also bootstraps the owned namespace, operator access, HOME, and native authentication, for new namespaces only. Explicit Agent chart/image/port pins are necessary. |
| `sandboxSources.platformConfigMapName` | Empty. A ConfigMap that already exists in the operator namespace and contains a versioned `platform.json`. Configuration admission and the controller share it. Refer to [The platform registration](../../operations/policy-teams/#the-platform-registration). |
| `sandboxSources.homeClaimName`, `sandboxSources.skillsClaimName` | `home`, `skills`. Claims that already exist stay read-only. Bootstrap can create an owned HOME only in new namespaces. Published skills stay external. |
| `sandboxSources.skillsCatalogConfigMapName` | Empty. It opts in to a separate operator-owned `skills.json` catalog. This catalog binds exact Team identities to Blob NFS content that is already published. Owned bootstrap is necessary. |
| `sandboxSources.helpers` | `doctor`, `logger`, `desktop` default to `false`. The helper selection for legacy held preparation. It does not enable reconciled (`v2`) helpers. |
| `skillMarketplace.enabled` | `false`. It uses the [Skill Marketplace](../../operations/skill-marketplace/) for the Team skills of Sandbox Agents, through `CETIRUN_SKILL_MARKETPLACE`. Every skill entry without the `npm:` prefix then names a marketplace skill. The operator does not pass these entries to `skills.clawHub`, and it refuses an Agent whose `skillOverrides` add or remove one. The operator creates the skills claim of each common-executor Agent of a policy-bound Team. Until the claim exists, the Agent waits (`SkillsMaterializationPending`); this is not a configuration error. The value needs `sandboxSources.enabled`, `sandboxSources.nativeExecution`, `sandboxSources.skillsClaimName`, and an empty `sandboxSources.skillsCatalogConfigMapName`. The chart refuses other settings. A release that `--reuse-values` upgrades from a chart without this value keeps it off. The other values are in [Skill Marketplace values](#skill-marketplace-values). |

Reconciled (`v2`) native lifetimes use the helper settings of the agent
chart, not `sandboxSources.helpers`. The chart sets both
`openclaw.doctor.enabled` and its `doctor.enabled` alias to `true` by default.
The init container checks the [doctor stamp](#agent-configuration-and-health)
at each Pod initialization, even with `sandboxSources.helpers.doctor: false`.
Hermes does not run doctor.

For these lifetimes, `Sandbox.spec.resources.helpers` supplies the resources of
every init container and Agent sidecar. This includes doctor and the credential
retirement steps.

The Portal's new-Sandbox form and the
[native example]({{< repo "examples/native-sandbox/README.md" >}}#helper-memory)
recommend a `2Gi` helper memory limit. A `512Mi` limit can cause an OOMKill of
the OpenClaw initialization. This value is an initial recommendation, not an
enforced minimum. Sandboxes that already exist keep their stored resource
settings. To change them, you must do an explicit coordinated update.

For Sandbox sources, configuration admission and Pod admission must be enabled
and enforced. The chart uses the same `sandboxSources.platformConfigMapName` and
operator `namespace` for both processes. There are no separate admission-source
values. `CETIRUN_SANDBOX_SOURCES` stays operator-only. Admission receives the
selected platform namespace and ConfigMap name in `CETIRUN_SANDBOX_ADMISSION`.
When sources are disabled, these settings are omitted.

The dedicated admission ServiceAccount keeps the namespace-scoped ConfigMap
`get` Role and the RuntimeClass/StorageClass `get` permissions that it already
has. When sources are enabled, they grant the controller `get`, `list`,
`watch`, `create`, `update`, `patch` and `delete` on namespaced
`ciliumnetworkpolicies.cilium.io`. These permissions are for the guarded
staging of compiled policies. These controller permissions are cluster-wide,
but staging still examines the exact Agent ownership and namespace identities.
Admission stays read-only. No write permissions for cluster-wide Cilium
policies or Cilium endpoints are added.

Sources also grant controller-only `get` on Istio Gateways. With this
permission, the controller can pin the exact native-access inputs. This is
read-only access to shared routing infrastructure. It does not change
Gateways, and it does not automatically activate routes or runtimes. The
optional skills catalog adds only PersistentVolume `get`, for its dependency
metadata. It adds no Secret lists and no cluster-wide ConfigMap access.

Use one release version for the Operator, Sandbox admission, Portal, and
configuration-change tools. Native execution selects the common flow without a
second rollout gate. The chart rejects `sandboxSources.reconciledExecution`.
Remove it from your values before an upgrade.

The persisted mode and ownership still control the lifetimes that already
exist. Configuration changes do not migrate namespace or HOME state.
Mixed-version rollouts and pre-upgrade bootstrap-only recovery are not
promised.
See [common Sandbox reconciliation]({{< repo "app/cetirun-operator/README.md" >}}#common-sandbox-reconciliation-explicit-opt-in).

By default, sources are read-only, and they do not create capability
registrations. With `bootstrapOwnedPrerequisites: true`, the operator creates
an owned protected namespace and its operator Role/RoleBinding. It also
creates HOME from the selected Sandbox, and a native authentication Secret.
Durable receipts bind those resources to their UIDs. Namespace inputs that
already exist stay read-only. They are never adopted, resized, or replaced.

The Agent must explicitly set the approved chart version, image, and port.
Published skills and model credentials stay external prerequisites. Bootstrap
does not use empty skills storage as a substitute. It does not authorize
execution or fencing. Tenant Helm values cannot select the source ConfigMap or
promote a different chart version.

When `skillsCatalogConfigMapName` is set, new catalog-backed bootstrap can
create owned static PV/PVC bindings to read-only skills that are already
published. The approval must match the current Team name and UID. Editable Team
storage settings are not authority. The operator records ownership before
effects occur. It never uploads content, resolves storage credentials, or
changes the publication that backs the skills.

Bindings use `Retain` and exact UID/resourceVersion cleanup. External
claims and older bootstrap receipts that already exist stay in their current
mode. See the
[catalog and recovery contract]({{< repo "app/cetirun-operator/README.md" >}}#published-blob-nfs-skills-catalog-separate-opt-in).

These sources use authoritative Kubernetes reads to examine explicit platform
declarations and the ownership of resources that already exist. Each
applicable configuration admission request examines the current inventory. It
does not use a cross-request cache. If the inventory is absent, inaccessible,
malformed, or drifted, it blocks governed configuration writes that must have
capability checks. It does not block authorized cleanup/status operations,
suspension-only updates, or unrelated legacy writes.

An authorized suspension can only change `spec.suspended` from false (or
omitted) to true. It keeps the other spec fields and the caller-controlled
metadata. Creation, resume, changes to bindings, and reauthorization still
must have a valid inventory.

Webhook match rules and outage behavior do not change. If the admission
service is unavailable, other matched writes still fail closed. The source
configuration does not give Portal callers Kubernetes admission authority. It
does not replace trusted Team assignments.

With `sandboxSources.enabled: true` alone, the operator prepares held Sandbox
workloads at zero replicas and does not run them. The held preparation path has
no qualified writer-exclusion adapter. To run Sandbox Agents, also set
`nativeExecution: true` and `bootstrapOwnedPrerequisites: true`. See
[Enable Sandbox execution](../../operations/policy-teams/#enable-sandbox-execution).
An empty Pod list or a PVC access mode is not fencing evidence. Before you
enable sources, see the
[source and lifecycle contract]({{< repo "app/cetirun-operator/README.md" >}}#kubernetes-backed-sources-opt-in).

The pull access of the Node kubelet and the operator’s credentials to pull OCI
charts are different paths. If one path works, this does not prove that the
other path works. The
[operator Deployment]({{< repo "app/cetirun-operator/chart/templates/deployment.yaml" >}})
mounts `acrDockerSecret` for the Helm registry client. It does not use
`imagePullSecrets`. As a result, that value alone cannot fix an operator image
pull failure. Use a separately configured, authorized image-pull path, and
examine the pod spec.

The deploy helper's `NAMESPACE` sets the Helm release namespace. The chart's
`namespace` controls its workload, service account, and binding. Keep these
two values aligned. A change to `--namespace` alone does not move those
resources.

The operator chart manages all four CRDs under `templates/crds/`. Helm
upgrades them with the release. Their `helm.sh/resource-policy: keep`
annotation keeps them during an uninstall. It does not protect them against a
schema downgrade.

`sandboxAdmission.placementConfigMapName` defaults to empty. To select a
placement registry in the operator namespace, configuration admission and Pod
admission must be enabled. The server serves the placement endpoint during
bootstrap. `enforce: true` also installs its cluster-wide checks for Pod
writes, scheduler bindings, and updates/deletion of reserved Nodes. There is no
namespace or Pod-label exemption.

Only read permissions for Nodes, DaemonSets, and explicit platform
PriorityClasses are added. State reads use the same operator-namespace
ConfigMap role. Pod fields derived from a PriorityClass are compared with the
current class state. The legacy core `bindings` endpoint is denied. Annotation
overrides in a binding cannot change a Pod without its normal validation.

This is a dedicated-pool pilot control, not an execution switch. Before you
enable it, register the complete current Node identity inventory and the
platform workloads that are allowed. Unknown or replaced nodes cannot receive a
binding. DaemonSet replacements on reserved nodes must have explicit Pod-UID
enrollment.

If the registry or the webhook is unavailable, it blocks matched writes across
the cluster. Ordinary Pod status and deletion stay outside those rules. Keep
the resources that serve requests and the registry-repair resources on
unreserved nodes that are registered separately. New Pods that serve requests
are also gated. Keep replicas that operate correctly, and keep a stopped
maintenance recovery procedure. Do not plan for a bypass for the workloads that
serve requests.

`sandboxSources.placementConfigMapName` separately opts the controller into
durable placement binding. It must match the admission registry. The default
is empty. When it is set, it adds only Node `get` permission to the controller.

After the zero-replica staging, the controller binds the current reservation
to the namespace, HOME, and workload identities of the preparation receipt. It
does this before it publishes the held expectation. Without enrollment, the
preparation stays incomplete. If an identity changes, a separately qualified
handoff is necessary. The controller does not reassign it automatically.

Cleanup keeps the historical Node UID/provider-ID tuple. It does not depend on
the live registry. This option upgrades selected internal receipts to `v2`.
Keep compatible readers until the cleanup of these receipts is complete. This
option does not qualify fencing, and it does not enable execution.

`sandboxAdmission.validationMode` defaults to `compatible`. `strict` is an
explicit option. For this mode, the schema/binary upgrades must occur in order.
The two modes do not disable authorization, and they do not change the webhook
failure policy. Separately from the Helm upgrade, examine the schema
compatibility and the ownership compatibility of resources that already exist.

`sandboxAdmission.coordinationConfigMapName` and `coordinationConfigMapUID`
default to empty. This is also true when older `--reuse-values` releases do not
have them. Explicit non-string values still fail validation. Set both values to
opt in to coordinated Team, Sandbox, and Agent Policy updates/deletions. These
changes are coordinated against one protected authority that already exists in
the operator namespace.

For this option, `validationMode: strict` is necessary. Configuration
admission and Pod admission must also be enabled and enforced. The chart does
not create authority state, and it does not grant write access to admission.
Admission uses the same namespace-scoped ConfigMap `get` permission that it
already has. The state must be separate from the platform, placement, and
skills ConfigMaps.

When this option is selected, a primary-resource update must have an exact
submitted coordination reservation. It must also have the normal configuration
authorization. Admission administrator or controller identity alone is not a
bypass. To submit or observe an update, use the operator's explicit
`sandbox-config-change` command with pinned before/after inputs.

If an update remains `changing` with an unchanged source version, use the
command's explicit `--action recover-update` with the same original files and
authority pin. It uses a conditional status update to exclude delayed writes
before releasing the reservation. This requires update permission on the source's
`/status` subresource; it never replays the desired configuration update.
See the [coordinated configuration recovery instructions]({{< repo "app/cetirun-operator/README.md" >}}#coordinated-configuration-updates).

Admission only reads state, including for dry runs. If the authority is absent, corrupt, or
replaced, it blocks matched updates.

Primary-resource deletion also must have the exact submitted reservation, the
original UID/resourceVersion preconditions, and background propagation. This
also applies to unreferenced configurations and legacy Teams. To delete a
primary resource, use `sandbox-config-change --action delete --before FILE`,
without `--after`. To recover uncertain outcomes, use `--action observe-delete`
with the unchanged original file.

The reservation covers the whole source, not only a Team class. Update tickets
never authorize deletion. An absent authority does not exempt a deletion.
Before you enable this option, upgrade the operational clients.

Deletion acceptance is observed when the exact original UID is in termination
at a new version, or when it is absent. Delayed conditional requests cannot
delete a replacement. Then an explicit `delete` can release the recorded
reservation without a new submission. A read-only observation keeps the
reservation. `deletion-accepted` does not mean that finalizers, dependents, or
physical cleanup are complete.

If that UID stays live at a newer resourceVersion, the old conditional Delete
cannot apply. `observe-delete` reports
`deletion-superseded-reservation-retained`. Explicit recovery reports
`deletion-superseded`, and it does not send the Delete again. Then a Portal
deletion can authorize a new request that uses the Portal administrator's
fresh UID/resourceVersion. An unchanged uncertain operation stays held.

If a configuration is already in termination, it can remove its current
finalizers through its normal authorized update path. A new change ticket is
not necessary for this. This read-only cleanup check must have the exact
current object. There must be no other content changes. Also, no execution or
change reservation can use that configuration.

The cleanup cannot add finalizers, change policy, or release an incomplete
operation. It cannot continue when the authority is absent. Dry runs do not
change the source or the authority. The ordinary updater still rejects objects
in termination.

This option covers configuration updates/deletions. It does not cover creation,
Agent changes, storage, Secrets, or the other execution inputs. The status
exclusions and the narrow garbage-collector cleanup exclusions that already
exist do not change. This option is not the complete source-write boundary
that is necessary for runtime activation. It does not enable a Sandbox Agent.
Keep the execution hold until all participants and the independently qualified
runtime provider are integrated.

The Portal's
[Upgrade action](../../operations/agent-lifecycle/#pin-and-update-a-chart)
still reads `cetirun-system/cetirun-operator`. If you use a non-default
operator namespace, also examine that dependency.

Keep `istioGateway` aligned with the portal chart's `istio.gateway`. The
namespace of the Istio `Gateway` resource can be different from its workload
namespace. Set `cetirun.helmValues.networkPolicy.istioIngressNamespace` to the
workload namespace, so that the NetworkPolicies of the Agents allow ingress
gateway traffic.

Instead, the governed native-access component resolves consumer namespaces
from the trusted platform ingress topology. It pins their identities
independently of the Istio `Gateway` resource. Its VirtualService keeps the
configured `Gateway` reference. But it exports to the enrolled namespaces of
those ingress workloads, not implicitly to the namespace of the `Gateway`
resource. These inputs do not qualify ingress gateway authentication, and they
do not enable governed execution.

`cetirun.helmValues` is a default layer, not an enforcement boundary. Team
settings and the `spec.helm.values` of an Agent can override it. Lists are
replaced, not appended. The operator rejects platform-reserved inputs, for
example `imagePullSecrets`, at both levels. See
[Helm-value admission](../crds/#helm-value-admission). The `spec.model` of an
Agent has priority over the default model of the deployment.

Each Agent's `spec.helm.version` is pinned during the first reconciliation.
As a result, a change to the operator's default chart version alone does not
upgrade the Agents that already exist.

### CetiAdmin values

`cetiadmin` configures [CetiAdmin](../../operations/cetiadmin/), the Hermes
operations Agent that the operator installs. The platform chart and
`make deploy` use the same values under `cetirun-operator.cetiadmin`.

| Value | Purpose / default |
| --- | --- |
| `cetiadmin.enabled` | `true`. To install the operator without CetiAdmin, set `false`. |
| `cetiadmin.instanceName` | `cetiadmin`, at most 44 characters. The name of the Agent and of its Team. The Agent runs in the namespace `cetirun-<instanceName>`. |
| `cetiadmin.owner.alias`, `cetiadmin.owner.tenantID`, `cetiadmin.owner.objectID` | Empty. Necessary when CetiAdmin is enabled. The Portal alias, the Entra tenant ID, and the Entra object ID of an owner that already exists. The owner opens CetiAdmin under **Admin → CetiAdmin** in the Portal, so the owner must also be in `admins.objectIDs` of the Portal chart. |
| `cetiadmin.model.default`, `cetiadmin.model.initialMonthlyBudgetUSD`, `cetiadmin.model.githubCopilot` | `auto`, empty, and `false`. The budget is necessary when CetiAdmin is enabled. It is a nonnegative decimal string, for example `"100"`. |
| `cetiadmin.kubernetes.apiServer`, `cetiadmin.kubernetes.caConfigMapName` | `https://kubernetes.default.svc` and `kube-root-ca.crt` |
| `cetiadmin.kubernetes.apiAudience`, `cetiadmin.kubernetes.apiEgressCIDRs` | Empty and `[]`. Both are necessary when CetiAdmin is enabled: a token audience that the API server accepts and that is different from the Connections MCP audience, and the endpoint addresses of the API server as `/32` or `/128` CIDRs. When the environment file leaves them out, `make deploy` reads them from the cluster and verifies the audience. For direct chart installations, inspect the published `issuer` with `kubectl get --raw /.well-known/openid-configuration` (for example the AKS OIDC issuer URL on OIDC-enabled clusters). It reads the addresses only when `cetiadmin.kubernetes.apiServer` is the in-cluster Service. |
| `cetiadmin.platformReadNamespaces` | `[]`. Other namespaces for read-only diagnostics. When the environment file leaves it out, `make deploy` sets the platform namespace, the Istio namespaces, and `kube-system`. CetiAdmin always reads its own namespace. |
| `cetiadmin.monitor.enabled`, `cetiadmin.monitor.schedule` | `true` and `every 6h`. Scheduled health checks. `monitor.deliver` is `local` or `slack`. A complete run reads about one million input tokens; a run whose change check finds no change ends after it; see [Model use and budget](../../operations/cetiadmin/#model-use-and-budget). |
| `cetiadmin.monitor.model` | Empty. The model of the scheduled health checks. When it is empty, they run on `cetiadmin.model.default`, or on a model that the owner chose for the job in CetiAdmin. Agent charts 0.2.2 and earlier do not accept it, so leave it empty when `cetiadmin.runtime.version` selects one. See [Model use and budget](../../operations/cetiadmin/#model-use-and-budget). |
| `cetiadmin.runtime.version`, `cetiadmin.runtime.image`, `cetiadmin.runtime.port` | Empty. CetiAdmin then uses the agent chart and the Hermes profile of the same release. |
| `cetiadmin.sharedSkills.enabled`, `cetiadmin.azureWorkloadIdentity.enabled` | `false` |
| `cetiadmin.hookTimeoutSeconds` | `600`. The wait budget of the CetiAdmin hooks. Helm's own `--timeout` must also allow this duration. |

An enabled CetiAdmin also needs the admission server, even when
`sandboxAdmission.enabled` is `false`. The chart refuses to render until these
items are available:

- Kubernetes 1.37 or later
- `sandboxAdmission.tlsSecretName`
- `sandboxAdmission.caBundle` (each CA certificate must carry `basicConstraints CA:TRUE` and `keyUsage` with `keyCertSign` for `cetirun-cetiadmin-check`; see [The admission certificate](../../operations/policy-teams/#the-admission-certificate))
- At least one entry in `sandboxAdmission.adminUsers` or
  `sandboxAdmission.adminGroups`
- `domainSuffix` and `aiGateway.enabled: true`

For a complete example, refer to
[Configure CetiAdmin]({{< repo "app/cetirun-platform/README.md" >}}#configure-cetiadmin).

## Portal chart

Source: [portal values]({{< repo "app/cetirun-portal/chart/values.yaml" >}}).
For all values and their defaults, see
[Portal chart values](../chart-values/#portal-chart).

| Value | Purpose / default |
| --- | --- |
| `replicaCount` | `2` |
| `istio.host` | Deployment apex hostname |
| `istio.gateway` | `aks-istio-ingress/cetirun-gateway` |
| `istio.gatewayNamespace`, `istio.gatewayServiceAccount` | `aks-istio-ingress`, `aks-istio-ingressgateway-external`. The access controls use them. |
| `istio.sidecarInjection` | `true`. Injection must be enabled on the namespace. |
| `admins.objectIDs` | Administrator object IDs in `agentIdentity.tenantId`. Used when the Portal verifies Entra tokens. The Portal reads the list when it starts, so a Helm upgrade that changes it restarts the Portal Pods. |
| `admins.groupIDs` | `[]`. Entra group object IDs in `agentIdentity.tenantId`. A matching group in a verified token grants Portal administration independently of login access groups. The Portal reads this list at startup; membership changes require a fresh token, not a Portal rollout. See [Portal administrators](../../operations/portal-administration/#portal-administrators). |
| `admins.aliases` | Legacy aliases, used only without a token verifier. Ignored in verified deployments. |
| `features.tailscaleEnabled` | `false` |
| `features.maxInstancesPerUser` | `1`. `0` means unlimited. |
| `features.allowedAgentTypes` | Defaults to `hermes`, `openclaw`, `custom`. Remove a type to disable its creation. The form and the backend both examine it. `make deploy` sets all three types. |
| `sandboxRuntimeProfiles` | `{}`. Approved pins for the creation of built-in Sandbox Agents. Each entry has `chartVersion`, a digest-pinned `image`, and `port` (18789 for OpenClaw, 8642 for Hermes). If a profile is absent, creation is rejected, unless controller defaults are explicitly enabled. |
| `sandboxStorage.platformNamespace`, `sandboxStorage.platformConfigMapName`, `sandboxStorage.defaultStorageClassName` | Empty. The platform inventory that gives the HOME StorageClass choices of the Sandbox form, and the default choice. |
| `istio.internalAuthMTLS` | `true`. The internal ownership port 8081 uses strict mTLS. Configure the matching `portalAuth.mtls` settings of the Istio chart, `agentIdentity.tenantId`, `agentIdentity.portalClientId`, and `istio.host`. Explicit `false` permits plaintext transport, but does not disable a configured token verifier. The plaintext gateway does not forward tokens and cannot authorize identity-bound Agents. |
| `features.agentIdentityEnabled`, `features.agentToolsEnabled` | `false`. `make deploy` sets both to `true`. Agent Identity and Agent Tools in the Portal. Each needs `agentIdentity.tenantId`, `agentIdentity.portalClientId`, and `istio.host`. Agent Tools also needs `agentTools.brokerURL`. |
| `features.aiGatewayEnabled` | `true`. The platform chart refuses to install with `false`. |
| `sandboxRuntimeDefaultsFromController` | `false`. Allow absent profiles only after the Operator's common Sandbox executor is enabled. |
| `skillMarketplace.enabled`, `skillMarketplace.catalogNamespace` | `false`, `cetirun-system`. When enabled, Team skills come from the Skill Marketplace catalog in the operator namespace. Team saves examine new skills against the catalog, Agent Policy saves keep the skills that a Team still selects, and the Agent page shows the Team's skills. It also adds the **Skills** administration page and `get` access to the `cetirun-skill-marketplace` ConfigMap. Keep it equal to the operator's `skillMarketplace.enabled`. See [Skill Marketplace administration](../portal-api/#skill-marketplace-administration). |
| `noticeBanner` | `""` (no banner). Set it to show a deployment notice. |
| `usage.enabled`, `usage.clusterName`, `usage.adx.endpoint`, `usage.adx.database`, `usage.adx.clientId` | `false`, empty, empty, `CetiRunLogs`, empty. With `usage.enabled`, the Portal reads the AI Gateway usage of this cluster from the logs database in Azure Data Explorer. It reads with the managed identity `usage.adx.clientId`, which the chart names on its ServiceAccount for workload identity. The identity needs the `Viewer` role on a logs database that holds the rows of this cluster alone. `make deploy` sets these values from the `observability.portal` block. See [The Portal's usage identity](../../operations/observability/#the-portals-usage-identity). |
| `image`, `imagePullSecrets` | Portal image pin and pull access |

The backend enforces `features.allowedAgentTypes`, the Tailscale feature flag,
and the per-user Agent limit. Custom uses the current Portal login and
Agent ownership checks. A separate admission grant is not necessary for
Custom.

An Agent Policy limits the agent types of a Team with `harnesses.allowed`.
Image approval is deployment-wide: a built-in image override must match its
agent type profile, and a Custom image must be in the Operator's
`customRuntime.approvedImages`. There is no per-user or per-Team image
allowlist. For the request contract and configuration, see
[Portal self-service](../agent-harness/#portal-self-service). Operator runtime
qualifications and Sandbox admission stay separate checks.

Enable `sandboxRuntimeDefaultsFromController` only when the Operator uses
`sandboxSources.nativeExecution`. The platform chart rejects a mismatch.
Disable this Portal setting before you disable native execution. Configured
profiles and explicit image/port requests are still subject to their current
validation and admission checks.

`istio.sidecarInjection: true` is only a chart validation assertion. It does
not label the namespace, and it does not inject a pod that runs. The deploy
helper labels the namespace. Direct Helm users must do that separately.

Ports 8080 and 8081 use strict mTLS by default. Explicit
`istio.internalAuthMTLS: false` permits legacy plaintext on the internal ownership
port 8081, protected by the chart's NetworkPolicy. Both ports
must have the namespace of the intended ingress gateway.

The portal service name comes from `fullnameOverride` or the chart name, not
from the Helm release name. If you change that name or the namespace, align the
shared Istio chart's `portalAuth.clusterHost`. `admins.objectIDs` and
`admins.groupIDs` control the Portal administrative APIs. They do not control access to the Agent UI of
every Agent. By default, `noticeBanner` is empty. When a notice is necessary,
set it to deployment text that you reviewed.

For shared authentication settings, use [Istio operations](../../operations/istio/).

## Skill Marketplace values

Source: [operator values]({{< repo "app/cetirun-operator/chart/values.yaml" >}}).
The operator chart runs the Skill Marketplace with the values below
`skillMarketplace`. In the platform chart, they are below
`cetirun-operator.skillMarketplace`. `make deploy` sets most of them from the
`skillMarketplace` block of the environment file. For the procedure, see
[Skill Marketplace](../../operations/skill-marketplace/).

| Value | Purpose / default |
| --- | --- |
| `enabled` | `false`. See the [operator values](#operator-chart). |
| `repository.url` | Necessary. An `https://` URL, or with `auth: ssh` an `ssh://` URL or the `user@host:path` form. The chart refuses an `https://` URL with credentials, and a URL with a query or a fragment. It also refuses an `http://` URL, unless `allowInsecureHTTP` is `true`. |
| `repository.ref` | Empty. A branch, a tag, or a full ref. Empty uses the branch that the remote HEAD names. |
| `repository.path` | Empty. The directory of the skills, relative to the repository root. Empty is the root. |
| `repository.syncInterval` | `5m`. How often the worker examines the remote. At least `30s`. |
| `repository.auth` | `none`. Also `token` or `ssh`. |
| `repository.existingSecret` | Empty. Necessary for `token` and `ssh`. A Secret in the operator namespace with the key `token`, or with the keys `ssh-privatekey` and `known_hosts`. |
| `repository.tokenUsername` | `x-access-token`. The user name that the worker sends with the token. |
| `repository.allowInsecureHTTP` | `false`. `true` allows an `http://` URL. Use it only for tests in a private network. |
| `storage.resourceGroup`, `storage.storageAccount`, `storage.containerName` | Necessary. The Blob NFS container of the Team releases. The account name has 3 to 24 lowercase letters and digits. |
| `storage.storageClassName` | `azureblob-nfs-premium`. The StorageClass of the worker's volume and of the Agents' volumes. |
| `storage.size` | `100Gi`. The capacity of the worker's own read-write volume and claim. The storage values are part of their names: when you change a storage value, the worker gets a new volume and claim, and Helm removes the earlier ones. The container keeps its data. See [Move to other storage](../../operations/skill-marketplace/#move-to-other-storage). |
| `reservedNames` | `cetirun-memory`, `connected-services`. Skill names that CetiRun or its images supply. The worker rejects repository skills with these names. |
| `teamGCGrace` | `1h`. How long the worker keeps the releases of a Team that left the policy-bound Teams, after it found the Team gone. A restart of the worker starts the time again. |
| `limits.maxRepositorySize`, `limits.maxRepositoryObjects`, `limits.maxSkillFiles`, `limits.maxSkillSize`, `limits.maxSkillMDSize`, `limits.maxSkillDepth`, `limits.maxDescriptionLength` | `256Mi`, `100000`, `500`, `5Mi`, `256Ki`, `8`, `1024`. The largest repository commit that the worker loads, the most objects in it, and the limits of each skill. The worker refuses a commit over a repository limit before it decodes the commit. Below `repository.path`, the repository limits also bound the paths of the tree as the worker reads it: each path counts, and the paths together count against `maxRepositorySize`. The worker does not publish a skill that exceeds a skill limit. Keep `worker.resources.limits.memory` at least three times `maxRepositorySize` plus 256 MiB. Sizes take a whole number of bytes, optionally with `Ki`, `Mi` or `Gi`; the chart refuses other forms. `maxSkillMDSize` cannot be larger than `maxSkillSize`, or the worker does not start. See [Skill limits](../../operations/skill-marketplace/#skill-limits). |
| `worker.resources` | Requests: CPU `50m`, memory `128Mi`. Limits: CPU `1`, memory `1Gi`. |
| `worker.podAnnotations`, `worker.nodeSelector`, `worker.tolerations`, `worker.affinity` | Empty |

The worker is the Deployment `cetirun-skill-marketplace` in the operator
namespace. It runs the operator image with the command `/skill-marketplace`,
one replica with the `Recreate` strategy, as a non-root user, with a read-only
root filesystem and without an Istio sidecar. Its ServiceAccount
`cetirun-skill-marketplace` has only a Role in the operator namespace. The Role
lets the worker read the ConfigMap `cetirun-skill-marketplace-teams` and read
and update the ConfigMap `cetirun-skill-marketplace`. The operator writes the
first ConfigMap, and it creates the second one. The operator also creates the
Agents' claims and volumes. Its ClusterRole already has these permissions.

## Observability chart

Source: [observability values]({{< repo "app/cetirun-observability/chart/values.yaml" >}}).
The platform chart installs it with the `cetirun-observability` values, which
are off by default. `make deploy` turns it on, and sets the first four rows
from the required `observability` block of the environment file. It sets the
`alerter` values from the optional `alerter` block of that block. For the
procedure, see [Monitoring and logs](../../operations/observability/).

| Value | Purpose / default |
| --- | --- |
| `clusterName` | Necessary. A DNS label that names this CetiRun cluster in every row. |
| `adx.endpoint` | Necessary. The query URI of the Kusto cluster, `https://<name>.<region>.kusto.windows.net`, without a path. |
| `adx.databases.logs`, `adx.databases.metrics`, `adx.databases.agentLogs` | `CetiRunLogs`, `CetiRunMetrics`, `CetiRunAgents`. |
| `ingestor.clientId` | Necessary. The client ID of the managed identity that the ingestor uses through workload identity. |
| `collector.image`, `ingestor.image`, `alerter.image` | The ADX-Mon images on MCR, `mcr.microsoft.com/aks/ai-runtime/adx-mon/<program>`, pinned by tag and digest. CetiRun does not build them. For a mirror, set their `repository`, `tag`, and `digest`. |
| `global.registry`, `global.version` | Empty. With a registry, the telemetry program's image is `<registry>/cetirun-operator`. Its tag is `telemetry.image.tag`, then `global.version`, then the `appVersion` of the chart. The other images stay as pinned. |
| `logs.platformNamespaces` | `cetirun-credentials`, `cetirun-istio`, `aks-istio-system`. The release namespace is always included. Keep a standalone Agent release that `nameOverride` renames out of these namespaces: its conversations would go to the `Platform` table. |
| `logs.platformPods` | Empty. Pods of other namespaces whose logs go to the `Platform` table. Each entry has a `namespace` and `labels`, and selects the Pods of that namespace that have all these labels, such as `k8s-app: cilium` for the Cilium agent. One of its labels must be a label that Agent Pods do not have, because an Agent can have any `app.kubernetes.io/name`. |
| `logs.ingressNamespace` | `aks-istio-ingress`. Empty leaves out the ingress gateway's access log. Its route collects every Pod of the namespace: keep a standalone Agent release that `nameOverride` renames out of it, or its conversations would go to the `Ingress` table. |
| `logs.agents.enabled` | `true`. The output of every container of Agent Pods, Custom terminals and GitHub Copilot proxies, into the Agent logs database. With `false`, the collector reads nothing from these Pods, also when a platform namespace or `logs.platformPods` selects them. The routes recognize an Agent Pod by `app.kubernetes.io/name: cetirun`. A standalone release that `nameOverride` renames does not have it, so a platform namespace or the ingress namespace collects its output into the `Platform` or `Ingress` table, also with `false`. |
| `logs.node.enabled` | `true`. The journal of the kubelet and containerd on every node, into the `Kubelet` and `Containerd` tables of the logs database. |
| `metrics.scrapeInterval`, `metrics.keep`, `metrics.drop` | `60` seconds; the regular expressions of the metric names that are kept, and of those that are dropped even when kept. Every other metric is dropped. By default, `metrics.drop` drops the series that ADX-Mon reports for each table, and the buckets of its histograms. The default `metrics.keep` also keeps five health metrics of the Cilium agent, from Cilium Pods with ADX-Mon annotations only. |
| `collector.maxDiskUsage`, `collector.hostPath` | `2147483648` bytes; `/var/lib/cetirun-adx-mon`. The write-ahead log and the log file positions on each node. |
| `collector.tolerations` | Every taint, so that the collector runs on every node. |
| `ingestor.storage.size`, `ingestor.maxDiskUsage` | `16Gi`; `12884901888` bytes. |
| `ingestor.tls.secretName` | Empty. The chart creates a CA and a certificate for the transfer endpoint on the first installation and keeps them. |
| `alerter.endpoint` | Empty: no alerter runs. The base URL of the alert receiver, without a trailing slash. The alerter posts each alert to `<endpoint>/alerts`. |
| `alerter.clientId` | Necessary with an endpoint. The client ID of the alerter's managed identity, with the `Viewer` role on the logs and metrics databases. |
| `alerter.destination` | Empty. The `Destination` field of every alert. |
| `alerter.ingestionDelay` | `10m`. How long a record can take from the cluster to ADX. The rules on failed Agents, volumes, and node file systems also count a record or a sample that is this much older than two snapshot or scrape intervals. |
| `alerter.rules.collectionHealth.enabled`, `alerter.rules.collectionHealth.interval` | `true`; `5m`. The `AlertRule` that sends an alert for each failed check of `CollectionHealth()`. The interval is at least `30s`, the shortest interval of an ADX-Mon `AlertRule`. |
| `alerter.rules.gatewayFailures.enabled`, `alerter.rules.gatewayFailures.interval`, `alerter.rules.gatewayFailures.failedShare`, `alerter.rules.gatewayFailures.minimumCalls` | `true`; `5m`; `0.25`; `20`. The `AlertRule` that sends an alert while more than `failedShare` of the AI Gateway calls of clients failed in 15 minutes, with at least `minimumCalls` calls. A call that LiteLLM sent on after a failed attempt counts once, with the outcome of its last attempt. |
| `alerter.rules.failedAgents.enabled`, `alerter.rules.failedAgents.interval` | `true`; `5m`. The `AlertRule` that sends an alert for each Agent in the phase `Failed`. It needs the telemetry program. An Agent without a record for two snapshot intervals and `alerter.ingestionDelay` is left out. |
| `alerter.rules.fullVolumes.enabled`, `alerter.rules.fullVolumes.interval`, `alerter.rules.fullVolumes.usedShare` | `true`; `5m`; `0.9`. The `AlertRule` that sends an alert for each volume claim that is more than `usedShare` full. The chart creates it only while the collector keeps `kubelet_volume_stats_available_bytes` and `kubelet_volume_stats_capacity_bytes`. |
| `alerter.rules.fullNodeFileSystems.enabled`, `alerter.rules.fullNodeFileSystems.interval`, `alerter.rules.fullNodeFileSystems.usedShare` | `true`; `5m`; `0.85`. The `AlertRule` that sends an alert for each file system of a node, of 1 GiB or more, that is more than `usedShare` full. The chart creates it only while the collector keeps `container_fs_usage_bytes` and `container_fs_limit_bytes`. |
| `alerter.rules.budgetRefusals.enabled`, `alerter.rules.budgetRefusals.interval` | `false`; `15m`. The `AlertRule` that sends an alert for each AI Gateway key whose calls the AI Gateway refused for a budget, among the refusals that reached ADX in the two intervals before each run. The key of an Agent goes by the Agent, another key by its hash. |
| `kubeStateMetrics.enabled`, `kubeStateMetrics.objects` | `true`; Pods, nodes, Deployments, StatefulSets, DaemonSets, Jobs, claims and namespaces. The chart refuses other kinds. |
| `kubeStateMetrics.image` | `mcr.microsoft.com/oss/v2/kubernetes/kube-state-metrics`, pinned by tag and digest. |
| `telemetry.enabled`, `telemetry.events`, `telemetry.snapshotInterval` | `true`; `warnings-and-cetirun`, also `all` or `none`; `1h`. |
| `crds.install` | `true`. The ADX-Mon definitions Function, ManagementCommand, SummaryRule, and AlertRule. |
