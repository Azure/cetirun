# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Run the actual init scripts against synthetic HOME/PVC directories only."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import pytest
import yaml


CHART = Path(__file__).resolve().parents[1]
IMAGE = "registry.example.com/agent@sha256:" + "a" * 64


@pytest.fixture(params=["openclaw", "hermes"])
def agent(request, tmp_path):
    return make_agent(request.param, tmp_path)


def make_agent(kind, tmp_path):
    source, target, config, secrets, binaries = [tmp_path / name for name in ("source", "pvc", "config", "secrets", "bin")]
    for directory in (source, target, config, secrets, binaries):
        directory.mkdir()
    (source / ".zshrc").write_text("image shell")
    (source / "dependency").write_text("image dependency")
    (source / "dependency").chmod(0o755)
    shutil.copy(CHART / "configs/init-home-common.sh", config)
    shutil.copytree(
        CHART / "skills/connected-services",
        source / f".{kind}/skills/connected-services",
        dirs_exist_ok=True,
    )
    command_log = tmp_path / "commands"
    for command in ("git", "curl", "az", "hermes"):
        stub = binaries / command
        stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "{command}" >> "$COMMAND_LOG"\nexit 1\n')
        stub.chmod(0o755)
    if kind == "openclaw":
        (source / ".openclaw/workspace").mkdir(parents=True)
        (source / ".openclaw/workspace/USER.md").write_text("image user")
        (config / "openclaw.json").write_text(json.dumps({
            "agents": {"defaults": {"model": {"primary": "test-model"}}},
        }))
        (config / "user-md").write_text("Example User")
        script = CHART / "agents/openclaw/bootstrap/init-home.sh"
        for helper in ("openclaw-models.py", "openclaw-plugins.py"):
            shutil.copy(script.with_name(helper), config)
        config_file = target / ".openclaw/openclaw.json"
    else:
        (config / "hermes-config.yaml").write_text(yaml.safe_dump(GATEWAY_CONFIG))
        (config / "hermes-soul.md").write_text("Example persona")
        (config / "hermes-user.md").write_text("Example User\n")
        (config / "hermes-team.md").write_text("Example Team")
        (secrets / "hermes.env").write_text("API_SERVER_KEY=sk-dummy\nOPENAI_API_KEY=sk-dummy-model\n")
        shutil.copy(CHART / "agents/hermes/bootstrap/hermes-apply-config.py", config)
        shutil.copy(CHART / "agents/hermes/compat/nfs_sqlite.py", config / "hermes-nfs-sqlite.py")
        script = CHART / "agents/hermes/bootstrap/hermes-init-home.sh"
        config_file = target / ".hermes/config.yaml"
    return {
        "kind": kind, "source": source, "target": target, "config": config,
        "secrets": secrets, "script": script, "config_file": config_file,
        "command_log": command_log, "binaries": binaries,
        "env": dict(
            os.environ,
            SOURCE_HOME=str(source), TARGET_HOME=str(target),
            CETIRUN_CONFIG_DIR=str(config), CETIRUN_SECRET_DIR=str(secrets),
            HERMES_PYTHON=sys.executable, CETIRUN_INIT_IMAGE=IMAGE,
            CETIRUN_AI_GATEWAY="true", CETIRUN_GATEWAY_KEY_ENV="CETIRUN_GATEWAY_API_KEY",
            CETIRUN_BUILTIN_SKILL_SYNC=str(CHART / "configs/builtin-skill-sync.sh"),
            AZDEVOPS_GIT_CREDENTIAL_ENABLED="false",
            COMMAND_LOG=str(command_log), PATH=str(binaries) + os.pathsep + os.environ["PATH"],
            AGENT_TMP=str(tmp_path / "scratch/tmp"),
        ),
    }


def run(agent):
    return subprocess.run(
        ["sh", str(agent["script"])], env=agent["env"],
        capture_output=True, text=True, timeout=15,
    )


def read_config(agent):
    return yaml.safe_load(agent["config_file"].read_text())


def native_marker(agent):
    return agent["target"] / f'.{agent["kind"]}/.initialized'


@pytest.mark.parametrize("agent", ["hermes"], indirect=True)
def test_hermes_context_preserves_personal_home_files(agent, tmp_path):
    view = tmp_path / "context-view"
    view.mkdir()
    agent["env"]["CETIRUN_CONTEXT_VIEW"] = str(view)
    personal = agent["source"] / ".agents/skills/personal"
    personal.mkdir(parents=True)
    (personal / "SKILL.md").write_text("personal skill")
    (agent["source"] / ".agents/AGENTS.md").write_text("personal instructions")

    result = run(agent)
    assert result.returncode == 0, result.stderr
    home_skill = agent["target"] / ".agents/skills/personal/SKILL.md"
    instructions = agent["target"] / ".agents/AGENTS.md"
    assert home_skill.read_text() == "personal skill"
    assert instructions.read_text() == "personal instructions"
    home_skill.write_text("updated personal skill")
    instructions.write_text("updated personal instructions")
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert home_skill.read_text() == "updated personal skill"
    assert instructions.read_text() == "updated personal instructions"
    assert not (view / "current/skills/personal").exists()


@pytest.mark.parametrize("unsafe", ["instructions-link", "instructions-directory", "skills-link", "skills-file"])
@pytest.mark.parametrize("agent", ["hermes"], indirect=True)
def test_hermes_context_rejects_unsafe_home_mount_targets(agent, tmp_path, unsafe):
    assert run(agent).returncode == 0
    view = tmp_path / "context-view"
    view.mkdir()
    agent["env"]["CETIRUN_CONTEXT_VIEW"] = str(view)
    personal = agent["target"] / ".agents"
    personal.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel"
    sentinel.write_text("retained")
    target = personal / ("AGENTS.md" if unsafe.startswith("instructions") else "skills")
    if unsafe.endswith("link"):
        target.symlink_to(sentinel if unsafe.startswith("instructions") else outside)
    elif unsafe.endswith("directory"):
        target.mkdir()
    else:
        target.write_text("retained")

    result = run(agent)
    assert result.returncode != 0
    assert sentinel.read_text() == "retained"
    assert not (view / "current").exists()


def test_native_first_start_and_repeat_preserve_user_files(agent):
    first = run(agent)
    assert first.returncode == 0, first.stderr
    assert native_marker(agent).is_file()
    assert (agent["target"] / ".cetirun-home-seeded").is_file()
    helper = agent["target"] / ".local/bin/copilot-auth"
    assert not helper.exists()
    skill_source = CHART / "skills/connected-services"
    skill_target = agent["target"] / f'.{agent["kind"]}/skills/connected-services'
    for path in skill_source.rglob("*"):
        if path.is_file():
            installed = skill_target / path.relative_to(skill_source)
            assert installed.read_bytes() == path.read_bytes()
    if agent["kind"] == "openclaw":
        user = agent["target"] / ".openclaw/workspace/USER.md"
        assert not (agent["target"] / ".acpx").exists()
    else:
        user = agent["target"] / ".hermes/memories/USER.md"
        assert "TEAM.md" in user.read_text()
    user.write_text("user edits")
    (agent["target"] / ".zshrc").unlink()
    (agent["source"] / "dependency").write_text("new dependency")
    current = read_config(agent)
    current["user_preference"] = "preserved"
    agent["config_file"].write_text(json.dumps(current))
    second = run(agent)
    assert second.returncode == 0, second.stderr
    assert user.read_text() == "user edits"
    assert not (agent["target"] / ".zshrc").exists()
    assert (agent["target"] / "dependency").read_text() == "image dependency"
    assert read_config(agent)["user_preference"] == "preserved"
    stages = ["seed_home_once", "agent_prepare_home", "agent_apply_config", "agent_prepare_integrations", "agent_verify", "complete"]
    offsets = [second.stderr.index("[agent-init] " + stage) for stage in stages]
    assert offsets == sorted(offsets)


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
def test_openclaw_gets_its_own_tmp_directory_with_the_sticky_bit(agent):
    directory = Path(agent["env"]["AGENT_TMP"])
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        assert directory.stat().st_mode & 0o1777 == 0o1777
        directory.chmod(0o755)


def test_corrupt_config_is_preserved_and_not_logged(agent):
    assert run(agent).returncode == 0
    corrupt = 'not-json-or-yaml: [secret-test-sentinel'
    agent["config_file"].write_text(corrupt)
    result = run(agent)
    assert result.returncode != 0
    assert agent["config_file"].read_text() == corrupt
    assert "secret-test-sentinel" not in result.stderr + result.stdout
    assert "[agent-init] complete" not in result.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="requires a non-root test process")
def test_short_error_in_home_does_not_repeat_the_first_initialization(agent):
    assert run(agent).returncode == 0
    directory = native_marker(agent).parent
    user_file = directory / ("workspace/USER.md" if agent["kind"] == "openclaw" else "SOUL.md")
    user_file.write_text("user edits")
    # HOME is not readable when the initializer looks for its marker, but
    # readable again before it writes a file.
    stubs = [
        fail_command(agent, "mkdir", 2, "*/.local/bin", f'chmod 000 "{directory}"'),
        fail_command(agent, "mktemp", 1, "*", f'chmod 700 "{directory}"'),
    ]
    stopped = run(agent)
    for stub in stubs:
        stub.unlink()
    directory.chmod(0o700)
    assert user_file.read_text() == "user edits"
    assert "HomeNotReadable" in stopped.stderr
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert user_file.read_text() == "user edits"


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
def test_openclaw_keeps_its_configuration_after_a_short_error_in_home(agent):
    assert run(agent).returncode == 0
    config = agent["config_file"]
    config.write_text(json.dumps({**read_config(agent), "user_preference": "preserved"}))
    # A link to itself gives an error, but not the one of a missing file. The
    # configuration is readable again before the initializer replaces it.
    readable = config.with_name("readable")
    stubs = [
        fail_command(agent, "jq", 3, agent["config"] / "openclaw.json",
                     f'mv "{config}" "{readable}"; ln -s "{config.name}" "{config}"'),
        fail_command(agent, "python3", 2, "*/openclaw-plugins.py", f'rm "{config}"; mv "{readable}" "{config}"'),
    ]
    assert run(agent).returncode != 0
    for stub in stubs:
        stub.unlink()
    readable.replace(config)
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert read_config(agent)["user_preference"] == "preserved"


@pytest.mark.parametrize("existing_home", [False, True])
def test_retired_teams_configuration_does_not_survive_initialization(agent, existing_home):
    if existing_home:
        assert run(agent).returncode == 0
        config_file = agent["config_file"]
    else:
        config_file = agent["source"] / f'.{agent["kind"]}' / agent["config_file"].name
        config_file.parent.mkdir(parents=True, exist_ok=True)
    if agent["kind"] == "openclaw":
        legacy = {
            "channels": {"msteams": {"enabled": True}, "telegram": {"enabled": False}},
            "plugins": {
                "allow": ["msteams", "home-plugin"],
                "entries": {"msteams": {"enabled": True}, "home-plugin": {"enabled": True}},
                "installs": {"msteams": {"source": "npm"}, "home-plugin": {"source": "path"}},
            },
            "user_preference": {"msteams": "unrelated user data"},
        }
        config_file.write_text(json.dumps(legacy))
    else:
        platforms = {"cetirun_teams": {"enabled": True}, "telegram": {"enabled": False}}
        # A YAML alias must not let retirement mutate an unrelated user field.
        legacy = {"platforms": platforms, "user_preference": platforms}
        config_file.write_text(yaml.safe_dump(legacy))
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        current = read_config(agent)
        assert current["user_preference"] == legacy["user_preference"]
        if agent["kind"] == "openclaw":
            assert current["channels"] == {"telegram": {"enabled": False}}
            assert current["plugins"]["entries"] == {"home-plugin": {"enabled": True}}
            assert current["plugins"]["allow"] == ["home-plugin"]
            assert current["plugins"]["installs"] == {"home-plugin": {"source": "path"}}
        else:
            assert current["platforms"] == {"telegram": {"enabled": False}}


ACPX_RECORD = {"source": "npm", "installPath": "/home/vibe/.openclaw/npm/projects/acpx/node_modules/@openclaw/acpx"}


def write_openclaw_install_records(agent, records):
    (agent["target"] / ".openclaw/state").mkdir(exist_ok=True)
    with sqlite3.connect(agent["target"] / ".openclaw/state/openclaw.sqlite") as database:
        database.execute("CREATE TABLE IF NOT EXISTS config_machine_state (state_key TEXT PRIMARY KEY, value_json TEXT) STRICT")
        database.executemany("INSERT OR REPLACE INTO config_machine_state VALUES (?, ?)", [
            ("plugins.installedIndex", json.dumps({"revision": 1, "index": {"installRecords": records, "plugins": []}})),
            ("auth.sharedStore", '{"location":"state-db"}'),
        ])
    database.close()


def openclaw_install_records(agent):
    with sqlite3.connect(agent["target"] / ".openclaw/state/openclaw.sqlite") as database:
        rows = dict(database.execute("SELECT * FROM config_machine_state"))
    database.close()
    assert rows["auth.sharedStore"] == '{"location":"state-db"}'
    return json.loads(rows["plugins.installedIndex"])["index"]["installRecords"]


def fail_to_replace(agent, name):
    stub = agent["binaries"] / "mv"
    real_mv = shutil.which("mv")
    stub.write_text(
        '#!/bin/sh\nfor arg in "$@"; do\n'
        f'case "$arg" in */.openclaw/{name}) exit 1;; esac\ndone\n'
        f'exec "{real_mv}" "$@"\n'
    )
    stub.chmod(0o755)
    return stub


def fail_command(agent, command, argument, pattern, action="exit 1"):
    """Let a command fail if its argument with this number matches the pattern."""
    stub = agent["binaries"] / command
    stub.write_text(
        f'#!/bin/sh\ncase "${argument}" in {pattern}) {action};; esac\n'
        f'exec "{shutil.which(command)}" "$@"\n'
    )
    stub.chmod(0o755)
    return stub


def write_openclaw_plugin(agent, directory, name):
    plugin = agent["target"] / ".openclaw" / directory
    plugin.mkdir(parents=True)
    (plugin / "openclaw.plugin.json").write_text(json.dumps({"id": name}))
    (plugin / "index.ts").touch()


def set_chart_plugins(agent, **enabled):
    source = agent["config"] / "openclaw.json"
    chart = json.loads(source.read_text())
    chart["plugins"] = {"allow": [name for name in enabled if enabled[name]],
                        "entries": {name: {"enabled": enabled[name]} for name in enabled}}
    source.write_text(json.dumps(chart))


def configure_retired_acpx(agent, managed=None, record=ACPX_RECORD):
    """Give HOME what the earlier images and charts stored for ACPX.

    `managed` is the version of the plugin record, if there is one.
    """
    set_chart_plugins(agent, github=True)
    assert run(agent).returncode == 0
    native_marker(agent).write_text("initialized-v1\n")
    config = read_config(agent)
    config["acp"] = {"enabled": True, "dispatch": {"enabled": True}, "backend": "acpx",
                     "defaultAgent": "claude", "allowedAgents": ["claude", "codex", "opencode"]}
    config["plugins"] = {
        "allow": ["github", "acpx", "home-plugin"],
        "load": {"paths": ["${OPENCLAW_STATE_DIR}/local-plugins", " ${HOME}/.openclaw/local-plugins/home-plugin/index.ts"]},
        "entries": {
            "acpx": {"enabled": True, "config": {"permissionMode": "approve-all", "timeoutSeconds": 120}},
            "home-plugin": {"enabled": True},
        },
    }
    agent["config_file"].write_text(json.dumps(config))
    write_openclaw_plugin(agent, "local-plugins/home-plugin", "home-plugin")
    if managed:
        entry = config["plugins"]["entries"]["acpx"] if managed == 1 else {"enabled": True}
        agent["config_file"].with_name(".cetirun-plugins.json").write_text(json.dumps({
            "version": managed, "allow": ["acpx", "github"],
            "entries": {"acpx": hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()},
            "configSHA256": "0" * 64, **({"disabled": [], "selector": None} if managed == 3 else {}),
        }))
    write_openclaw_install_records(agent, {"slack": {"source": "npm"}, **({"acpx": record} if record else {})})
    return config


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("managed", [None, 1, 3])
def test_retired_acpx_does_not_survive_initialization(agent, managed):
    configure_retired_acpx(agent, managed)
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        assert "WARNING" not in result.stderr
        current = read_config(agent)
        assert "acp" not in current
        assert sorted(current["plugins"]["allow"]) == ["github", "home-plugin"]
        assert current["plugins"]["entries"] == {"github": {"enabled": True}, "home-plugin": {"enabled": True}}
        assert openclaw_install_records(agent) == {"slack": {"source": "npm"}}
        assert "acpx" not in agent["config_file"].with_name(".cetirun-plugins.json").read_text()

    # Settings that the owner adds after the upgrade stay.
    current["acp"] = {"enabled": True, "backend": "acpx"}
    current["plugins"]["allow"].append("acpx")
    current["plugins"]["entries"]["acpx"] = {"enabled": True}
    agent["config_file"].write_text(json.dumps(current))
    assert run(agent).returncode == 0
    saved = read_config(agent)
    assert saved["acp"] == current["acp"]
    assert sorted(saved["plugins"]["allow"]) == ["acpx", "github", "home-plugin"]
    assert saved["plugins"]["entries"]["acpx"] == {"enabled": True}


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("database,backend", [(False, "acpx"), (True, "acpx"), (True, None), (True, ""), (True, " ACPX")])
def test_retired_acpx_without_an_install_record_does_not_survive_initialization(agent, database, backend):
    saved = configure_retired_acpx(agent, record=None)
    saved["acp"]["backend"] = backend
    # The file can start with a byte order mark.
    agent["config_file"].write_text("\ufeff" + json.dumps(saved))
    if not database:
        (agent["target"] / ".openclaw/state/openclaw.sqlite").unlink()
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert "WARNING" not in result.stderr
    current = read_config(agent)
    assert "acp" not in current
    assert "acpx" not in current["plugins"]["allow"] and "acpx" not in current["plugins"]["entries"]


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("failed", ["jq", "openclaw.json", ".cetirun-plugins.json", ".initialized"])
def test_interrupted_acpx_removal_continues_at_the_next_start(agent, failed):
    configure_retired_acpx(agent, managed=3)
    stub = fail_command(agent, "jq", 1, "*acpx*") if failed == "jq" else fail_to_replace(agent, failed)
    assert run(agent).returncode != 0
    assert ("acpx" in openclaw_install_records(agent)) is (failed != ".initialized")
    stub.unlink()
    assert run(agent).returncode == 0
    current = read_config(agent)
    assert "acp" not in current
    assert "acpx" not in current["plugins"]["allow"] and "acpx" not in current["plugins"]["entries"]
    assert "acpx" not in openclaw_install_records(agent)


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("managed", [None, 1, 3])
@pytest.mark.parametrize("package,record", [
    ("npm/projects/acpx/node_modules/@openclaw/acpx", ACPX_RECORD),
    (None, {"source": "path", "installPath": "/home/vibe/acpx"}),
], ids=["npm", "linked"])
def test_openclaw_keeps_an_acpx_package_in_home(agent, managed, package, record):
    saved = configure_retired_acpx(agent, managed, record)
    if package:
        (agent["target"] / ".openclaw" / package).mkdir(parents=True)
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        current = read_config(agent)
        assert current["acp"] == saved["acp"]
        assert sorted(current["plugins"]["allow"]) == ["acpx", "github", "home-plugin"]
        assert current["plugins"]["entries"]["acpx"] == saved["plugins"]["entries"]["acpx"]
        assert openclaw_install_records(agent).get("acpx") == record

    # Later, the owner installs another package. The next Pod does not have it.
    record = {**ACPX_RECORD, "installPath": ACPX_RECORD["installPath"].replace("projects/acpx", "projects/later")}
    write_openclaw_install_records(agent, {"acpx": record})
    assert run(agent).returncode == 0
    assert read_config(agent)["acp"] == saved["acp"]
    assert openclaw_install_records(agent) == {"acpx": record}


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("managed", [None, 1, 3])
@pytest.mark.parametrize("package,load_path,agents", [
    ("extensions/acpx", None, {}),
    ("extensions/.acpx", None, {}),
    ("workspace/.openclaw/extensions/acpx", None, {}),
    ("work/.openclaw/extensions/acpx", None, {"defaults": {"workspace": "/home/vibe/.openclaw/work"}}),
    ("work/.openclaw/extensions/acpx", None, {"entries": {"main": {}, "work": {"workspace": "~/.openclaw/work"}}}),
    ("work/.openclaw/extensions/acpx", None, {"list": [{"id": "main"}, {"id": "work", "workspace": "~/.openclaw/work"}]}),
    ("local-plugins/acpx", None, {}),
    ("own/fork", "/home/vibe/.openclaw/own/fork", {}),
    ("own/fork", "/home/vibe/.openclaw/own/fork/index.ts", {}),
    ("own/fork", ".openclaw/own", {}),
    ("own/fork", " ${HOME}/.openclaw/own", {}),
], ids=["extensions", "hidden", "default-workspace", "workspace", "agent-entries", "agent-list",
        "parent-directory", "directory", "file", "relative", "variable"])
