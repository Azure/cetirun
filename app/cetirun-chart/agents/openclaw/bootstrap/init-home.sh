#!/bin/sh
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

set -e
if [ "${1:-}" = "--help" ]; then
  printf '%s\n' "Initialize an OpenClaw HOME using SOURCE_HOME, TARGET_HOME and CETIRUN_INIT_IMAGE."
  exit 0
fi
SOURCE_HOME=${SOURCE_HOME:-/home/vibe}
TARGET_HOME=${TARGET_HOME:-/home-data}
RUNTIME_HOME=${RUNTIME_HOME:-/home/vibe}
CETIRUN_CONFIG_DIR=${CETIRUN_CONFIG_DIR:-/etc/cetirun}
CETIRUN_BUILTIN_SKILL_SYNC=${CETIRUN_BUILTIN_SKILL_SYNC:-/usr/local/share/cetirun/builtin-skill-sync.sh}
AGENT_TMP=${AGENT_TMP:-/tmp/tmp}
LEGACY_HOME_MARKER=.openclaw/.initialized
. "$CETIRUN_CONFIG_DIR/init-home-common.sh"

agent_check_requirements() {
  for tool in jq ln readlink python3; do
    command -v "$tool" >/dev/null 2>&1 || { init_error "InitToolsMissing: $tool"; return 1; }
  done
  [ -f "$CETIRUN_CONFIG_DIR/openclaw.json" ] && [ -f "$CETIRUN_CONFIG_DIR/openclaw-plugins.py" ] || {
    init_error "OpenClawInputMissing"
    return 1
  }
  [ -f "$CETIRUN_BUILTIN_SKILL_SYNC" ] || {
    init_error "OpenClawInputMissing: builtin-skill-sync.sh"
    return 1
  }
  if [ "${CETIRUN_AI_GATEWAY:-false}" != true ]; then
    init_error "AIGatewayRequired"
    return 1
  fi
}

agent_prepare_home() {
  # The /tmp of doctor and the Agent. OpenClaw refuses temporary workspaces in
  # a shared directory without the sticky bit, such as an emptyDir volume. Only
  # the owner of a directory can set this bit, so they get their own directory.
  mkdir -p "$AGENT_TMP"
  chmod 1777 "$AGENT_TMP"
  for directory in .openclaw .openclaw/logs .openclaw/workspace .local/bin; do
    home_ensure_dir "$directory"
  done
  native_marker=$(home_path "$LEGACY_HOME_MARKER")
  user_file=$(home_path .openclaw/workspace/USER.md)
  # Resume first native initialization even when HOME has already been copied.
  if [ -f "$CETIRUN_CONFIG_DIR/user-md" ] && ! home_exists "$LEGACY_HOME_MARKER"; then
    if [ ! -e "$user_file" ] ||
      { [ -f "$SOURCE_HOME/.openclaw/workspace/USER.md" ] &&
        cmp -s "$user_file" "$SOURCE_HOME/.openclaw/workspace/USER.md"; }; then
      home_atomic_copy "$CETIRUN_CONFIG_DIR/user-md" .openclaw/workspace/USER.md 600
    fi
  fi
  acpx_state=$(find_acpx_state)
}

