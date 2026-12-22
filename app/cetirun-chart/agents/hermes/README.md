# Maintaining the Hermes runtime

CetiRun serves the Hermes browser workspace from the gateway's Webapp listener.
The same gateway owns API requests, message-channel sessions, queues, and the
workspace. There is one supervised gateway, plus the separate ttyd and Tailscale
services. Closing a browser does not stop the gateway. Restarting the gateway
ends its host-terminal shells; persistent history does not make in-flight tools
or model requests resumable.

## Pinned build

| Input | Value |
| --- | --- |
| Hermes release | `v0.22.7` |
| Source commit | `b200f5bc60e31588ba2cb60e288029c4a54ba5fa` |
| Commit archive SHA-256 | `1f7d43fa1a515283929a739c42e10bf8d48910e523eccec74b2a2bece858d2b5` |
| Python | PM `3.14.9+20261021` |
| Node / npm | PM `26.12.1` / `12.0.2` |
| uv | PM `0.13.5` |
| SQLite | `3.53.4`, tested by the Hermes interpreter |
| CPython SQLite extension source | `Python-3.14.9.tar.xz`, SHA-256 `e02d9ac21cebda6e46435369744a92c65cc7cd8669697694122cf97ffacd1e53` |

The [Dockerfile](Dockerfile) downloads the exact commit archive and checks its
hash. [PM build helper](pm/build.py) consumes that source's `pm/lock.json` and
uses upstream PM to verify tool downloads, build the application `.venv`, record
the `all`, `messaging`, `anthropic`, and `azure-identity` selections, and package
an independent manager runtime. The tools live in the Hermes image directory.
Ordinary shells use the image's Hermes `.venv` for `python` and `python3`, and
the base image's Node and npm. PM's private tool directory is not on their PATH.
Hermes entry points still activate the selected dependencies and PM tools for
the gateway and its child processes, including Hermes' own terminal tool.

`NPM_REGISTRY` applies to the npm tool download and JavaScript dependencies.
`PYPI_INDEX_URL` selects the Python package index. Python, uv and Node binary
downloads use the URLs in the upstream PM lock and its checksum-addressed mirror.

The PM Python embeds SQLite 3.53.1. The image compiles the matching CPython
3.14.9 SQLite extension against the pinned 3.53.4 library, then loads it before
Hermes imports SQLite. It keeps the PM interpreter artifact unchanged. Both the
PM entry point and the base environment source binding install this extension;
a missing or mismatched extension fails qualification and startup.

The package metadata intentionally reports `0.0.0`. The release identity comes
from upstream `scripts/write_install_stamp.py`, including the exact release,
commit, Docker distribution and external update ownership. Runtime checks use
`hermes_cli.version_info`, the image provenance, and the PM tool facts.
`hermes update` does not upgrade the CetiRun image.

The image builds `apps/desktop/dist-webapp` with upstream
`build-webapp.mjs --deps-only`, followed by `--no-install`, and builds the TUI
with `scripts/build/tui.mjs`. It retains product receipts and the upstream agent
manifest. Browser startup does not install npm packages or download Electron.
The Chrome/CDP sidecar remains available for agent browser tools.

## Dependency lifecycle

`HERMES_PYTHON=/usr/local/bin/hermes-python` is the supported Python entry point
for the gateway, CLI, administrative helpers and native probes. It checks the
PM selection before activating dependencies and imports application code only
after that check. The image `.venv` is a build artifact, not a bypass for a
persisted plugin selection.

A fresh HOME uses the image's prepared environment. An explicit plugin install
uses upstream PM to create a generation below
`$HERMES_HOME/installs/<install-key>/environments`; the accompanying `facts.json`
is PM's selection record. The manifest keeps tool and core source writes out
of the immutable image. Platform extras remain required after plugin changes.
The managed Webapp does not execute runtime Desktop plugins. The image disables
their module evaluation, folder scanning and hot reload, and the server returns
404 for `/api/desktop-plugins/*`. This policy is fixed at build time because the
Webapp shares the Portal's browser origin. Saved plugin files and enable choices
cannot turn it on. Existing files in the persistent Hermes root's
`desktop-plugins` are left untouched. Bundled UI plugins and Python Agent plugins,
including Memory, keep their existing behavior. Native windows, global shortcuts,
updater actions and unsupported file APIs retain upstream's unavailable behavior.