def test_openclaw_keeps_an_acpx_plugin_without_an_install_record(agent, managed, package, load_path, agents):
    saved = configure_retired_acpx(agent, managed)
    if load_path:
        saved["plugins"]["load"]["paths"].append(load_path)
    saved["agents"].update(agents)
    agent["config_file"].write_text(json.dumps(saved))
    write_openclaw_plugin(agent, package, "acpx")
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        current = read_config(agent)
        assert current["acp"] == saved["acp"]
        assert sorted(current["plugins"]["allow"]) == ["acpx", "github", "home-plugin"]
        assert current["plugins"]["entries"]["acpx"] == saved["plugins"]["entries"]["acpx"]
        assert current["plugins"]["load"] == saved["plugins"]["load"]
        assert openclaw_install_records(agent) == {"slack": {"source": "npm"}}


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("directory,manifest,found", [
    ("acpx", '{"id": "acpx-tools", "name": "acpx \xe9"}', False),
    ("acpx", "{\n  // JSON5\n  id: ' acpx ',\n}\n", True),
    ("acpx.BAK", '{"id": "acpx"}', False),
    ("acpx.disabled", '{"id": "acpx"}', False),
    ("acpx.backup-1", '{"id": "acpx"}', False),
    ("link", '{"id": "acpx"}', True),
], ids=["other", "json5", "bak", "disabled", "backup", "link"])
def test_openclaw_initializer_searches_acpx_like_openclaw(agent, directory, manifest, found):
    saved = configure_retired_acpx(agent, managed=3)
    extensions = agent["target"] / ".openclaw/extensions"
    # The initializer does not wait for a writer of this file.
    (extensions / "fifo").mkdir(parents=True)
    os.mkfifo(extensions / "fifo/openclaw.plugin.json")
    plugin = agent["target"] / "own" if directory == "link" else extensions / directory
    plugin.mkdir()
    (plugin / "openclaw.plugin.json").write_bytes(manifest.encode("latin-1"))
    if directory == "link":
        # The initializer has HOME at another path than the Agent.
        (extensions / "acpx").symlink_to("/home/vibe/own")
    result = run(agent)
    assert result.returncode == 0, result.stderr
    current = read_config(agent)
    assert current.get("acp") == (saved["acp"] if found else None)
    assert ("acpx" in current["plugins"]["allow"]) is found
    assert current["plugins"]["entries"].get("acpx") == (saved["plugins"]["entries"]["acpx"] if found else None)


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("load", [{"paths": ["${OTHER_VARIABLE}/acpx"]}, {"$include": "./load.json"}], ids=["variable", "include"])
def test_openclaw_keeps_acpx_settings_if_a_path_is_not_known(agent, load):
    saved = configure_retired_acpx(agent, managed=3)
    saved["plugins"]["load"] = load
    agent["config_file"].write_text(json.dumps(saved))
    result = run(agent)
    assert result.returncode == 0, result.stderr
    current = read_config(agent)
    assert current["acp"] == saved["acp"]
    assert "acpx" in current["plugins"]["allow"]
    assert current["plugins"]["entries"]["acpx"] == saved["plugins"]["entries"]["acpx"]


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("selected", [False, True])
def test_openclaw_keeps_acpx_settings_if_the_new_chart_adds_the_load_path(agent, selected):
    saved = configure_retired_acpx(agent, managed=3)
    write_openclaw_plugin(agent, "own/acpx", "acpx")
    set_chart_plugins(agent, github=True, **({"acpx": True} if selected else {}))
    source = agent["config"] / "openclaw.json"
    chart = json.loads(source.read_text())
    chart["plugins"]["load"] = {"paths": ["~/.openclaw/own"]}
    source.write_text(json.dumps(chart))
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        current = read_config(agent)
        assert current["acp"] == saved["acp"]
        assert "acpx" in current["plugins"]["allow"]
        assert current["plugins"]["entries"]["acpx"] == saved["plugins"]["entries"]["acpx"]


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("package,failed", [
    ("extensions/acpx", "extensions"),
    ("extensions/acpx", "extensions/acpx/openclaw.plugin.json"),
    ("own/acpx", "own"),
    ("npm/projects/acpx/node_modules/@openclaw/acpx", "npm/projects/acpx"),
], ids=["directory", "manifest", "load-path", "record"])
def test_openclaw_keeps_acpx_settings_after_an_error_in_home(agent, package, failed):
    saved = configure_retired_acpx(agent, managed=3)
    saved["plugins"]["load"]["paths"].append("~/.openclaw/own/acpx/index.ts")
    agent["config_file"].write_text(json.dumps(saved))
    write_openclaw_plugin(agent, package, "acpx")
    # A link to itself gives an error, but not the one of a missing file.
    path = agent["target"] / ".openclaw" / failed
    path.rename(agent["target"] / "readable")
    path.symlink_to(path.name)
    assert run(agent).returncode == 0
    path.unlink()
    (agent["target"] / "readable").rename(path)
    for _ in range(2):
        current = read_config(agent)
        assert current["acp"] == saved["acp"]
        assert sorted(current["plugins"]["allow"]) == ["acpx", "github", "home-plugin"]
        assert current["plugins"]["entries"]["acpx"] == saved["plugins"]["entries"]["acpx"]
        if package.startswith("npm"):
            assert openclaw_install_records(agent)["acpx"] == ACPX_RECORD
        assert run(agent).returncode == 0


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("entries", [False, 0, "", []])
def test_openclaw_replaces_invalid_plugin_entries_of_an_earlier_home(agent, entries):
    saved = configure_retired_acpx(agent, managed=3)
    saved["plugins"]["entries"] = entries
    agent["config_file"].write_text(json.dumps(saved))
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert read_config(agent)["plugins"]["entries"] == {"github": {"enabled": True}}


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("earlier_home,failed", [
    (False, None), (True, None), (True, "find"), (True, "remove"), (True, "find|remove"),
])
@pytest.mark.parametrize("enabled", [False, True])
def test_openclaw_keeps_acpx_that_the_owner_installs_later(agent, earlier_home, failed, enabled):
    if earlier_home:
        configure_retired_acpx(agent, managed=3)
    else:
        set_chart_plugins(agent, github=True)
    stub = fail_command(agent, "python3", 3, failed) if failed else None
    result = run(agent)
    assert result.returncode == 0, result.stderr
    current = read_config(agent)
    assert "acp" not in current
    assert "acpx" not in current["plugins"]["allow"] and "acpx" not in current["plugins"]["entries"]
    if stub:
        assert "WARNING: OpenClaw plugin record cleanup failed" in result.stderr
        assert ("acpx" in openclaw_install_records(agent)) is ("remove" in failed)
        stub.unlink()

    # `npm` in HOME is a link into the container, so a new Pod has only the record of the package.
    write_openclaw_install_records(agent, {"acpx": ACPX_RECORD})
    saved = read_config(agent)
    saved["acp"] = {"enabled": True, "backend": "acpx"}
    saved["plugins"]["entries"]["acpx"] = {"enabled": enabled, "config": {"timeoutSeconds": 120}}
    if enabled:
        saved["plugins"]["allow"].append("acpx")
    agent["config_file"].write_text(json.dumps(saved))
    stub = fail_to_replace(agent, "openclaw.json")
    assert run(agent).returncode != 0
    stub.unlink()
    for marker_error in (False, True, False):
        if marker_error:
            # A path below the marker gives an error, but not the one of a missing file.
            stub = fail_command(agent, "python3", 3, "*/.openclaw/.initialized", 'set -- "$1" "$2" "$3/error"')
        result = run(agent)
        assert result.returncode == 0, result.stderr
        if marker_error:
            stub.unlink()
        current = read_config(agent)
        assert current["acp"] == saved["acp"]
        assert current["plugins"] == saved["plugins"]
        assert openclaw_install_records(agent) == {"acpx": ACPX_RECORD}


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("marker,removed", [
    (None, True), ("", True), ("initialized-v1\n", True), ("\0" * 15, False),
], ids=["missing", "first-version", "earlier-version", "damaged"])
def test_openclaw_removes_acpx_only_for_the_marker_of_an_earlier_version(agent, marker, removed):
    configure_retired_acpx(agent, managed=3)
    native_marker(agent).unlink()
    if marker is not None:
        native_marker(agent).write_text(marker)
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert ("acp" not in read_config(agent)) is removed
    assert ("acpx" not in openclaw_install_records(agent)) is removed
    assert native_marker(agent).read_text() == "initialized-v1\nacpx-retired\n"


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
def test_openclaw_keeps_acpx_until_the_image_no_longer_contains_it(agent, tmp_path):
    packages = tmp_path / "image-packages"
    (packages / "projects/acpx/node_modules/@openclaw/acpx").mkdir(parents=True)
    (agent["source"] / ".openclaw/npm").symlink_to(packages)
    saved = configure_retired_acpx(agent, managed=3)
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        current = read_config(agent)
        assert current["acp"] == saved["acp"]
        assert sorted(current["plugins"]["allow"]) == ["acpx", "github", "home-plugin"]
        assert current["plugins"]["entries"]["acpx"] == saved["plugins"]["entries"]["acpx"]
        assert openclaw_install_records(agent)["acpx"] == ACPX_RECORD

    shutil.rmtree(packages / "projects/acpx")
    assert run(agent).returncode == 0
    current = read_config(agent)
    assert "acp" not in current
    assert "acpx" not in current["plugins"]["allow"] and "acpx" not in current["plugins"]["entries"]
    assert "acpx" not in openclaw_install_records(agent)


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("record", [None, ACPX_RECORD], ids=["new-home", "earlier-home"])
@pytest.mark.parametrize("interrupted", [False, True])
def test_openclaw_withdraws_acpx_that_only_the_chart_enabled(agent, record, interrupted):
    set_chart_plugins(agent, github=True)
    assert run(agent).returncode == 0
    write_openclaw_plugin(agent, "extensions/acpx", "acpx")
    write_openclaw_install_records(agent, {"acpx": record} if record else {})
    set_chart_plugins(agent, github=True, acpx=True)
    if interrupted:
        stub = fail_to_replace(agent, ".cetirun-plugins.json")
        assert run(agent).returncode != 0
        stub.unlink()
    else:
        assert run(agent).returncode == 0
    plugins = read_config(agent)["plugins"]
    assert plugins["allow"] == ["github", "acpx"]
    assert plugins["entries"]["acpx"] == {"enabled": True}

    set_chart_plugins(agent, github=True)
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        plugins = read_config(agent)["plugins"]
        assert plugins["allow"] == ["github"]
        assert plugins["entries"]["acpx"] == {"enabled": False}


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("selection", ["switch", "allow"])
@pytest.mark.parametrize("interrupted", [False, True])
def test_openclaw_withdraws_acpx_but_keeps_its_options(agent, selection, interrupted):
    set_chart_plugins(agent, github=True)
    assert run(agent).returncode == 0
    write_openclaw_plugin(agent, "extensions/acpx", "acpx")
    source = agent["config"] / "openclaw.json"
    chart = json.loads(source.read_text())
    options = {"config": {"timeoutSeconds": 120}}
    for selected in (False, True, False):
        chart["plugins"]["allow"] = ["github", "acpx"] if selected and selection == "allow" else ["github"]
        chart["plugins"]["entries"]["acpx"] = {**options, "enabled": True} if selected and selection == "switch" else options
        source.write_text(json.dumps(chart))
        if interrupted:
            stub = fail_to_replace(agent, ".cetirun-plugins.json")
            run(agent)
            stub.unlink()
        for _ in range(2):
            result = run(agent)
            assert result.returncode == 0, result.stderr
            plugins = read_config(agent)["plugins"]
            assert ("acpx" in plugins["allow"]) is selected
            # Without `enabled: false`, OpenClaw enables a plugin that has options.
            assert plugins["entries"]["acpx"] == {**options, "enabled": selected}


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("options_first", [False, True])
def test_openclaw_withdraws_acpx_that_only_the_chart_allowed_but_keeps_options_of_the_owner(agent, options_first):
    set_chart_plugins(agent, github=True)
    assert run(agent).returncode == 0
    write_openclaw_plugin(agent, "extensions/acpx", "acpx")
    options = {"config": {"permissionMode": "approve-all"}}

    def allow_in_chart():
        source = agent["config"] / "openclaw.json"
        chart = json.loads(source.read_text())
        chart["plugins"]["allow"].append("acpx")
        source.write_text(json.dumps(chart))
        assert run(agent).returncode == 0
        plugins = read_config(agent)["plugins"]
        assert plugins["allow"] == ["github", "acpx"]
        assert plugins["entries"].get("acpx") == ({**options, "enabled": True} if options_first else None)

    if not options_first:
        allow_in_chart()
    saved = read_config(agent)
    saved["plugins"]["entries"]["acpx"] = options
    agent["config_file"].write_text(json.dumps(saved))
    if options_first:
        allow_in_chart()
    set_chart_plugins(agent, github=True)
    for _ in range(2):
        assert run(agent).returncode == 0
        plugins = read_config(agent)["plugins"]
        assert plugins["allow"] == ["github"]
        assert plugins["entries"]["acpx"] == {**options, "enabled": False}


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("managed", [1, 3])
def test_openclaw_withdraws_acpx_that_the_earlier_and_the_current_chart_enabled(agent, managed):
    saved = configure_retired_acpx(agent, managed)["plugins"]["entries"]["acpx"]
    write_openclaw_plugin(agent, "local-plugins/acpx", "acpx")
    for named in ({"acpx": True}, {}):
        set_chart_plugins(agent, github=True, **named)
        for _ in range(2):
            result = run(agent)
            assert result.returncode == 0, result.stderr
            plugins = read_config(agent)["plugins"]
            assert ("acpx" in plugins["allow"]) is bool(named)
            assert plugins["entries"]["acpx"] == {**saved, "enabled": bool(named)}


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("enabled", [False, True, None], ids=["disabled", "enabled", "only-allowed"])
@pytest.mark.parametrize("options", [{}, {"config": {"timeoutSeconds": 120}}], ids=["no-options", "options"])
def test_openclaw_chart_does_not_change_the_acpx_choice_of_the_owner(agent, enabled, options):
    set_chart_plugins(agent, github=True)
    assert run(agent).returncode == 0
    write_openclaw_plugin(agent, "extensions/acpx", "acpx")
    saved = read_config(agent)
    saved["plugins"]["allow"].append("acpx")
    if enabled is not None:
        saved["plugins"]["entries"]["acpx"] = {"enabled": enabled}
    agent["config_file"].write_text(json.dumps(saved))
    source = agent["config"] / "openclaw.json"
    chart = json.loads(source.read_text())
    for switch in ({}, {"enabled": True}, {}, {"enabled": True}, {}):
        chart["plugins"]["entries"]["acpx"] = {**options, **switch}
        source.write_text(json.dumps(chart))
        assert run(agent).returncode == 0
        plugins = read_config(agent)["plugins"]
        assert plugins["allow"] == ["github", "acpx"]
        assert plugins["entries"]["acpx"] == {**options, "enabled": enabled is not False}


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("managed", [None, 1, 3])
@pytest.mark.parametrize("enabled", [False, True])
def test_openclaw_chart_names_the_retired_acpx(agent, managed, enabled):
    configure_retired_acpx(agent, managed)
    set_chart_plugins(agent, github=True, acpx=enabled)
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        current = read_config(agent)
        assert "acp" not in current
        assert ("acpx" in current["plugins"]["allow"]) is enabled
        assert current["plugins"]["entries"]["acpx"] == {"enabled": enabled}
        assert "acpx" not in openclaw_install_records(agent)

    set_chart_plugins(agent, github=True)
    assert run(agent).returncode == 0
    current = read_config(agent)
    assert "acpx" not in current["plugins"]["allow"]
    assert current["plugins"]["entries"]["acpx"] == {"enabled": False}


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("managed", [None, 1, 3])
@pytest.mark.parametrize("named", [False, True], ids=["chart-names-it-later", "chart-names-it"])
def test_openclaw_keeps_an_opt_out_from_the_retired_acpx(agent, managed, named):
    saved = configure_retired_acpx(agent, managed)
    saved["acp"]["enabled"] = False
    saved["plugins"]["entries"]["acpx"]["enabled"] = False
    agent["config_file"].write_text(json.dumps(saved))
    if not named:
        assert run(agent).returncode == 0
    set_chart_plugins(agent, github=True, acpx=True)
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        current = read_config(agent)
        assert current["acp"] == {"enabled": False}
        assert current["plugins"]["entries"]["acpx"] == saved["plugins"]["entries"]["acpx"]
        assert "acpx" not in openclaw_install_records(agent)


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
def test_openclaw_keeps_another_acp_backend_and_acp_settings_of_the_chart(agent):
    saved = configure_retired_acpx(agent)
    saved["acp"]["backend"] = "home-backend"
    agent["config_file"].write_text(json.dumps(saved))
    assert run(agent).returncode == 0
    assert read_config(agent)["acp"] == saved["acp"]

    source = agent["config"] / "openclaw.json"
    chart = json.loads(source.read_text())
    chart["acp"] = {"enabled": True, "backend": "acpx"}
    chart["plugins"] = {"allow": ["acpx"], "entries": {"acpx": {"enabled": True}}}
    source.write_text(json.dumps(chart))
    for _ in range(2):
        assert run(agent).returncode == 0
        current = read_config(agent)
        assert current["acp"]["backend"] == "acpx"
        assert "acpx" in current["plugins"]["allow"]
        assert current["plugins"]["entries"]["acpx"]["enabled"] is True


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("package", [
    None, "npm/projects/acpx/node_modules/@openclaw/acpx", "npm/projects/fork/node_modules/@owner/fork",
    "npm/node_modules/fork", "git/git-acpx/repo",
])
def test_unreadable_openclaw_state_does_not_prevent_initialization(agent, package):
    saved = configure_retired_acpx(agent)
    link = agent["target"] / ".openclaw/npm"
    if package:
        write_openclaw_plugin(agent, package, "acpx")
    else:
        link.symlink_to("/usr/local/share/openclaw-npm")
    state = agent["target"] / ".openclaw/state/openclaw.sqlite"
    readable = state.read_bytes()
    state.write_text("secret-test-sentinel")
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert "WARNING: OpenClaw plugin record cleanup failed" in result.stderr
    assert "secret-test-sentinel" not in result.stderr + result.stdout
    assert state.read_text() == "secret-test-sentinel"
    assert link.is_symlink() is (package is None)
    current = read_config(agent)
    if package:
        assert current["acp"] == saved["acp"]
        assert current["plugins"]["entries"]["acpx"] == saved["plugins"]["entries"]["acpx"]
    else:
        assert "acp" not in current
        assert "acpx" not in current["plugins"]["allow"] and "acpx" not in current["plugins"]["entries"]
    # Only the first start removes something, because later the record can belong to the owner.
    state.write_bytes(readable)
    assert run(agent).returncode == 0
    assert read_config(agent) == current
    assert openclaw_install_records(agent)["acpx"] == ACPX_RECORD
    assert not link.is_symlink()


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
def test_openclaw_state_behind_a_link_gives_a_warning(agent):
    configure_retired_acpx(agent)
    state = agent["target"] / ".openclaw/state"
    state.rename(agent["target"] / "state")
    state.symlink_to("../state")
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        assert openclaw_install_records(agent)["acpx"] == ACPX_RECORD
    assert "WARNING" not in result.stderr
    (agent["target"] / ".openclaw/npm").symlink_to("/usr/local/share/openclaw-npm")
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert "WARNING: OpenClaw plugin record cleanup failed" in result.stderr


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
def test_openclaw_home_of_an_earlier_image_can_hold_plugins(agent):
    links = {name: f"/usr/local/share/openclaw-{name}" for name in ("npm", "extensions")}
    home = agent["target"] / ".openclaw"
    installed = "/home/vibe/.openclaw/npm/projects/{0}/node_modules/@openclaw/{0}"
    image_plugins = {name: {"source": "npm", "installPath": installed.format(name)}
                     for name in ("discord", "feishu", "perplexity", "slack")}
    # The owner linked another copy of Brave, and installed a plugin that the image does not have.
    own_plugins = {"brave": {"source": "path", "installPath": "/home/vibe/my-plugins/brave"},
                   "example": {"source": "npm", "installPath": installed.format("example")}}
    records = {**image_plugins, **own_plugins}
    for name, link in links.items():
        (agent["source"] / ".openclaw" / name).symlink_to(link)
    assert run(agent).returncode == 0
    write_openclaw_install_records(agent, records)
    assert run(agent).returncode == 0
    assert {name: os.readlink(home / name) for name in links} == links
    assert openclaw_install_records(agent) == records

    for name in links:
        (agent["source"] / ".openclaw" / name).unlink()
    # After an error, the next start removes the other records.
    stub = fail_command(agent, "python3", 4, "feishu")
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert "WARNING: OpenClaw plugin record cleanup failed" in result.stderr
    assert "feishu" in openclaw_install_records(agent)
    stub.unlink()
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        assert "WARNING" not in result.stderr
        assert not any(os.path.lexists(home / name) for name in links)
        assert openclaw_install_records(agent) == own_plugins

    # From now on, both directories and all records belong to the owner.
    (home / "npm/projects/example").mkdir(parents=True)
    (home / "extensions").symlink_to(agent["target"] / "my-plugins")
    with sqlite3.connect(home / "state/openclaw.sqlite") as database:
        database.execute("UPDATE config_machine_state SET value_json = ? WHERE state_key = 'plugins.installedIndex'",
                         (json.dumps({"index": {"installRecords": records}}),))
    database.close()
    assert run(agent).returncode == 0
    assert (home / "npm/projects/example").is_dir()
    assert os.readlink(home / "extensions") == str(agent["target"] / "my-plugins")
    assert openclaw_install_records(agent) == records