# Earlier images contained the ACPX plugin, so HOME can have its install record
# and its settings. The first complete start with a later image removes them and
# adds "acpx-retired" to the marker, also if the record is not readable. From then
# on, a record belongs to the owner, even if the plugin is missing because it was
# only installed in the previous Pod.
find_acpx_state() {
  for package in "$SOURCE_HOME"/.openclaw/npm/projects/*/node_modules/@openclaw/acpx; do
    [ ! -d "$package" ] || { printf 'in-image\n'; return; }
  done
  # Only a missing marker or one of an earlier version permits the removal. The
  # first version left it empty. The shell cannot tell a missing file from an I/O
  # error, so Python reads the marker.
  python3 -I - "$native_marker" 2>/dev/null <<'PY' || { printf 'retired\n'; return; }
import sys

try:
    with open(sys.argv[1]) as marker:
        sys.exit(marker.read() not in ("", "initialized-v1\n"))
except FileNotFoundError:
    pass
PY
  result=0
  missing_plugin_record find acpx || result=$?
  if [ "$result" -eq 3 ]; then printf 'retired\n'; else printf 'missing\n'; fi
}

# HOMEs of earlier images have install records for the plugins of these images.
# If the image no longer has such a plugin, OpenClaw tries to repair it at each
# start. Return 0 if the plugin $2 has no record or if its package is missing,
# and also remove the record if $1 is "remove". Return 3 if HOME has the package.
missing_plugin_record() {
  result=0
  database=$(home_path .openclaw/state/openclaw.sqlite 2>/dev/null) &&
    python3 -I - "$1" "$2" "$database" "$RUNTIME_HOME/.openclaw/npm/" "$TARGET_HOME/.openclaw/npm/" 2>/dev/null <<'PY' || result=$?
import os
import sqlite3
import sys

action, plugin, path, image_packages, home_packages = sys.argv[1:]
try:
    os.stat(path)
except FileNotFoundError:
    sys.exit(0)
record = f"$.index.installRecords.{plugin}"
with sqlite3.connect(path) as database:
    row = database.execute(
        "SELECT json_extract(value_json, ?) FROM config_machine_state WHERE state_key = 'plugins.installedIndex'",
        (f"{record}.installPath",),
    ).fetchone()
    package = row[0] if row and row[0] else ""
    missing = False
    if package.startswith(image_packages):
        try:
            os.stat(home_packages + package.removeprefix(image_packages))
        except (FileNotFoundError, NotADirectoryError):
            missing = True
    if missing and action == "remove":
        database.execute(
            "UPDATE config_machine_state SET value_json = json_remove(value_json, ?)"
            " WHERE state_key = 'plugins.installedIndex'",
            (record,),
        )
database.close()
sys.exit(0 if missing or not package else 3)
PY
  [ "$result" -eq 0 ] || [ "$result" -eq 3 ] ||
    printf '[agent-init] WARNING: OpenClaw plugin record cleanup failed\n' >&2
  return "$result"
}

# Succeed if HOME has no ACPX plugin that OpenClaw finds without an install
# record: through `plugins.load.paths` of the configuration $1, and in the
# extension directories of HOME and of the workspaces. If the record is not
# readable, the plugin can also be in the npm and git directories of OpenClaw.
# Fail if the search is not complete, for example after an I/O error, so that
# the settings of the owner stay.
no_own_acpx() {
  python3 -I - "$1" "$TARGET_HOME" "$RUNTIME_HOME" 2>/dev/null <<'PY'
import json
import os
import re
import sys

config, home, runtime_home = sys.argv[1:]


def in_volume(path):
    # Read the path as OpenClaw does. In this container, HOME has another path.
    path = path.strip().replace("${HOME}", "~").replace("${OPENCLAW_STATE_DIR}", "~/.openclaw")
    if "${" in path:
        sys.exit("Only the Agent container has the other variables.")
    for prefix in (runtime_home, "~"):
        if f"{path}/".startswith(f"{prefix}/"):
            return home + path[len(prefix):]
    return os.path.join(home, path)


def children(path):
    try:
        entries = list(os.scandir(path))
    except (FileNotFoundError, NotADirectoryError):
        return []
    # OpenClaw ignores these names. A link contains a path of the Agent container.
    return [in_volume(os.path.join(path, os.readlink(entry))) if entry.is_symlink() else entry.path
            for entry in entries if not re.search(r"\.bak$|\.backup-|\.disabled", entry.name, re.I)]


def is_acpx(plugin):
    try:
        # Do not wait for a writer if this is a FIFO.
        manifest = os.open(f"{plugin}/openclaw.plugin.json", os.O_RDONLY | os.O_NONBLOCK)
    except (FileNotFoundError, NotADirectoryError):
        return None
    with open(manifest, errors="replace") as file:
        # OpenClaw also accepts JSON5.
        return re.search(r"""\bid["']?\s*:\s*["']\s*acpx\s*["']""", file.read())


with open(config, encoding="utf-8-sig") as file:
    text = file.read()
if "$include" in text:
    sys.exit("The included files can also contain paths.")
config = json.loads(text)
agents = config.get("agents") or {}
workspaces = ["~", (agents.get("defaults") or {}).get("workspace") or "~/.openclaw/workspace"]
for agent in [*(agents.get("entries") or {}).values(), *(agents.get("list") or [])]:
    workspaces.append(agent.get("workspace"))
paths = [f"{in_volume(workspace)}/.openclaw/extensions" for workspace in workspaces if workspace]
paths += map(in_volume, ((config.get("plugins") or {}).get("load") or {}).get("paths") or [])
plugins = []
for path in paths:
    # A load path can be a plugin, a file of a plugin or a directory with plugins.
    plugins += [path, os.path.dirname(path), *children(path)]
npm = f"{home}/.openclaw/npm"
for project in [npm, *children(f"{npm}/projects")]:
    for package in children(f"{project}/node_modules"):
        plugins += children(package) if os.path.basename(package).startswith("@") else [package]
for source in children(f"{home}/.openclaw/git"):
    plugins += [f"{source}/repo", *children(f"{source}/repo")]
sys.exit(any(map(is_acpx, plugins)))
PY
}

agent_apply_config() (
  set -e
  dest=$(home_path .openclaw/openclaw.json)
  source=$CETIRUN_CONFIG_DIR/openclaw.json
  state=$(home_path .openclaw/.cetirun-plugins.json)
  pending=$(home_path .openclaw/.cetirun-plugins.pending)
  for record in "$state" "$pending"; do
    [ ! -e "$record" ] || [ -f "$record" ] || { init_error "OpenClawPluginStateInvalid"; exit 1; }
  done
  jq -e 'type == "object"' "$source" >/dev/null 2>&1 ||
    { init_error "OpenClawConfigInvalid"; exit 1; }
  if home_exists .openclaw/openclaw.json; then
    [ -f "$dest" ] && jq -e 'type == "object"' "$dest" >/dev/null 2>&1 ||
      { init_error "OpenClawConfigInvalid: preserving existing configuration"; exit 1; }
  fi
  temp=$(mktemp "${dest}.tmp.XXXXXX")
  trap 'rm -f "$temp" "$temp.home"' 0
  # Replace platform-owned model routing on every start. Personal settings
  # outside model/auth configuration remain in HOME. This also removes the
  # provider openai that earlier charts used for the AI Gateway.
  native_gateway=false
  if [ "${CETIRUN_NATIVE_SANDBOX:-false}" = true ]; then
    native_gateway=true
    jq -e '
      (.models.providers | keys) == ["cetirun"]
      and .auth == {"profiles": {}}
      and .models.providers.cetirun.apiKey == {"source": "env", "provider": "default", "id": "OPENAI_API_KEY"}
      and (.models.providers.cetirun.baseUrl | type == "string" and length > 0)
      and (.agents.defaults.model.primary as $primary | .agents.defaults.models | has($primary))
      and ((.agents.list // []) | length == 0)
    ' "$source" >/dev/null 2>&1 ||
      { init_error "OpenClawNativeModelConfigInvalid"; exit 1; }
  fi
  # Earlier charts enabled the ACPX plugin of the image. If there is no other
  # copy, continue without these settings. If the plugin or ACP is off, it stays
  # off. OpenClaw uses ACPX if the backend is empty, and ignores case and spaces.
  # Settings with an unexpected form stay.
  home=$dest
  if [ "$acpx_state" = missing ] && home_exists .openclaw/openclaw.json &&
    no_own_acpx "$dest" && no_own_acpx "$source"; then
    home=$temp.home
    (umask 077 && jq '
      . as $config | try (
        if .plugins.entries.acpx.enabled == false then .
        else del(.plugins.entries.acpx) | if .plugins.allow then .plugins.allow -= ["acpx"] else . end end
        | if (.acp | type) != "object" or (.acp.backend // "" | tostring | test("^\\s*(acpx)?\\s*$"; "i") | not) then .
          elif .acp.enabled == false then .acp = {"enabled": false}
          else del(.acp) end
      ) catch $config
    ' "$dest" > "$home" 2>/dev/null) ||
      { init_error "OpenClawConfigApplyFailed"; exit 1; }
  fi
  # The owner can select a model for one agent in OpenClaw, for sub-agents and
  # for compaction. It stays only while the Gateway offers it. With a model that
  # is not offered, each request fails, because OpenClaw has no fallback there.
  # The filter reads a name in the same order as OpenClaw: an alias in the models
  # of the agent, then provider/model, then the ID of a model. For the model of
  # the agent itself ($own), the full name of an offered model comes before an
  # alias, and the models of the agent can give an ID to another provider.
  # An empty list of fallbacks stays, because it disables the fallbacks. Agents
  # without a model for sub-agents share one. If not all of them can use all its
  # names, because their aliases differ, each agent gets a copy of what it can use.
  filter='
    . as $inputs
    | .[-1] as $source
    | reduce .[] as $item ({}; . * $item)
    | del(.channels.msteams, .plugins.entries.msteams, .plugins.installs.msteams)
    | reduce [["plugins", "allow"], ["plugins", "load", "paths"], ["skills", "load", "extraDirs"]][] as $path
        (. ; [$inputs[] | getpath($path) | select(. != null)] as $lists
          | if ($lists | length) == 0 then .
            elif all($lists[]; type == "array" and all(.[]; type == "string")) then
              (if $path == ["plugins", "allow"] then ($lists | reverse | add) else ($lists | add) end) as $entries
              | setpath($path; reduce $entries[] as $entry ([]; if index($entry) == null then . + [$entry] else . end))
            else error("invalid plugin or skills list") end)
    | if (.plugins.allow | type) == "array" then .plugins.allow |= map(select(. != "msteams")) else . end
    | if ($inputs | length) > 1 and ($inputs[0].meta.lastTouchedVersion | type) == "string" then
        .meta.lastTouchedVersion = $inputs[0].meta.lastTouchedVersion
      else . end
    | if $source.plugins.entries["cetirun-memory-context"].enabled != true then
        if (.plugins.entries | type) == "object" then .plugins.entries |= del(.["cetirun-memory-context"]) else . end
        | if (.plugins.allow | type) == "array" then .plugins.allow |= map(select(. != "cetirun-memory-context")) else . end
        | if (.plugins.load.paths | type) == "array" then .plugins.load.paths |= map(select(. != "/opt/cetirun-memory/adapters/openclaw")) else . end
        | if (.skills.load.extraDirs | type) == "array" and (($source.skills.load.extraDirs // []) | index("/home/vibe/.agents/skills") | not)
          then .skills.load.extraDirs |= map(select(. != "/home/vibe/.agents/skills")) else . end
      else . end
    | if $source.plugins.entries["cetirun-session-log"].enabled != true then
        if (.plugins.entries | type) == "object" then .plugins.entries |= del(.["cetirun-session-log"]) else . end
        | if (.plugins.allow | type) == "array" then .plugins.allow |= map(select(. != "cetirun-session-log")) else . end
        | if (.plugins.load.paths | type) == "array" then .plugins.load.paths |= map(select(. != "/usr/local/lib/cetirun/openclaw-plugins/cetirun-session-log")) else . end
      else . end
    | .agents.defaults.models = ($source.agents.defaults.models // {})
    | .models = ($source.models // {})
    | .auth = ($source.auth // {"profiles": {}})
    | .agents.defaults.model = $source.agents.defaults.model
    | .agents.defaults.modelPolicy = $source.agents.defaults.modelPolicy
    | .agents.defaults.utilityModel = $source.agents.defaults.utilityModel
    | if $native_gateway then
        .agents |= del(.list)
        | .gateway = ($source.gateway // {})
      else . end
    | ($source.agents.defaults.models // {}) as $offered
    | def name: strings | gsub("^\\s+|\\s+$"; "") | select(. != "") | sub("^cetirun/"; "cetirun/"; "i");
      def offered($models; $own): name as $name
        | [$models | objects | to_entries[] | {key: (.key | name), value}] as $entries
        | first(
            ($name | select($own and in($offered))),
            ($entries | reverse[] | .key as $key
              | select(.value | objects | .alias | name | ., ($key | sub("/.*"; "/")) + .
                  | ascii_downcase == ($name | ascii_downcase)) | $key),
            ($name | select(contains("/"))),
            ($entries[].key | select($own and sub("^[^/]*/"; "") == $name and (startswith("cetirun/") | not))),
            "cetirun/" + $name)
        | in($offered);
      def keep($models; $own):
        if type == "object" then
          .primary |= select(offered($models; $own))
          | (.fallbacks | arrays | select(. != [])) |= (map(select(offered($models; false))) | select(. != []))
          | select(. != {})
        else select(offered($models; $own)) end;
      def object: if type == "string" then {primary: .} else . // {} end;
      def agents: .agents | .list[]?, .entries[]? | objects;
      def inheriting: agents | select(.subagents | objects, nulls | .model | object | .primary == null);
      (.agents.defaults.compaction | objects | .model) |= keep(null; false)
      | agents |= (.models as $models
          | .model |= keep($models; true)
          | (.subagents | objects | .model) |= keep($models; false))
      | [.agents.defaults.subagents | objects | .model][0] as $shared
      | def inherited: .models as $models | [$shared | keep($models; false)];
        if [inheriting | inherited] | unique | length < 2 then
          (first(inheriting, agents, {}) | inherited) as $model
          | (.agents.defaults.subagents | objects | .model) |= $model[]
        else
          inheriting |= (((inherited[0] | object) + (.subagents.model | object)) as $model
            | if $model == {} then . else .subagents.model = $model end)
          | del(.agents.defaults.subagents.model)
        end
    | if ($source.gateway.auth.mode // "") == "trusted-proxy" then
        .gateway.auth = $source.gateway.auth
        | del(.gateway.remote.token)
      elif (.gateway.auth.mode // "") == "trusted-proxy" then .gateway |= del(.auth)
      else . end
    '
  if home_exists .openclaw/openclaw.json; then
    jq -s --argjson native_gateway "$native_gateway" "$filter" "$home" "$source" > "$temp" 2>/dev/null ||
      { init_error "OpenClawConfigApplyFailed"; exit 1; }
  else
    jq -s --argjson native_gateway "$native_gateway" "$filter" "$source" > "$temp" 2>/dev/null ||
      { init_error "OpenClawConfigApplyFailed"; exit 1; }
  fi
  record=$(python3 -I "$CETIRUN_CONFIG_DIR/openclaw-plugins.py" "$source" "$dest" "$temp" "$state" "$pending" "$home" 2>/dev/null) ||
    { init_error "OpenClawPluginApplyFailed: preserving existing configuration"; exit 1; }
  if [ -n "$record" ]; then home_write_marker .openclaw/.cetirun-plugins.pending "$record"; fi
  chmod 600 "$temp"
  mv -f "$temp" "$dest"
  if [ -n "$record" ]; then mv -f "$pending" "$state"; fi
  health_record=$(home_path .openclaw/logs/config-health.json)
  if [ -f "$health_record" ]; then rm -f "$health_record"; fi
  # Without the session log plugin, nothing that it wrote stays to be copied
  # after the logger is turned on again, and its read positions go too.
  if ! jq -e '.plugins.entries["cetirun-session-log"].enabled == true' "$source" >/dev/null 2>&1; then
    session_log=$(home_path .openclaw)/cetirun-session-log
    if [ -d "$session_log" ] && [ ! -L "$session_log" ]; then
      rm -rf "$session_log"
    elif [ -e "$session_log" ] || [ -L "$session_log" ]; then
      rm -f "$session_log"
    fi
  fi
)

prepare_plugin_link() {
  source=$SOURCE_HOME/.openclaw/npm
  parent=$(home_path .openclaw)
  dest=$parent/npm
  if [ -L "$source" ]; then
    link=$(readlink "$source")
    if [ -L "$dest" ]; then
      if [ "$(readlink "$dest")" != "$link" ]; then
        init_error "OpenClawPluginLinkChanged: explicit maintenance required"
        return 1
      fi
    elif [ -e "$dest" ]; then
      printf '[agent-init] preserving existing OpenClaw plugin directory\n' >&2
    else
      ln -s "$link" "$dest"
    fi
  fi
}

# Earlier images kept their plugins behind these links, where the owner could
# not install any. OpenClaw now includes the plugins, and creates both
# directories in HOME when the owner installs one. If the records of these
# plugins cannot be removed, the link stays, so that the next start tries again.
remove_earlier_plugin_links() {
  parent=$(home_path .openclaw)
  for name in npm extensions; do
    # An earlier image has both the link and its target. After an I/O error, only
    # one of them looks missing.
    if [ ! -L "$SOURCE_HOME/.openclaw/$name" ] && [ ! -e "/usr/local/share/openclaw-$name" ] &&
      [ "$(readlink "$parent/$name")" = "/usr/local/share/openclaw-$name" ]; then
      if [ "$name" = npm ]; then
        for plugin in brave discord feishu perplexity slack; do
          # 3: the owner has another copy of this plugin.
          missing_plugin_record remove "$plugin" || [ "$?" -eq 3 ] || continue 2
        done
      fi
      rm -f "$parent/$name"
    fi
  done
}

install_image_skills() (
  set -e
  source=$SOURCE_HOME/.openclaw/skills
  [ -d "$source" ] && [ ! -L "$source" ] || exit 0
  home_ensure_dir .openclaw/skills
  for entry in "$source"/*; do
    [ -d "$entry" ] && [ ! -L "$entry" ] || continue
    dest=$(home_path ".openclaw/skills/${entry##*/}")
    [ ! -e "$dest" ] || continue
    stage=$(mktemp -d "$TARGET_HOME/.openclaw/skills/.install.XXXXXX")
    trap 'rm -rf "$stage"' 0
    cp -a "$entry" "$stage/skill"
    mv "$stage/skill" "$dest"
    rm -rf "$stage"
  done
)

