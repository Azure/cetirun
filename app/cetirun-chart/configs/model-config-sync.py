#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Synchronize live AI Gateway model catalog and default-model updates into HOME.

The Agent's ConfigMap mount (/etc/cetirun) refreshes in place when the owner
signs in to GitHub Copilot, switches the Portal default model, or receives a
shared-model catalog update. Watching the mounted source file and updating only
the platform-owned model routing keys lets OpenClaw and Hermes pick up model
changes without restarting the Agent Pod.
"""

from __future__ import annotations

import argparse
import copy
from functools import lru_cache
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import stat
import sys
import tempfile
import threading
from typing import Any

GATEWAY_PROVIDER = "cetirun-gateway"
OPENCLAW_PROVIDER = "cetirun"


@lru_cache(maxsize=4)
def _load_openclaw_models_module(helper_path: str):
    path = Path(helper_path)
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("cetirun_openclaw_models", path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _resolve_openclaw_models_helper(source_path: Path) -> Path:
    adjacent = source_path.parent / "openclaw-models.py"
    if adjacent.is_file():
        return adjacent
    return Path(__file__).resolve().parents[1] / "agents/openclaw/bootstrap/openclaw-models.py"


def _load_yaml_module():
    try:
        import hermes_yaml as yaml_mod
    except ImportError:
        import yaml as yaml_mod
    return yaml_mod


def _detach(value: Any) -> Any:
    """Return a deep copy with no shared dict/list references (detaches YAML aliases)."""
    if isinstance(value, dict):
        return {k: _detach(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_detach(item) for item in value]
    return copy.deepcopy(value)


def check_regular_target(target: Path) -> Path | None:
    """Validate that target and its ancestors are not symlinks; return None if absent."""
    resolved_anchor = Path(target.anchor)
    if not resolved_anchor.exists():
        raise ValueError("invalid target path")
    current = resolved_anchor
    for part in target.parts[1:]:
        current = current / part
        try:
            st = current.lstat()
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(st.st_mode):
            raise ValueError("target path contains a symlink")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("target is not a regular file")
    return current


def replace_file_atomic(path: Path, content: str) -> None:
    """Atomically replace path with a fresh inode (0600) so stat-based caches invalidate."""
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".tmp.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def write_file_inplace(path: Path, content: str) -> None:
    """Rewrite an existing regular file in place, preserving its inode for single-file watchers."""
    payload = content.encode("utf-8")
    flags = os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.geteuid():
            raise ValueError("unsafe target file state")
        os.lseek(fd, 0, os.SEEK_SET)
        view = memoryview(payload)
        written = 0
        while written < len(payload):
            written += os.write(fd, view[written:])
        os.ftruncate(fd, len(payload))
        os.fsync(fd)
    finally:
        os.close(fd)


def validate_openclaw_gateway_source(source: dict[str, Any], *, native_sandbox: bool = False) -> None:
    providers = (source.get("models") or {}).get("providers")
    if not isinstance(providers, dict) or list(providers.keys()) != [OPENCLAW_PROVIDER]:
        raise ValueError("invalid OpenClaw provider map")
    if source.get("auth") != {"profiles": {}}:
        raise ValueError("invalid OpenClaw auth block")
    cetirun = providers[OPENCLAW_PROVIDER]
    if not isinstance(cetirun, dict):
        raise ValueError("invalid OpenClaw provider entry")
    if cetirun.get("apiKey") != {"source": "env", "provider": "default", "id": "OPENAI_API_KEY"}:
        raise ValueError("invalid OpenClaw apiKey binding")
    base_url = cetirun.get("baseUrl")
    if not isinstance(base_url, str) or not base_url:
        raise ValueError("invalid OpenClaw baseUrl")
    agents = source.get("agents")
    defaults = agents.get("defaults") if isinstance(agents, dict) else None
    model = defaults.get("model") if isinstance(defaults, dict) else None
    models = defaults.get("models") if isinstance(defaults, dict) else None
    primary = model.get("primary") if isinstance(model, dict) else None
    if not isinstance(primary, str) or not isinstance(models, dict) or primary not in models:
        raise ValueError("invalid OpenClaw primary model")
    if native_sandbox:
        agent_list = agents.get("list") if isinstance(agents, dict) else None
        if agent_list is not None and (not isinstance(agent_list, list) or len(agent_list) != 0):
            raise ValueError("invalid Sandbox OpenClaw agent list")


def apply_openclaw_models(
    existing: dict[str, Any], generated: dict[str, Any], *, native_sandbox: bool = False
) -> dict[str, Any]:
    if not isinstance(existing, dict) or not isinstance(generated, dict):
        raise ValueError("OpenClaw configuration must be a JSON object")
    if native_sandbox:
        validate_openclaw_gateway_source(generated, native_sandbox=True)
    gen_agents = generated.get("agents")
    gen_defaults = gen_agents.get("defaults") if isinstance(gen_agents, dict) else None
    if not isinstance(gen_defaults, dict) or "model" not in gen_defaults:
        raise ValueError("generated OpenClaw model defaults are incomplete")

    updated = _detach(existing)
    agents = updated.get("agents")
    if agents is None:
        agents = {}
        updated["agents"] = agents
    elif not isinstance(agents, dict):
        raise ValueError("existing OpenClaw agents section is invalid")
    defaults = agents.get("defaults")
    if defaults is None:
        defaults = {}
        agents["defaults"] = defaults
    elif not isinstance(defaults, dict):
        raise ValueError("existing OpenClaw agents.defaults section is invalid")

    defaults["models"] = _detach(gen_defaults.get("models") or {})
    defaults["model"] = _detach(gen_defaults["model"])
    defaults["modelPolicy"] = _detach(gen_defaults.get("modelPolicy"))
    if "utilityModel" in gen_defaults:
        defaults["utilityModel"] = _detach(gen_defaults["utilityModel"])
    else:
        defaults.pop("utilityModel", None)

    updated["models"] = _detach(generated.get("models") or {})
    updated["auth"] = _detach(generated.get("auth") or {"profiles": {}})

    if native_sandbox:
        agents.pop("list", None)
    return updated


def prune_openclaw_agent_models(
    updated: dict[str, Any],
    generated: dict[str, Any],
    *,
    target_path: Path,
    source_path: Path,
) -> dict[str, Any]:
    helper = _load_openclaw_models_module(str(_resolve_openclaw_models_helper(source_path)))
    if helper is None:
        return updated

    resolved_target = target_path.resolve()
    openclaw_dir = resolved_target.parent

    @lru_cache
    def load(include_path: str):
        candidate = Path(include_path).resolve()
        if not candidate.is_relative_to(openclaw_dir) or not candidate.is_file():
            raise ValueError("OpenClaw does not accept this file")
        return helper.parse(candidate.read_text("utf-8-sig"))

    staged = _detach(updated)
    try:
        settings = helper.Settings(staged, str(resolved_target), load)
        offered = helper.section(generated["agents"]["defaults"], "models")
        shared = settings.effective(["agents", "defaults", "models"])
        new = helper.Names(offered, shared, {})
        agents = [
            (path, helper.Names(offered, shared, helper.section(entry, "models")))
            for path, entry in settings.agents()
        ]
        for _ in range(2):
            for path, names in agents:
                helper.prune(settings, [*path, "model"], helper.Names.main, [names])
                helper.prune(settings, [*path, "subagents", "model"], helper.Names.sub_agent, [names])
            helper.prune(settings, ["agents", "defaults", "compaction", "model"], helper.Names.compaction, [new])
            helper.prune_shared(settings, agents, new)
        return settings.config
    except Exception:
        print("[model-config-sync] WARNING: OpenClaw model settings are not checked", file=sys.stderr, flush=True)
        return updated


def apply_hermes_models(existing: dict[str, Any], generated: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(existing, dict) or not isinstance(generated, dict):
        raise ValueError("Hermes configuration must be a YAML mapping")
    providers = generated.get("providers")
    gateway_provider = providers.get(GATEWAY_PROVIDER) if isinstance(providers, dict) else None
    model = generated.get("model")
    if not isinstance(gateway_provider, dict) or not isinstance(model, dict):
        raise ValueError("generated Hermes Gateway configuration is incomplete")

    updated = _detach(existing)
    updated["providers"] = {GATEWAY_PROVIDER: _detach(gateway_provider)}
    updated["model"] = _detach(model)

    gen_overrides = generated.get("model_overrides")
    if isinstance(gen_overrides, dict):
        current_overrides = updated.get("model_overrides")
        overrides = _detach(current_overrides) if isinstance(current_overrides, dict) else {}
        for section_name in ("custom", GATEWAY_PROVIDER):
            desired_section = gen_overrides.get(section_name)
            if not isinstance(desired_section, dict):
                continue
            current_section = overrides.get(section_name)
            section = _detach(current_section) if isinstance(current_section, dict) else {}
            desired_lower = {k.lower() for k in desired_section if isinstance(k, str) and k != "_default"}
            section = {
                k: v
                for k, v in section.items()
                if not (
                    isinstance(k, str)
                    and k != "_default"
                    and k.lower() not in desired_lower
                    and isinstance(v, dict)
                    and set(v.keys()) == {"supports_reasoning"}
                )
            }
            for model_id, desired_entry in desired_section.items():
                if model_id == "_default" or not isinstance(desired_entry, dict):
                    continue
                target_key = None
                if isinstance(section.get(model_id), dict):
                    target_key = model_id
                else:
                    lower_id = model_id.lower()
                    for candidate, candidate_val in section.items():
                        if (
                            isinstance(candidate, str)
                            and candidate != "_default"
                            and candidate.lower() == lower_id
                            and isinstance(candidate_val, dict)
                        ):
                            target_key = candidate
                            break
                if target_key is not None:
                    merged_entry = _detach(section[target_key])
                    if "supports_reasoning" in desired_entry:
                        merged_entry["supports_reasoning"] = bool(desired_entry["supports_reasoning"])
                    section[target_key] = merged_entry
                else:
                    section[model_id] = _detach(desired_entry)
            overrides[section_name] = section
        updated["model_overrides"] = overrides
    return updated


def sync_once(agent_type: str, source_path: Path, target_path: Path, *, native_sandbox: bool = False) -> bool:
    """Synchronize source_path model settings into target_path. Return True if target_path changed."""
    checked_target = check_regular_target(target_path.absolute())
    if checked_target is None or not source_path.is_file():
        return False

    source_text = source_path.read_text(encoding="utf-8")
    target_text = checked_target.read_text(encoding="utf-8")

    if agent_type == "openclaw":
        generated = json.loads(source_text)
        existing = json.loads(target_text)
        updated = apply_openclaw_models(existing, generated, native_sandbox=native_sandbox)
        updated = prune_openclaw_agent_models(
            updated,
            generated,
            target_path=checked_target,
            source_path=source_path,
        )
        if updated == existing:
            return False
        write_file_inplace(checked_target, json.dumps(updated, indent=2, ensure_ascii=False) + "\n")
        return True

    if agent_type == "hermes":
        yaml_mod = _load_yaml_module()
        generated = yaml_mod.safe_load(source_text)
        existing = yaml_mod.safe_load(target_text)
        if existing is None:
            existing = {}
        updated = apply_hermes_models(existing, generated)
        if updated == existing:
            return False
        replace_file_atomic(checked_target, yaml_mod.safe_dump(updated, sort_keys=False))
        return True

    raise ValueError(f"unsupported agent type: {agent_type}")


def _file_state(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def watch_loop(
    agent_type: str,
    source_path: Path,
    target_path: Path,
    *,
    interval: float,
    native_sandbox: bool,
    stop_event: threading.Event | None = None,
) -> int:
    stop = stop_event or threading.Event()
    last_applied_digest: str | None = None
    last_failed_pair: tuple[str, tuple[int, int] | None] | None = None

    while not stop.is_set():
        try:
            source_bytes = source_path.read_bytes()
        except OSError:
            stop.wait(interval)
            continue

        digest = hashlib.sha256(source_bytes).hexdigest()
        if digest != last_applied_digest:
            target_state = _file_state(target_path)
            if target_state is not None:
                failure_key = (digest, target_state)
                if failure_key != last_failed_pair:
                    try:
                        sync_once(agent_type, source_path, target_path, native_sandbox=native_sandbox)
                        last_applied_digest = digest
                        last_failed_pair = None
                    except Exception:
                        # Configuration files can contain user values or secrets; never echo parse details.
                        print("[model-config-sync] SyncSkipped: preserving existing configuration", file=sys.stderr, flush=True)
                        last_failed_pair = failure_key

        stop.wait(interval)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent-type", choices=("openclaw", "hermes"), required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    if args.interval <= 0:
        parser.error("--interval must be positive")

    native_sandbox = os.environ.get("CETIRUN_NATIVE_SANDBOX") == "true"
    if args.once:
        try:
            sync_once(args.agent_type, args.source, args.target, native_sandbox=native_sandbox)
            return 0
        except Exception:
            print("[model-config-sync] SyncSkipped: preserving existing configuration", file=sys.stderr)
            return 1

    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    return watch_loop(
        args.agent_type,
        args.source,
        args.target,
        interval=args.interval,
        native_sandbox=native_sandbox,
        stop_event=stop_event,
    )


if __name__ == "__main__":
    raise SystemExit(main())
