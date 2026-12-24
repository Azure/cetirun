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
  for directory in .openclaw .openclaw/logs .openclaw/workspace .local/bin; do
    home_ensure_dir "$directory"
  done
  native_marker=$(home_path "$LEGACY_HOME_MARKER")
  user_file=$(home_path .openclaw/workspace/USER.md)
  # Resume first native initialization even when HOME has already been copied.
  if [ -f "$CETIRUN_CONFIG_DIR/user-md" ] && [ ! -f "$native_marker" ]; then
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
  if [ -e "$native_marker" ]; then
    marker=$(cat "$native_marker" 2>/dev/null) || marker=acpx-retired
    case "$marker" in *acpx-retired*) printf 'retired\n'; return ;; esac
  fi
  result=0
  missing_plugin_record find acpx || result=$?
  if [ "$result" -eq 3 ]; then printf 'retired\n'; else printf 'missing\n'; fi
}

# HOMEs of earlier images have install records for the plugins of these images.
# If the image no longer has such a plugin, OpenClaw tries to repair it at each
# start. Return 0 if the plugin $2 has no record or if its package is missing,
# and also remove the record if $1 is "remove". Return 3 if HOME has the package.
missing_plugin_record() {
  database=$(home_path .openclaw/state/openclaw.sqlite 2>/dev/null) || return 1
  [ -f "$database" ] || return 0
  result=0
  python3 -I - "$1" "$2" "$database" "$RUNTIME_HOME/.openclaw/npm/" "$TARGET_HOME/.openclaw/npm/" 2>/dev/null <<'PY' || result=$?
import os
import sqlite3
import sys

action, plugin, path, image_packages, home_packages = sys.argv[1:]
record = f"$.index.installRecords.{plugin}"
with sqlite3.connect(path) as database:
    row = database.execute(
        "SELECT json_extract(value_json, ?) FROM config_machine_state WHERE state_key = 'plugins.installedIndex'",
        (f"{record}.installPath",),
    ).fetchone()
    package = row[0] if row and row[0] else ""
    missing = package.startswith(image_packages) and not os.path.isdir(
        home_packages + package.removeprefix(image_packages))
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

# Print a line for each ACPX plugin that OpenClaw finds without an install
# record: through `plugins.load.paths` of the configuration $1, and in the
# extension directories of HOME and of the workspaces. If the record is not
# readable, the plugin can also be in the npm and git directories of OpenClaw.
find_own_acpx() {
  {
    jq -r '
      (.plugins.load.paths // [])[],
      (("~", .agents.defaults.workspace // "~/.openclaw/workspace", (.agents.list // [])[].workspace // empty)
        | "\(.)/.openclaw/extensions")
    ' "$1" 2>/dev/null || :
    printf '%s\n' "$TARGET_HOME"/.openclaw/npm/projects/*/node_modules/@openclaw/acpx "$TARGET_HOME"/.openclaw/git/*/repo
  } | while IFS= read -r path; do
    case "$path" in
      "$RUNTIME_HOME"/*) path=$TARGET_HOME${path#"$RUNTIME_HOME"} ;;
      /*) ;;
      *) path=$TARGET_HOME/${path#"~/"} ;;
    esac
    [ ! -f "$path" ] || path=${path%/*}
    for manifest in "$path/openclaw.plugin.json" "$path"/*/openclaw.plugin.json "$path"/.[!.]*/openclaw.plugin.json; do
      jq -r '.id | select(. == "acpx")' "$manifest" 2>/dev/null || :
    done
  done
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
  if [ -e "$dest" ]; then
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
  # Earlier charts enabled the ACPX plugin of the image. If HOME has no other
  # copy, continue without these settings. If the plugin is off, it stays off.
  home=$dest
  if [ "$acpx_state" = missing ] && [ -f "$dest" ] && [ -z "$(find_own_acpx "$dest")" ]; then
    home=$temp.home
    (umask 077 && jq '
      if .plugins.entries.acpx.enabled == false then .
      else del(.plugins.entries.acpx) | if .plugins.allow then .plugins.allow -= ["acpx"] else . end end
      | if (.acp | type) == "object" and (.acp.backend // "acpx") == "acpx" then del(.acp) else . end
    ' "$dest" > "$home" 2>/dev/null) ||
      { init_error "OpenClawConfigApplyFailed"; exit 1; }
  fi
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
      elif (.agents.list | type) == "array" then
        .agents.list |= map(del(.model))
      else . end
    | if ($source.gateway.auth.mode // "") == "trusted-proxy" then
        .gateway.auth = $source.gateway.auth
        | del(.gateway.remote.token)
      elif (.gateway.auth.mode // "") == "trusted-proxy" then .gateway |= del(.auth)
      else . end
    '
  if [ -f "$dest" ]; then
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