def test_openclaw_disabling_memory_removes_only_platform_plugin_config(agent):
    if agent["kind"] != "openclaw":
        return
    source = agent["config"] / "openclaw.json"
    config = json.loads(source.read_text())
    config["plugins"] = {
        "allow": ["cetirun-memory-context", "fixture-plugin"],
        "load": {"paths": ["/opt/cetirun-memory/adapters/openclaw", "/fixture/plugin"]},
        "entries": {"cetirun-memory-context": {"enabled": True}, "fixture-plugin": {"enabled": True}},
    }
    config["skills"] = {"load": {"extraDirs": ["/home/vibe/.agents/skills", "/fixture/skills"]}}
    source.write_text(json.dumps(config))
    assert run(agent).returncode == 0
    del config["plugins"]
    del config["skills"]
    source.write_text(json.dumps(config))
    disabled = run(agent)
    assert disabled.returncode == 0, disabled.stderr
    saved = read_config(agent)
    assert saved["plugins"]["allow"] == ["fixture-plugin"]
    assert saved["plugins"]["load"]["paths"] == ["/fixture/plugin"]
    assert saved["plugins"]["entries"] == {"fixture-plugin": {"enabled": True}}
    assert saved["skills"]["load"]["extraDirs"] == ["/fixture/skills"]
    assert run(agent).returncode == 0
    assert read_config(agent) == saved


def native_gateway_fixture():
    helpers = CHART.parents[1] / "scripts/tests/test_native_gateway_chart.py"
    spec = importlib.util.spec_from_file_location("native_gateway_chart_fixture", helpers)
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    return fixture


@pytest.fixture
def standalone_openclaw(tmp_path):
    if shutil.which("helm") is None:
        pytest.skip("requires Helm")
    agent = make_agent("openclaw", tmp_path)
    fixture = native_gateway_fixture()
    values = fixture.native_values()
    values.pop("sandboxWorkload")
    values["sidecarScope"]["enabled"] = True

    def start():
        data = fixture.object_of_kind(fixture.render(CHART, values), "ConfigMap")["data"]
        for name in ("openclaw.json", "openclaw-plugins.py", "init-home.sh"):
            (agent["config"] / name).write_text(data[name])
        agent["script"] = agent["config"] / "init-home.sh"
        result = run(agent)
        assert result.returncode == 0, result.stderr
        return read_config(agent)["plugins"]

    return agent, values, start


@pytest.mark.parametrize("provider", ["brave", "perplexity"])
def test_openclaw_web_search_survives_secret_switch_and_reselection(standalone_openclaw, provider):
    _, values, start = standalone_openclaw
    secrets = values["secrets"]
    existing = secrets.pop("existingSecret")
    secrets.update(openclawGatewayToken="lint-token")
    secrets[provider + "ApiKey"] = "sk-dummy"
    config = values["openclaw"]["config"]

    assert start()["entries"][provider]["enabled"] is True
    del secrets[provider + "ApiKey"], secrets["openclawGatewayToken"]
    secrets["existingSecret"] = existing
    config["tools"] = {"web": {"search": {"provider": provider}}}
    selected = start()
    assert selected["allow"].count(provider) == 1
    assert selected["entries"][provider]["enabled"] is True
    assert start() == selected

    for selector in ("tools", "plugins"):
        config.pop("tools", None)
        config.pop("plugins", None)
        removed = start()
        assert provider not in removed["allow"]
        assert removed["entries"][provider]["enabled"] is False
        if selector == "tools":
            config["tools"] = {"web": {"search": {"provider": provider}}}
        else:
            config["plugins"] = {"allow": [provider]}
        restored = start()
        assert restored["allow"].count(provider) == 1
        assert restored["entries"][provider]["enabled"] is True


@pytest.mark.parametrize("provider,fallback", [("brave", "perplexity"), ("perplexity", "brave")])
def test_openclaw_withdraws_only_the_chart_search_selector(standalone_openclaw, provider, fallback):
    agent, values, start = standalone_openclaw
    config = values["openclaw"]["config"]
    config["plugins"] = {"entries": {fallback: {"config": {"webSearch": {"apiKey": "sk-dummy"}}}}}
    assert start()["entries"][fallback]["enabled"] is True
    search = {"provider": provider, "maxResults": 3}
    config["tools"] = {"web": {"search": search}}
    assert start()["entries"][provider]["enabled"] is True
    del search["provider"]

    retired = start()
    assert read_config(agent)["tools"]["web"]["search"] == {"maxResults": 3}
    assert provider not in retired["allow"]
    assert retired["entries"][provider]["enabled"] is False
    assert retired["allow"].count(fallback) == 1
    assert retired["entries"][fallback]["enabled"] is True
    assert start() == retired


def test_openclaw_search_selector_preserves_owner_choices_and_replacements(standalone_openclaw):
    agent, values, start = standalone_openclaw
    start()
    saved = read_config(agent)
    saved["tools"]["web"] = {"search": {"provider": "perplexity"}}
    agent["config_file"].write_text(json.dumps(saved))
    config = values["openclaw"]["config"]
    for provider in ("perplexity", "brave"):
        config["tools"] = {"web": {"search": {"provider": provider}}}
        start()
        assert read_config(agent)["tools"]["web"]["search"]["provider"] == provider
    del config["tools"]
    for _ in range(2):
        plugins = start()
        assert read_config(agent)["tools"]["web"]["search"]["provider"] == "perplexity"
        assert plugins["entries"]["perplexity"]["enabled"] is True
        assert "perplexity" in plugins["allow"]

    config["tools"] = {"web": {"search": {"provider": "brave"}}}
    start()
    saved = read_config(agent)
    saved["tools"]["web"]["search"] = {"provider": "gemini", "enabled": False}
    agent["config_file"].write_text(json.dumps(saved))
    del config["tools"]
    start()
    assert read_config(agent)["tools"]["web"]["search"] == {"provider": "gemini", "enabled": False}


@pytest.mark.parametrize("provider", ["brave", "perplexity"])
@pytest.mark.parametrize("restore", [False, True])
def test_openclaw_home_provider_after_chart_withdrawal(standalone_openclaw, provider, restore):
    agent, values, start = standalone_openclaw
    config = values["openclaw"]["config"]
    config["tools"] = {"web": {"search": {"provider": provider}}}
    assert start()["entries"][provider]["enabled"] is True
    del config["tools"]
    assert start()["entries"][provider]["enabled"] is False
    saved = read_config(agent)
    search = saved["tools"]["web"]["search"]
    assert "provider" not in search
    search["provider"] = provider
    agent["config_file"].write_text(json.dumps(saved))

    if restore:
        other = "brave" if provider == "perplexity" else "perplexity"
        config["tools"] = {"web": {"search": {"provider": other}}}
        start()
        del config["tools"]
        config["plugins"] = {"deny": [provider]}
        denied = start()
        assert read_config(agent)["tools"]["web"]["search"]["provider"] == provider
        assert provider not in denied["allow"]
        assert denied["entries"][provider]["enabled"] is False
        config["plugins"]["deny"] = []

    enabled = start()
    assert enabled["entries"][provider]["enabled"] is True
    assert enabled["allow"].count(provider) == 1
    assert start() == enabled
    saved = read_config(agent)
    saved["plugins"]["entries"][provider]["enabled"] = False
    agent["config_file"].write_text(json.dumps(saved))
    assert start()["entries"][provider]["enabled"] is False


@pytest.mark.parametrize("provider", ["brave", "perplexity"])
def test_openclaw_replaces_a_retained_chart_key_after_a_keyless_start(standalone_openclaw, provider):
    agent, values, start = standalone_openclaw
    config = values["openclaw"]["config"]
    config["plugins"] = {"entries": {provider: {"config": {"webSearch": {"apiKey": "sk-dummy"}}}}}
    assert start()["entries"][provider]["enabled"] is True
    del config["plugins"]
    assert start()["entries"][provider]["enabled"] is False
    saved = read_config(agent)
    del saved["plugins"]["entries"][provider]["config"]["webSearch"]["apiKey"]
    agent["config_file"].write_text(json.dumps(saved))
    assert start()["entries"][provider]["enabled"] is False
    saved = read_config(agent)
    saved["plugins"]["entries"][provider]["config"]["webSearch"]["apiKey"] = "sk-dummy-home"
    agent["config_file"].write_text(json.dumps(saved))
    restored = start()
    assert restored["entries"][provider]["enabled"] is True
    assert restored["allow"].count(provider) == 1
    assert start() == restored


@pytest.mark.parametrize("provider", ["brave", "perplexity"])
@pytest.mark.parametrize("deny_first", [False, True])
def test_openclaw_owner_can_add_a_search_key_after_chart_withdrawal(standalone_openclaw, provider, deny_first):
    agent, values, start = standalone_openclaw
    secrets = values["secrets"]
    del secrets["existingSecret"]
    secrets["openclawGatewayToken"] = "lint-token"
    secrets[provider + "ApiKey"] = "sk-dummy"
    assert start()["entries"][provider]["enabled"] is True
    del secrets[provider + "ApiKey"]
    assert start()["entries"][provider]["enabled"] is False
    saved = read_config(agent)
    saved["plugins"]["entries"][provider]["config"] = {"webSearch": {"apiKey": "sk-dummy-home"}}
    agent["config_file"].write_text(json.dumps(saved))

    if deny_first:
        plugins = values["openclaw"]["config"]["plugins"] = {"deny": [provider]}
        denied = start()
        assert denied["entries"][provider]["enabled"] is False
        assert provider not in denied["allow"]
        plugins["deny"] = []
    restored = start()
    assert restored["entries"][provider]["enabled"] is True
    assert restored["allow"].count(provider) == 1
    assert start() == restored
    saved = read_config(agent)
    saved["plugins"]["entries"][provider]["enabled"] = False
    agent["config_file"].write_text(json.dumps(saved))
    assert start()["entries"][provider]["enabled"] is False


@pytest.mark.parametrize("provider", ["brave", "perplexity"])
@pytest.mark.parametrize("denied_on_merge", [True, False])
@pytest.mark.parametrize("same_key", [False, True])
def test_openclaw_only_a_surviving_home_key_reactivates_search(
        standalone_openclaw, provider, denied_on_merge, same_key):
    agent, values, start = standalone_openclaw
    config = values["openclaw"]["config"]
    config["tools"] = {"web": {"search": {"provider": provider}}}
    assert start()["entries"][provider]["enabled"] is True
    del config["tools"]
    assert start()["entries"][provider]["enabled"] is False

    saved = read_config(agent)
    saved["plugins"]["entries"][provider]["config"] = {"webSearch": {"apiKey": "sk-dummy-home"}}
    agent["config_file"].write_text(json.dumps(saved))
    plugins = config["plugins"] = {"deny": [provider]}
    assert start()["entries"][provider]["enabled"] is False

    key = "sk-dummy-home" if same_key else "sk-dummy-chart"
    plugins["entries"] = {provider: {"config": {"webSearch": {"apiKey": key}}}}
    plugins["deny"] = [provider] if denied_on_merge else []
    merged = start()
    assert merged["entries"][provider]["enabled"] is not denied_on_merge
    assert merged["entries"][provider]["config"]["webSearch"]["apiKey"] == key

    del plugins["entries"]
    plugins["deny"] = []
    after = start()
    assert after["entries"][provider]["enabled"] is same_key
    assert after["allow"].count(provider) == int(same_key)
    assert start() == after


def test_openclaw_settings_edit_does_not_turn_chart_disable_into_owner_opt_out(standalone_openclaw):
    agent, values, start = standalone_openclaw
    secrets = values["secrets"]
    del secrets["existingSecret"]
    secrets.update(openclawGatewayToken="lint-token", braveApiKey="sk-dummy")
    assert start()["entries"]["brave"]["enabled"] is True
    del secrets["braveApiKey"]
    assert start()["entries"]["brave"]["enabled"] is False
    saved = read_config(agent)
    saved["plugins"]["entries"]["brave"]["config"] = {"webSearch": {"mode": "llm-context"}}
    agent["config_file"].write_text(json.dumps(saved))

    secrets["braveApiKey"] = "sk-dummy"
    restored = start()
    assert restored["entries"]["brave"] == {"enabled": True, "config": {"webSearch": {"mode": "llm-context"}}}
    assert restored["allow"].count("brave") == 1
    assert start() == restored
    del secrets["braveApiKey"]
    assert start()["entries"]["brave"]["enabled"] is False


@pytest.mark.parametrize("owner_enabled", [None, True, False])
def test_openclaw_chart_toggle_over_a_personal_entry(standalone_openclaw, owner_enabled):
    agent, values, start = standalone_openclaw
    start()
    saved = read_config(agent)
    entry = {"config": {"webSearch": {"apiKey": "sk-dummy"}}}
    if owner_enabled is not None:
        entry["enabled"] = owner_enabled
    saved["plugins"]["entries"]["brave"] = entry
    agent["config_file"].write_text(json.dumps(saved))
    plugins = values["openclaw"]["config"]["plugins"] = {"entries": {"brave": {"enabled": False}}}
    assert start()["entries"]["brave"]["enabled"] is False
    plugins["entries"]["brave"]["enabled"] = True
    restored = start()
    assert restored["entries"]["brave"]["enabled"] is (owner_enabled is not False)
    assert restored["entries"]["brave"]["config"] == entry["config"]
    assert start() == restored
    del plugins["entries"]["brave"]
    assert start()["entries"]["brave"]["enabled"] is (owner_enabled is not False)


@pytest.mark.parametrize("name", ["telegram", "brave", "perplexity"])
def test_openclaw_native_channel_or_web_config_selects_plugin(standalone_openclaw, name):
    agent, values, start = standalone_openclaw
    config = values["openclaw"]["config"]
    secrets = values["secrets"]
    del secrets["existingSecret"]
    secrets["openclawGatewayToken"] = "lint-token"
    if name == "telegram":
        key, value = "telegramTokenFile", "/example/telegram"
        field, native = "channels", {"telegram": {"enabled": True, "tokenFile": value}}
    else:
        key, value = name + "ApiKey", "sk-dummy"
        field, native = "plugins", {"entries": {name: {"config": {"webSearch": {"apiKey": value}}}}}
    secrets[key] = value
    assert start()["entries"][name]["enabled"] is True
    del secrets[key]
    config[field] = native
    switched = start()
    assert switched["entries"][name]["enabled"] is True
    assert switched["allow"].count(name) == 1
    assert start() == switched
    if name != "telegram":
        state = agent["config_file"].with_name(".cetirun-plugins.json")
        ownership = json.loads(state.read_text())["entries"]
        native["entries"][name]["config"]["webSearch"]["apiKey"] = "sk-dummy-rotated"
        switched = start()
        assert switched["entries"][name]["config"]["webSearch"]["apiKey"] == "sk-dummy-rotated"
        assert json.loads(state.read_text())["entries"] == ownership

    del config[field]
    retired = start()
    assert name not in retired["allow"]
    assert retired["entries"][name]["enabled"] is False
    assert start() == retired
    config[field] = native
    assert start() == switched
    config.setdefault("plugins", {})["deny"] = [name]
    denied = start()
    assert name not in denied["allow"]
    assert denied["entries"][name]["enabled"] is False
    config["plugins"]["deny"] = []
    if name == "telegram":
        native[name]["enabled"] = False
    else:
        native["entries"][name]["enabled"] = False
    disabled = start()
    assert name not in disabled["allow"]
    assert disabled["entries"][name]["enabled"] is False


@pytest.mark.parametrize("doctor_enabled", [False, True])
@pytest.mark.parametrize("name,chart,home", [
    ("telegram", {"telegramBotToken": "example-bot"}, {"botToken": "example-home"}),
    ("slack", {"slackBotToken": "example-bot", "slackAppToken": "example-app"},
     {"botToken": "example-home", "appToken": "example-home-app"}),
    ("discord", {"discordBotToken": "example-bot"}, {"token": "example-home"}),
    ("feishu", {"feishuAppId": "example-id", "feishuAppSecret": "example-secret"},
     {"appId": "example-home", "appSecret": "example-home-secret"}),
])
def test_openclaw_owner_enables_channel_after_chart_withdrawal(
        standalone_openclaw, name, chart, home, doctor_enabled):
    agent, values, start = standalone_openclaw
    secrets = values["secrets"]
    del secrets["existingSecret"]
    secrets.update(openclawGatewayToken="lint-token", **chart)
    assert start()["entries"][name]["enabled"] is True
    if doctor_enabled:
        # Doctor can enable a channel from the environment without copying its credentials.
        saved = read_config(agent)
        saved.setdefault("channels", {}).setdefault(name, {})["enabled"] = True
        agent["config_file"].write_text(json.dumps(saved))
    for key in chart:
        del secrets[key]
    retired = start()
    assert name not in retired["allow"]
    assert retired["entries"][name]["enabled"] is False
    assert start() == retired

    saved = read_config(agent)
    saved.setdefault("channels", {}).setdefault(name, {}).update(enabled=True, **home)
    agent["config_file"].write_text(json.dumps(saved))
    restored = start()
    assert restored["entries"][name]["enabled"] is True
    assert restored["allow"].count(name) == 1
    assert read_config(agent)["channels"][name] == saved["channels"][name]
    assert start() == restored

    saved = read_config(agent)
    saved["plugins"]["entries"][name]["enabled"] = False
    agent["config_file"].write_text(json.dumps(saved))
    assert start()["entries"][name]["enabled"] is False


@pytest.mark.parametrize("name,home", [
    ("telegram", {"botToken": "example-home"}),
    ("slack", {"botToken": "example-home", "appToken": "example-home-app"}),
    ("discord", {"token": "example-home"}),
    ("feishu", {"appId": "example-home", "appSecret": "example-home-secret"}),
])
def test_openclaw_chart_toggle_keeps_a_pending_home_channel(standalone_openclaw, name, home):
    agent, values, start = standalone_openclaw
    config = values["openclaw"]["config"]
    config["channels"] = {name: {"enabled": True}}
    assert start()["entries"][name]["enabled"] is True
    del config["channels"]
    assert start()["entries"][name]["enabled"] is False

    saved = read_config(agent)
    saved["channels"][name].update(home)
    agent["config_file"].write_text(json.dumps(saved))
    config["plugins"] = {"deny": [name]}
    assert start()["entries"][name]["enabled"] is False
    config["channels"] = {name: {"enabled": False}}
    toggled = start()
    assert name not in toggled["allow"]
    assert toggled["entries"][name]["enabled"] is False
    assert start() == toggled
    config["channels"][name]["enabled"] = True
    config["plugins"]["deny"] = []
    assert start()["entries"][name]["enabled"] is True
    del config["channels"]
    retained = start()
    assert retained["allow"].count(name) == 1
    assert retained["entries"][name]["enabled"] is True
    assert start() == retained


HOME_TOKEN = {"botToken": "example-home"}


@pytest.mark.parametrize("choice,before,during,after,kept", [
    ({"enabled": True, **HOME_TOKEN}, {}, {}, {}, True),
    ({"enabled": True, **HOME_TOKEN}, {"enabled": False}, {}, {}, False),
    ({"enabled": True, **HOME_TOKEN}, {"botToken": None}, {}, {}, False),
    ({"enabled": True, **HOME_TOKEN}, {}, {"botToken": None}, {}, False),
    ({"enabled": True, **HOME_TOKEN}, {}, {}, {"botToken": None}, False),
    ({"enabled": True, **HOME_TOKEN}, {}, {}, {"enabled": False}, False),
    ({"enabled": True, **HOME_TOKEN}, {}, {"enabled": True, "botToken": None}, {}, True),
    # The credential can come from the environment.
    ({"enabled": True}, {}, {}, {}, True),
    ({"enabled": True}, {}, {"enabled": None}, {}, False),
    ({"enabled": True}, {}, HOME_TOKEN, {"botToken": None}, False),
])
def test_openclaw_home_edits_end_a_channel_choice_that_the_chart_toggles(
        standalone_openclaw, choice, before, during, after, kept):
    agent, values, start = standalone_openclaw
    config = values["openclaw"]["config"]

    def edit(changes):
        saved = read_config(agent)
        channel = {**saved["channels"]["telegram"], **changes}
        saved["channels"]["telegram"] = {key: value for key, value in channel.items() if value is not None}
        agent["config_file"].write_text(json.dumps(saved))

    config["channels"] = {"telegram": {"dmPolicy": "pairing"}}
    assert start()["entries"]["telegram"]["enabled"] is True
    del config["channels"]
    assert start()["entries"]["telegram"]["enabled"] is False
    edit(choice)
    config["plugins"] = {"deny": ["telegram"]}
    assert start()["entries"]["telegram"]["enabled"] is False

    edit(before)
    for while_off, while_on in ((during, after), ({}, {})):
        config["channels"] = {"telegram": {"enabled": False}}
        assert start()["entries"]["telegram"]["enabled"] is False
        edit(while_off)
        config["channels"] = {"telegram": {"enabled": True}}
        assert start()["entries"]["telegram"]["enabled"] is False
        edit(while_on)
    config["plugins"]["deny"] = []
    assert start()["entries"]["telegram"]["enabled"] is True
    del config["channels"]
    withdrawn = start()
    assert ("telegram" in withdrawn["allow"]) is kept
    assert withdrawn["entries"]["telegram"]["enabled"] is kept
    assert start() == withdrawn