Container startup runs `hermes-prepare-dependencies` before the runtime check.
Upstream PM reuses a matching environment without downloading or rebuilding it.
When an image upgrade changes dependency inputs, it prepares a new generation
for the retained plugin and extra selection, including the required platform
extras, and validates startup imports. Downloads use the Agent's existing
network policy; preparation fails if required packages are unavailable or
incompatible. A failed PM build leaves the previous selection available for
diagnosis and stops startup without falling back to the base or disabling Python plugins.
Supervised gateway restarts and health probes only validate the prepared selection.

The same command remains available for preparing dependencies explicitly before
an upgrade. `hermes doctor --fix` does not replace this dependency sync and is not
run automatically. Startup after successful preparation must also pass with
external network access disabled. Back up the Agent before upgrading its
runtime or database; do not run an old image on a migrated database.

The image applies a source-hash guarded change to the pinned PM candidate builder:
its existing startup import check runs before every generation publication, not
only dependency repair. This keeps a plugin with broken imports from replacing
a working selection. PM still owns building, validation and atomic publication.

## Platform-owned settings and access

The platform manages the API port (default `8642`), Webapp port `9120`, the public URL,
listener addresses and browser authentication on every supervised gateway start.
The AI Gateway model and provider settings are reapplied from the generated
configuration before each start. Persistent default-model edits in the Webapp
or CLI are reset to the platform selection; change `spec.model` through CetiRun
to retain a different platform model. Message channels, plugins, sessions and
unrelated preferences remain in HOME. Invalid managed input causes
startup failure. User profiles, `.env` files and alternate configuration loaders
cannot override these platform settings. External secret sources may populate
unrelated integration credentials through the pinned OnePassword source's
explicit environment mappings. Reserved variable mappings and bulk sources with
undeclared output names are rejected before hydration; this also applies to
profile aliases and the AI Gateway key.

The AI Gateway answers 502 with the error code `cetirun_provider_credentials`,
or `cetirun_copilot_credentials` for the Agent's GitHub Copilot route, when a
provider refuses the AI Gateway's own credentials. Hermes 0.22.7 retries a 502
for about five minutes. The platform plugin `cetirun-gateway-errors` classifies
these answers with Hermes's `transform_api_error_classification` hook as
errors that a retry does not fix. Hermes then ends the turn instead of retrying
it, and shows its own error with the AI Gateway's message in the details.
The generated configuration enables the plugin on every start; other errors
keep Hermes's classification.

The browser username is `cetirun`; the password is the existing `API_SERVER_KEY`.
`CETIRUN_AUTH_KEY` is the independent session-signing key. Both keys must exist
and are reused across normal restarts. The upstream browser credential at
`$HERMES_HOME/webapp/session-token` also persists, with directory mode `0700`
and file mode `0600`. Browser cookies still expire or can be signed out; the
persistent password is not an unlimited browser session. Never print these
values in logs, commands, URLs or test results.

The Webapp does not read the cookies that the old Dashboard set
(`hermes_session_*`). After an upgrade, these cookies can stay in the browser.
They do not give access to the Webapp, and they expire. Users can delete them
in the browser settings for the Portal host.

On a new HOME, the platform answers the Hermes "Share usage stats with Nous"
question with "No thanks" (`telemetry.shared_metrics` in
`$HERMES_HOME/config.yaml`). An answer that the user saved stays. A user can
change the answer with `hermes setup telemetry`.

The Operator routes `/ui/<instance>/`, removes the prefix when forwarding, and
sets `X-Forwarded-Prefix`. `webapp.public_url` carries the full HTTPS Agent
URL. Native Webapp prefix handling owns assets, auth, files and sockets; there
is no Dashboard prefix rewrite middleware. Cookie paths, storage, WebSocket
tickets and plugin/file URLs must be qualified using two Agents on one host.

