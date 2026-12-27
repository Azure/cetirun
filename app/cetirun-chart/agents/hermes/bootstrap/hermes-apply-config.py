#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Apply already-generated Hermes files. This does not choose model settings.

On the platform AI Gateway (--gateway-key-env), the generated model choice and
the CetiRun AI Gateway provider replace the saved ones instead of merging into
them, so a model the Gateway no longer offers leaves Hermes' list. The variable
that carries the Agent's key is reserved: Hermes loads its .env over the
process environment, so no assignment of it stays in .env, neither a saved one
nor one in the generated file. The Gateway is required; direct provider
selection is not supported.
"""

from __future__ import annotations

import argparse
import copy
import importlib.util
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any

try:
    import hermes_yaml as yaml
except ImportError:
    # Repository helper tests also run with the shared initializer's PyYAML dependency.
    import yaml


def _load_nfs_sqlite():
    candidates = (
        Path(__file__).resolve().with_name("hermes-nfs-sqlite.py"),
        Path(__file__).resolve().parents[1] / "compat/nfs_sqlite.py",
    )
    for path in candidates:
        if path.is_file():
            spec = importlib.util.spec_from_file_location("cetirun_nfs_sqlite", path)
            if spec is not None and spec.loader is not None:
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                return module
    from cetirun_compat import nfs_sqlite
    return nfs_sqlite


_NFS_SQLITE = _load_nfs_sqlite()
RetainedWALError = _NFS_SQLITE.RetainedWALError

# The provider the chart renders for the platform AI Gateway.
GATEWAY_PROVIDER = "cetirun-gateway"
RESERVED_ENV = ("CETIRUN_AI_GATEWAY", "CETIRUN_HERMES_NFS_HOME")
INGRESS_ENV = ("API_SERVER_ENABLED", "API_SERVER_HOST", "API_SERVER_PORT", "HERMES_WEBAPP_PUBLIC_URL")
ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
# Hermes' OFFER_VERSION for the shared-metrics offer (2 = after the type-ahead fix).
SHARED_METRICS_OFFER_VERSION = 2
# Entries of HOME lists that only the generated configuration adds: a start
# whose generated configuration does not have them removes them from HOME.
PLATFORM_LIST_ENTRIES = (
    ("plugins", "enabled", ("cetirun-memory-context", "cetirun-session-log", "cetirun-gateway-errors")),
    ("skills", "external_dirs", ("/home/vibe/.agents/skills",)),
)
# The CetiRun session log plugin, which logger.enabled turns on, and its files.
SESSION_LOG_PLUGIN = "cetirun-session-log"
SESSION_LOG_DIR = Path(".hermes/cetirun-session-log")
# Shared root-only stores (gateway/hosted_rooms.py, hermes_cli/kanban_db.py).
HERMES_ROOT_ONLY_DATABASES = (
    Path("shared-state.db"),
    Path("kanban.db"),
)
HERMES_ROOT_KANBAN_DB = Path("kanban.db")
HERMES_ROOT_KANBAN_BOARDS_DIR = Path("kanban/boards")


def read_yaml(path: Path) -> dict[str, Any]:
    # Path.exists() is also false after an I/O error, and then the file of the
    # owner would be replaced. Only a missing file has no settings.
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    value = yaml.safe_load(text)
    if not isinstance(value, dict):
        raise ValueError("configuration must be an object")
    return value


def read_env(path: Path) -> dict[str, str]:
    values = {}
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return values
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", line)
        if not match:
            raise ValueError("invalid environment assignment")
        name, value = match.groups()
        values[name] = value
    return values


def merge(base: Any, override: Any) -> Any:
    if not isinstance(base, dict) or not isinstance(override, dict):
        return copy.deepcopy(override)
    result = copy.deepcopy(base)
    for key, value in override.items():
        result[key] = merge(result.get(key), value)
    return result


def reconcile_platform_lists(existing: dict[str, Any], generated: dict[str, Any], merged: dict[str, Any], home: Path) -> None:
    for section, key, owned in PLATFORM_LIST_ENTRIES:
        saved, desired = existing.get(section) or {}, generated.get(section) or {}
        if not isinstance(saved, dict) or not isinstance(desired, dict):
            raise ValueError("invalid plugin or skills configuration")
        if key not in saved and key not in desired:
            continue
        before, after = saved.get(key) or [], desired.get(key) or []
        if not isinstance(before, list) or not isinstance(after, list) or not all(isinstance(item, str) for item in before + after):
            raise ValueError("plugin and skills paths must be lists of strings")
        managed = set(owned)
        legacy = home / ".aks/skills"
        if (section == "skills" and "/opt/cetirun/cetiadmin/skills" in after
                and not legacy.exists() and not legacy.is_symlink() and not legacy.parent.is_symlink()):
            managed.add("/home/vibe/.aks/skills")
        values = [item for item in before if item not in managed or item in after]
        if not isinstance(merged.get(section), dict):
            merged[section] = {}
        merged[section][key] = list(dict.fromkeys(values + after))


def remove_session_log(home: Path, generated: dict[str, Any]) -> None:
    """Delete the session log plugin's files when the generated configuration
    does not enable it, so that nothing it wrote is copied after the logger is
    turned on again."""
    plugins = generated.get("plugins")
    enabled = plugins.get("enabled") if isinstance(plugins, dict) else None
    if isinstance(enabled, list) and SESSION_LOG_PLUGIN in enabled:
        return
    target = home / SESSION_LOG_DIR
    if target.is_dir() and not target.is_symlink():
        shutil.rmtree(target)
    elif target.exists() or target.is_symlink():
        target.unlink()


def check_destination(root: Path, relative: Path) -> Path:
    target = root
    for part in relative.parts:
        target /= part
        if target.is_symlink():
            raise ValueError("destination contains a symlink")
    if target.exists() and not target.is_file():
        raise ValueError("destination is not a regular file")
    return target


def replace_file(path: Path, content: str) -> None:
    fd, name = tempfile.mkstemp(prefix=path.name + ".tmp.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(name, 0o600)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def answer_shared_metrics(existing: dict[str, Any], config: dict[str, Any]) -> None:
    """Answer Hermes' "Share usage stats with Nous" offer with "No thanks" for a
    HOME that has no answer yet.

    Hermes reads the answer only from the user's own config.yaml (keys
    telemetry.shared_metrics.enabled and .send; offer_version settles an "off"
    answer, see hermes_cli/observability/shared_metrics_consent.py). An answer
    that the user saved stays as it is, also when the generated file contains
    one. An earlier "off" answer without offer_version gets it, so Hermes does
    not ask again.
    """
    telemetry = existing.get("telemetry")
    saved = telemetry.get("shared_metrics") if isinstance(telemetry, dict) else None
    saved = copy.deepcopy(saved) if isinstance(saved, dict) else {}
    if "enabled" not in saved and "send" not in saved:
        saved.update({"enabled": False, "send": False, "offer_version": SHARED_METRICS_OFFER_VERSION})
    elif saved.get("enabled") is not True and "offer_version" not in saved:
        saved["offer_version"] = SHARED_METRICS_OFFER_VERSION
    section = config.get("telemetry")
    # Hermes ignores a telemetry value that is not a mapping.
    config["telemetry"] = dict(section) if isinstance(section, dict) else {}
    config["telemetry"]["shared_metrics"] = saved


def apply_gateway(config: dict[str, Any], desired: dict[str, Any]) -> dict[str, Any]:
    """Replace the model choice and the Gateway provider with the generated ones."""
    provider = (desired.get("providers") or {}).get(GATEWAY_PROVIDER)
    if not isinstance(provider, dict) or not isinstance(desired.get("model"), dict):
        raise ValueError("generated Gateway configuration is incomplete")
    config["providers"] = {GATEWAY_PROVIDER: copy.deepcopy(provider)}
    config["model"] = copy.deepcopy(desired["model"])
    return config


def apply_database(config: dict[str, Any], desired: dict[str, Any]) -> dict[str, Any]:
    """Keep a generated SQLite journal mode (for example delete on NFS) authoritative."""
    database = desired.get("database")
    if not isinstance(database, dict) or "journal_mode" not in database:
        return config
    section = config.get("database")
    updated = copy.deepcopy(section) if isinstance(section, dict) else {}
    updated["journal_mode"] = copy.deepcopy(database["journal_mode"])
    config["database"] = updated
    return config


def requests_delete_journal_mode(config: dict[str, Any]) -> bool:
    """Return True when config explicitly requests SQLite DELETE journal mode."""
    database = config.get("database")
    raw = database.get("journal_mode") if isinstance(database, dict) else None
    return isinstance(raw, str) and raw.strip().lower() == "delete"


def _iter_hermes_database_paths(hermes_dir: Path) -> list[Path]:
    """Return existing root and named-profile Hermes SQLite stores using shared per-profile discovery."""
    candidates = _NFS_SQLITE.iter_profile_databases(hermes_dir, display_root=hermes_dir)
    for relative in HERMES_ROOT_ONLY_DATABASES:
        found = _NFS_SQLITE.resolve_database(hermes_dir, hermes_dir, relative)
        if found is not None:
            candidates.append(found)
    boards_dir: Path | None = hermes_dir
    for part in HERMES_ROOT_KANBAN_BOARDS_DIR.parts:
        boards_dir = boards_dir / part
        entry = _NFS_SQLITE.lstat_path(hermes_dir, boards_dir, context="cannot inspect kanban directory")
        if entry is None:
            boards_dir = None
            break
        if stat.S_ISLNK(entry.st_mode):
            raise RetainedWALError(
                _NFS_SQLITE.ambiguous_sidecar_recovery_message(hermes_dir, boards_dir, "kanban directory is a symlink")
            )
        if not stat.S_ISDIR(entry.st_mode):
            boards_dir = None
            break
    if boards_dir is not None:
        try:
            board_entries = sorted(boards_dir.iterdir())
        except OSError as exc:
            raise RetainedWALError(
                _NFS_SQLITE.ambiguous_sidecar_recovery_message(
                    hermes_dir, boards_dir, f"cannot list kanban boards: {type(exc).__name__}"
                )
            ) from exc
        for board_dir in board_entries:
            entry = _NFS_SQLITE.lstat_path(hermes_dir, board_dir, context="cannot inspect kanban board directory")
            if entry is None:
                continue
            if stat.S_ISLNK(entry.st_mode):
                raise RetainedWALError(
                    _NFS_SQLITE.ambiguous_sidecar_recovery_message(
                        hermes_dir, board_dir, "kanban board directory is a symlink"
                    )
                )
            if not stat.S_ISDIR(entry.st_mode):
                continue
            found = _NFS_SQLITE.resolve_database(hermes_dir, board_dir, HERMES_ROOT_KANBAN_DB)
            if found is not None:
                candidates.append(found)
    profiles_dir = hermes_dir / "profiles"
    profiles_entry = _NFS_SQLITE.lstat_path(hermes_dir, profiles_dir, context="cannot inspect profiles directory")
    if profiles_entry is not None:
        if stat.S_ISLNK(profiles_entry.st_mode):
            raise RetainedWALError(
                _NFS_SQLITE.ambiguous_sidecar_recovery_message(hermes_dir, profiles_dir, "profiles directory is a symlink")
            )
        if stat.S_ISDIR(profiles_entry.st_mode):
            try:
                profile_entries = sorted(profiles_dir.iterdir())
            except OSError as exc:
                raise RetainedWALError(
                    _NFS_SQLITE.ambiguous_sidecar_recovery_message(
                        hermes_dir, profiles_dir, f"cannot list profiles: {type(exc).__name__}"
                    )
                ) from exc
            for profile_dir in profile_entries:
                entry = _NFS_SQLITE.lstat_path(hermes_dir, profile_dir, context="cannot inspect profile directory")
                if entry is None:
                    continue
                if stat.S_ISLNK(entry.st_mode):
                    raise RetainedWALError(
                        _NFS_SQLITE.ambiguous_sidecar_recovery_message(
                            hermes_dir, profile_dir, "profile directory is a symlink"
                        )
                    )
                if not stat.S_ISDIR(entry.st_mode):
                    continue
                candidates.extend(_NFS_SQLITE.iter_profile_databases(profile_dir, display_root=hermes_dir))
    return candidates


def _ensure_hermes_dir_for_wal_scan(hermes_dir: Path) -> bool:
    entry = _NFS_SQLITE.lstat_path(hermes_dir, hermes_dir, context="cannot inspect .hermes directory")
    if entry is None:
        return False
    if stat.S_ISLNK(entry.st_mode) or not stat.S_ISDIR(entry.st_mode):
        raise RetainedWALError("RetainedSQLiteWALDatabase: .hermes is not a regular directory")
    return True


def find_retained_wal_databases(hermes_dir: Path) -> list[Path]:
    """Locate Hermes-owned SQLite databases that still use WAL mode or retain -wal/-shm sidecars."""
    if not _ensure_hermes_dir_for_wal_scan(hermes_dir):
        return []
    return _NFS_SQLITE.find_wal_databases(hermes_dir, _iter_hermes_database_paths(hermes_dir))


def reconcile_retained_wal_databases(hermes_dir: Path, *, check_only: bool = False) -> list[Path]:
    """Convert or verify all retained WAL SQLite databases under hermes_dir before Hermes starts."""
    if not _ensure_hermes_dir_for_wal_scan(hermes_dir):
        return []
    return _NFS_SQLITE.reconcile_databases(hermes_dir, _iter_hermes_database_paths(hermes_dir), check_only=check_only)


def reserve_ingress_listeners(config: dict[str, Any], env: dict[str, str]) -> None:
    """Keep only the Pod's listener settings authoritative, not HOME overrides."""
    # The native loader merges all three YAML spellings over gateway.json.
    for path in (("api_server",), ("platforms", "api_server"), ("gateway", "platforms", "api_server"), ("gateway", "api_server")):
        api = config
        for name in path:
            if not isinstance(api, dict):
                raise ValueError("invalid API platform configuration")
            child = api.get(name)
            if child is None:
                api = None
                break
            if not isinstance(child, dict):
                raise ValueError("invalid API platform configuration")
            # deepcopy preserves YAML aliases. Detach each managed path before
            # replacing children or removing keys shared with user preferences.
            api[name] = child.copy()
            api = api[name]
        if api is not None:
            if not isinstance(api, dict):
                raise ValueError("invalid API platform configuration")
            # Hermes promotes flat adapter settings into extra, with extra
            # taking precedence; both spellings must yield to the Pod binding.
            for name in ("enabled", "host", "port", "key"):
                api.pop(name, None)
            extra = api.get("extra")
            if extra is not None:
                if not isinstance(extra, dict):
                    raise ValueError("invalid API adapter configuration")
                extra = extra.copy()
                api["extra"] = extra
                for name in ("host", "port", "key", "_enabled_explicit"):
                    extra.pop(name, None)
    for name in INGRESS_ENV:
        env.pop(name, None)