@pytest.mark.parametrize("toggle", [False, True])
def test_openclaw_chart_token_cannot_inherit_a_pending_home_channel(standalone_openclaw, toggle):
    agent, values, start = standalone_openclaw
    config = values["openclaw"]["config"]
    config["channels"] = {"telegram": {"enabled": True}}
    start()
    del config["channels"]
    assert start()["entries"]["telegram"]["enabled"] is False

    saved = read_config(agent)
    saved["channels"]["telegram"]["botToken"] = "example-home"
    agent["config_file"].write_text(json.dumps(saved))
    config["plugins"] = {"deny": ["telegram"]}
    assert start()["entries"]["telegram"]["enabled"] is False
    chart = {"botToken": "example-chart"}
    if toggle:
        config["channels"] = {"telegram": {"enabled": False}}
        assert start()["entries"]["telegram"]["enabled"] is False
        chart["enabled"] = True
    config["channels"] = {"telegram": chart}
    config["plugins"]["deny"] = []
    assert start()["entries"]["telegram"]["enabled"] is True
    del config["channels"]
    retired = start()
    assert "telegram" not in retired["allow"]
    assert retired["entries"]["telegram"]["enabled"] is False


def test_openclaw_channel_requires_a_new_home_choice_and_respects_denial(standalone_openclaw):
    agent, values, start = standalone_openclaw
    config = values["openclaw"]["config"]
    config["channels"] = {"telegram": {"enabled": True, "tokenFile": "/example/telegram"}}
    assert start()["entries"]["telegram"]["enabled"] is True
    del config["channels"]
    retired = start()
    assert retired["entries"]["telegram"]["enabled"] is False
    assert read_config(agent)["channels"]["telegram"]["enabled"] is True
    assert start() == retired

    saved = read_config(agent)
    channel = saved["channels"]["telegram"]
    channel["tokenFile"] = "/example/owner"
    agent["config_file"].write_text(json.dumps(saved))
    assert start() == retired
    channel["enabled"] = False
    agent["config_file"].write_text(json.dumps(saved))
    assert start() == retired
    channel["enabled"] = True
    agent["config_file"].write_text(json.dumps(saved))
    config["plugins"] = {"deny": ["telegram"]}
    denied = start()
    assert "telegram" not in denied["allow"]
    assert denied["entries"]["telegram"]["enabled"] is False
    config["plugins"]["deny"] = []
    restored = start()
    assert restored["entries"]["telegram"]["enabled"] is True
    assert restored["allow"].count("telegram") == 1


@pytest.mark.parametrize("name,cleanup", [
    ("telegram", "switch"), ("telegram", "credential"), ("brave", "credential"), ("perplexity", "credential"),
])
def test_openclaw_home_cleanup_does_not_keep_a_withdrawn_plugin(standalone_openclaw, name, cleanup):
    agent, values, start = standalone_openclaw
    config = values["openclaw"]["config"]
    if name == "telegram":
        field, selection = "channels", {name: {"enabled": True, "tokenFile": "/example/telegram"}}
    else:
        field, selection = "plugins", {"entries": {name: {"config": {"webSearch": {"apiKey": "sk-dummy"}}}}}
    config[field] = selection
    assert start()["entries"][name]["enabled"] is True
    del config[field]
    assert start()["entries"][name]["enabled"] is False

    saved = read_config(agent)
    if cleanup == "switch":
        saved["channels"][name]["enabled"] = False
    elif name == "telegram":
        del saved["channels"][name]["tokenFile"]
    else:
        del saved["plugins"]["entries"][name]["config"]["webSearch"]["apiKey"]
    agent["config_file"].write_text(json.dumps(saved))
    config[field] = selection
    assert start()["entries"][name]["enabled"] is True
    del config[field]
    retired = start()
    assert name not in retired["allow"]
    assert retired["entries"][name]["enabled"] is False
    assert start() == retired


def test_openclaw_home_switch_alone_enables_a_withdrawn_channel(standalone_openclaw):
    agent, values, start = standalone_openclaw
    config = values["openclaw"]["config"]
    config["channels"] = {"slack": {"groupPolicy": "open"}}
    assert start()["entries"]["slack"]["enabled"] is True
    del config["channels"]
    assert start()["entries"]["slack"]["enabled"] is False

    # The credentials can come from the environment.
    saved = read_config(agent)
    saved["channels"]["slack"]["enabled"] = True
    agent["config_file"].write_text(json.dumps(saved))
    restored = start()
    assert restored["entries"]["slack"]["enabled"] is True
    assert restored["allow"].count("slack") == 1
    assert start() == restored


def test_openclaw_withdrawing_a_provider_keeps_a_preexisting_home_grant(standalone_openclaw):
    agent, values, start = standalone_openclaw
    start()
    saved = read_config(agent)
    saved["plugins"]["allow"].append("brave")
    agent["config_file"].write_text(json.dumps(saved))
    config = values["openclaw"]["config"]
    config["tools"] = {"web": {"search": {"provider": "brave"}}}
    assert start()["entries"]["brave"]["enabled"] is True
    del config["tools"]
    retained = start()
    assert retained["allow"].count("brave") == 1
    assert retained["entries"].get("brave", {}).get("enabled") is not False
    assert start() == retained
    config["plugins"] = {"deny": ["brave"]}
    assert start()["entries"]["brave"]["enabled"] is False
    config["plugins"]["deny"] = []
    assert start()["entries"]["brave"]["enabled"] is True


def test_openclaw_chart_configures_no_acp(standalone_openclaw):
    agent, values, start = standalone_openclaw
    # A deployment can still have the settings of an earlier chart.
    values["openclaw"]["acpx"] = {"enabled": True, "agents": {"codex": {"command": "custom-codex"}}}
    plugins = start()
    assert "acpx" not in plugins["entries"] and "acpx" not in plugins["allow"]
    assert "acp" not in read_config(agent)