Before building the Webapp, `compat/apply_webapp_storage.py` verifies the pinned
renderer entry and native window handoff source hashes, and installs browser
state scoping before any preference stores load. Local storage, session storage, storage events and
BroadcastChannel names are scoped to `/ui/<instance>`. Clearing one Agent's
storage leaves the others intact. Existing unscoped browser keys are not
migrated because their owning Agent is unknown. Only a native launch grant
already bound to the current origin and Agent is carried into that Agent's
session storage; child-window authorization uses the same scoped channel.
Native Desktop keeps its
existing storage behavior. The patch changes source modules, without rewriting
served HTML or JavaScript.

`compat/apply_webapp_plugins.py` separately checks the pinned runtime loader and
server surface policy before disabling runtime Desktop plugins. Both patched
sources are kept in the final image alongside the rebuilt Webapp. Existing Agents
need the updated Hermes image, and open browser tabs need a reload. This closes
the Desktop plugin entry points; it does not provide a separate browser origin
for Agent content.

`compat/apply_workload_mcp.py` checks the pinned MCP transport and run loop
sources. It adds the workload authentication of Connections MCP to the
transport.

`compat/apply_nfs_sqlite.py` checks the pinned profile import, plugin storage,
and Kanban connection sources. On an NFS HOME, it converts staged per-profile
WAL stores before activation and checks selected plugin or Kanban databases
(including `HERMES_KANBAN_DB`) before writable use.

Hermes connects to its MCP servers before it starts its gateway. A starting
Agent is not Ready yet at that time, so Connections MCP refuses it.
Hermes then parks the server and probes it again every five minutes. For ten
minutes after its first connection, a parked Connections MCP server probes
again every 15 seconds. Other MCP servers keep the Hermes interval.

In managed ingress mTLS mode, both application listeners bind to loopback.
External TLS `15443` forwards API requests to the configured API port; TLS `15444` forwards Webapp
requests to `9120`. The target registration must explicitly approve the new
Webapp port. An old approval for `9119` does not authorize `9120`.

Readiness includes API health, gateway control-socket Webapp state, the password
auth provider and prebuilt products. Startup and liveness use a lightweight
Node probe for loopback API `/health`, without starting Python or checking the
PM selection on every probe. Dependency validation remains on container and
supervised gateway startup, and on readiness. The lightweight probe requires
HTTP 200 and a valid JSON response and bounds all checks with one deadline.
All three probes also verify managed ingress certificates against Envoy's active
certificate and check the managed egress proxy when those helpers are enabled.
If the Webapp listener fails after startup validation, upstream keeps a private
loopback listener so message channels and scheduled tasks can continue. The
Webapp remains unready; its failure alone does not restart the container.
Platform configuration and dependency failures still stop startup at validation.

## Bounded long-running tools

Hermes defaults to a 420-second outer tool deadline. Increasing a terminal
tool's requested timeout alone does not increase that deadline. For longer
work, merge finite limits into the existing native configuration:

```yaml
timeouts:
  tools:
    concurrent_batch: 600
    sequential_call: 600
```

Keep the overall run budget larger than the tool deadline and limit turns:

```bash
hermes chat --oneshot -Q --max-turns 8 --run-budget 660 --query-file -
```

CLI requests execute through the resident gateway, so a timeout environment
variable set only on the CLI process does not configure gateway execution.
Apply the native settings to the gateway without replacing unrelated retained
configuration. A child process writing output after a tool timeout does not
mean the foreground tool completed successfully.

## Sessions and integrations

A browser can resume an eligible gateway message-channel session. A reply to a
Discord-origin session retains its original delivery source; opening it in the
browser does not create a private branch. Old history without an executable
source binding remains history. The UI's source and takeover state must stay
visible when validating this behavior.