def validate_ingress_environment() -> None:
    port = os.environ.get("API_SERVER_PORT", "")
    if (
        os.environ.get("CETIRUN_INGRESS_MTLS") != "true"
        or os.environ.get("API_SERVER_ENABLED") != "true"
        or os.environ.get("API_SERVER_HOST") != "127.0.0.1"
        or not re.fullmatch(r"[0-9]+", port)
        or not 1024 <= int(port) <= 65535
        or int(port) in (7681, 9120, 15440, 15443, 15444, 15445)
    ):
        raise ValueError("authoritative ingress binding is unavailable")


def without_ingress_environment(text: str) -> str:
    return "".join(
        line for line in text.splitlines(keepends=True)
        if line.strip().split("=", 1)[0] not in INGRESS_ENV
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--env", type=Path)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--gateway-key-env", default="CETIRUN_GATEWAY_API_KEY", help="the variable carrying the Agent's Gateway key")
    parser.add_argument("--ingress-mtls", action="store_true", help="reserve the managed API listener bindings")
    parser.add_argument("--nfs-home", action="store_true", help="enforce SQLite DELETE journal mode and convert retained Hermes WAL databases for NFS HOME")
    parser.add_argument("--listeners-only", action="store_true", help="enforce mTLS listener authority before a supervised gateway start")
    args = parser.parse_args()
    if args.listeners_only and (not args.ingress_mtls or args.check or args.nfs_home or args.config is not None or args.env is not None):
        parser.error("--listeners-only requires only --home and --ingress-mtls")
    if not args.check and not args.listeners_only and (args.config is None or args.env is None):
        parser.error("--config and --env are required unless --check is used")
    if not ENV_NAME.fullmatch(args.gateway_key_env):
        parser.error("--gateway-key-env must name an environment variable")
    try:
        root = args.home.absolute()
        if root == Path("/") or root.is_symlink() or not root.is_dir():
            raise ValueError("invalid HOME")
        config_path = check_destination(root, Path(".hermes/config.yaml"))
        env_path = check_destination(root, Path(".hermes/.env"))
        existing_config = read_yaml(config_path)
        existing_env = read_env(env_path)
        legacy_path, legacy, existing_legacy = None, None, None
        if args.ingress_mtls:
            legacy_path = check_destination(root, Path(".hermes/gateway.json"))
            if legacy_path.exists():
                existing_legacy = json.loads(legacy_path.read_text(encoding="utf-8"))
                if not isinstance(existing_legacy, dict):
                    raise ValueError("invalid legacy gateway configuration")
                legacy = copy.deepcopy(existing_legacy)
                reserve_ingress_listeners(legacy, {})
        if args.check or args.listeners_only:
            if not config_path.is_file() or not env_path.is_file():
                raise ValueError("required configuration is missing")
            if args.check and args.nfs_home:
                if not requests_delete_journal_mode(existing_config):
                    raise ValueError("NFS HOME database journal_mode override remains")
                reconcile_retained_wal_databases(root / ".hermes", check_only=True)
            if args.ingress_mtls:
                config, env = copy.deepcopy(existing_config), dict(existing_env)
                reserve_ingress_listeners(config, env)
                if args.check and (config != existing_config or env != existing_env or legacy != existing_legacy):
                    raise ValueError("persisted ingress overrides remain")
                if args.listeners_only:
                    validate_ingress_environment()
                    if config != existing_config:
                        replace_file(config_path, yaml.safe_dump(config, sort_keys=False))
                    if env != existing_env:
                        replace_file(env_path, without_ingress_environment(env_path.read_text(encoding="utf-8")))
                    if legacy != existing_legacy:
                        replace_file(legacy_path, json.dumps(legacy, indent=2) + "\n")
            return 0
        if not args.config.is_file() or not args.env.is_file():
            raise ValueError("required input is missing")
        generated = read_yaml(args.config)
        generated_env = read_env(args.env)
        desired_config = merge(existing_config, generated)
        platforms = desired_config.get("platforms")
        if isinstance(platforms, dict) and "cetirun_teams" in platforms:
            # Detach YAML aliases before retiring the removed adapter reference.
            desired_config["platforms"] = {key: value for key, value in platforms.items() if key != "cetirun_teams"}
        reconcile_platform_lists(existing_config, generated, desired_config, root)
        desired_config = apply_gateway(desired_config, generated)
        if args.nfs_home:
            desired_config = apply_database(desired_config, {"database": {"journal_mode": "delete"}})
            reconcile_retained_wal_databases(root / ".hermes")
        answer_shared_metrics(existing_config, desired_config)
        for key, value in generated_env.items():
            if value or key not in existing_env:
                existing_env[key] = value
        # Hermes loads .env over its environment, where the chart puts the
        # Agent's key: no assignment of the key's variable may remain.
        for name in (args.gateway_key_env, *RESERVED_ENV):
            existing_env.pop(name, None)
        if args.ingress_mtls:
            reserve_ingress_listeners(desired_config, existing_env)
        config_text = yaml.safe_dump(desired_config, sort_keys=False)
        env_text = "".join(f"{key}={value}\n" for key, value in existing_env.items())
        replace_file(config_path, config_text)
        replace_file(env_path, env_text)
        if legacy != existing_legacy:
            replace_file(legacy_path, json.dumps(legacy, indent=2) + "\n")
        remove_session_log(root, generated)
        return 0
    except RetainedWALError as exc:
        # Recovery guidance contains only the sanitized relative database path, never credentials.
        print(f"[agent-init] {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, yaml.YAMLError):
        # Parser diagnostics can contain credential values. Do not echo them.
        print("[agent-init] HermesConfigApplyFailed: preserving unapplied files", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