def test_openclaw_upgrades_matching_whole_entry_records(standalone_openclaw):
    agent, values, start = standalone_openclaw
    config = values["openclaw"]["config"]
    config["plugins"] = {"entries": {"slack": {"enabled": True}}}
    slack = start()["entries"]["slack"]
    path = agent["config_file"]
    path.with_name(".cetirun-plugins.json").write_text(json.dumps({
        "version": 1, "allow": ["slack"],
        "entries": {"slack": hashlib.sha256(json.dumps(slack, sort_keys=True).encode()).hexdigest()},
        "configSHA256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }))
    del config["plugins"]
    assert start()["entries"]["slack"]["enabled"] is False
    config["plugins"] = {"entries": {"slack": {"enabled": True}}}
    assert start()["entries"]["slack"] == slack


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("blocked", [
    {"plugins": {"enabled": False}},
    {"plugins": {"entries": {"brave": {"enabled": False}}}},
    {"plugins": {"deny": ["brave"]}},
    {"tools": {"web": {"search": {"provider": "brave", "enabled": False}}}},
])
def test_disabled_or_denied_native_search_is_not_reenabled(agent, blocked):
    source = agent["config"] / "openclaw.json"
    config = json.loads(source.read_text())
    config["plugins"] = {"allow": ["github", "brave"], "entries": {"brave": {"enabled": True}}}
    source.write_text(json.dumps(config))
    assert run(agent).returncode == 0
    config["tools"] = blocked.get("tools", {"web": {"search": {"provider": "brave"}}})
    config["plugins"] = {"allow": ["github"], **blocked.get("plugins", {})}
    source.write_text(json.dumps(config))
    assert run(agent).returncode == 0
    plugins = read_config(agent)["plugins"]
    assert "brave" not in plugins["allow"]
    assert plugins["entries"]["brave"]["enabled"] is False
    config["plugins"] = {"enabled": True, "allow": ["github"], "deny": []}
    config["tools"] = {"web": {"search": {"enabled": True, "provider": "brave"}}}
    source.write_text(json.dumps(config))
    assert run(agent).returncode == 0
    restored = read_config(agent)["plugins"]
    assert restored["allow"].count("brave") == 1
    assert restored["entries"]["brave"]["enabled"] is True


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("legacy", [False, True])
def test_openclaw_keeps_owner_integrations_and_explicit_disables(agent, legacy):
    source = agent["config"] / "openclaw.json"
    chart = json.loads(source.read_text())
    chart["plugins"] = {"allow": ["github"], "entries": {"github": {"enabled": True}}}
    source.write_text(json.dumps(chart))
    assert run(agent).returncode == 0
    state = agent["config_file"].with_name(".cetirun-plugins.json")
    if legacy:
        state.unlink()
    saved = read_config(agent)
    personal = ["brave", "telegram", "slack", "discord", "feishu", "acpx", "personal"]
    saved["plugins"]["allow"].extend(personal)
    entries = saved["plugins"]["entries"]
    entries.update({name: {"enabled": True} for name in personal})
    entries["brave"]["config"] = {"webSearch": {"apiKey": "sk-dummy"}}
    entries["perplexity"] = {"enabled": False}
    agent["config_file"].write_text(json.dumps(saved))
    chart["tools"] = {"web": {"search": {"provider": "perplexity"}}}
    source.write_text(json.dumps(chart))

    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        assert "sk-dummy" not in result.stdout + result.stderr
        assert read_config(agent)["plugins"] == saved["plugins"]


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
def test_openclaw_owner_changes_take_precedence_over_retiring_a_chart_plugin(agent):
    source = agent["config"] / "openclaw.json"
    chart = json.loads(source.read_text())
    chart["plugins"] = {"allow": ["github", "brave", "slack"],
                        "entries": {"brave": {"enabled": True}, "slack": {"enabled": True}}}
    source.write_text(json.dumps(chart))
    assert run(agent).returncode == 0
    saved = read_config(agent)
    saved["plugins"]["entries"]["brave"]["config"] = {"webSearch": {"apiKey": "sk-dummy"}}
    saved["plugins"]["entries"]["slack"]["enabled"] = False
    agent["config_file"].write_text(json.dumps(saved))
    assert run(agent).returncode == 0
    assert read_config(agent)["plugins"] == saved["plugins"]
    state = agent["config_file"].with_name(".cetirun-plugins.json")
    assert state.stat().st_mode & 0o777 == 0o600
    assert "sk-dummy" not in state.read_text()
    chart["plugins"] = {"allow": ["github"]}
    source.write_text(json.dumps(chart))
    assert run(agent).returncode == 0
    plugins = read_config(agent)["plugins"]
    assert "brave" in plugins["allow"]
    assert plugins["entries"]["brave"] == saved["plugins"]["entries"]["brave"]
    chart["plugins"]["allow"].append("slack")
    source.write_text(json.dumps(chart))
    assert run(agent).returncode == 0
    assert read_config(agent)["plugins"]["entries"]["slack"]["enabled"] is False


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("invalid", ["symlink", "malformed"])
def test_openclaw_invalid_plugin_state_preserves_home(agent, invalid):
    assert run(agent).returncode == 0
    original = agent["config_file"].read_bytes()
    state = agent["config_file"].with_name(".cetirun-plugins.json")
    if invalid == "symlink":
        state.symlink_to(agent["config_file"])
    else:
        state.write_text(json.dumps({"version": 1, "allow": ["sk-dummy"], "entries": [], "configSHA256": ""}))
    result = run(agent)
    assert result.returncode != 0
    assert ("HomePathIsSymlink" if invalid == "symlink" else "OpenClawPluginApplyFailed") in result.stderr
    assert "sk-dummy" not in result.stdout + result.stderr
    assert agent["config_file"].read_bytes() == original


@pytest.mark.parametrize("agent", ["openclaw", "hermes"], indirect=True)
@pytest.mark.skipif(shutil.which("helm") is None, reason="requires Helm")
def test_reconciled_rendered_memory_survives_home_initialization(agent):
    fixture = native_gateway_fixture()
    values = fixture.native_values()
    values["agentType"] = agent["kind"]
    values["sandboxWorkload"].update(reconciled=True, executionHeld=False)
    values["memoryContext"] = {"enabled": True, "image": "registry.example.com/memory:1.2.3"}
    agent["env"].update(CETIRUN_AI_GATEWAY="true", CETIRUN_NATIVE_SANDBOX="true")
    config_name = "openclaw.json" if agent["kind"] == "openclaw" else "hermes-config.yaml"
    source = agent["config"] / config_name
    rendered = fixture.object_of_kind(fixture.render(CHART, values), "ConfigMap")["data"][config_name]
    source.write_text(rendered)
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        current = read_config(agent)
        if agent["kind"] == "openclaw":
            plugin = current.get("plugins", {}).get("entries", {}).get("cetirun-memory-context", {})
            assert plugin.get("enabled") is True
            assert plugin.get("hooks", {}).get("allowConversationAccess") is True
            assert current["plugins"]["allow"].count("cetirun-memory-context") == 1
            assert current["plugins"]["load"]["paths"].count("/opt/cetirun-memory/adapters/openclaw") == 1
            assert current["skills"]["load"]["extraDirs"].count("/home/vibe/.agents/skills") == 1
        else:
            assert current.get("plugins", {}).get("enabled", []).count("cetirun-memory-context") == 1
            assert current.get("skills", {}).get("external_dirs", []).count("/home/vibe/.agents/skills") == 1
        current["user_preference"] = "synthetic-retained-preference"
        agent["config_file"].write_text(json.dumps(current))

    values["memoryContext"]["enabled"] = False
    source.write_text(fixture.object_of_kind(fixture.render(CHART, values), "ConfigMap")["data"][config_name])
    result = run(agent)
    assert result.returncode == 0, result.stderr
    disabled = read_config(agent)
    if agent["kind"] == "openclaw":
        assert "cetirun-memory-context" not in disabled["plugins"]["entries"]
        assert "/opt/cetirun-memory/adapters/openclaw" not in disabled["plugins"]["load"]["paths"]
        assert "/home/vibe/.agents/skills" not in disabled["skills"]["load"]["extraDirs"]
    else:
        assert "cetirun-memory-context" not in disabled["plugins"]["enabled"]
        assert "/home/vibe/.agents/skills" not in disabled["skills"]["external_dirs"]
    assert disabled["user_preference"] == "synthetic-retained-preference"


def test_memory_upgrade_preserves_home_plugin_and_skill_lists(agent):
    assert run(agent).returncode == 0
    saved = read_config(agent)
    source = agent["config"] / ("openclaw.json" if agent["kind"] == "openclaw" else "hermes-config.yaml")
    desired = yaml.safe_load(source.read_text())
    if agent["kind"] == "openclaw":
        saved["plugins"] = {"allow": ["home-plugin"], "load": {"paths": ["/fixture/home-plugin"]},
                            "entries": {"home-plugin": {"enabled": True}}}
        saved["skills"] = {"load": {"extraDirs": ["/fixture/home-skills"]}}
        desired["plugins"] = {"allow": ["home-plugin", "cetirun-memory-context", "chart-plugin"],
                              "load": {"paths": ["/opt/cetirun-memory/adapters/openclaw", "/fixture/chart-plugin"]},
                              "entries": {"cetirun-memory-context": {"enabled": True}, "chart-plugin": {"enabled": True}}}
        desired["skills"] = {"load": {"extraDirs": ["/home/vibe/.agents/skills", "/fixture/chart-skills"]}}
    else:
        saved["plugins"] = {"enabled": ["home-plugin"]}
        saved["skills"] = {"external_dirs": ["/fixture/home-skills"]}
        desired["plugins"] = {"enabled": ["cetirun-memory-context", "chart-plugin"]}
        desired["skills"] = {"external_dirs": ["/home/vibe/.agents/skills", "/fixture/chart-skills"]}
    agent["config_file"].write_text(json.dumps(saved))
    source.write_text(json.dumps(desired))
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        enabled = read_config(agent)
        if agent["kind"] == "openclaw":
            assert enabled["plugins"]["allow"] == ["home-plugin", "cetirun-memory-context", "chart-plugin"]
            assert enabled["plugins"]["load"]["paths"] == ["/fixture/home-plugin", "/opt/cetirun-memory/adapters/openclaw", "/fixture/chart-plugin"]
            assert enabled["skills"]["load"]["extraDirs"] == ["/fixture/home-skills", "/home/vibe/.agents/skills", "/fixture/chart-skills"]
        else:
            assert enabled["plugins"]["enabled"] == ["home-plugin", "cetirun-memory-context", "chart-plugin"]
            assert enabled["skills"]["external_dirs"] == ["/fixture/home-skills", "/home/vibe/.agents/skills", "/fixture/chart-skills"]
    if agent["kind"] == "openclaw":
        desired["plugins"] = {"allow": ["home-plugin", "chart-plugin"], "load": {"paths": ["/fixture/chart-plugin"]}}
        desired["skills"] = {"load": {"extraDirs": ["/fixture/chart-skills"]}}
    else:
        desired["plugins"] = {"enabled": ["chart-plugin"]}
        desired["skills"] = {"external_dirs": ["/fixture/chart-skills"]}
    source.write_text(json.dumps(desired))
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        disabled = read_config(agent)
        if agent["kind"] == "openclaw":
            assert disabled["plugins"]["allow"] == ["home-plugin", "chart-plugin"]
            assert disabled["plugins"]["load"]["paths"] == ["/fixture/home-plugin", "/fixture/chart-plugin"]
            assert disabled["skills"]["load"]["extraDirs"] == ["/fixture/home-skills", "/fixture/chart-skills"]
            assert "cetirun-memory-context" not in disabled["plugins"]["entries"]
        else:
            assert disabled["plugins"]["enabled"] == ["home-plugin", "chart-plugin"]
            assert disabled["skills"]["external_dirs"] == ["/fixture/home-skills", "/fixture/chart-skills"]


def test_hermes_null_generated_sections_preserve_home_lists(agent):
    if agent["kind"] != "hermes":
        return
    assert run(agent).returncode == 0
    saved = read_config(agent)
    saved["plugins"] = {"enabled": ["home-plugin", "cetirun-memory-context"]}
    saved["skills"] = {"external_dirs": ["/fixture/home-skills", "/home/vibe/.agents/skills"]}
    agent["config_file"].write_text(json.dumps(saved))
    source = agent["config"] / "hermes-config.yaml"
    desired = yaml.safe_load(source.read_text())
    desired.update(plugins=None, skills=None)
    source.write_text(json.dumps(desired))
    result = run(agent)
    assert result.returncode == 0, result.stderr
    actual = read_config(agent)
    assert actual["plugins"]["enabled"] == ["home-plugin"]
    assert actual["skills"]["external_dirs"] == ["/fixture/home-skills"]


SESSION_LOG = "cetirun-session-log"
SESSION_LOG_PATH = "/usr/local/lib/cetirun/openclaw-plugins/cetirun-session-log"


def session_log_files(agent):
    return agent["target"] / f'.{agent["kind"]}/cetirun-session-log'


def write_session_log_files(agent):
    state = session_log_files(agent)
    state.mkdir(parents=True, exist_ok=True)
    (state / f'{agent["kind"]}.jsonl').write_text('{"v": 1, "id": "synthetic-record"}\n')
    (state / f'{agent["kind"]}.jsonl.1').write_text('{"v": 1, "id": "synthetic-rotated-record"}\n')
    if agent["kind"] == "openclaw":
        (state / "cursors.json").write_text('{"version": 1, "since": "2026-01-01T00:00:00.000Z", "sessions": {}}')


def test_disabling_the_session_log_removes_its_plugin_and_files(agent):
    assert run(agent).returncode == 0
    source = agent["config"] / ("openclaw.json" if agent["kind"] == "openclaw" else "hermes-config.yaml")
    desired = yaml.safe_load(source.read_text())
    saved = read_config(agent)
    if agent["kind"] == "openclaw":
        saved["plugins"] = {"allow": ["home-plugin"], "load": {"paths": ["/fixture/home-plugin"]},
                            "entries": {"home-plugin": {"enabled": True}}}
        desired["plugins"] = {"allow": ["home-plugin", "github", SESSION_LOG], "load": {"paths": [SESSION_LOG_PATH]},
                              "entries": {"github": {"enabled": True}, SESSION_LOG: {"enabled": True}}}
    else:
        saved["plugins"] = {"enabled": ["home-plugin"]}
        desired["plugins"] = {"enabled": [SESSION_LOG, "chart-plugin"]}
    agent["config_file"].write_text(json.dumps(saved))
    source.write_text(json.dumps(desired))
    for start in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        enabled = read_config(agent)["plugins"]
        if agent["kind"] == "openclaw":
            assert enabled["allow"] == ["home-plugin", "github", SESSION_LOG]
            assert enabled["load"]["paths"] == ["/fixture/home-plugin", SESSION_LOG_PATH]
            assert enabled["entries"][SESSION_LOG] == {"enabled": True}
        else:
            assert enabled["enabled"] == ["home-plugin", SESSION_LOG, "chart-plugin"]
        # The plugin's files stay while it is enabled.
        assert session_log_files(agent).is_dir() == (start == 1)
        write_session_log_files(agent)
    # The logger is turned off: the generated configuration no longer has the plugin.
    if agent["kind"] == "openclaw":
        desired["plugins"] = {"allow": ["home-plugin", "github"], "entries": {"github": {"enabled": True}}}
    else:
        desired["plugins"] = {"enabled": ["chart-plugin"]}
    source.write_text(json.dumps(desired))
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        disabled = read_config(agent)["plugins"]
        if agent["kind"] == "openclaw":
            assert disabled["allow"] == ["home-plugin", "github"]
            assert disabled["load"]["paths"] == ["/fixture/home-plugin"]
            assert disabled["entries"] == {"home-plugin": {"enabled": True}, "github": {"enabled": True}}
        else:
            assert disabled["enabled"] == ["home-plugin", "chart-plugin"]
        assert not session_log_files(agent).exists()


def test_hermes_reconciles_each_platform_plugin_on_its_own(agent):
    if agent["kind"] != "hermes":
        return
    assert run(agent).returncode == 0
    source = agent["config"] / "hermes-config.yaml"
    desired = yaml.safe_load(source.read_text())
    platform = ["cetirun-memory-context", SESSION_LOG, "cetirun-gateway-errors"]
    for plugin in platform:
        saved = read_config(agent)
        saved["plugins"] = {"enabled": ["home-plugin", *platform]}
        agent["config_file"].write_text(json.dumps(saved))
        desired["plugins"] = {"enabled": [plugin]}
        source.write_text(json.dumps(desired))
        result = run(agent)
        assert result.returncode == 0, result.stderr
        assert read_config(agent)["plugins"]["enabled"] == ["home-plugin", plugin]


def test_a_session_log_link_is_removed_without_following_it(agent, tmp_path):
    assert run(agent).returncode == 0
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "sentinel").write_text("retained")
    session_log_files(agent).symlink_to(outside)
    # The fixture's generated configuration has no session log plugin.
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert not session_log_files(agent).is_symlink() and not session_log_files(agent).exists()
    assert (outside / "sentinel").read_text() == "retained"


@pytest.mark.parametrize("agent", ["openclaw", "hermes"], indirect=True)
@pytest.mark.skipif(shutil.which("helm") is None, reason="requires Helm")
def test_rendered_session_log_follows_the_logger_through_home_initialization(agent):
    fixture = native_gateway_fixture()
    values = fixture.native_values()
    values["agentType"] = agent["kind"]
    values["sandboxWorkload"].update(reconciled=True, executionHeld=False)
    values["memoryContext"] = {"enabled": False}
    agent["env"].update(CETIRUN_AI_GATEWAY="true", CETIRUN_NATIVE_SANDBOX="true")
    config_name = "openclaw.json" if agent["kind"] == "openclaw" else "hermes-config.yaml"
    source = agent["config"] / config_name

    def start(enabled):
        values["logger"] = {"enabled": enabled}
        source.write_text(fixture.object_of_kind(fixture.render(CHART, values), "ConfigMap")["data"][config_name])
        result = run(agent)
        assert result.returncode == 0, result.stderr
        plugins = read_config(agent).get("plugins") or {}
        if agent["kind"] == "openclaw":
            assert plugins.get("allow", []).count(SESSION_LOG) == int(enabled)
            assert (plugins.get("load") or {}).get("paths", []).count(SESSION_LOG_PATH) == int(enabled)
            assert ((plugins.get("entries") or {}).get(SESSION_LOG) or {}).get("enabled") is (True if enabled else None)
        else:
            assert plugins.get("enabled", []).count(SESSION_LOG) == int(enabled)

    start(True)
    write_session_log_files(agent)
    start(True)
    assert session_log_files(agent).is_dir()
    start(False)
    assert not session_log_files(agent).exists()
    start(True)
    assert not session_log_files(agent).exists()


@pytest.mark.parametrize("admin,explicit_alias", [(True, False), (True, True), (False, False)])
@pytest.mark.parametrize("source_state", ["missing", "directory", "dangling-link", "parent-link"])
def test_hermes_cetiadmin_retires_only_unconfigured_default_skill_alias(agent, admin, explicit_alias, source_state):
    if agent["kind"] != "hermes":
        return
    assert run(agent).returncode == 0
    legacy = "/home/vibe/.aks/skills"
    builtin = "/opt/cetirun/cetiadmin/skills"
    source = agent["config"] / "hermes-config.yaml"
    desired = yaml.safe_load(source.read_text())
    paths = ([builtin] if admin else []) + ([legacy] if explicit_alias else [])
    desired["skills"] = {"external_dirs": paths}
    source.write_text(json.dumps(desired))
    saved = read_config(agent)
    saved["skills"] = {"external_dirs": [legacy, "/fixture/home-skills"]}
    agent["config_file"].write_text(json.dumps(saved))
    personal = agent["target"] / ".aks/skills/personal/SKILL.md"
    if source_state == "directory":
        personal.parent.mkdir(parents=True)
        personal.write_text("User-owned skill contents.\n")
    elif source_state == "dangling-link":
        (agent["target"] / ".aks").mkdir()
        (agent["target"] / ".aks/skills").symlink_to(agent["target"] / "unavailable")
    elif source_state == "parent-link":
        (agent["target"] / ".aks").symlink_to(agent["target"] / "unavailable")
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        current = read_config(agent)["skills"]["external_dirs"]
        assert (legacy in current) == (not admin or explicit_alias or source_state != "missing")
        assert "/fixture/home-skills" in current
        assert (builtin in current) == admin
        if source_state == "directory":
            assert personal.read_text() == "User-owned skill contents.\n"


def test_native_failure_after_seed_resumes_without_recopy(agent):
    source = agent["config"] / ("openclaw.json" if agent["kind"] == "openclaw" else "hermes-config.yaml")
    saved = source.read_text()
    source.write_text("invalid: [")
    result = run(agent)
    assert result.returncode != 0
    assert (agent["target"] / ".cetirun-home-seeded").is_file()
    assert not native_marker(agent).exists()
    (agent["source"] / "new-dependency").write_text("must not recopy")
    source.write_text(saved)
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert native_marker(agent).is_file()
    assert not (agent["target"] / "new-dependency").exists()


def test_native_config_link_is_rejected(agent, tmp_path):
    assert run(agent).returncode == 0
    outside = tmp_path / "outside"
    outside.write_text("keep")
    agent["config_file"].unlink()
    agent["config_file"].symlink_to(outside)
    result = run(agent)
    assert result.returncode != 0
    assert outside.read_text() == "keep"


def test_existing_home_is_not_scanned_for_legacy_credentials(agent):
    directory = agent["target"] / f'.{agent["kind"]}'
    directory.mkdir()
    native_marker(agent).touch()
    token = agent["target"] / ".litellm/github_copilot/access-token"
    token.parent.mkdir(parents=True)
    token.write_text("legacy-test-sentinel")
    other = agent["target"] / ".openclaw/agents/main/agent/auth-profiles.json"
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text('{"profiles":{"github-copilot:github":{"token":"legacy-test-sentinel"}}}')
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert token.read_text() == "legacy-test-sentinel"
    assert not agent["command_log"].exists()
    if agent["kind"] == "hermes":
        assert "legacy-test-sentinel" not in (directory / ".env").read_text()


@pytest.mark.parametrize("agent", ["hermes"], indirect=True)
def test_hermes_preserves_env_and_updates_team(agent):
    assert run(agent).returncode == 0
    env = agent["target"] / ".hermes/.env"
    env.write_text("API_SERVER_KEY=old-key\nOPENAI_API_KEY=retained-key\nCUSTOM_FIELD=keep\n")
    (agent["secrets"] / "hermes.env").write_text("API_SERVER_KEY=rotated-key\nOPENAI_API_KEY=\n")
    (agent["config"] / "hermes-team.md").write_text("")
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert "API_SERVER_KEY=rotated-key" in env.read_text()
    assert "OPENAI_API_KEY=retained-key" in env.read_text()
    assert "CUSTOM_FIELD=keep" in env.read_text()
    assert not (agent["target"] / ".hermes/memories/TEAM.md").exists()


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
def test_openclaw_optional_git_failure_and_managed_skill(agent):
    assert run(agent).returncode == 0
    skill = agent["source"] / ".openclaw/skills/example"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("Example task")
    agent["env"]["AZDEVOPS_GIT_CREDENTIAL_ENABLED"] = "true"
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert "WARNING" in result.stderr
    assert agent["command_log"].read_text().splitlines() == ["git", "git", "git"]
    assert (agent["target"] / ".openclaw/skills/example/SKILL.md").read_text() == "Example task"
    assert native_marker(agent).is_file()


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
def test_duplicate_git_setting_does_not_skip_other_settings(agent):
    assert run(agent).returncode == 0
    (agent["binaries"] / "git").unlink()
    real_git = shutil.which("git")
    config = agent["target"] / ".gitconfig"
    prefix = "credential.https://dev.azure.com"
    for value in ("true", "false"):
        subprocess.run(
            [real_git, "config", "--file", str(config), "--add", prefix + ".useHttpPath", value],
            check=True, capture_output=True,
        )
    agent["env"]["AZDEVOPS_GIT_CREDENTIAL_ENABLED"] = "true"
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert "WARNING" in result.stderr
    for name, expected in (("provider", "generic"), ("helper", "/home/vibe/.git-credential-azdevops.sh")):
        value = subprocess.run(
            [real_git, "config", "--file", str(config), "--get", prefix + "." + name],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        assert value == expected


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("failed", ["openclaw.json", ".cetirun-plugins.json"])
def test_openclaw_recovers_plugin_ownership_after_replace_failure(agent, failed):
    source = agent["config"] / "openclaw.json"
    chart = json.loads(source.read_text())
    chart["plugins"] = {"allow": ["github", "brave"], "entries": {"brave": {"enabled": True}}}
    source.write_text(json.dumps(chart))
    assert run(agent).returncode == 0
    original = agent["config_file"].read_bytes()
    state = agent["config_file"].with_name(".cetirun-plugins.json")
    previous = state.read_bytes()
    chart["plugins"] = {"allow": ["github"]}
    source.write_text(json.dumps(chart))
    stub = fail_to_replace(agent, failed)
    result = run(agent)
    assert result.returncode != 0
    assert state.read_bytes() == previous
    if failed == "openclaw.json":
        assert agent["config_file"].read_bytes() == original
    else:
        assert read_config(agent)["plugins"]["entries"]["brave"]["enabled"] is False

    stub.unlink()
    chart["plugins"]["allow"].append("brave")
    source.write_text(json.dumps(chart))
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert read_config(agent)["plugins"]["entries"]["brave"]["enabled"] is True
    assert not state.with_suffix(".pending").exists()


@pytest.mark.parametrize("helper", ["hermes-apply-config", "hermes-runtime"])
def test_hermes_yaml_round_trip_preserves_owner_values(helper):
    spec = importlib.util.spec_from_file_location(helper, CHART / f"agents/hermes/bootstrap/{helper}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    owner = {"mode": "off", "answer": "yes", "flag": "on", "quiet_from": "22:00"}
    original = yaml.safe_dump(owner, sort_keys=False)
    rewritten = module.yaml.safe_dump(module.yaml.safe_load(original), sort_keys=False)
    actual = yaml.safe_load(rewritten)
    assert actual == owner
    assert list(actual) == list(owner)


@pytest.mark.parametrize("read", ["read_yaml", "read_env"])
def test_hermes_does_not_take_an_unreadable_file_for_a_missing_one(tmp_path, read):
    spec = importlib.util.spec_from_file_location("hermes_apply", CHART / "agents/hermes/bootstrap/hermes-apply-config.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert getattr(module, read)(tmp_path / "missing") == {}
    # A link to itself gives an error, but not the one of a missing file.
    unreadable = tmp_path / "unreadable"
    unreadable.symlink_to(unreadable.name)
    with pytest.raises((OSError, RuntimeError)):
        getattr(module, read)(unreadable)


def test_hermes_atomic_replace_failure(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("hermes_apply", CHART / "agents/hermes/bootstrap/hermes-apply-config.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    dest = tmp_path / "config.yaml"
    dest.write_text("original")

    def reject(*_):
        raise OSError("synthetic failure")

    monkeypatch.setattr(module.os, "replace", reject)
    with pytest.raises(OSError):
        module.replace_file(dest, "new")
    assert dest.read_text() == "original"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["config.yaml"]


def gateway_config(models, provider=None):
    # The configuration an Agent on the AI Gateway renders: a cetirun/
    # default and the Gateway provider cetirun.
    return {
        "agents": {"defaults": {"model": {"primary": "cetirun/model-a"}, "models": models}},
        "models": {"providers": {"cetirun": provider or {"baseUrl": "https://models.example.com/v1", "models": []}}},
    }


# The Gateway provider as the chart renders it: bound to the Agent's virtual
# key in OPENAI_API_KEY.
GATEWAY_PROVIDER = {
    "baseUrl": "http://cetirun-ai-gateway.cetirun-system.svc.cluster.local:4000/v1",
    "api": "openai-completions",
    "models": [{"id": "model-a", "name": "model-a", "api": "openai-completions", "input": ["text"],
                "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}}],
    "auth": "api-key",
    "apiKey": {"source": "env", "provider": "default", "id": "OPENAI_API_KEY"},
}


def saved_openclaw_config(agent, provider=None):
    # A HOME the Agent has used: its own model settings, a sign-in profile,
    # and the owner's own keys, for openai and for another provider. Its
    # model references name the provider openai, the Gateway's provider in
    # earlier charts.
    assert run(agent).returncode == 0
    saved = read_config(agent)
    saved["agents"]["defaults"]["models"] = {
        "openai/model-a": {"alias": "my-alias", "params": {"temperature": 0.2}},
        "openai/model-old": {},
    }
    saved["auth"] = {"profiles": {"github-copilot:github": {"provider": "github-copilot"}}}
    saved["models"] = {"providers": {
        "openai": {
            "baseUrl": "https://api.openai.com/v1",
            "apiKey": "owner-test-key",
            "request": {"auth": {"mode": "authorization-bearer", "token": "owner-test-key"}},
        },
        "anthropic": {"apiKey": "owner-anthropic-test-key"},
    }}
    agent["config_file"].write_text(json.dumps(saved))
    (agent["config"] / "openclaw.json").write_text(
        json.dumps(gateway_config({"cetirun/model-a": {}, "cetirun/model-b": {}}, provider)))


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
def test_openclaw_on_the_gateway_takes_the_gateway_model_list(agent):
    agent["env"]["CETIRUN_AI_GATEWAY"] = "true"
    saved_openclaw_config(agent, GATEWAY_PROVIDER)
    saved = read_config(agent)
    saved["agents"]["list"] = [{"id": "research", "name": "Research", "model": "anthropic/old-model"}]
    agent["config_file"].write_text(json.dumps(saved))
    result = run(agent)
    assert result.returncode == 0, result.stderr
    config = read_config(agent)
    assert config["agents"]["defaults"]["models"] == {"cetirun/model-a": {}, "cetirun/model-b": {}}
    assert config["agents"]["defaults"]["model"] == {"primary": "cetirun/model-a"}
    assert "github-copilot:github" not in config["auth"]["profiles"]
    # The Gateway provider is CetiRun's, bound to the Agent's key: a key or a
    # request override saved on it would be sent to the Gateway instead.
    assert config["models"]["providers"]["cetirun"] == GATEWAY_PROVIDER
    # Saved direct providers cannot survive the platform Gateway configuration,
    # and neither can the provider openai of an earlier chart.
    assert set(config["models"]["providers"]) == {"cetirun"}
    # Existing named Agents retain their identity and inherit the Gateway model.
    assert config["agents"]["list"] == [{"id": "research", "name": "Research"}]


def native_openclaw_source(agent):
    saved_openclaw_config(agent, GATEWAY_PROVIDER)
    source_file = agent["config"] / "openclaw.json"
    source = json.loads(source_file.read_text())
    source["auth"] = {"profiles": {}}
    source["gateway"] = {"auth": {"mode": "token"}, "controlUi": {"basePath": "/ui/example-agent"}}
    source["agents"]["defaults"].update({
        "model": {"primary": "cetirun/model-a"},
        "modelPolicy": {"allow": ["cetirun/model-a", "cetirun/model-b"]},
        "utilityModel": "cetirun/model-a",
    })
    source_file.write_text(json.dumps(source))
    agent["env"].update(CETIRUN_AI_GATEWAY="true", CETIRUN_NATIVE_SANDBOX="true")
    return source


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
def test_native_openclaw_replaces_saved_model_and_gateway_overrides(agent):
    source = native_openclaw_source(agent)
    saved = read_config(agent)
    saved["user_preference"] = "preserved"
    saved["gateway"] = {"auth": {"mode": "none"}, "controlUi": {"allowInsecureAuth": True}}
    saved["agents"]["list"] = [{"id": "example-extra", "model": "anthropic/ungranted"}]
    saved["agents"]["defaults"]["model"]["fallbacks"] = ["anthropic/ungranted"]
    agent["config_file"].write_text(json.dumps(saved))
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        config = read_config(agent)
        assert config["models"] == source["models"]
        assert config["auth"] == source["auth"]
        assert config["gateway"] == source["gateway"]
        assert config["agents"]["defaults"]["model"] == source["agents"]["defaults"]["model"]
        assert config["agents"]["defaults"]["modelPolicy"] == source["agents"]["defaults"]["modelPolicy"]
        assert config["agents"]["defaults"]["utilityModel"] == "cetirun/model-a"
        assert "list" not in config["agents"]
        assert config["user_preference"] == "preserved"


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize(("roster", "native"), [("entries", False), ("entries", True), ("list", False)])
def test_openclaw_agents_keep_only_models_that_the_gateway_offers(agent, roster, native):
    if native:
        native_openclaw_source(agent)
    else:
        saved_openclaw_config(agent, GATEWAY_PROVIDER)
    # The model that the owner selected for an agent and for its sub-agents, and
    # what stays of it. The Gateway offers model-a and model-b.
    selections = {
        "offered": ("cetirun/model-b", "cetirun/model-b"),
        "offered-short": ("model-b", "model-b"),
        "removed": ("cetirun/model-old", None),
        "removed-short": ("model-old", None),
        "other-provider": ("anthropic/model-b", None),
        "first-removed": ({"primary": "cetirun/model-old", "fallbacks": ["cetirun/model-b"]},
                          {"fallbacks": ["cetirun/model-b"]}),
        "fallback-removed": ({"primary": "cetirun/model-b", "fallbacks": ["cetirun/model-old", "model-a"]},
                             {"primary": "cetirun/model-b", "fallbacks": ["model-a"]}),
        "all-removed": ({"primary": "cetirun/model-old", "fallbacks": ["model-old"]}, None),
        # An empty list disables the fallbacks.
        "no-fallbacks": ({"primary": "cetirun/model-b", "fallbacks": []}, {"primary": "cetirun/model-b", "fallbacks": []}),
        "only-no-fallbacks": ({"primary": "cetirun/model-old", "fallbacks": []}, {"fallbacks": []}),
        "default": (None, None),
    }

    def agents(index):
        entries = {}
        for name, models in selections.items():
            model = {} if models[index] is None else {"model": models[index]}
            entries[name] = {"name": f"Agent {name}", **model, "subagents": {"maxConcurrent": 2, **model}}
        return entries if roster == "entries" else [{"id": name, **entry} for name, entry in entries.items()]

    # OpenClaw ignores the older list if there are entries.
    ignored = {"list": [{"id": "ignored", "model": "cetirun/model-old"}]} if roster == "entries" and not native else {}
    saved = read_config(agent)
    saved["agents"] |= ignored | {roster: agents(0)}
    saved["agents"]["defaults"] |= {
        "subagents": {"maxConcurrent": 4, "model": {"primary": "cetirun/model-old", "fallbacks": []}},
        "compaction": {"timeoutSeconds": 900, "model": "cetirun/model-old"},
    }
    agent["config_file"].write_text(json.dumps(saved))
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        config = read_config(agent)["agents"]
        assert {name: config[name] for name in ("entries", "list") if name in config} == ignored | {roster: agents(1)}
        assert config["defaults"]["subagents"] == {"maxConcurrent": 4, "model": {"fallbacks": []}}
        assert config["defaults"]["compaction"] == {"timeoutSeconds": 900}


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
def test_openclaw_model_names_have_the_same_meaning_as_in_openclaw(agent):
    saved_openclaw_config(agent, GATEWAY_PROVIDER)
    source_file = agent["config"] / "openclaw.json"
    source = json.loads(source_file.read_text())
    source["agents"]["defaults"]["models"]["cetirun/vendor/model-c"] = {}
    source_file.write_text(json.dumps(source))
    agent["config_file"].with_name("models.json5").write_text(
        "// OpenClaw accepts JSON5 here.\n"
        "{ $include: './more/models.json', 'cetirun\\/model-b': { alias: \"included\", params: { temperature: .5 } }, }\n")
    more = agent["config_file"].with_name("more")
    more.mkdir()
    (more / "models.json").write_text(json.dumps({
        "$include": "./old.json", "cetirun/model-a": {"alias": "more"}, "cetirun/model-b": {"alias": "replaced"}}))
    (more / "old.json").write_text(json.dumps({"cetirun/model-old": {"alias": "old"}}))
    included = {"$include": "/home/vibe/.openclaw/models.json5"}
    fast = {"cetirun/model-b": {"alias": "Fast"}}
    # The models of an agent, a name, and if the name stays for the agent itself,
    # for its sub-agents, and as a fallback. The Gateway does not offer model-old.
    # scripts/tests/openclaw_models.test.mjs compares more names with OpenClaw.
    cases = [
        (fast, "fast", True, True, True),
        (fast, "cetirun/FAST", True, True, True),
        ({"cetirun/model-old": {"alias": "model-a"}}, "model-a", False, False, False),
        ({"cetirun/model-old": {"alias": "model-a"}}, "cetirun/model-a", True, False, False),
        ({"cetirun/model-b": {"alias": "cetirun/model-old"}}, "cetirun/model-old", False, True, True),
        # For sub-agents, OpenClaw replaces "fast" and then finds the second alias.
        (fast | {"cetirun/model-old": {"alias": "cetirun/model-b"}}, "fast", True, False, True),
        (fast | {"cetirun/model-a": {"alias": "cetirun/model-b"}}, "fast", True, True, True),
        # An alias with "@" counts only for the agent itself.
        ({"cetirun/model-b": {"alias": "fast@work"}}, "fast@work", True, False, False),
        (fast | {"cetirun/model-old": {"alias": "fast@work"}}, "fast@work", False, True, True),
        # The model of the agent itself has another default provider for a key.
        ({"model-b": {"alias": "fast"}}, "fast", False, True, True),
        ({"model-b": {}}, "model-b", True, True, True),
        ({"openai/model-b": {}}, "model-b", False, True, True),
        ({}, "CetiRun/model-b", True, True, True),
        ({}, "cetirun/model-b@profile", True, True, True),
        ({}, "vendor/model-c", False, False, False),
        ({}, "cetirun/vendor/model-c", True, True, True),
        ({"$include": ["./models.json5"], "cetirun/model-old": {"alias": "other"}}, "included", True, True, True),
        (included, "more", True, True, True),
        (included, "replaced", False, False, False),
        (included, "old", False, False, False),
    ]

    def selection(name, primary=True, fallback=True):
        return ({"primary": name} if primary else {}) | {"fallbacks": [name] * fallback + ["cetirun/vendor/model-c"]}

    saved = read_config(agent)
    saved["agents"]["entries"] = {
        f"agent-{index}": {"models": models, "model": selection(name), "subagents": {"model": selection(name)}}
        for index, (models, name, *_) in enumerate(cases)}
    agent["config_file"].write_text(json.dumps(saved))
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        assert read_config(agent)["agents"]["entries"] == {
            f"agent-{index}": {"models": models, "model": selection(name, own, fallback),
                               "subagents": {"model": selection(name, sub_agents, fallback)}}
            for index, (models, name, own, sub_agents, fallback) in enumerate(cases)}


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize(("name", "stays"), [
    ("fast", True), ("model-b", True), ("cetirun/model-b", True), ("cetirun/fast", False),
    # The ID of a shared model comes before an alias, also if it is not offered.
    ("model-a", True), ("model-old", False), ("model-other", False),
])
def test_openclaw_compaction_model_with_shared_models_of_an_included_file(agent, name, stays):
    saved_openclaw_config(agent, GATEWAY_PROVIDER)
    agent["config_file"].with_name("defaults.json5").write_text(json.dumps({"models": {
        "cetirun/model-a": {"alias": "model-old"}, "cetirun/model-b": {"alias": "fast"},
        "cetirun/model-old": {"alias": "model-a"}, "example/model-other": {}, "cetirun/vendor/model-c": {"alias": "model-other"}}}))
    saved = read_config(agent)
    saved["agents"]["defaults"] = {"$include": "./defaults.json5", "compaction": {"timeoutSeconds": 900, "model": name}}
    agent["config_file"].write_text(json.dumps(saved))
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert read_config(agent)["agents"]["defaults"]["compaction"] == {"timeoutSeconds": 900} | ({"model": name} if stays else {})


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize(("second", "shared", "own", "expected"), [
    # All agents can use the shared primary, but a new agent has no alias.
    ({"cetirun/model-a": {"alias": "fast"}}, "fast", None, (None, {"primary": "fast"}, {"primary": "fast"})),
    # Only the first agent can use the shared primary. It also keeps its fallbacks.
    ({}, "fast", None, (None, {"primary": "fast"}, None)),
    ({}, {"primary": "fast", "fallbacks": ["cetirun/model-old", "cetirun/model-a"]}, None,
     ({"fallbacks": ["cetirun/model-a"]}, {"primary": "fast", "fallbacks": ["cetirun/model-a"]}, None)),
    ({}, {"primary": "fast", "fallbacks": []}, None,
     ({"fallbacks": []}, {"primary": "fast", "fallbacks": []}, None)),
    ({}, {"primary": "fast", "fallbacks": ["cetirun/model-a"]}, {"fallbacks": []},
     ({"fallbacks": ["cetirun/model-a"]}, {"primary": "fast", "fallbacks": []}, None)),
    # Only the first agent can use a shared fallback. The primary stays shared.
    ({"cetirun/model-old": {"alias": "fast"}}, {"primary": "cetirun/model-b", "fallbacks": ["fast"]}, None,
     ({"primary": "cetirun/model-b"}, {"fallbacks": ["fast"]}, None)),
    ({}, {"primary": "cetirun/model-b", "fallbacks": ["fast", "cetirun/model-a"]}, None,
     ({"primary": "cetirun/model-b", "fallbacks": ["cetirun/model-a"]}, {"fallbacks": ["fast", "cetirun/model-a"]}, None)),
    # The second agent cannot use a fallback that a new agent can use.
    ({"cetirun/model-old": {"alias": "model-b"}}, {"primary": "cetirun/model-a", "fallbacks": ["model-b"]}, None,
     ({"primary": "cetirun/model-a", "fallbacks": ["model-b"]}, None, {"fallbacks": []})),
    # No other agent uses the shared fallbacks.
    ({"cetirun/model-old": {"alias": "model-b"}}, {"primary": "cetirun/model-a", "fallbacks": ["model-b"]}, "cetirun/model-a",
     ({"primary": "cetirun/model-a", "fallbacks": ["model-b"]}, "cetirun/model-a", {"fallbacks": []})),
    # The first agent does not use the shared fallbacks.
    ({}, {"primary": "cetirun/model-b", "fallbacks": ["fast"]}, {"fallbacks": []},
     ({"primary": "cetirun/model-b"}, {"fallbacks": []}, None)),
])
def test_openclaw_shared_sub_agent_model_with_a_different_alias_for_each_agent(agent, second, shared, own, expected):
    saved_openclaw_config(agent, GATEWAY_PROVIDER)

    def agents(shared, *own):
        def subagents(model):
            return {"maxConcurrent": 2} | ({} if model is None else {"model": model})
        return {
            "defaults": subagents(shared),
            "first": {"models": {"cetirun/model-b": {"alias": "fast"}}, "subagents": subagents(own[0])},
            "second": {"models": second, "subagents": subagents(own[1])},
            # This agent has another model for each shared name, but it uses none of them.
            "third": {"models": {"cetirun/model-old": {"alias": "model-b"}, "openai/model-old": {"alias": "fast"}},
                      "subagents": subagents("cetirun/model-a")},
        }

    entries = agents(shared, own, None)
    saved = read_config(agent)
    saved["agents"]["defaults"]["subagents"] = entries.pop("defaults")
    saved["agents"]["entries"] = entries
    agent["config_file"].write_text(json.dumps(saved))
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        config = read_config(agent)["agents"]
        assert {"defaults": config["defaults"]["subagents"], **config["entries"]} == agents(*expected)


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize(("shared", "expected"), [
    ("cetirun/model-b", "cetirun/model-b"),
    ({"primary": "cetirun/model-b", "fallbacks": ["fast", "model-a"]}, {"primary": "cetirun/model-b", "fallbacks": ["model-a"]}),
    ("fast", None),
])
def test_openclaw_shared_sub_agent_model_that_no_agent_uses_is_for_new_agents(agent, shared, expected):
    saved_openclaw_config(agent, GATEWAY_PROVIDER)
    saved = read_config(agent)
    saved["agents"]["defaults"]["subagents"] = {"model": shared}
    saved["agents"]["entries"] = {"main": {
        "models": {"cetirun/model-old": {"alias": "model-b"}, "cetirun/model-a": {"alias": "fast"}},
        "subagents": {"model": "cetirun/model-a"},
    }}
    agent["config_file"].write_text(json.dumps(saved))
    result = run(agent)
    assert result.returncode == 0, result.stderr
    config = read_config(agent)["agents"]
    assert config["defaults"]["subagents"].get("model") == expected
    assert config["entries"] == saved["agents"]["entries"]


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize(("level", "roster"), [("agents", "entries"), ("root", "entries"), ("root", "list")])
def test_openclaw_models_with_agents_in_an_included_file(agent, level, roster):
    saved_openclaw_config(agent, GATEWAY_PROVIDER)

    def agents(defaults, **entries):
        return {"defaults": defaults,
                roster: entries if roster == "entries" else [{"id": name, **entry} for name, entry in entries.items()]}

    # "own" is an alias only for the helper, and "fast" is an alias for all agents.
    content = agents(
        {"models": {"cetirun/model-b": {"alias": "fast"}}, "subagents": {"model": "cetirun/model-old"}},
        helper={"models": {"cetirun/model-a": {"alias": "own"}}, "model": "cetirun/model-old"})
    if level == "root":
        content = {"agents": content}
    included = agent["config_file"].with_name("included.json5")
    included.write_text(json.dumps(content))
    saved = read_config(agent)
    saved["agents"] = agents({"subagents": {"model": "own"}}, main={"model": {"primary": "cetirun/fast", "fallbacks": ["own"]}})
    (saved["agents"] if level == "agents" else saved)["$include"] = "./included.json5"
    agent["config_file"].write_text(json.dumps(saved))
    # OpenClaw does not accept an agent in openclaw.json that is also in the list of
    # an included file. Thus, the helper cannot get its own settings then.
    helper = {"helper": {"model": "", "subagents": {"model": {"primary": "own"}}}} if roster == "entries" else {}
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        config = read_config(agent)["agents"]
        assert config["defaults"]["subagents"] == {"model": ""}
        assert config[roster] == agents({}, main={"model": {"primary": "cetirun/fast"}}, **helper)[roster]
        assert json.loads(included.read_text()) == content


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
def test_openclaw_models_of_an_included_file_do_not_replace_a_removed_model(agent):
    saved_openclaw_config(agent, GATEWAY_PROVIDER)
    old, offered = "cetirun/model-old", "cetirun/model-b"
    # The model in the included file, the model in openclaw.json, and what stays there.
    # An empty name hides the name of the included file.
    cases = [
        (offered, None, None),
        (offered, old, None),
        (old, None, ""),
        (old, "cetirun/model-gone", ""),
        (old, offered, offered),
        ({"primary": old, "fallbacks": [offered]}, None, {"primary": ""}),
        ({"primary": old}, {"primary": old, "fallbacks": [offered]}, {"primary": "", "fallbacks": [offered]}),
        ({"primary": old}, {"$include": "./fallbacks.json5"}, {"$include": "./fallbacks.json5", "primary": ""}),
        ({"primary": offered}, {"primary": old, "fallbacks": [old]}, None),
        # The object in openclaw.json replaces the name in the included file.
        (offered, {"fallbacks": [old]}, {}),
        (old, {"fallbacks": [offered]}, {"fallbacks": [offered]}),
        # The setting in openclaw.json is the content of a file.
        (None, {"$include": "./offered.json5"}, {"$include": "./offered.json5"}),
        (None, {"$include": "./old.json5"}, None),
        (old, {"$include": "./old.json5"}, ""),
        (None, {"primary": {"$include": "./offered.json5"}, "fallbacks": [{"$include": "./offered.json5"}]},
         {"primary": {"$include": "./offered.json5"}, "fallbacks": [{"$include": "./offered.json5"}]}),
        (None, {"primary": {"$include": "./old.json5"}, "fallbacks": {"$include": "./list.json5"}}, {"fallbacks": [offered]}),
        (None, {"$include": "./object.json5"}, {"fallbacks": [offered]}),
    ]

    def agents(index):
        def settings(model):
            return {} if model is None else {"model": model}
        return {f"agent-{number}": {"name": "Example", **settings(case[index]), "subagents": {"thinking": "low", **settings(case[index])}}
                for number, case in enumerate(cases)}

    files = {
        "included": {"entries": agents(0), "defaults": {"subagents": {"model": {"primary": old}}, "compaction": {"model": old}}},
        "offered": offered, "old": old, "list": [old, offered], "object": {"primary": old, "fallbacks": [offered, old]},
        "fallbacks": {"fallbacks": [offered]},
    }
    for name, content in files.items():
        agent["config_file"].with_name(f"{name}.json5").write_text(json.dumps(content))
    saved = read_config(agent)
    saved["agents"] |= {"$include": "./included.json5", "entries": agents(1)}
    agent["config_file"].write_text(json.dumps(saved))
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        config = read_config(agent)["agents"]
        assert config["entries"] == agents(2)
        assert config["defaults"]["subagents"] == {"model": {"primary": ""}}
        assert config["defaults"]["compaction"] == {"model": ""}

    # The Gateway offers the model of the included files again. Thus, no name is hidden.
    source_file = agent["config"] / "openclaw.json"
    source = json.loads(source_file.read_text())
    source["agents"]["defaults"]["models"][old] = {}
    source_file.write_text(json.dumps(source))
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert '""' not in json.dumps(read_config(agent)["agents"])
    assert {name: json.loads(agent["config_file"].with_name(f"{name}.json5").read_text()) for name in files} == files


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize(("third", "shared", "expected"), [
    # The second agent cannot use the shared fallback.
    ({}, {}, {"second": {"fallbacks": []}}),
    # The third agent cannot use the shared primary.
    ({"cetirun/model-old": {"alias": "cetirun/model-b"}}, {"model": {"primary": ""}}, {
        "first": {"primary": "cetirun/model-b", "fallbacks": ["model-a"]}, "second": {"primary": "cetirun/model-b"}}),
])
def test_openclaw_shared_sub_agent_model_of_an_included_file_replaces_a_removed_model(agent, third, shared, expected):
    saved_openclaw_config(agent, GATEWAY_PROVIDER)
    agent["config_file"].with_name("included.json5").write_text(json.dumps({
        "defaults": {"subagents": {"model": {"primary": "cetirun/model-b", "fallbacks": ["model-a"]}}},
        "entries": {"second": {"subagents": {"model": "cetirun/model-old"}}}}))
    entries = {"first": {"models": {}}, "second": {"models": {"cetirun/model-old": {"alias": "model-a"}}}, "third": {"models": third}}
    saved = read_config(agent)
    saved["agents"]["defaults"]["subagents"] = {"model": "cetirun/model-old"}
    saved["agents"] |= {"$include": "./included.json5", "entries": entries}
    agent["config_file"].write_text(json.dumps(saved))
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        config = read_config(agent)["agents"]
        assert config["defaults"]["subagents"] == shared
        assert config["entries"] == {
            name: entry | ({"subagents": {"model": expected[name]}} if name in expected else {}) for name, entry in entries.items()}


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
def test_openclaw_shared_sub_agent_model_of_an_included_file_that_the_gateway_offers_again(agent):
    saved_openclaw_config(agent, GATEWAY_PROVIDER)
    # Only the second agent has a model with the name "own".
    agent["config_file"].with_name("included.json5").write_text(json.dumps({
        "defaults": {"subagents": {"model": "own"}},
        "entries": {"first": {}, "second": {"models": {"cetirun/model-old": {"alias": "own"}}}}}))
    saved = read_config(agent)
    saved["agents"] |= {"$include": "./included.json5", "entries": {}}
    agent["config_file"].write_text(json.dumps(saved))
    result = run(agent)
    assert result.returncode == 0, result.stderr
    config = read_config(agent)["agents"]
    assert config["defaults"]["subagents"] == {"model": ""}
    assert config["entries"] == {}

    source_file = agent["config"] / "openclaw.json"
    source = json.loads(source_file.read_text())
    source["agents"]["defaults"]["models"]["cetirun/model-old"] = {}
    source_file.write_text(json.dumps(source))
    result = run(agent)
    assert result.returncode == 0, result.stderr
    config = read_config(agent)["agents"]
    assert config["defaults"]["subagents"] == {"model": ""}
    assert config["entries"] == {"second": {"subagents": {"model": {"primary": "own"}}}}


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("path", ["./missing.json5", "./fifo.json5", "../outside.json5", "./link.json5"])
def test_openclaw_models_stay_if_openclaw_does_not_accept_an_included_file(agent, path):
    saved_openclaw_config(agent, GATEWAY_PROVIDER)
    os.mkfifo(agent["config_file"].with_name("fifo.json5"))
    outside = agent["target"] / "outside.json5"
    outside.write_text("{}")
    agent["config_file"].with_name("link.json5").symlink_to(outside)
    saved = read_config(agent)
    saved["agents"]["entries"] = {"main": {"models": {"$include": path}, "model": "fast"}}
    agent["config_file"].write_text(json.dumps(saved))
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert "WARNING: OpenClaw model settings are not checked" in result.stderr
    assert read_config(agent)["agents"]["entries"] == saved["agents"]["entries"]


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
def test_native_openclaw_requires_a_gateway_binding(agent):
    agent["env"]["CETIRUN_NATIVE_SANDBOX"] = "true"
    agent["env"].pop("CETIRUN_AI_GATEWAY")
    result = run(agent)
    assert result.returncode != 0
    assert "AIGatewayRequired" in result.stderr
    assert not (agent["target"] / ".cetirun-home-seeded").exists()


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("invalid", ["key", "named-agent", "openai-provider"])
def test_native_openclaw_refuses_unbound_configuration(agent, invalid):
    native_openclaw_source(agent)
    source_file = agent["config"] / "openclaw.json"
    source = json.loads(source_file.read_text())
    if invalid == "key":
        source["models"]["providers"]["cetirun"]["apiKey"] = "sk-dummy-unbound"
    elif invalid == "openai-provider":
        # The Gateway as the provider openai, whose model names OpenClaw's
        # doctor rewrites.
        source["models"]["providers"]["openai"] = source["models"]["providers"].pop("cetirun")
    else:
        source["agents"]["list"] = [{"id": "example-extra", "model": "anthropic/ungranted"}]
    source_file.write_text(json.dumps(source))
    saved = agent["config_file"].read_text()
    result = run(agent)
    assert result.returncode != 0
    assert "OpenClawNativeModelConfigInvalid" in result.stderr
    assert "sk-dummy-unbound" not in result.stdout + result.stderr
    assert agent["config_file"].read_text() == saved


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("marker", [None, "false"])
def test_openclaw_refuses_direct_model_mode(agent, marker):
    assert run(agent).returncode == 0
    before = agent["config_file"].read_bytes()
    if marker is None:
        agent["env"].pop("CETIRUN_AI_GATEWAY", None)
    else:
        agent["env"]["CETIRUN_AI_GATEWAY"] = marker
    result = run(agent)
    assert result.returncode != 0
    assert "AIGatewayRequired" in result.stderr
    assert agent["config_file"].read_bytes() == before


GATEWAY_CONFIG = {
    "model": {"default": "gpt-6-sol", "provider": "cetirun-gateway"},
    "providers": {"cetirun-gateway": {
        "name": "CetiRun AI Gateway", "api": "http://gateway.example.svc.cluster.local:4000/v1",
        "key_env": "CETIRUN_GATEWAY_API_KEY", "transport": "chat_completions", "default_model": "gpt-6-sol",
        "discover_models": False, "models": {"gpt-6-sol": {"context_length": 272000}},
    }},
}


def on_gateway(agent):
    """Render the agent's next start as the chart does on the AI Gateway."""
    (agent["config"] / "hermes-config.yaml").write_text(yaml.safe_dump(GATEWAY_CONFIG))
    (agent["config"] / "hermes-auth.sh").unlink(missing_ok=True)
    agent["env"].update(CETIRUN_AI_GATEWAY="true", CETIRUN_GATEWAY_KEY_ENV="CETIRUN_GATEWAY_API_KEY")


def env_names(agent):
    return [line.split("=", 1)[0] for line in (agent["target"] / ".hermes/.env").read_text().splitlines() if line]


@pytest.mark.parametrize("agent", ["hermes"], indirect=True)
def test_hermes_replaces_platform_model_configuration(agent):
    assert run(agent).returncode == 0
    (agent["target"] / ".hermes/.env").write_text(
        "API_SERVER_KEY=old\nGITHUB_TOKEN=ghp_example_own\nCETIRUN_GATEWAY_API_KEY=stale\n")
    config = read_config(agent)
    config["providers"] = {
        "cetirun-gateway": {"api": "http://old.example/v1", "models": {"gone-model": {}}},
        "mine": {"api": "https://models.example.com/v1", "key_env": "MY_KEY"},
    }
    config["model"]["base_url"] = "https://models.example.com/v1"
    config["user_preference"] = "preserved"
    agent["config_file"].write_text(yaml.safe_dump(config))
    on_gateway(agent)

    result = run(agent)
    assert result.returncode == 0, result.stderr
    config = read_config(agent)
    # The Gateway owns the model choice and its provider: replaced, not merged.
    assert config["model"] == GATEWAY_CONFIG["model"]
    assert config["providers"]["cetirun-gateway"] == GATEWAY_CONFIG["providers"]["cetirun-gateway"]
    assert set(config["providers"]) == {"cetirun-gateway"}
    assert config["user_preference"] == "preserved"
    # The Gateway key cannot be overridden from .env.
    names = env_names(agent)
    assert "CETIRUN_GATEWAY_API_KEY" not in names
    assert {"GITHUB_TOKEN", "API_SERVER_KEY"} <= set(names)
    assert native_marker(agent).is_file()

    # Model configuration remains platform-owned on subsequent starts.
    env = agent["target"] / ".hermes/.env"
    env.write_text(env.read_text() + "CETIRUN_GATEWAY_API_KEY=again\n")
    result = run(agent)
    assert result.returncode == 0, result.stderr
    names = env_names(agent)
    assert "CETIRUN_GATEWAY_API_KEY" not in names


@pytest.mark.parametrize("agent", ["hermes"], indirect=True)
def test_hermes_refuses_gateway_disable_without_modifying_home(agent):
    on_gateway(agent)
    assert run(agent).returncode == 0
    before = agent["config_file"].read_bytes()
    agent["env"].pop("CETIRUN_AI_GATEWAY")
    result = run(agent)
    assert result.returncode != 0
    assert "AI Gateway is required" in result.stderr
    assert agent["config_file"].read_bytes() == before


@pytest.mark.parametrize("agent", ["hermes"], indirect=True)
def test_hermes_on_the_gateway_with_another_key_variable(agent):
    # Standalone Helm can bind the key to another variable, such as
    # OPENAI_API_KEY, which the chart also writes into the generated
    # hermes.env: empty without secrets.apiKey. Hermes loads .env over its
    # environment, where the key is, so no assignment of the variable may
    # stay in .env, generated or saved.
    on_gateway(agent)
    agent["env"]["CETIRUN_GATEWAY_KEY_ENV"] = "OPENAI_API_KEY"
    config = json.loads(json.dumps(GATEWAY_CONFIG))
    config["providers"]["cetirun-gateway"]["key_env"] = "OPENAI_API_KEY"
    (agent["config"] / "hermes-config.yaml").write_text(yaml.safe_dump(config))
    (agent["secrets"] / "hermes.env").write_text("API_SERVER_KEY=sk-dummy\nOPENAI_API_KEY=\nBRAVE_API_KEY=\n")
    result = run(agent)
    assert result.returncode == 0, result.stderr
    names = env_names(agent)
    assert "OPENAI_API_KEY" not in names
    assert {"API_SERVER_KEY", "BRAVE_API_KEY"} <= set(names)

    env = agent["target"] / ".hermes/.env"
    env.write_text(env.read_text() + "OPENAI_API_KEY=sk-example-saved\n")
    (agent["secrets"] / "hermes.env").write_text("API_SERVER_KEY=sk-dummy\nOPENAI_API_KEY=sk-example-generated\n")
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert "OPENAI_API_KEY" not in env_names(agent)
    assert read_config(agent)["providers"]["cetirun-gateway"]["key_env"] == "OPENAI_API_KEY"


@pytest.mark.parametrize("agent", ["hermes"], indirect=True)
def test_hermes_nfs_database_journal_mode_initial_and_restart(agent):
    on_gateway(agent)
    config = json.loads(json.dumps(GATEWAY_CONFIG))
    config["database"] = {"journal_mode": "delete"}
    (agent["config"] / "hermes-config.yaml").write_text(yaml.safe_dump(config))
    agent["env"]["CETIRUN_HERMES_NFS_HOME"] = "true"

    # Initial boot on empty NFS HOME writes database.journal_mode=delete before Hermes starts.
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert read_config(agent)["database"] == {"journal_mode": "delete"}

    # Subsequent start restores journal_mode=delete if HOME drifted to wal, preserving other database keys.
    saved = read_config(agent)
    saved["database"] = {"journal_mode": "wal", "busy_timeout": 5000}
    agent["config_file"].write_text(yaml.safe_dump(saved))
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert read_config(agent)["database"] == {"journal_mode": "delete", "busy_timeout": 5000}

    # Corrupted non-mapping database section in HOME is replaced cleanly on NFS HOME.
    saved = read_config(agent)
    saved["database"] = "wal"
    agent["config_file"].write_text(yaml.safe_dump(saved))
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert read_config(agent)["database"] == {"journal_mode": "delete"}

    # When CETIRUN_HERMES_NFS_HOME is absent (non-NFS), HOME database preference stays untouched.
    agent["env"].pop("CETIRUN_HERMES_NFS_HOME", None)
    on_gateway(agent)
    saved = read_config(agent)
    saved["database"] = {"journal_mode": "wal", "busy_timeout": 5000}
    agent["config_file"].write_text(yaml.safe_dump(saved))
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert read_config(agent)["database"] == {"journal_mode": "wal", "busy_timeout": 5000}


def _create_wal_sqlite_db(path, rows, *, leave_uncheckpointed=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), isolation_level=None)
    try:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
        if leave_uncheckpointed:
            conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE IF NOT EXISTS sessions (id INTEGER PRIMARY KEY, body TEXT)")
        for row_id, body in rows:
            conn.execute("INSERT OR REPLACE INTO sessions (id, body) VALUES (?, ?)", (row_id, body))
    finally:
        conn.close()


@pytest.mark.parametrize("agent", ["hermes"], indirect=True)
def test_hermes_nfs_converts_retained_wal_databases_and_refuses_locked_wal(agent):
    # Initialize HOME before this change (no NFS gate), then create real WAL DBs
    # as an existing pre-upgrade Hermes Agent on NFS would have retained.
    on_gateway(agent)
    assert run(agent).returncode == 0
    config = json.loads(json.dumps(GATEWAY_CONFIG))
    config["database"] = {"journal_mode": "delete"}
    (agent["config"] / "hermes-config.yaml").write_text(yaml.safe_dump(config))
    agent["env"]["CETIRUN_HERMES_NFS_HOME"] = "true"

    # Pre-populate real SQLite WAL databases at exact Hermes-owned paths (root state.db,
    # root shared-state.db, root kanban.db, root kanban board DB, root cron DBs, and named
    # profile state.db, projects.db, cron DBs, verification_evidence.db).
    state_db = agent["target"] / ".hermes/state.db"
    shared_state_db = agent["target"] / ".hermes/shared-state.db"
    kanban_db = agent["target"] / ".hermes/kanban.db"
    board_db = agent["target"] / ".hermes/kanban/boards/sprint-1/kanban.db"
    root_cron_exec = agent["target"] / ".hermes/cron/executions.db"
    root_cron_deliv = agent["target"] / ".hermes/cron/deliveries.db"
    root_cron_note = agent["target"] / ".hermes/cron/notepad.db"
    profile_state_db = agent["target"] / ".hermes/profiles/work/state.db"
    profile_projects_db = agent["target"] / ".hermes/profiles/work/projects.db"
    profile_cron_exec = agent["target"] / ".hermes/profiles/work/cron/executions.db"
    profile_cron_deliv = agent["target"] / ".hermes/profiles/work/cron/deliveries.db"
    profile_cron_note = agent["target"] / ".hermes/profiles/work/cron/notepad.db"
    profile_verify_db = agent["target"] / ".hermes/profiles/work/verification_evidence.db"
    profile_cfg = agent["target"] / ".hermes/profiles/work/config.yaml"
    managed_dbs = (
        (state_db, [(1, "before-nfs-migration")]),
        (shared_state_db, [(2, "shared-room")]),
        (kanban_db, [(3, "root-kanban")]),
        (board_db, [(4, "board-card")]),
        (root_cron_exec, [(5, "root-cron-exec")]),
        (root_cron_deliv, [(6, "root-cron-deliv")]),
        (root_cron_note, [(7, "root-cron-note")]),
        (profile_state_db, [(8, "profile-state")]),
        (profile_projects_db, [(9, "profile-project")]),
        (profile_cron_exec, [(10, "profile-cron-exec")]),
        (profile_cron_deliv, [(11, "profile-cron-deliv")]),
        (profile_cron_note, [(12, "profile-cron-note")]),
        (profile_verify_db, [(13, "profile-verify")]),
    )
    for db, rows in managed_dbs:
        _create_wal_sqlite_db(db, rows)
    profile_cfg_original = yaml.safe_dump({"database": {"journal_mode": "wal", "busy_timeout": 3000}})
    profile_cfg.write_text(profile_cfg_original)

    # Read-only inactive profile dir + config must not break init (managed overlay is authoritative).
    ro_profile_dir = agent["target"] / ".hermes/profiles/readonly-inactive"
    ro_profile_dir.mkdir(parents=True)
    ro_profile_cfg = ro_profile_dir / "config.yaml"
    ro_profile_cfg_original = yaml.safe_dump({"database": {"journal_mode": "wal"}})
    ro_profile_cfg.write_text(ro_profile_cfg_original)
    ro_profile_cfg.chmod(0o444)
    ro_profile_dir.chmod(0o555)

    # Unrelated user files under .hermes/memories AND unused read-only backups beside a plugin's
    # active data.db under .hermes/plugin-data/ must be ignored on startup/restart.
    user_wal_backup = agent["target"] / ".hermes/memories/backup.sqlite"
    _create_wal_sqlite_db(user_wal_backup, [(99, "user-backup")])
    plugin_ro_backup = agent["target"] / ".hermes/plugin-data/sample-plugin/backup.sqlite"
    _create_wal_sqlite_db(plugin_ro_backup, [(100, "plugin-ro-backup")])
    plugin_ro_backup.chmod(0o444)
    user_unreadable = agent["target"] / ".hermes/memories/private.dat"
    user_unreadable.write_bytes(b"opaque-user-data")
    user_unreadable.chmod(0o000)
    user_symlink = agent["target"] / ".hermes/memories/link.db"
    user_symlink.symlink_to("/nonexistent/user.db")

    try:
        for db, _ in managed_dbs:
            header = db.read_bytes()[:20]
            assert (header[18], header[19]) == (2, 2)

        # Running init on a quiesced NFS HOME converts all Hermes-owned retained WAL databases to DELETE
        # without touching profile configs, read-only profile dirs, plugin-data backups, or memories files.
        result = run(agent)
        assert result.returncode == 0, result.stderr
        assert read_config(agent)["database"] == {"journal_mode": "delete"}
        assert profile_cfg.read_text() == profile_cfg_original
        assert ro_profile_cfg.read_text() == ro_profile_cfg_original
        backup_header = user_wal_backup.read_bytes()[:20]
        assert (backup_header[18], backup_header[19]) == (2, 2)
        plugin_backup_header = plugin_ro_backup.read_bytes()[:20]
        assert (plugin_backup_header[18], plugin_backup_header[19]) == (2, 2)
        for db, expected_rows in managed_dbs:
            header = db.read_bytes()[:20]
            assert (header[18], header[19]) == (1, 1)
            assert not db.with_name(db.name + "-wal").exists()
            assert not db.with_name(db.name + "-shm").exists()
            conn = sqlite3.connect(str(db))
            try:
                assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
                assert conn.execute("SELECT id, body FROM sessions ORDER BY id").fetchall() == expected_rows
            finally:
                conn.close()

        # If a retained WAL database is held open by another connection (not exclusively owned),
        # startup must be refused with recovery instructions and preserve existing data.
        _create_wal_sqlite_db(state_db, [(1, "before-nfs-migration"), (6, "active-wal-row")], leave_uncheckpointed=True)
        blocker = sqlite3.connect(str(state_db), isolation_level=None)
        try:
            blocker.execute("PRAGMA wal_autocheckpoint=0")
            blocker.execute("BEGIN")
            blocker.execute("INSERT OR REPLACE INTO sessions (id, body) VALUES (7, 'uncheckpointed-wal-row')")
            blocker.execute("COMMIT")
            blocker.execute("BEGIN")
            assert blocker.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 3
            assert state_db.with_name(state_db.name + "-wal").exists()

            blocked = run(agent)
            assert blocked.returncode != 0
            assert "RetainedSQLiteWALDatabase" in blocked.stderr
            assert "PRAGMA journal_mode=DELETE" in blocked.stderr
            blocker.execute("COMMIT")
        finally:
            blocker.close()

        # Once all openers release the database, retrying init converts cleanly and preserves every row.
        recovered = run(agent)
        assert recovered.returncode == 0, recovered.stderr
        conn = sqlite3.connect(str(state_db))
        try:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
            assert conn.execute("SELECT id, body FROM sessions ORDER BY id").fetchall() == [
                (1, "before-nfs-migration"),
                (6, "active-wal-row"),
                (7, "uncheckpointed-wal-row"),
            ]
        finally:
            conn.close()

        # Optional memory-fallback stores (response_store.db, runs_idempotency.db) as directories
        # without sidecars must allow startup so native constructors can reach :memory: fallback;
        # orphan sidecars alongside those directories must still refuse startup without deleting them.
        resp_dir = agent["target"] / ".hermes/response_store.db"
        idem_dir = agent["target"] / ".hermes/runs_idempotency.db"
        resp_dir.mkdir()
        idem_dir.mkdir()
        opt_ok = run(agent)
        assert opt_ok.returncode == 0, opt_ok.stderr
        resp_wal = agent["target"] / ".hermes/response_store.db-wal"
        resp_wal.write_bytes(b"orphan-resp-wal")
        opt_orphan = run(agent)
        assert opt_orphan.returncode != 0
        assert "orphan WAL sidecar" in opt_orphan.stderr
        assert resp_wal.read_bytes() == b"orphan-resp-wal"
        resp_wal.unlink()
        resp_dir.rmdir()
        idem_dir.rmdir()

        # --check --nfs-home rejects a WAL database introduced after apply.
        _create_wal_sqlite_db(state_db, [(1, "drifted-back-to-wal")])
        apply_script = agent["config"] / "hermes-apply-config.py"
        check_res = subprocess.run(
            ["python3", str(apply_script), "--home", str(agent["target"]), "--check", "--nfs-home"],
            capture_output=True, text=True, check=False,
        )
        assert check_res.returncode != 0
        assert "RetainedSQLiteWALDatabase" in check_res.stderr

        # Orphan state.db-wal without state.db in a profile must be refused without deleting recovery files.
        orphan_profile = agent["target"] / ".hermes/profiles/orphan-wal-only"
        orphan_profile.mkdir(parents=True)
        orphan_wal = orphan_profile / "state.db-wal"
        orphan_wal.write_bytes(b"orphan-wal-recovery-data")
        orphan_res = run(agent)
        assert orphan_res.returncode != 0
        assert "orphan WAL sidecar" in orphan_res.stderr
        assert orphan_wal.read_bytes() == b"orphan-wal-recovery-data"
        orphan_wal.unlink()
        orphan_profile.rmdir()

        # Non-NFS Hermes (CETIRUN_HERMES_NFS_HOME unset) leaves WAL databases untouched even when
        # the user saved database.journal_mode=delete in ~/.hermes/config.yaml.
        agent["env"].pop("CETIRUN_HERMES_NFS_HOME", None)
        on_gateway(agent)
        saved = read_config(agent)
        saved["database"] = {"journal_mode": "delete"}
        agent["config_file"].write_text(yaml.safe_dump(saved))
        non_nfs = run(agent)
        assert non_nfs.returncode == 0, non_nfs.stderr
        header = state_db.read_bytes()[:20]
        assert (header[18], header[19]) == (2, 2)
    finally:
        ro_profile_dir.chmod(0o755)
        ro_profile_cfg.chmod(0o644)
        plugin_ro_backup.chmod(0o644)
        user_unreadable.chmod(0o644)

PORTAL_SIGN_IN = {
    "mode": "trusted-proxy",
    "trustedProxy": {"userHeader": "x-auth-request-email", "allowLoopback": True, "deviceAutoApprove": {"enabled": True}},
}


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("remote_token_source", ["source", "home"])
def test_native_openclaw_portal_sign_in_replaces_retained_auth_and_can_be_disabled(agent, remote_token_source):
    source = native_openclaw_source(agent)
    saved = read_config(agent)
    saved["gateway"] = {
        "auth": {"mode": "token", "token": "saved-test-token"},
        "trustedProxies": ["10.244.0.0/16"], "bind": "lan",
        "remote": {"token": "sk-dummy-saved-remote"},
    }
    saved["user_preference"] = "preserved"
    agent["config_file"].write_text(json.dumps(saved))
    source["gateway"].update({
        "bind": "loopback", "trustedProxies": ["127.0.0.1"], "auth": PORTAL_SIGN_IN,
        "mode": "local", "remote": {"url": "wss://gateway.example.com"},
    })
    if remote_token_source == "source":
        source["gateway"]["remote"]["token"] = "sk-dummy-source-remote"
    expected_gateway = {**source["gateway"], "remote": {"url": "wss://gateway.example.com"}}
    source_file = agent["config"] / "openclaw.json"
    source_file.write_text(json.dumps(source))
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        current = read_config(agent)
        assert current["gateway"] == expected_gateway
        assert current["user_preference"] == "preserved"
    del source["gateway"]["auth"]
    source_file.write_text(json.dumps(source))
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert read_config(agent)["gateway"] == source["gateway"]
    assert "auth" not in read_config(agent)["gateway"]


@pytest.mark.parametrize("agent", ["openclaw"], indirect=True)
@pytest.mark.parametrize("remote_token_source", ["source", "home"])
def test_openclaw_portal_sign_in_replaces_and_then_leaves_the_saved_gateway_auth(agent, remote_token_source):
    # A HOME that saved a token: OpenClaw refuses a token in trusted-proxy mode.
    assert run(agent).returncode == 0
    saved = read_config(agent)
    saved["gateway"] = {
        "port": 18789, "auth": {"mode": "token", "token": "saved-test-token"},
        "remote": {"token": "sk-dummy-saved-remote"},
    }
    agent["config_file"].write_text(json.dumps(saved))
    source_file = agent["config"] / "openclaw.json"
    source = json.loads(source_file.read_text())
    remote = {"url": "wss://gateway.example.com", "password": "sk-dummy-password"}
    source["gateway"] = {
        "trustedProxies": ["127.0.0.6"], "auth": PORTAL_SIGN_IN, "mode": "local", "remote": dict(remote),
    }
    if remote_token_source == "source":
        source["gateway"]["remote"]["token"] = "sk-dummy-source-remote"
    source_file.write_text(json.dumps(source))
    for _ in range(2):
        result = run(agent)
        assert result.returncode == 0, result.stderr
        config = read_config(agent)
        assert config["gateway"]["auth"] == PORTAL_SIGN_IN
        assert config["gateway"]["port"] == 18789
        assert config["gateway"]["remote"] == remote
    # Turned off again: the chart's mode goes, and OpenClaw falls back to the
    # token from its environment.
    del source["gateway"]["auth"]
    source_file.write_text(json.dumps(source))
    result = run(agent)
    assert result.returncode == 0, result.stderr
    config = read_config(agent)
    assert "auth" not in config["gateway"]
    assert config["gateway"]["trustedProxies"] == ["127.0.0.6"]
    assert config["gateway"]["remote"] == source["gateway"]["remote"]
    # An owner's own non-proxy auth settings are not the chart's to remove.
    config["gateway"]["auth"] = {"mode": "password"}
    agent["config_file"].write_text(json.dumps(config))
    result = run(agent)
    assert result.returncode == 0, result.stderr
    assert read_config(agent)["gateway"]["auth"] == {"mode": "password"}


# Skill Marketplace mode: CETIRUN_SHARED_SKILLS_DIR is the Team's subtree, and
# the initializer copies the release that CURRENT names into the context
# view's team-skills, which native Agents mount at skills.mountPath. Plain
# unittest cases: pytest collects them, and python3 -m unittest runs them too
# where pytest can be imported for the fixtures above.
SELECTION = "sha256:" + "0123456789abcdef" * 4
RELEASE = "0123456789abcdef0123"
NEXT_RELEASE = "fedcba9876543210fedc"


def snapshot(root):
    """Every path below root with its link target or file content."""
    return {
        str(path.relative_to(root)): os.readlink(path) if path.is_symlink()
        else path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }


class SkillsReleaseTests(unittest.TestCase):
    def setUp(self):
        self.use("hermes")

    def use(self, kind):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.agent = make_agent(kind, self.root)
        self.team, self.view = self.root / "team", self.root / "view"
        self.team.mkdir()
        self.view.mkdir()
        self.agent["env"].update(
            CETIRUN_CONTEXT_VIEW=str(self.view),
            CETIRUN_SHARED_SKILLS_DIR=str(self.team),
            CETIRUN_SKILLS_RELEASE_SELECTION=SELECTION,
        )

    def release(self, release_id=RELEASE, selection=SELECTION, skills=("team-skill",)):
        """A release directory as the marketplace publishes it."""
        directory = self.team / "releases" / release_id
        directory.mkdir(parents=True)
        for name in skills:
            (directory / name).mkdir()
            (directory / name / "SKILL.md").write_text(f"Synthetic {name} instructions.\n")
        (directory / ".cetirun-selection").write_text(selection + "\n")
        (directory / ".cetirun-release.json").write_text(json.dumps({"skills": list(skills)}) + "\n")
        return directory

    def publish(self, release_id=RELEASE):
        """Name a release in CURRENT: written aside, then renamed into place."""
        written = self.root / "CURRENT.new"
        written.write_text(release_id + "\n")
        os.replace(written, self.team / "CURRENT")

    def run_init(self, **env):
        self.agent["env"].update(env)
        return run(self.agent)

    def published_skills(self):
        return sorted(path.name for path in (self.view / "current/team-skills").iterdir())

    def assert_refused(self, result, error):
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn(error, result.stderr)
        self.assertNotIn("[agent-init] complete", result.stderr)
        # Neither a view nor its staging copy is left behind.
        self.assertEqual(list(self.view.iterdir()), [])

    def stub_release_copy(self, script):
        """Run script whenever the initializer copies a released skill."""
        real = shutil.which("cp")
        stub = self.agent["binaries"] / "cp"
        stub.write_text(
            f'#!/bin/sh\ncase "$1 $2" in "-RP {self.team}/releases/"*)\n{script}\n;;\nesac\n'
            f'exec "{real}" "$@"\n'
        )
        stub.chmod(0o755)

    def test_only_skills_of_the_current_release_are_copied(self):
        for kind in ("openclaw", "hermes"):
            with self.subTest(kind=kind):
                self.use(kind)
                self.release(NEXT_RELEASE, skills=("older-skill",))
                release = self.release(skills=("team-skill", "second-skill"))
                (release / "team-skill/references").mkdir()
                (release / "team-skill/references/guide.md").write_text("Synthetic reference.\n")
                (release / "team-skill/run.sh").write_text("#!/bin/sh\n")
                (release / "team-skill/run.sh").chmod(0o755)
                (release / "README.md").write_text("Synthetic release notes.\n")
                for name in (".hidden-skill", "Upper-skill", "double--dash", "-leading", "trailing-"):
                    (release / name).mkdir()
                    (release / name / "SKILL.md").write_text("Not a skill name.\n")
                (release / "Latest").symlink_to("team-skill")
                self.publish()
                sources = snapshot(self.team)
                result = run(self.agent)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.published_skills(), ["second-skill", "team-skill"])
                skill = self.view / "current/team-skills/team-skill"
                self.assertEqual((skill / "SKILL.md").read_text(), "Synthetic team-skill instructions.\n")
                self.assertEqual((skill / "references/guide.md").read_text(), "Synthetic reference.\n")
                self.assertEqual((skill / "run.sh").stat().st_mode & 0o777, 0o755)
                self.assertEqual(sorted(os.listdir(self.view / "current")),
                                 [".ready", ".skills-release", "AGENTS.md", "skills", "team-skills"])
                self.assertEqual((self.view / "current/.skills-release").read_text(), RELEASE + "\n")
                # Team skills stay apart from the composed platform skills.
                self.assertEqual(os.listdir(self.view / "current/skills"), [])
                self.assertEqual(snapshot(self.team), sources)

    def test_waits_for_current_to_name_the_release(self):
        self.release()
        self.assertFalse((self.team / "CURRENT").exists())
        writer = threading.Timer(3, self.publish)
        writer.start()
        self.addCleanup(writer.join)
        self.addCleanup(writer.cancel)
        result = self.run_init(CETIRUN_SKILLS_RELEASE_TIMEOUT="10")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.published_skills(), ["team-skill"])

    def test_release_that_never_arrives_is_pending_after_the_timeout(self):
        self.release()  # Published, but CURRENT never names it.
        started = time.monotonic()
        result = self.run_init(CETIRUN_SKILLS_RELEASE_TIMEOUT="3")
        self.assert_refused(result, "SkillsReleasePending")
        self.assertGreaterEqual(time.monotonic() - started, 3)

    def test_release_of_another_selection_is_pending(self):
        release = self.release(selection="sha256:" + "f" * 64)
        self.publish()
        started = time.monotonic()
        result = self.run_init(CETIRUN_SKILLS_RELEASE_TIMEOUT="2")
        self.assert_refused(result, "SkillsReleasePending")
        self.assertGreaterEqual(time.monotonic() - started, 2)
        # Only the first line counts, and only exactly.
        self.agent["env"]["CETIRUN_SKILLS_RELEASE_TIMEOUT"] = "0"
        for content in (f"\n{SELECTION}\n", f"{SELECTION} \n", ""):
            with self.subTest(selection=content):
                (release / ".cetirun-selection").write_text(content)
                self.assert_refused(run(self.agent), "SkillsReleasePending")
        (release / ".cetirun-selection").write_text(f"{SELECTION}\nsynthetic note\n")
        result = run(self.agent)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.published_skills(), ["team-skill"])

    def test_invalid_current_is_pending(self):
        self.agent["env"]["CETIRUN_SKILLS_RELEASE_TIMEOUT"] = "0"
        self.release()
        # Each malformed id names a release that would otherwise be accepted.
        malformed = [RELEASE.upper(), RELEASE[:19], RELEASE + "4", "./" + RELEASE[:18]]
        for value in malformed:
            self.release(value)
        current = self.team / "CURRENT"
        for content in [value + "\n" for value in malformed] + ["", f" {RELEASE}\n", f"{RELEASE}\n{RELEASE}\n"]:
            with self.subTest(current=content):
                current.write_text(content)
                self.assert_refused(run(self.agent), "SkillsReleasePending")
        current.unlink()
        pointer = self.root / "pointer"
        pointer.write_text(RELEASE + "\n")
        current.symlink_to(pointer)
        with self.subTest(current="link"):
            self.assert_refused(run(self.agent), "SkillsReleasePending")
        current.unlink()
        current.mkdir()
        with self.subTest(current="directory"):
            self.assert_refused(run(self.agent), "SkillsReleasePending")
        current.rmdir()
        current.write_text(RELEASE)  # One line needs no final newline.
        result = run(self.agent)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.published_skills(), ["team-skill"])

    def test_release_that_is_not_in_place_is_pending(self):
        self.agent["env"]["CETIRUN_SKILLS_RELEASE_TIMEOUT"] = "0"
        other = self.release(NEXT_RELEASE)
        self.publish()
        releases = self.team / "releases"
        with self.subTest(release="missing"):
            self.assert_refused(run(self.agent), "SkillsReleasePending")
        (releases / RELEASE).symlink_to(NEXT_RELEASE)
        with self.subTest(release="link"):
            self.assert_refused(run(self.agent), "SkillsReleasePending")
        (releases / RELEASE).unlink()
        marker = self.release() / ".cetirun-selection"
        marker.unlink()
        with self.subTest(selection="missing"):
            self.assert_refused(run(self.agent), "SkillsReleasePending")
        marker.symlink_to(other / ".cetirun-selection")
        with self.subTest(selection="link"):
            self.assert_refused(run(self.agent), "SkillsReleasePending")
        marker.unlink()
        marker.write_text(SELECTION + "\n")
        moved = self.root / "releases"
        releases.rename(moved)
        releases.symlink_to(moved)
        with self.subTest(releases="link"):
            self.assert_refused(run(self.agent), "SkillsReleasePending")
        releases.unlink()
        moved.rename(releases)
        result = run(self.agent)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.published_skills(), ["team-skill"])

    def test_links_and_special_files_in_a_released_skill_are_refused(self):
        outside = self.root / "outside-skill"
        outside.mkdir()
        (outside / "SKILL.md").write_text("Synthetic skill outside the release.\n")
        for case in ("file", "dangling", "nested", "skill", "fifo"):
            with self.subTest(case=case):
                shutil.rmtree(self.team / "releases", ignore_errors=True)
                skill = self.release() / "team-skill"
                if case == "file":
                    (skill / "copy.md").symlink_to("SKILL.md")
                elif case == "dangling":
                    (skill / "absent").symlink_to("/nonexistent/synthetic")
                elif case == "nested":
                    (skill / "references").mkdir()
                    (skill / "references/parent").symlink_to("..")
                elif case == "skill":
                    shutil.rmtree(skill)
                    skill.symlink_to(outside)
                else:
                    os.mkfifo(skill / "pipe")
                self.publish()
                self.assert_refused(run(self.agent), "UnsupportedSkillFile")

    def test_released_skill_cannot_replace_the_memory_skill(self):
        # These tests mount no Memory assets; the shared conflict check
        # reserves the Memory skill's name in any case.
        self.release(skills=("team-skill", "cetirun-memory"))
        self.publish()
        self.assert_refused(run(self.agent), "SharedSkillConflictsWithCanonicalContext")

    def test_current_moving_during_the_copy_copies_the_new_release(self):
        self.release(skills=("first-skill",))
        self.release(NEXT_RELEASE, skills=("second-skill",))
        self.publish()
        moved = self.root / "moved"
        self.stub_release_copy(
            f'if [ ! -e "{moved}" ]; then\n'
            f'  : > "{moved}"\n'
            f'  printf "%s\\n" {NEXT_RELEASE} > "{self.root}/CURRENT.new"\n'
            f'  mv "{self.root}/CURRENT.new" "{self.team}/CURRENT"\n'
            "fi"
        )
        result = run(self.agent)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(moved.exists())
        # The copy of the release CURRENT no longer names is removed.
        self.assertEqual(self.published_skills(), ["second-skill"])
        self.assertEqual((self.view / "current/.skills-release").read_text(), NEXT_RELEASE + "\n")

    def test_current_that_keeps_moving_is_unstable(self):
        self.release(skills=("first-skill",))
        self.release(NEXT_RELEASE, skills=("second-skill",))
        self.publish()
        copies = self.root / "copies"
        self.stub_release_copy(
            f'printf "copy\\n" >> "{copies}"\n'
            f'IFS= read -r id < "{self.team}/CURRENT"\n'
            f"next={NEXT_RELEASE}\n"
            f'[ "$id" = {RELEASE} ] || next={RELEASE}\n'
            f'printf "%s\\n" "$next" > "{self.root}/CURRENT.new"\n'
            f'mv "{self.root}/CURRENT.new" "{self.team}/CURRENT"'
        )
        self.assert_refused(run(self.agent), "SkillsReleaseUnstable")
        self.assertEqual(copies.read_text().splitlines(), ["copy"] * 5)

    def test_without_a_selection_the_shared_directory_is_copied_as_before(self):
        del self.agent["env"]["CETIRUN_SKILLS_RELEASE_SELECTION"]
        self.release()
        self.publish()
        (self.team / ".team-notes").write_text("Synthetic notes.\n")
        (self.team / "notes-link").symlink_to(".team-notes")
        log = self.root / "termination-log"
        log.write_text("")
        self.agent["env"]["CETIRUN_TERMINATION_LOG"] = str(log)
        result = run(self.agent)
        self.assertEqual(result.returncode, 0, result.stderr)
        skills = self.view / "current/skills"
        self.assertEqual(sorted(path.name for path in skills.iterdir()), [".team-notes", "CURRENT", "notes-link", "releases"])
        self.assertFalse((self.view / "current/team-skills").exists())
        self.assertEqual(os.readlink(skills / "notes-link"), ".team-notes")
        self.assertEqual((skills / "releases" / RELEASE / ".cetirun-selection").read_text(), SELECTION + "\n")
        # Only a Skill Marketplace release is reported.
        self.assertFalse((self.view / "current/.skills-release").exists())
        self.assertEqual(log.read_text(), "")

    def test_the_copied_release_is_reported_in_the_termination_message(self):
        # The Portal compares the report with the Team's current release.
        self.release(skills=("first-skill",))
        self.publish()
        log = self.root / "termination-log"
        log.write_text("")
        self.agent["env"]["CETIRUN_TERMINATION_LOG"] = str(log)
        result = run(self.agent)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(log.read_text(), f"cetirun.skills.release={RELEASE}\n")
        # A later release does not reach a Pod that has its view: an
        # initializer that runs again in the same Pod reports the copy again.
        self.release(NEXT_RELEASE, skills=("second-skill",))
        self.publish(NEXT_RELEASE)
        log.write_text("")
        result = run(self.agent)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.published_skills(), ["first-skill"])
        self.assertEqual(log.read_text(), f"cetirun.skills.release={RELEASE}\n")

    def test_an_unavailable_termination_message_does_not_stop_the_initializer(self):
        self.release()
        self.publish()
        for case in ("missing", "directory", "read-only"):
            with self.subTest(case=case):
                shutil.rmtree(self.view)
                self.view.mkdir()
                log = self.root / f"termination-{case}"
                if case == "directory":
                    log.mkdir()
                elif case == "read-only":
                    log.write_text("")
                    log.chmod(0o444)
                result = self.run_init(CETIRUN_TERMINATION_LOG=str(log))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.published_skills(), ["team-skill"])
                if case == "missing":
                    # Outside Kubernetes, no file appears at the path.
                    self.assertFalse(log.exists())

    def test_release_mode_configuration_errors(self):
        self.release()
        self.publish()
        for timeout in ("3m", "-1", "1.5"):
            with self.subTest(timeout=timeout):
                result = self.run_init(CETIRUN_SKILLS_RELEASE_TIMEOUT=timeout)
                self.assert_refused(result, "InvalidSkillsReleaseTimeout")
        del self.agent["env"]["CETIRUN_SKILLS_RELEASE_TIMEOUT"]
        del self.agent["env"]["CETIRUN_SHARED_SKILLS_DIR"]
        self.assert_refused(run(self.agent), "SharedSkillsUnavailable")


class OpenClawDoctorStampTests(unittest.TestCase):
    SCRIPT = Path(__file__).resolve().parents[1] / "agents/openclaw/bootstrap/openclaw-doctor.sh"

    def _run_doctor(self, root, state_dir, bin_dir, *, image="registry.example.com/openclaw:2026.9.6",
                    skills_digest="", always=False, fail_doctor=False):
        env = dict(
            os.environ,
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            OPENCLAW_STATE_DIR=str(state_dir),
            OPENCLAW_CONFIG_PATH=str(state_dir / "openclaw.json"),
            CETIRUN_INIT_IMAGE=image,
            CETIRUN_SKILLS_DIGEST=skills_digest,
            DOCTOR_CALLS=str(root / "doctor-calls.log"),
            DOCTOR_FAIL="1" if fail_doctor else "0",
        )
        if always:
            env["CETIRUN_DOCTOR_ALWAYS"] = "true"
        else:
            env.pop("CETIRUN_DOCTOR_ALWAYS", None)
        return subprocess.run(["/bin/sh", str(self.SCRIPT)], env=env, text=True, capture_output=True)

    def test_doctor_skips_unchanged_restarts_and_reruns_on_any_input_change_or_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "home/.openclaw"
            state_dir.mkdir(parents=True)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            awk_stub = bin_dir / "awk"
            awk_stub.write_text("#!/bin/sh\necho 'awk must not be required in minimal openclaw image' >&2\nexit 127\n")
            awk_stub.chmod(0o755)
            calls = root / "doctor-calls.log"
            stub = bin_dir / "openclaw"
            stub.write_text(
                "#!/bin/sh\n"
                "set -e\n"
                'printf "%s\\n" "$*" >> "${DOCTOR_CALLS}"\n'
                'if [ "${DOCTOR_FAIL:-0}" = "1" ]; then exit 42; fi\n'
                # Simulate doctor reformatting openclaw.json with different key order/indentation.
                'if [ -f "${OPENCLAW_CONFIG_PATH}" ]; then\n'
                '  python3 -c "import json, os; p=os.environ[\'OPENCLAW_CONFIG_PATH\']; '
                'd=json.load(open(p)); d[\'migrated\']=True; '
                'open(p,\'w\').write(json.dumps(d, indent=2, sort_keys=False))"\n'
                "fi\n"
            )
            stub.chmod(0o755)
            config_file = state_dir / "openclaw.json"
            config_file.write_text('{"b": 2, "a": 1}\n')

            # 1. First start runs doctor and writes 0600 post-doctor stamp.
            r1 = self._run_doctor(root, state_dir, bin_dir)
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertEqual(calls.read_text().splitlines(), ["doctor --fix --non-interactive --yes"])
            stamp = state_dir / ".cetirun-doctor-stamp"
            self.assertTrue(stamp.is_file())
            self.assertEqual(stamp.stat().st_mode & 0o777, 0o600)

            # 2. Unchanged restart (even if init-home reformats JSON key order/whitespace via jq) skips doctor.
            config_file.write_text('{"a":1,"b":2,"migrated":true}\n')
            r2 = self._run_doctor(root, state_dir, bin_dir)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertEqual(len(calls.read_text().splitlines()), 1)

            # 3. Image upgrade re-runs doctor.
            r3 = self._run_doctor(root, state_dir, bin_dir, image="registry.example.com/openclaw:2026.9.7")
            self.assertEqual(r3.returncode, 0, r3.stderr)
            self.assertEqual(len(calls.read_text().splitlines()), 2)

            # 4. Semantic config change re-runs doctor.
            config_file.write_text('{"a": 1, "b": 3, "migrated": true}\n')
            r4 = self._run_doctor(root, state_dir, bin_dir, image="registry.example.com/openclaw:2026.9.7")
            self.assertEqual(r4.returncode, 0, r4.stderr)
            self.assertEqual(len(calls.read_text().splitlines()), 3)

            # 5. Added user extension (including through symlinked extensions dir) re-runs doctor.
            ext_target = root / "shared-extensions"
            ext_target.mkdir()
            (state_dir / "extensions").symlink_to(ext_target)
            (ext_target / "custom-plugin").mkdir()
            r5 = self._run_doctor(root, state_dir, bin_dir, image="registry.example.com/openclaw:2026.9.7")
            self.assertEqual(r5.returncode, 0, r5.stderr)
            self.assertEqual(len(calls.read_text().splitlines()), 4)

            # 5b. Corrupted JSON in openclaw.json forces doctor to run (jq failure must not skip).
            config_file.write_text("{broken json\n")
            r5b = self._run_doctor(root, state_dir, bin_dir, image="registry.example.com/openclaw:2026.9.7", fail_doctor=True)
            self.assertEqual(r5b.returncode, 42)
            self.assertFalse(stamp.exists())
            config_file.write_text('{"a": 1, "b": 3, "migrated": true}\n')
            r5c = self._run_doctor(root, state_dir, bin_dir, image="registry.example.com/openclaw:2026.9.7")
            self.assertEqual(r5c.returncode, 0, r5c.stderr)
            self.assertEqual(len(calls.read_text().splitlines()), 6)

            # 6. Skills selection digest change re-runs doctor.
            r6 = self._run_doctor(
                root, state_dir, bin_dir,
                image="registry.example.com/openclaw:2026.9.7",
                skills_digest="sha256:" + "a" * 64,
            )
            self.assertEqual(r6.returncode, 0, r6.stderr)
            self.assertEqual(len(calls.read_text().splitlines()), 7)

            # 7. Forced run via CETIRUN_DOCTOR_ALWAYS=true runs even when inputs match.
            r7 = self._run_doctor(
                root, state_dir, bin_dir,
                image="registry.example.com/openclaw:2026.9.7",
                skills_digest="sha256:" + "a" * 64,
                always=True,
            )
            self.assertEqual(r7.returncode, 0, r7.stderr)
            self.assertEqual(len(calls.read_text().splitlines()), 8)

            # 8. Failed doctor clears stale stamp so next restart with unchanged inputs re-runs doctor.
            r8 = self._run_doctor(
                root, state_dir, bin_dir,
                image="registry.example.com/openclaw:2026.9.8",
                skills_digest="sha256:" + "a" * 64,
                fail_doctor=True,
            )
            self.assertEqual(r8.returncode, 42)
            self.assertFalse(stamp.exists())
            r9 = self._run_doctor(
                root, state_dir, bin_dir,
                image="registry.example.com/openclaw:2026.9.7",
                skills_digest="sha256:" + "a" * 64,
            )
            self.assertEqual(r9.returncode, 0, r9.stderr)
            self.assertEqual(len(calls.read_text().splitlines()), 10)
            self.assertTrue(stamp.is_file())

    def test_real_extensions_ignore_parent_mtime_but_include_hidden_plugins(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "home/.openclaw"
            extensions = state_dir / "extensions"
            extensions.mkdir(parents=True)
            (state_dir / "openclaw.json").write_text("{}")
            bin_dir = root / "bin"
            bin_dir.mkdir()
            stub = bin_dir / "openclaw"
            stub.write_text('#!/bin/sh\necho doctor >> "$DOCTOR_CALLS"\n')
            stub.chmod(0o755)
            calls = root / "doctor-calls.log"

            def start(expected_calls):
                result = self._run_doctor(root, state_dir, bin_dir)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(calls.read_text().splitlines()), expected_calls)

            start(1)
            # Replacing openclaw.json changes this directory's mtime, not the extensions.
            os.utime(state_dir, (946684800, 946684800))
            start(1)
            (extensions / ".custom-plugin").mkdir()
            start(2)
            (state_dir / ".cetirun-doctor-stamp").unlink()
            start(3)

    def test_init_home_replaces_stale_plugin_permissions_and_preserves_doctor_version(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            agent = make_agent("openclaw", root)
            source_file = agent["config"] / "openclaw.json"
            source = json.loads(source_file.read_text())
            source["plugins"] = {
                "allow": ["github", "acpx", "brave", "slack"],
                "entries": {name: {"enabled": True} for name in ("github", "acpx", "brave", "slack")},
            }
            source_file.write_text(json.dumps(source))
            assert run(agent).returncode == 0
            saved = read_config(agent)
            saved["meta"] = {"lastTouchedVersion": "2026.9.6"}
            saved["plugins"] = {
                "allow": ["github", "acpx", "brave", "slack", "browser", "msteams"],
                "entries": {name: {"enabled": True} for name in ("github", "acpx", "brave", "slack", "browser")},
            }
            agent["config_file"].write_text(json.dumps(saved))
            source["meta"] = {"lastTouchedVersion": "0.2.4"}
            source["plugins"] = {
                "allow": ["github", "perplexity"],
                "entries": {"github": {"enabled": True}, "perplexity": {"enabled": True}},
            }
            source_file.write_text(json.dumps(source))
            result = run(agent)
            self.assertEqual(result.returncode, 0, result.stderr)
            merged = read_config(agent)
            self.assertEqual(merged["meta"]["lastTouchedVersion"], "2026.9.6")
            self.assertEqual(merged["plugins"]["allow"], ["github", "perplexity", "browser"])
            self.assertTrue(merged["plugins"]["entries"]["browser"]["enabled"])
            for name in ("acpx", "brave", "slack"):
                self.assertFalse(merged["plugins"]["entries"][name]["enabled"])
            self.assertEqual(run(agent).returncode, 0)
            self.assertEqual(read_config(agent), merged)

            source["browser"] = {"enabled": False}
            source["plugins"]["allow"].append("acpx")
            source["plugins"]["entries"]["acpx"] = {"enabled": True}
            source_file.write_text(json.dumps(source))
            self.assertEqual(run(agent).returncode, 0)
            updated = read_config(agent)["plugins"]
            self.assertEqual(updated["allow"], ["github", "perplexity", "acpx"])
            self.assertTrue(updated["entries"]["acpx"]["enabled"])
            self.assertNotIn("browser", updated["entries"])