CetiRun keeps AI Gateway routing, model selection, workload-authenticated
Connections MCP and the platform Memory plugin. Memory authorization follows
the trusted session source and parent relationship. Every host-admitted channel
can use Memory by default; configured restrictions still apply when a channel
session is opened in the browser. Native descendants require a matching spawn
event and inherit their parent's scope and restrictions. Plugin operations must
preserve the platform-managed integrations. See
[Memory access controls](../../../cetirun-memory-context/OWNER_ACCESS.md) for
environment variables, helper flags and platform/sender/conversation limits.

With Memory enabled, Hermes mounts platform instructions read-only at
`$HOME/.agents/AGENTS.md` and keeps personal files and skills elsewhere in
`$HOME/.agents` writable. Shared Skills stay on their direct read-only PVC mount
at `skills.mountPath`, so published updates do not require a Pod restart.
An explicit shared mount at `$HOME/.agents/skills` still occupies that directory.
The context volumes of standard Hermes Agents have a `40Mi` limit; protected
reconciled workloads retain their configured scratch limit.

The managed Hermes image discovers personal, configured and shared skills
alongside the installed Memory assets. The source-hash guarded
[`apply-memory-skills.py`](../../configs/apply-memory-skills.py) patch in the
chart `configs/` directory keeps
the reserved `cetirun-memory` skill bound to
`/opt/cetirun-memory/skills/cetirun-memory/SKILL.md` in both the native catalog and
direct skill lookup. User or shared copies cannot replace it by directory name,
flat filename or frontmatter name. Ordinary skills keep native discovery and
precedence; a symlink to the canonical read-only skill remains valid.
When Memory is enabled, native prompt construction reads skill metadata from the
files and does not read or write persisted skill snapshots. Disabling Memory
restores native snapshot behavior without replacing an existing snapshot.

## Configure Memory paths for Hermes

The plugin declares `requires_hermes: ">=0.22.7"`. CetiRun's image and native
qualification host remain pinned to `0.22.7`; accepting installation on a newer
Hermes release does not mean that release has been qualified.

The helper currently supports Linux only. The Hermes plugin accepts these
absolute paths:

| Environment variable | Purpose and default |
| --- | --- |
| `CETIRUN_MEMORY_ROOT` | Memory data directory. No required directory name or suffix; unset leaves Memory unbound. |
| `CETIRUN_MEMORY_ASSETS` | Installed asset directory. Unset disables plugin registration. |
| `CETIRUN_MEMORY_BINARY` | Helper executable; defaults to `$CETIRUN_MEMORY_ASSETS/bin/cetirun-memory`. Its digest must match the installed manifest. |
| `CETIRUN_MEMORY_CONTEXT` | Instruction file; defaults to `$HOME/.agents/AGENTS.md`. |

The managed platform still supplies `$HOME/.cetirun/memory` and
`/opt/cetirun-memory` for the data and assets. For a local installation, use a
normalized absolute data path with real directories, not symlinks, and keep the
assets outside that data directory. For example, from the repository root:

```bash
export CETIRUN_MEMORY_ROOT="$HOME/.local/share/cetirun-memory"
export CETIRUN_MEMORY_ASSETS="$HOME/.local/lib/cetirun-memory"
export CETIRUN_MEMORY_BINARY="$CETIRUN_MEMORY_ASSETS/bin/cetirun-memory"
export CETIRUN_MEMORY_CONTEXT="$CETIRUN_MEMORY_ASSETS/AGENTS.md"

make -C app/cetirun-memory-context build
mkdir -p "$CETIRUN_MEMORY_ASSETS" "$HOME/.hermes/plugins"
app/cetirun-memory-context/bin/cetirun-memory install-assets "$CETIRUN_MEMORY_ASSETS"
cp -R app/cetirun-chart/agents/hermes/plugins/cetirun-memory-context \
  "$HOME/.hermes/plugins/"
```

The build requires the repository's Go version and cached Go dependencies.
`install-assets` requires an existing target directory and refuses to overwrite
assets from a different build. For an update, install into a new asset directory
and update the configured paths together. A separately located helper can be
selected with `CETIRUN_MEMORY_BINARY`; use a binary built from the same source as
the installed assets. The plugin checks this at registration. Keep the helper and
assets unchanged while Hermes is running; local writable files do not provide
the managed image's read-only mount protection. Let the helper create the data
directory on its first permitted write, with mode `0700`. If the directory
already exists, ensure it is private; the helper does not change its mode.

