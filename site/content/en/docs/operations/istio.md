---
title: "Istio authentication and egress"
description: "Operate the shared ingress gateway, OAuth2 Proxy, ownership checks, and egress policy."
weight: 30
---

The [infra/istio chart]({{< repo "infra/istio" "tree" >}}) is installed one time
for each deployment. It supplies OAuth2 Proxy, an Istio Gateway and
VirtualService, AuthorizationPolicy, redirect and ownership filters, security
headers, and mesh-wide egress resources.

> **Warning:** If you use `make deploy`, do only the identity, DNS, and
> certificate steps in [Prepare identity, DNS, and TLS](#prepare-identity-dns-and-tls).
> `make deploy` installs and upgrades the CetiRun Istio release. It enables
> mTLS to the Portal ownership endpoint and patches the mesh configuration. Do
> not also run `infra/istio/deploy.sh` or the
> [direct Helm installation](#direct-helm-installation) on the same cluster. The
> helper installs the release without Portal mTLS. When it has a certificate,
> it also makes a chart-owned `cetirun-tls` Secret, and a later `make deploy`
> then stops.

## Prepare identity, DNS, and TLS

1. Enable AKS managed Istio and its external ingress gateway. The
   [cluster template](../infrastructure/) enables both.
2. Register a single-tenant Entra **Web** application for Portal sign-in, with
   the OAuth2 callback `https://<domain>/oauth2/callback` (for example,
   `https://example.com/oauth2/callback`). OAuth2 Proxy authenticates as this
   application through Workload Identity, so the application has no client
   secret. If Agent Identity is enabled, add the `login_hint` optional claim to
   the ID tokens of this app. `make deploy` always enables Agent Identity.
   Entra defines this opaque claim as the reliable value to carry SSO into
   another app. This includes B2B guest and cross-tenant scenarios.
3. Configure application-assigned group claims (`ApplicationGroup`). Create the
   service principal of the application, and assign each allowed group to it.
   With `ApplicationGroup`, the ID token contains only the groups that are
   assigned to the application. Without an assignment, OAuth2 Proxy refuses
   every sign-in. Use the object IDs of these groups as the allowed group IDs.
4. Add a federated credential to the Portal login application. Its issuer is
   the cluster’s OIDC issuer URL, with the slash at the end. Its subject is
   `system:serviceaccount:cetirun-istio:oauth2-proxy`, and its audience is
   `api://AzureADTokenExchange`.
5. Point the Portal hostname and `*.apps.example.com` at the ingress address.
   Set `instanceDomainSuffix: apps.example.com` consistently in the platform,
   Istio and Portal configuration, and `domainSuffix` in the Operator chart.
   The Portal hostname must be outside this suffix.
6. Supply `cetirun-tls` for the Portal and `cetirun-apps-tls` for
   `*.apps.example.com` in the ingress namespace. Optional
   [Public DNS and TLS](../public-ingress/) manages Portal HTTP-01 and instance
   wildcard Azure DNS DNS-01 certificates separately.

The [OAuth2 Proxy deployment]({{< repo "infra/istio/templates/ingress/oauth2-proxy-deployment.yaml" >}})
sets the apex callback. Its
[VirtualService]({{< repo "infra/istio/templates/ingress/oauth2-proxy-virtualservice.yaml" >}})
routes apex `/oauth2` requests. An `oauth2.<domain>` exemption in the values
does **not** create a callback route that works on that host.

The [portal's Sign out action]({{< repo "app/cetirun-portal/web/src/components/Header.tsx" >}})
revokes the browser login family through `POST /api/v1/instance-auth/logout`
before leaving for `/oauth2/sign_in`. Direct `/oauth2/sign_out` navigation shows
a confirmation form and uses the same revocation endpoint.

The chart does not issue or renew certificates. The helper can read supplied
PEM files, decode PFX content, read a PFX file, or download a certificate from
Key Vault, in that order. The helper parses PFX content with an empty password.
The helper has no input for a PFX password. You are responsible for the
issuance and the renewal of the certificate. Refer to
[Certificates and credentials](../certificates/).

The [`Gateway` template]({{< repo "infra/istio/templates/ingress/gateway.yaml" >}})
declares separate HTTPS servers on port 443 with `credentialName: cetirun-tls`
for the Portal and `credentialName: cetirun-apps-tls` for instances. By
default, `tls.enabled` is false. This value prevents the creation of the TLS
Secret. It does **not** prevent HTTPS. Supply `cetirun-tls` in the ingress
gateway namespace out of band, or set `tls.enabled: true` with the certificate
and key. A render without that Secret is not a usable TLS deployment.

`make deploy` refuses the certificate and key in values. With `make deploy`,
supply the Secret out of band.

### Set the example inputs

The examples below do steps 2 to 6 with the Azure CLI, Microsoft Graph,
kubectl, and OpenSSL. They also use jq and Python 3. These **connected,
mutating** commands change Entra, Azure, and the cluster. Replace the example
values first. Run the examples in one Bash session, because later commands use
the variables of earlier ones.

The `az ad` commands and the `az rest` requests to Microsoft Graph use the
tenant of the active subscription of the Azure CLI. Before you run them, make
sure that this tenant is the deployment tenant. Refer to
[Prepare Agent connections](../agent-identity/#1-prepare-access-and-record-the-coordinates).

```bash
SUBSCRIPTION_ID=your-subscription-id
AKS_RESOURCE_GROUP=example-cluster-rg
AKS_CLUSTER_NAME=example-cluster
ALLOWED_GROUP_ID="<allowed-group-object-id>"
AKS_OIDC_ISSUER=$(az aks show --subscription "$SUBSCRIPTION_ID" \
  --resource-group "$AKS_RESOURCE_GROUP" --name "$AKS_CLUSTER_NAME" \
  --query oidcIssuerProfile.issuerUrl --output tsv)
```

### Name the ingress address

AKS creates a public IP address for the external ingress gateway, in the node
resource group of the cluster. Do this step first, because the application and
the certificate use the domain. Read the address:

```bash
INGRESS_IP=$(kubectl get service aks-istio-ingressgateway-external \
  --namespace aks-istio-ingress \
  -o jsonpath='{.status.loadBalancer.ingress[0].ip}')
```

For your own domain, create a DNS `A` record for the apex that points to this
address. Then set the domain:

```bash
DOMAIN=example.com
```

For a test environment without a domain, give the public IP address a DNS
label instead. The label must be unique in the region. The domain is then
`<label>.<region>.cloudapp.azure.com`:

```bash
NODE_RESOURCE_GROUP=$(az aks show --subscription "$SUBSCRIPTION_ID" \
  --resource-group "$AKS_RESOURCE_GROUP" --name "$AKS_CLUSTER_NAME" \
  --query nodeResourceGroup --output tsv)
INGRESS_IP_NAME=$(az network public-ip list --subscription "$SUBSCRIPTION_ID" \
  --resource-group "$NODE_RESOURCE_GROUP" \
  --query "[?ipAddress=='$INGRESS_IP'].name | [0]" --output tsv)
DOMAIN=$(az network public-ip update --subscription "$SUBSCRIPTION_ID" \
  --resource-group "$NODE_RESOURCE_GROUP" --name "$INGRESS_IP_NAME" \
  --dns-name example-cetirun --query dnsSettings.fqdn --output tsv)
```

There are no DNS names below a `cloudapp.azure.com` label. It can host the
Portal, but instances still require a separately controlled wildcard domain.
If AKS replaces the public IP address, update both DNS configurations.

### Register the Portal login application

Create the application of steps 2 and 3, with the `login_hint` claim:

```bash
cat > portal-login-app.json <<EOF
{
  "displayName": "cetirun-portal-login",
  "signInAudience": "AzureADMyOrg",
  "web": {"redirectUris": ["https://$DOMAIN/oauth2/callback"]},
  "groupMembershipClaims": "ApplicationGroup",
  "optionalClaims": {"idToken": [{"name": "login_hint", "essential": false}]}
}
EOF
PORTAL_APP=$(az rest --method post \
  --url https://graph.microsoft.com/v1.0/applications \
  --body @portal-login-app.json)
PORTAL_APP_OBJECT_ID=$(jq -r .id <<< "$PORTAL_APP")
PORTAL_CLIENT_ID=$(jq -r .appId <<< "$PORTAL_APP")
```

`PORTAL_CLIENT_ID` is the client ID of the application. It is the `clientId`
of the Istio release, and `identity.portalClientId` of `make deploy`. Create
the service principal of the application. Then assign the allowed group with
the default access role. The ID of this role contains only zeros:

```bash
PORTAL_SP_ID=$(az ad sp create --id "$PORTAL_CLIENT_ID" --query id --output tsv)
DEFAULT_ACCESS_ROLE_ID=$(python3 -c 'import uuid; print(uuid.UUID(int=0))')
az rest --method post \
  --url "https://graph.microsoft.com/v1.0/servicePrincipals/$PORTAL_SP_ID/appRoleAssignedTo" \
  --body "$(jq -n --arg group "$ALLOWED_GROUP_ID" --arg sp "$PORTAL_SP_ID" \
    --arg role "$DEFAULT_ACCESS_ROLE_ID" \
    '{principalId: $group, resourceId: $sp, appRoleId: $role}')" --output none
```

Do the assignment for each allowed group.

OAuth2 Proxy requests the OIDC scopes `openid`, `email`, and `profile`. In the
Redis session mode, it also requests `offline_access`. Add the Microsoft Graph
delegated permissions `openid`, `profile`, `email`, and `User.Read` to the
application. OAuth2 Proxy uses `User.Read` to read the groups of a user from
Microsoft Graph when the ID token cannot contain all of them:

```bash
GRAPH_APP_ID=$(az ad sp list --filter "displayName eq 'Microsoft Graph'" \
  --query '[0].appId' --output tsv)
for scope in openid profile email User.Read; do
  scope_id=$(az ad sp show --id "$GRAPH_APP_ID" \
    --query "oauth2PermissionScopes[?value=='$scope'].id | [0]" --output tsv)
  az ad app permission add --id "$PORTAL_CLIENT_ID" --api "$GRAPH_APP_ID" \
    --api-permissions "$scope_id=Scope"
done
```

Then decide how users consent to these permissions:

- If the user consent settings of the tenant allow it, each user consents at
  the first sign-in.
- An administrator consents one time for all users. In the Microsoft Entra
  admin center, open **API permissions** of the application and select
  **Grant admin consent**. You can also run
  `az ad app permission admin-consent --id "$PORTAL_CLIENT_ID"`. A role that
  can grant tenant-wide consent is necessary, for example Cloud Application
  Administrator.

Add the federated credential of step 4. If the Istio release uses another
namespace, use that namespace in the subject:

```bash
az rest --method post \
  --url "https://graph.microsoft.com/v1.0/applications/$PORTAL_APP_OBJECT_ID/federatedIdentityCredentials" \
  --body "$(jq -n --arg issuer "$AKS_OIDC_ISSUER" '{name: "oauth2-proxy",
    issuer: $issuer, subject: "system:serviceaccount:cetirun-istio:oauth2-proxy",
    audiences: ["api://AzureADTokenExchange"]}')" --output none
```

### Supply the ingress gateway certificate

The ingress gateway reads its certificate from the `cetirun-tls` Secret in its
namespace, `aks-istio-ingress` by default. The Secret has the keys `tls.crt`
and `tls.key`.

For a single exact public hostname on AKS managed Istio, prefer
[Public DNS and TLS](../public-ingress/). Set `publicTLS.enabled: true` in the
normal environment file. The platform deployment creates a separate port-80
Gateway API listener for cert-manager HTTP-01 while this chart keeps the
port-443 Gateway. It sets this chart's `tls.enabled: false` and platform
`istio.tlsMode: external`; cert-manager then owns `cetirun-tls`. This mode does
not support wildcard certificates, DNS-01, certificate ownership migration, or
an arbitrary proxy/CDN in front of the ingress.

The Istio `Gateway` of CetiRun listens only on HTTPS port 443. As a result, an
ACME HTTP-01 challenge through it fails. For a domain whose DNS you
control outside the `publicTLS` path, use DNS-01 validation, or a certificate
from the CA of your organization.

If you do not use the `publicTLS` path, provide a certificate yourself.
This example creates a self-signed certificate; browsers show a warning until
they trust its CA:

```bash
umask 077
INGRESS_TLS_DIR=/absolute/private/ingress-tls
# Refuse to replace an existing directory.
mkdir -m 700 "$INGRESS_TLS_DIR" || exit 1
openssl req -x509 -newkey rsa:3072 -nodes -sha256 -days 90 \
  -subj "/CN=$DOMAIN" -addext "subjectAltName=DNS:$DOMAIN" \
  -keyout "$INGRESS_TLS_DIR/tls.key" -out "$INGRESS_TLS_DIR/tls.crt"
```

If a CA issued the certificate, put its intermediate CA certificates after the
leaf certificate in `tls.crt`. Then create the Secret:

```bash
kubectl create secret tls cetirun-tls --namespace aks-istio-ingress \
  --cert="$INGRESS_TLS_DIR/tls.crt" --key="$INGRESS_TLS_DIR/tls.key"
```

Before it writes, `make deploy` makes sure that the certificate is valid now
and that it covers `domain`. With `publicTLS`, it issues that certificate before
the normal platform preflight. It does not examine if browsers trust the
certificate.

## Deploy helper inputs

[Install CetiRun](../../getting-started/platform/) with `make deploy` is the
supported installation path. Use the helper only for development, or for an
installation without `make deploy`. Do not use it on a cluster that
`make deploy` manages.

To run [infra/istio/deploy.sh]({{< repo "infra/istio/deploy.sh" >}}), you must
have Bash, Helm, kubectl, jq, OpenSSL, Python 3, and the pinned PyYAML
dependency. Before deployment, install the Python dependency:

```bash
python3 -m pip install --requirement infra/istio/requirements.txt
```

For its normal path, the helper also must have these inputs:

| Variable | Purpose |
| --- | --- |
| `AZURE_SUBSCRIPTION_ID` | Subscription used for cluster validation |
| `CLIENT_ID`, `TENANT_ID` | OAuth2 Proxy app identity |
| `ALLOWED_GROUPS` | Comma-separated allowed group IDs |
| `RESOURCE_GROUP`, `AKS_CLUSTER_NAME` | Target cluster |
| `DOMAIN` | Deployment domain |
| `KEY_VAULT_NAME` | Necessary for the helper, even with supplied certificate files |

Optional inputs include `KEY_VAULT_CERT_NAME` (default `sslcert`),
`TLS_CERT_PATH` plus `TLS_KEY_PATH`, `PFX_BASE64`, `PFX_PATH`, `COOKIE_SECRET`,
`ADMIN_ALIASES`, and `RELEASE_NAME` (default `cetirun-istio`).
For the normal path, you also must have Azure CLI and an already-authorized
Azure session. To download a certificate, Key Vault secret access is necessary.
Permission to list certificates is not enough.

After you set the necessary variables, deploy the shared Istio resources:

```bash
bash infra/istio/deploy.sh
```

The helper selects the Azure subscription and examines the current context. It
installs or upgrades the Helm resources and waits for OAuth2 Proxy. Then it
patches the AKS Istio shared ConfigMap with the external authorization
provider. Context validation only tests if the context name contains
`AKS_CLUSTER_NAME`. Independently, make sure that the actual target is correct.

AKS managed Istio reads the mesh settings that you add from the shared
ConfigMap `istio-shared-configmap-<revision>` in `aks-istio-system`. On a new
cluster, this ConfigMap does not exist yet. A listing of the namespace shows
`istio-<revision>` instead. AKS manages that ConfigMap, so do not edit it. The
helper creates the shared ConfigMap when it does not exist. `make deploy` with
`istio.mode: manage` also creates it, with the name in `istio.meshConfigMap`.

`SKIP_AZ_VALIDATION` skips the Azure validation and the context validation, and
the subscription ID is then not necessary. The helper still must have the other
necessary inputs and the supplied certificate material. `SKIP_AZ_VALIDATION` is
not a dry-run flag.

The patch selects the revision on the first Istiod pod that matches. It parses
the mesh configuration as YAML. There must be at most one provider named exactly
`oauth2-proxy`. The patch adds this provider if it does not exist, or it adds
`authorization` to the upstream header list of that provider. The update uses
the ConfigMap `resourceVersion` as a compare-and-swap precondition. After a
conflict, it retries against the latest mesh configuration.

During Istio upgrades, examine every active revision. Revision discovery still
selects the first Istiod pod that matches.

## Direct Helm installation

**Offline render**, with only synthetic identity values:

```bash
helm template cetirun-istio infra/istio --namespace cetirun-istio \
  --set-string clientId=example-client --set-string tenantId=example-tenant \
  --set-string allowedGroups=example-group --set-string domain=example.com \
  > /dev/null
```

This command does not validate identity, TLS, Secrets that already exist, or
the managed mesh configuration. Do not apply this rendered example.

**Connected, mutating:** for an installation without `make deploy`,
platform administrators can install the local chart with a separately prepared
private values file:

```bash
helm upgrade --install cetirun-istio infra/istio \
  --namespace cetirun-istio --create-namespace \
  -f /absolute/path/reviewed-istio-values.yaml
```

This path must have **separate external authorization provider configuration**
in the AKS shared ConfigMap. A Helm install alone does not configure
`ext_authz`. The chart reuses a cookie Secret that already exists through a
lookup, or it generates one at the first installation. Offline `helm template`
cannot find that Secret and can generate a different cookie key. Do not use an
offline rendered Secret to update a live release.

### Authentication availability during node maintenance

OAuth2 Proxy has two replicas by default. When
`oauth2Proxy.podDisruptionBudget.enabled` is `true` and
`oauth2Proxy.replicas` is greater than one, the chart creates a
PodDisruptionBudget (PDB) with `maxUnavailable: 1`. A node drain that uses the
Kubernetes eviction API must respect this budget. If one Proxy is unavailable,
the drain must wait before it can evict another Ready Proxy. The budget uses
`unhealthyPodEvictionPolicy: AlwaysAllow`, so running Pods that are not Ready
can still be evicted when the budget is exhausted. This prevents a session-store
outage that makes both Proxies unhealthy from blocking a drain. The chart
creates no budget for zero or one replica. Set `enabled: false` to disable the
budget explicitly; other keys under `podDisruptionBudget` are not supported.

The default `oauth2Proxy.topologySpreadConstraints` prefers different nodes
with `maxSkew: 1`, `topologyKey: kubernetes.io/hostname`, and
`whenUnsatisfiable: ScheduleAnyway`. The selector matches `app: oauth2-proxy`;
`matchLabelKeys: [pod-template-hash]` counts each rollout revision separately.
Old Pods therefore do not hide an imbalance in the new revision. The scheduler
still respects `nodeSelector` and `tolerations`. With the defaults, eligible
nodes must have the `agentpool: system` label.

This preference permits installation on a single node. It does not guarantee
that replicas use separate nodes. If both Ready replicas use the only eligible
node, a manual drain evicts one and then waits: its replacement cannot run on
the cordoned node. Provide spare eligible capacity before draining that node.

Explicit spread constraints replace the scheduler's default spreading,
including any preference for different zones. Supply a complete replacement
constraint list to change the placement policy or include a zone constraint.
Set `topologySpreadConstraints: []` in a values file, or use
`--set-json 'oauth2Proxy.topologySpreadConstraints=[]'`, to remove the chart's
placement constraint. Helm's plain `--set` treats `[]` as a string and is not
supported for this value. Strict placement can leave Pods pending when too few
eligible nodes or insufficient capacity are available.

Omitted or `null` values for `podDisruptionBudget` and
`topologySpreadConstraints` use the new defaults, including upgrades with
`--reuse-values`. Use `enabled: false` and an empty list for explicit disabling.
Adding the spread constraint changes the Proxy Pod
template and causes one rolling update. It does not change the bundled session
store's Pod template, credentials, or persistent volume.

With `make deploy` and `istio.mode: external`, upgrade the external Istio release
first, or set `istio.values.oauth2Proxy.podDisruptionBudget.enabled: false` in
the environment file until it has the budget. Preflight requires every rendered
non-Secret Istio object to exist, including this PDB, and stops before writing
if one is missing. Keep `istio.values.oauth2Proxy.replicas` consistent with the
external release, because that value determines whether a budget is required.

Before upgrading, check for administrator-managed budgets that already select
`app: oauth2-proxy`. An existing `oauth2-proxy` PDB with another owner blocks
installation; a differently named PDB with an overlapping selector blocks
evictions. Keep the existing budget and disable the chart's PDB, or coordinate
its removal as part of the upgrade so only one budget selects the Proxy Pods.

A PDB controls voluntary evictions. It does not prevent node failures, direct
Pod deletion, or Deployment rollouts. Proxy replicas also share a session
store: its availability limits login and authorization availability. The
ingress continues to deny requests when external authorization fails. These
Proxy protections alone do not make the default authentication service highly
available.

### OAuth session storage

The default `oauth2Proxy.sessionStore.type: redis` mode stores encrypted login
sessions in a dedicated Valkey. The browser keeps a short session ticket.
OAuth2 Proxy requests `offline_access` and tries to refresh tokens on the first
HTTP request after the 30-minute refresh interval. The cookie lifetime is eight
hours and successful refreshes renew it. These settings are not an absolute
eight-hour login limit and do not override the identity provider's sign-in or
revocation policies. Entra must permit refresh tokens for the application.

The bundled `oauth2-proxy-sessions` Deployment has one replica, password
authentication, and a NetworkPolicy that accepts connections only from
OAuth2 Proxy Pods in the same namespace. It does not share the AI Gateway's
cache. Use the namespace's Istio injection and mesh encryption for transport
protection. The chart does not create a public Redis endpoint.

By default, `oauth2Proxy.sessionStore.redis.bundled.persistence.enabled` is
`true`. Valkey writes an append-only file to a 1 GiB PVC with the cluster's
default StorageClass. Configure `persistence.storageClass` and
`persistence.size` for the environment. The Deployment uses `Recreate` so that
two Pods do not write the same volume. The chart retains the PVC and generated
password Secret on uninstall. Remove retained objects only when their sessions
are no longer needed. Persistence reduces session loss after a restart. A single
replica is not highly available, and AOF flushes once per second.

The bundled store has no PDB. A budget that requires its only replica to stay
available would block a normal node drain without adding failover. A drain or
node failure can interrupt session access until the replacement Pod and its
volume are ready. OAuth2 Proxy can also fail to start while the store is down.
If the StorageClass provisions a zonal LRS disk, the replacement needs an
eligible system node in that disk's zone. Session access stays down if that
zone has no eligible capacity. For multi-zone clusters, consider a supported
ZRS StorageClass through `oauth2Proxy.sessionStore.redis.bundled.persistence.storageClass`
when provisioning the store. Changing the value does not migrate an existing
PVC or disk; plan that storage migration separately. ZRS does not add a second
Valkey replica or automatic service failover.
For production that must tolerate a node outage, use a separately managed,
highly available Redis-compatible session service.

Set `persistence.enabled: false` to use temporary storage. A Valkey restart then
requires users to sign in again. A storage outage prevents session lookup and
can also require a new sign-in after recovery. Keep backups and storage access
under the same controls as other credential-bearing data.

An explicit external `connectionURL` takes precedence over the bundled server.
The chart then creates no session Valkey, PVC, or password Secret:

```yaml
oauth2Proxy:
  sessionStore:
    type: redis
    redis:
      connectionURL: rediss://oauth-session.example.com:6379/0
      existingSecret: oauth-session-credentials
      passwordKey: redis-password
```

For an external service, configure availability, persistence, network access,
and encryption separately. Replace the synthetic hostname with a private DNS
endpoint that has a trusted TLS certificate. Use `rediss://` for a TLS Redis
endpoint. Keep credentials out of `connectionURL` and Helm values. OAuth2 Proxy reads the
password from the referenced Secret in the release namespace.

External means managed outside this chart; the service can run in the same
cluster or be a managed service reached through a private network. It must
provide replication, automatic failover, and a stable endpoint compatible with
OAuth2 Proxy's ordinary Redis connection. This chart does not configure Redis
Cluster or Sentinel discovery. A different address alone does not establish
high availability. Confirm the endpoint, authentication, TLS trust, network
access, and failover behavior before serving users.

Switching from the bundled store does not copy its sessions to the external
service. Plan a maintenance window and a new sign-in for users. Keep the cookie
Secret unchanged. The retained bundled PVC and generated password Secret stay
until they are deliberately removed; protect them as credential-bearing data.

To use a pre-created password with the bundled server, set `existingSecret`
without setting `connectionURL`. This also keeps offline GitOps renders from
generating a different password each time.

After you rotate the referenced Secret for the Redis password, reconcile the
Istio Helm release. The chart hashes the live Secret data into both Pod
templates. Helm reconciliation restarts OAuth2 Proxy and the bundled Valkey
with the new password. Plan for sign-in interruption during this rotation.
A Secret update alone does not restart existing Pods.

The initial Secret and both Pod templates use the same credentials when the
chart creates the session store. An upgrade with unchanged credentials and
settings does not restart the store. Applying this fix to a release created by
an older chart can cause a one-time rollout if its saved checksum is stale.

When upgrading a cookie-mode installation, explicitly set
`oauth2Proxy.sessionStore.type: redis`. An existing values file can retain
`type: cookie` despite the new default. Keep the existing cookie Secret and
Entra configuration. Users must sign in again after the storage change.
Reconcile the mesh with `scripts/ensure-oauth2-proxy-id-token-header.py` through
the deployment entry point. The external authorization provider must include
`headersToDownstreamOnAllow: [set-cookie]` so that refreshed cookies reach the
browser. A Helm upgrade alone does not change that mesh setting.

Explicit `type: cookie` remains available. It does not request `offline_access`
and expires after 45 minutes without refresh. This avoids large refresh-token
cookies that can exceed common 8 KiB request header limits. Increasing that
cookie lifetime alone does not refresh the ID token sent to the Portal.

### Expired sessions

After a session expires, the next page load signs the user in again. OAuth2
Proxy keeps a separate CSRF cookie for each sign-in that is in progress. As a
result, sign-ins that start at the same time do not invalidate each other.
These sign-ins can come from a page reload and background requests, or from
several tabs. When a sign-in starts, OAuth2 Proxy deletes the oldest of these
cookies beyond `oauth2Proxy.cookie.csrfPerRequestLimit` (default 20).

Portal API requests and instance API, asset, or WebSocket requests return
`401` when their session expires. A top-level instance page navigation starts
a new one-time handoff through the Portal. The existing Portal sign-in can be
reused while valid; scripts do not follow authentication redirects.

On an OAuth2 Proxy error page, **Sign in** starts a new authentication attempt
and returns to the Portal home page. It does not revisit the failed callback
URL. If sign-in is temporarily unavailable, wait for the authentication service
and its session store to recover before trying again. Access remains denied
while the session cannot be verified; CSRF, nonce, and PKCE checks still apply.

OAuth2 Proxy also checks Redis during startup. The pinned version exits if
that check fails, and Kubernetes retries it. The error page and safe return
URL do not remove this startup dependency or make the single-replica store
highly available.

## Authentication and ownership

```text
Portal host   → gateway → OAuth2 Proxy → Portal
Instance host → gateway → Portal instance-session check → Agent Service
First visit   → instance auth/start → Portal authorize → instance auth/callback
```

Each instance gets a hostname made from its name (up to 26 characters, with
trailing hyphens removed), a hyphen, its full Kubernetes UID, and the configured
suffix. Recreating an Agent with the same name creates a different origin.
The Portal OAuth cookie is host-only `__Host-cetirun_oauth2`; instance cookies
are host-only `__Host-cetirun_instance`. No parent-domain cookie is needed.

The handoff binds a single-use code to a browser nonce, exact hostname, Agent
UID and verified owner. The public start endpoint only sets the browser nonce
and redirects to Portal; it does not query Kubernetes or allocate session-store
records. After Portal authentication and ownership verification, the authorize
endpoint reserves the transaction once and issues the code. Each browser family
can request up to 60 grants per one-minute fixed window; return paths longer
than 4096 bytes fall back to `/`. Codes last 60 seconds, transactions five minutes,
instance sessions at most 30 minutes (capped by the verified ID token expiry),
and browser families at most eight hours. Every instance request rechecks the
current owner, UID, readiness and suspension state against a watched Agent
snapshot. The Portal requires Agent `get`, `list`, and `watch` permissions.
Watch updates replace or delete authorization data; a closed watch, failed
reconnection, or snapshot older than its 35-second watch deadline denies
requests until a new list and watch succeed. These changes have normal Kubernetes
watch propagation latency. Portal readiness also requires a usable snapshot
and a successful expiring session-store write and delete. Logout revokes the whole
browser family; already-open instance streams have a 300-second maximum
lifetime. Portal Chat keeps its separate stream timeout.

The Portal replicas share a dedicated Valkey store, separate from OAuth2 Proxy's
store and credentials. Its bundled single replica uses ephemeral storage: a
restart invalidates sessions and pending handoffs. Store failure denies access.
For an external store, set `instanceSessions.bundled.enabled: false`, `redisURL`
and `existingSecret` in the Portal chart. Use a private, trusted TLS endpoint
and do not restore stale session snapshots. A password rotation requires
coordinated Portal and store restarts.
The external store ACL must permit `PING`, `GET`, `SET` (including `NX` and
expiry options), `GETDEL`, `DEL`, and `EVAL` with `SET`/`INCR` for the grant
limiter, scoped to `cetirun:instanceauth:*`. Readiness exercises the write,
atomic consume, and limiter commands with short-lived probe keys.

Browser writes and WebSockets require an exact `Origin`. Fetch metadata checks
also reject sibling-origin resource requests, while permitting top-level page
navigation. Resource requests without Fetch Metadata require an exact `Origin`;
older browsers that supply neither are unsupported. Portal management APIs
apply the same browser boundary. Different
subdomains can still be same-site; `SameSite` alone is not the isolation check.

By default, OAuth2 Proxy uses Entra's `preferred_username` as its email claim.
It is not certain that local tenant users receive an `email` claim. But the
tenant-facing UPN stays available for Portal identity headers. Set
`oauth2Proxy.emailClaim: email` only when you know that every allowed user in
the tenant receives that claim.

With a configured Entra token verifier, Portal administration uses object IDs
in the configured tenant, and ownership requires matching tenant and object ID
annotations. An unbound Agent is denied, even when its alias or email matches.
After successful ownership verification over mTLS, the gateway forwards those
IDs to the Custom terminal. It strips client-supplied owner-ID headers first.

Only installations without a token verifier retain alias-based administration
and alias/email ownership for unbound Agents. In that mode, providers must keep
local parts unique and non-user-editable, and guest accounts must stay out of
the allowed groups. Generic OIDC does not enable Entra token verification.
For custom issuers, see [cloud and OIDC parameters]({{< repo "infra/istio/README.md" >}}#cloud-and-oidc-parameters).

When the Portal ID token includes Entra's optional `login_hint` claim, the
Portal passes that opaque value to the separate Agent authorization client.
It uses `preferred_username` instead only for app registrations where the
optional claim is not enabled. The authorization request does not force an
account picker, so Entra can reuse the hinted Portal session. The hint selects
a sign-in session, and it is never an authorization key. The callback must
still match the verified tenant and object IDs of the Agent owner. As a
result, if you enable the claim, this does not relax owner isolation.

The Agent authorization client requests the `access_agent` scope of the
Blueprint and the OIDC scopes `openid`, `profile`, and `offline_access`. Entra's
`profile` scope supplies the immutable object ID that the callback owner check
uses. `openid` alone does not guarantee that claim. Do not replace the
object-ID check with a username or email fallback. For the consent to these
scopes, refer to
[Prepare Microsoft Entra Agent Identity](../entra-agent-identity/#add-microsoft-delegated-access-when-needed).

For authenticated Portal routes, OAuth2 Proxy returns its validated ID token in
the internal `Authorization` header. The ingress gateway filter first removes
any client-supplied `X-CetiRun-Portal-ID-Token`. Then it moves the validated
token to that header only for the Portal, and it removes `Authorization`. Agent
routes receive neither the Portal ID token nor its authorization header. Before
the Portal uses the token for Agent authorization ownership, it verifies the
token signature, issuer, audience, tenant, object ID, and timestamps.

The gateway strips spoofed internal identity and routing headers before
external authorization. It supplies the actual host, path and method to the
Portal's `/internal/instance-auth` endpoint over mesh mTLS. Only verified
owner and instance identity headers are forwarded. The post-auth filter
removes platform cookies and credentials before the request reaches a workload,
while preserving the application's own authentication headers and cookies.

The gateway has one CUSTOM authorization provider, `oauth2-proxy`, for Portal
traffic. Instance hosts are checked by the ownership Lua filter, which calls
Portal's `/internal/instance-auth/check` endpoint through the dedicated
`portal_auth_mtls_cluster`. The call sends only the request metadata, the two
host-bound instance session cookies, and the browser origin/fetch metadata; it
never sends `Authorization`. The filter accepts only HTTP 200 responses with
all four trusted owner and instance identity headers, and requires the returned
instance name and UID to reconstruct the requested UID-bound hostname. Missing
headers, a mismatched host, an error, or an unexpected status fails closed.
The mTLS cluster is mandatory for this call; disabling `portalAuth.mtls` does
not fall back to plaintext and causes instance requests to fail closed.

Keeping one CUSTOM provider avoids requiring Istio's optional multiple-CUSTOM-
provider feature flag. A Helm upgrade alone does not change an AKS-managed mesh
ConfigMap; `make deploy` and `infra/istio/deploy.sh` reconcile the gateway
configuration.

When replacing a previously installed instance CUSTOM policy, protect the
transition with a temporary DENY policy scoped to the gateway selector, HTTPS
port and instance hosts. Envoy configuration updates are not atomic. Keep that
policy until every ingress replica has loaded both new Lua filters and the
strict mTLS cluster, and only the Portal CUSTOM provider remains selected.
Then remove the temporary policy with its UID and resource version as
preconditions, and verify login redirects and unauthenticated request denial.

Portal ports 8080 and 8081 remain private to the configured ingress gateway
service account, with strict mTLS and NetworkPolicy. Set
`portalAuth.clusterHost` and `portalAuth.mtls.serverIdentity` to the actual
Portal Service and exact SPIFFE identity. The Operator's `portalServiceHost`
must point at that same Service for browser handoff routes on port 8080.
`make deploy` supplies the namespaces and identities for these settings.
The Portal's `instanceGatewayAddress` names the internal ingress Service on
port 443; native Hermes sign-in still verifies TLS against the instance host.

Upgrade Portal, Operator, agent charts, Istio and mesh provider configuration
as one coordinated change. Old path addresses and name-only subdomains have
no compatibility proxy or redirect. Plan a maintenance window, preserve Agent
UIDs and HOME storage, update native application roots, and qualify the new
origins before reopening access.

Sources: [ownership filter]({{< repo "infra/istio/templates/ingress/envoy-filter-alias.yaml" >}}),
[portal peer authentication]({{< repo "app/cetirun-portal/chart/templates/peer-authentication.yaml" >}}),
and [portal NetworkPolicy]({{< repo "app/cetirun-portal/chart/templates/network-policy-internal-auth.yaml" >}}).
The operator owns per-instance VirtualServices, not this shared chart.

Portal `admins.objectIDs` enables administrative APIs in the verified tenant.
Legacy `admins.aliases` is ignored in this mode. Administration is not blanket
authorization to read another user's Agent. The Istio helper passes
`authPolicy.adminAliases`, but no Istio template uses it. Configure the
reviewed list of Portal administrators separately. If you run only the Istio
helper, this does not grant Portal administrator access.

### Agent UI content security policy

Applications served on instance origins own their script and resource CSP.
The gateway preserves CSP nonces and report-only policies and adds a separate
`frame-ancestors 'none'` policy, intersecting with any application policy. It
also keeps HSTS and `nosniff`. Authentication callbacks retain `no-store` and
`no-referrer` so handoff codes are not carried into application requests.

Workload responses cannot set reserved platform cookie names or parent-domain
cookies. Application cookies stay on their instance host. Local storage,
IndexedDB and Service Workers are separated by the UID-bound origin. Services
within one instance (UI, Terminal and Desktop) intentionally share that origin.

### Portal ownership endpoint

If you change the portal service name or namespace, also update
`portalAuth.clusterHost`. By default, the standalone helper uses
`cetirun-portal.cetirun-portal.svc.cluster.local:8081`.
The platform umbrella installs the portal in `cetirun-system`. For this reason,
if you install the umbrella directly, without `make deploy`, set
`PORTAL_AUTH_NAMESPACE=cetirun-system` before you run the separate Istio
deployment helper.

Use `PORTAL_AUTH_SERVICE` for a custom service name or
`PORTAL_AUTH_CLUSTER_HOST` for a service FQDN override, without a port suffix.
Set `PORTAL_AUTH_SERVER_IDENTITY` to the exact SPIFFE identity of the Portal
service account in that namespace. The ownership endpoint uses port 8081. The umbrella
does not reconfigure the independent Istio release. Refer to the
[deployment helper]({{< repo "infra/istio/deploy.sh" >}}) and
[platform installation](../../getting-started/platform/#platform-chart).

## Exemptions

Only the exact instance `GET /_cetirun/auth/start` and
`GET /_cetirun/auth/callback` routes bypass instance-session authorization.
The Operator places them before each instance's workload routes and sends them
to the Portal. They still validate the host and the browser handoff state.
The Portal keeps its OAuth callback, health probes and explicitly configured
callback exemptions. Logout bypasses OAuth only for the exact POST endpoint;
it still checks the Portal origin and revokes the family before sign-out.

## Egress and logging

The chart adds ServiceEntries and access logging in the
Istio root namespace. Access logging is enabled by default and can include
destination names. A ServiceEntry list alone does not create an egress
allowlist. The chart does not implement a complete outbound allowlist.
These audit resources do not enforce Agent Policies. Guest-external network
controls and approved Pod-local visible-SNI capture belong to each Agent's
common Sandbox execution pipeline.

The Agent NetworkPolicy allows external IPv4 egress, except to blocked ranges.
It does not restrict all external traffic to HTTPS. Each `allowedInternalCIDRs`
entry is a separate allow rule, so it opens its CIDR on the listed ports even
inside the blocked ranges. The list is empty by default.

### Retired shared blacklist

The chart no longer contains the mesh-wide `egress.blacklist` filter and
values. If you supply that retired values key, the chart render now fails.
This is also true when the key contains `enabled: false`. The chart does not
silently ignore a former enforcement setting. Remove the key from your reviewed
configuration.

Do not use `--reuse-values` from an older release. Upgrade with
`--reset-values -f <reviewed-values.yaml>`. Keep the necessary TLS/OIDC, owner,
routing, header, and logging configuration.

Before you remove the old enforcement, qualify the necessary Agent Policy
network outcomes on your supported runtime profiles. The old filter has the
`helm.sh/resource-policy: keep` annotation. As a result, if you remove its
template, this does not prove that the filter is gone. If you uninstall the
release, this also does not prove that the filter is gone.

After you upgrade, run the explicit
[cleanup helper]({{< repo "scripts/cetirun-istio-cleanup.py" >}}) with your
approved target coordinates. Its default action is read-only:

```bash
python3 scripts/cetirun-istio-cleanup.py \
  --kubeconfig /path/to/test-kubeconfig --context test-cluster \
  --cluster-uid '<observed-kube-system-uid>' \
  --release cetirun-istio --release-namespace cetirun-istio \
  --legacy-namespace aks-istio-system
```

Review the object UID/resourceVersion that the helper returns. Then run the
helper again with `--apply`, `--expected-uid '<reviewed-uid>'`, and
`--expected-resource-version '<reviewed-resource-version>'`. Add
`--after-uninstall` only after Helm confirms that the exact release does not
exist. The helper examines cluster identity, release state, current manifest,
Helm ownership, and the shape of the retired filter. It issues one conditional
deletion and then makes sure that the filter is gone. The helper does not
silently retry a foreign/replaced/changed object, a failed release, a deletion
conflict, or a lost reply.

No cleanup hook runs automatically. The helper never lists or deletes unrelated
filters, removes finalizers, changes the shared authorization provider, or
removes the ServiceEntries/access logging that the chart keeps. Do not publish
its environment-specific receipt or Helm values. Record only sanitized outcomes.

## Inspect, upgrade, or remove

**Connected, read-only:**

```bash
helm status cetirun-istio -n cetirun-istio
kubectl get gateway.networking.istio.io cetirun-gateway -n aks-istio-ingress
kubectl get envoyfilter -n aks-istio-ingress
kubectl get pods -n cetirun-istio
```

For diagnosis, examine the specific shared ConfigMap revision and ingress
gateway listeners with `istioctl`. Review OAuth2 Proxy logs privately. Helm
values can contain certificate or cookie material. For this reason, do not copy
them into reports.

An upgrade can affect every Agent. Before you apply changed values and the
external authorization patch, review them. A Helm uninstall does not remove the
external authorization provider from the managed ConfigMap. For an older kept
blacklist, the explicit cleanup above is necessary. Make an explicit plan for
the resources that are left and for the effect on shared access. Do not remove a
shared provider without a review.

To remove the whole installation, follow [Uninstall CetiRun](../uninstall/).