sync_managed_image_skills() {
  . "$CETIRUN_BUILTIN_SKILL_SYNC"
  cetirun_sync_builtin_skills \
    "$SOURCE_HOME/.openclaw/skills" \
    "$(home_path .openclaw/skills)"
}

setup_azdevops_git_credential() (
  set -e
  [ "${AZDEVOPS_GIT_CREDENTIAL_ENABLED:-false}" = true ] || exit 0
  helper=$(home_path .git-credential-azdevops.sh)
  config=$(home_path .gitconfig)
  temp=$(mktemp "${helper}.tmp.XXXXXX")
  trap 'rm -f "$temp"' 0
  cat > "$temp" <<'SCRIPT'
#!/bin/sh
echo "username=azuredevops"
echo "password=$(az account get-access-token --resource 499b84ac-1321-427f-aa17-267ca6975798 --query accessToken -o tsv)"
SCRIPT
  chmod 700 "$temp"
  mv -f "$temp" "$helper"
  # Installation does not perform login. Optional git settings remain best-effort.
  if ! git config --file "$config" credential.https://dev.azure.com.useHttpPath true; then
    printf '[agent-init] WARNING: Azure DevOps git useHttpPath configuration failed\n' >&2
  fi
  if ! git config --file "$config" credential.https://dev.azure.com.provider generic; then
    printf '[agent-init] WARNING: Azure DevOps git provider configuration failed\n' >&2
  fi
  if ! git config --file "$config" credential.https://dev.azure.com.helper "$RUNTIME_HOME/.git-credential-azdevops.sh"; then
    printf '[agent-init] WARNING: Azure DevOps git helper configuration failed\n' >&2
  fi
)

agent_prepare_integrations() {
  prepare_plugin_link
  remove_earlier_plugin_links
  sync_managed_image_skills
  install_image_skills
  setup_azdevops_git_credential
}

agent_verify() {
  config=$(home_path .openclaw/openclaw.json)
  jq -e 'type == "object"' "$config" >/dev/null 2>&1 ||
    { init_error "OpenClawConfigInvalid"; return 1; }
  # Do this last, so that the next start continues after an interruption.
  if [ "$acpx_state" = missing ]; then missing_plugin_record remove acpx || :; fi
  if [ "$acpx_state" = in-image ]; then
    home_write_marker "$LEGACY_HOME_MARKER" initialized-v1
  else
    home_write_marker "$LEGACY_HOME_MARKER" initialized-v1 acpx-retired
  fi
}

run_agent_init