Append the plugin and skill directory to the existing lists in
`~/.hermes/config.yaml`. Preserve the other entries. Replace `/home/example`
below with your actual home directory. Hermes also expands `~` and environment
variables in `skills.external_dirs`:

```yaml
plugins:
  enabled:
    - cetirun-memory-context
skills:
  external_dirs:
    - /home/example/.local/lib/cetirun-memory/skills
```

For persistent configuration, add the four variables to the Hermes profile's
`.env` file (`~/.hermes/.env` for the default profile), using absolute paths and
`NAME=value` entries. Hermes loads that file at startup and can reload it during
gateway turns. The Memory plugin fixes its paths and helper HOME at registration;
later environment changes do not switch an active binding. Use one set of Memory
paths per Hermes process, not separate stores selected by routed profiles in a
multiplexed process.
Restart the gateway and start a new private session after changing the paths;
exports in a CLI shell do not update a gateway that is already running. This
setup does not migrate existing data.

A local plugin installation does not apply the managed image's skill-loader
patch. Native skill precedence and snapshots still apply: a same-named personal
or project skill can shadow the external `cetirun-memory` skill. Avoid such
duplicates; installing this plugin alone does not reserve the skill name.

Memory is available to all host-admitted channels by default. Configured access
restrictions still apply, and native descendants inherit their parent's limits.
The standalone CLI and stdio MCP accept the same custom data root. Explicit
imports use the HOME containing a managed `.cetirun/memory` root; other data
layouts use the process's `HOME`. They reject the active Memory data directory
and credential paths, including credential directories inside nested homes.

## Validation and upgrades

Update the release, commit and checksum together, then check the new PM lock,
Webapp/TUI builders, native configuration and plugin contracts. Synchronize the
Hermes profile and Memory host pins. A CetiRun release change is separate and
must use `make set-version VERSION=X.Y.Z` when requested.

Upgrade each Hermes Agent to the matching agent chart and image when updating
the Operator. An Agent still pinned to an older Hermes profile is marked
`Failed` with `AgentConfigInvalid`; that preparation error does not replace its
existing workload or route. Portal Restart is unavailable until the Agent is
Ready again with the matching runtime. Other lifecycle or Agent Policy changes can
still stop a workload according to their normal rules.

The new runtime does not load packages from the old `lazy-packages` directory.
Install required optional dependencies through the current PM workflow; existing
files in that directory are retained. Memory playbooks qualified against the
old native version report `CompatibilityChanged` and require qualification for
the new version.

Run the repository's offline validation entry points:

```bash
python3 -B -m unittest scripts.tests.test_cetirun_image_dependencies scripts.tests.test_hermes_pm_runtime -v
make check
make docs-check
```

The image build runs `pm/verify.py` to check Python, Node/npm, Webapp/TUI assets,
time zones and SQLite WAL/FTS5. Unit tests cover environment selection, startup
configuration, authentication keys, routing and retained state. Memory and MCP
tests exercise the changed native adapter interfaces.

The focused browser storage test and existing native ingress test are described
in [DEVELOPMENT.md](../../../../DEVELOPMENT.md#agent-chart-and-python-helpers).

With a pristine copy of the pinned Hermes source, run the plugin boundary tests:

```bash
MEMORY_HERMES_SOURCE=/path/to/hermes-source python3 -B -m unittest scripts.tests.test_hermes_webapp_plugins -v
```

These tests execute the original and patched loader in Node with synthetic host
APIs, and check the native server surface policy without starting a server.
They need Node.js 24 or later, not a Hermes image or model endpoint. Without
`MEMORY_HERMES_SOURCE`, the native cases skip; the installer checks still run.
They use synthetic data. Report offline validation and live deployment results
separately; local checks do not establish public login or model access.
