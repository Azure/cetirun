# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Install NFS SQLite DELETE guards into pinned Hermes profile import, plugin storage, and Kanban connect."""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path


PROFILES_SHA256 = "9d3879d8bba807f03249b82595e8082116613c5e205cb902c67a825bece22e46"
PROFILES_REPLACEMENTS = (
    (
        '    "state.db", "state.db-wal", "state.db-shm", "sessions", "backups", "state-snapshots", "checkpoints",\n',
        '    "state.db", "state.db-wal", "state.db-shm", "state.db-journal", "sessions", "backups", "state-snapshots", "checkpoints",\n',
    ),
    (
        '    "state.db", "state.db-shm", "state.db-wal",\n'
        '    "hermes_state.db",\n'
        '    "response_store.db", "response_store.db-shm", "response_store.db-wal",\n',
        '    "state.db", "state.db-shm", "state.db-wal", "state.db-journal",\n'
        '    "hermes_state.db", "hermes_state.db-journal",\n'
        '    "response_store.db", "response_store.db-shm", "response_store.db-wal", "response_store.db-journal",\n',
    ),
    (
        "        for child in final_source.iterdir():\n"
        "            if child.name in PM_RUNTIME_ROOT_DIRS:\n"
        "                if child.is_dir():\n"
        "                    shutil.rmtree(child)\n"
        "                else:\n"
        "                    child.unlink()\n"
        "        shutil.move(str(final_source), str(profile_dir))\n",
        "        for child in final_source.iterdir():\n"
        "            if child.name in PM_RUNTIME_ROOT_DIRS:\n"
        "                if child.is_dir():\n"
        "                    shutil.rmtree(child)\n"
        "                else:\n"
        "                    child.unlink()\n"
        "        from cetirun_compat.nfs_sqlite import prepare_imported_profile_for_nfs\n"
        "        prepare_imported_profile_for_nfs(final_source)\n"
        "        shutil.move(str(final_source), str(profile_dir))\n",
    ),
)

PLUGIN_STORAGE_SHA256 = "97a396933dab9e8f3a2d3bf1d437881c5d2677cd2c0e993f05c681d489a7c758"
PLUGIN_STORAGE_REPLACEMENTS = (
    (
        '    return open_db(plugin_data_dir(name) / filename, db_label=f"plugin-data/{name}/{filename}",\n'
        '                   foreign_keys=True, row_factory=None, check_same_thread=False)\n',
        '    from cetirun_compat.nfs_sqlite import ensure_store_delete_for_nfs, validate_plugin_db_filename\n'
        '    validate_plugin_db_filename(filename)\n'
        '    target = plugin_data_dir(name) / filename\n'
        '    ensure_store_delete_for_nfs(target)\n'
        '    return open_db(target, db_label=f"plugin-data/{name}/{filename}",\n'
        '                   foreign_keys=True, row_factory=None, check_same_thread=False)\n',
    ),
)

SQLITE_UTIL_SHA256 = "1ffde9d5e896dee3282514c81676d00d7535c833fc6d5ef9c43a42ae3778de79"
SQLITE_UTIL_REPLACEMENTS = (
    (
        "    # Resolved at call time: fd-leak tests patch ``sqlite3.connect`` through the caller's module.\n"
        "    conn = sqlite3.connect(path, timeout=busy_timeout_ms / 1000, check_same_thread=check_same_thread)\n",
        "    # Resolved at call time: fd-leak tests patch ``sqlite3.connect`` through the caller's module.\n"
        "    # Route through connect_tracked so open_db() callers (including plugins) coordinate with\n"
        "    # sqlite_safe_read._live_lock alongside SessionDB and Kanban connections.\n"
        "    from hermes_cli.sqlite_safe_read import connect_tracked\n"
        "    conn = connect_tracked(\n"
        "        path,\n"
        "        tracking_path=path,\n"
        "        connect_fn=sqlite3.connect,\n"
        "        timeout=busy_timeout_ms / 1000,\n"
        "        check_same_thread=check_same_thread,\n"
        "    )\n",
    ),
)

KANBAN_CONNECT_SHA256 = "4b6e14bd4796db77c255d8267ff2ae24cc463db25a4ee80abe3d80d83d29ccbc"
KANBAN_CONNECT_REPLACEMENTS = (
    (
        "    path = db_path if db_path is not None else _kb.kanban_db_path(board=board)\n"
        "    try:\n"
        "        resolved = path.resolve()\n",
        "    path = db_path if db_path is not None else _kb.kanban_db_path(board=board)\n"
        "    from cetirun_compat.nfs_sqlite import validate_sqlite_store_path\n"
        "    validate_sqlite_store_path(path)\n"
        "    try:\n"
        "        resolved = path.resolve()\n",
    ),
    (
        "    with _cross_process_init_lock(resolved):\n"
        "        messages, reason = _probe_for_corruption(resolved)\n",
        "    with _cross_process_init_lock(resolved):\n"
        "        from cetirun_compat.nfs_sqlite import prepare_store_for_repair\n"
        "        prepare_store_for_repair(resolved)\n"
        "        messages, reason = _probe_for_corruption(resolved)\n",
    ),
    (
        "    _refuse_dead_board_resurrection(path, board)\n"
        "    path.parent.mkdir(parents=True, exist_ok=True)\n"
        "\n"
        "    # Fast path: once THIS process has initialized this path, skip the\n",
        "    _refuse_dead_board_resurrection(path, board)\n"
        "    from cetirun_compat.nfs_sqlite import validate_sqlite_store_path\n"
        "    validate_sqlite_store_path(path)\n"
        "    path.parent.mkdir(parents=True, exist_ok=True)\n"
        "\n"
        "    # Fast path: once THIS process has initialized this path, skip the\n",
    ),
    (
        "    resolved = str(path.resolve())\n"
        "    if resolved in _INITIALIZED_PATHS:\n",
        "    resolved = str(path.resolve())\n"
        "    from cetirun_compat.nfs_sqlite import is_wal_store_for_nfs\n"
        "    if resolved in _INITIALIZED_PATHS and not is_wal_store_for_nfs(path):\n",
    ),
    (
        "        _validate_sqlite_header(path)\n"
        "        _guard_existing_db_is_healthy(path)\n",
        "        from cetirun_compat.nfs_sqlite import ensure_store_delete_for_nfs\n"
        "        ensure_store_delete_for_nfs(path)\n"
        "        _validate_sqlite_header(path)\n"
        "        _guard_existing_db_is_healthy(path)\n",
    ),
    (
        "    _refuse_dead_board_resurrection(path, board)\n"
        "    path.parent.mkdir(parents=True, exist_ok=True)\n"
        "    # Clear the cache entry so connect() re-runs schema + migrations.\n",
        "    _refuse_dead_board_resurrection(path, board)\n"
        "    from cetirun_compat.nfs_sqlite import validate_sqlite_store_path\n"
        "    validate_sqlite_store_path(path)\n"
        "    path.parent.mkdir(parents=True, exist_ok=True)\n"
        "    # Clear the cache entry so connect() re-runs schema + migrations.\n",
    ),
)

STATE_WAL_SHA256 = "5fb152d748a373995093e253b10af3ab662f7331202ebd99d2897340d14b0e61"
STATE_WAL_REPLACEMENTS = (
    (
        "    config_module = sys.modules.get(\"hermes_cli.config\")\n"
        "    if getattr(getattr(config_module, \"__spec__\", None), \"_initializing\", False):\n"
        "        config_module = None\n"
        "    config_lock = getattr(config_module, \"_CONFIG_LOCK\", None)\n"
        "    acquired = config_lock is not None and config_lock.acquire(blocking=False)\n"
        "    try:\n"
        "        if config_lock is not None and not acquired:\n"
        "            # A config writer cannot hold up work on an initialized database.\n"
        "            # Preserve its observed mode; defer configuration-driven transitions.\n"
        "            current_mode = _on_disk_journal_mode(conn)\n"
        "            if current_mode == \"wal\":\n"
        "                if is_sqlite_wal_reset_vulnerable():\n"
        "                    return _apply_delete_for_wal_reset_bug(conn, db_label=db_label)\n"
        "                _apply_wal_companions(conn)\n"
        "                return \"wal\"\n"
        "            if current_mode == \"delete\" and not require_wal and _database_has_content(conn):\n"
        "                if is_sqlite_wal_reset_vulnerable():\n"
        "                    _log_wal_reset_bug_once(db_label, kept_wal=False)\n"
        "                return \"delete\"\n"
        "        configured = resolve_journal_mode()\n"
        "    finally:\n"
        "        if acquired:\n"
        "            config_lock.release()\n",
        "    db_file = _connection_db_file(conn)\n"
        "    # In-memory fallback connections (e.g. ResponseStore / RunIdempotencyStore when disk open fails)\n"
        "    # report journal_mode='memory'; keep them working even under NFS DELETE or unreadable policy.\n"
        "    if not db_file and not require_wal and _on_disk_journal_mode(conn) == \"memory\":\n"
        "        return \"memory\"\n"
        "    from cetirun_compat.nfs_sqlite import resolve_required_journal_mode\n"
        "    required_mode = resolve_required_journal_mode(db_file)\n"
        "    if required_mode == \"delete\":\n"
        "        configured = \"delete\"\n"
        "    else:\n"
        "        config_module = sys.modules.get(\"hermes_cli.config\")\n"
        "        if getattr(getattr(config_module, \"__spec__\", None), \"_initializing\", False):\n"
        "            config_module = None\n"
        "        config_lock = getattr(config_module, \"_CONFIG_LOCK\", None)\n"
        "        acquired = config_lock is not None and config_lock.acquire(blocking=False)\n"
        "        try:\n"
        "            if config_lock is not None and not acquired:\n"
        "                # A config writer cannot hold up work on an initialized database.\n"
        "                # Preserve its observed mode; defer configuration-driven transitions.\n"
        "                current_mode = _on_disk_journal_mode(conn)\n"
        "                if current_mode == \"wal\":\n"
        "                    if is_sqlite_wal_reset_vulnerable():\n"
        "                        return _apply_delete_for_wal_reset_bug(conn, db_label=db_label)\n"
        "                    _apply_wal_companions(conn)\n"
        "                    return \"wal\"\n"
        "                if current_mode == \"delete\" and not require_wal and _database_has_content(conn):\n"
        "                    if is_sqlite_wal_reset_vulnerable():\n"
        "                        _log_wal_reset_bug_once(db_label, kept_wal=False)\n"
        "                    return \"delete\"\n"
        "            configured = resolve_journal_mode()\n"
        "        finally:\n"
        "            if acquired:\n"
        "                config_lock.release()\n",
    ),
)

STATE_SHA256 = "dd50e9091ce6b9ebd76d157661bf82aa135d9c6bfe56ec57aed02b3cf901c4f2"
STATE_REPLACEMENTS = (
    (
        '                    preflight_db_writability(self.db_path, db_label="state.db")\n'
        '                    self._handle_quarantine_if_invalid(already_locked=lock_acquired)\n',
        '                    preflight_db_writability(self.db_path, db_label="state.db")\n'
        '                    from cetirun_compat.nfs_sqlite import ensure_store_delete_for_nfs\n'
        '                    ensure_store_delete_for_nfs(self.db_path)\n'
        '                    self._handle_quarantine_if_invalid(already_locked=lock_acquired)\n',
    ),
    (
        '                preflight_db_writability(self.db_path, db_label="state.db")\n'
        '                self._handle_quarantine_if_invalid(already_locked=False)\n',
        '                preflight_db_writability(self.db_path, db_label="state.db")\n'
        '                from cetirun_compat.nfs_sqlite import ensure_store_delete_for_nfs\n'
        '                ensure_store_delete_for_nfs(self.db_path)\n'
        '                self._handle_quarantine_if_invalid(already_locked=False)\n',
    ),
)

STATE_DBFILE_SHA256 = "76351e8319a0697d7acda37cd4421ac81e7ab8b1fd6bdc6259101916a76db5b6"
STATE_DBFILE_REPLACEMENTS = (
    (
        '        n = 0\n'
        '        while dest.exists():\n'
        '            n += 1\n'
        '            dest = path.with_name(f"{stem}-{n}.bak")\n'
        '        try:\n'
        '            path.rename(dest)\n'
        '        except OSError as exc:\n'
        '            logger.error("Failed to quarantine invalid %s: %s", path, exc)\n'
        '            return None\n'
        '        for suffix in ("-wal", "-shm"):\n'
        '            side = Path(str(path) + suffix)\n'
        '            if side.exists():\n'
        '                with contextlib.suppress(OSError):\n'
        '                    side.rename(Path(str(dest) + suffix))\n'
        '        return dest\n',
        '        n = 0\n'
        '        while True:\n'
        '            collision = False\n'
        '            for candidate in (dest, *(Path(str(dest) + s) for s in ("-wal", "-shm", "-journal"))):\n'
        '                try:\n'
        '                    os.lstat(candidate)\n'
        '                    collision = True\n'
        '                    break\n'
        '                except FileNotFoundError:\n'
        '                    continue\n'
        '                except OSError as exc:\n'
        '                    logger.error("Failed to inspect quarantine destination %s: %s", candidate, exc)\n'
        '                    return None\n'
        '            if not collision:\n'
        '                break\n'
        '            n += 1\n'
        '            dest = path.with_name(f"{stem}-{n}.bak")\n'
        '        moved_sides = []\n'
        '        for suffix in ("-wal", "-shm", "-journal"):\n'
        '            side = Path(str(path) + suffix)\n'
        '            try:\n'
        '                os.lstat(side)\n'
        '            except FileNotFoundError:\n'
        '                continue\n'
        '            except OSError as exc:\n'
        '                for orig_side, archived_side in reversed(moved_sides):\n'
        '                    with contextlib.suppress(OSError):\n'
        '                        archived_side.rename(orig_side)\n'
        '                logger.error("Failed to inspect sidecar %s: %s", side, exc)\n'
        '                return None\n'
        '            side_dest = Path(str(dest) + suffix)\n'
        '            try:\n'
        '                side.rename(side_dest)\n'
        '                moved_sides.append((side, side_dest))\n'
        '            except OSError as exc:\n'
        '                for orig_side, archived_side in reversed(moved_sides):\n'
        '                    with contextlib.suppress(OSError):\n'
        '                        archived_side.rename(orig_side)\n'
        '                logger.error("Failed to quarantine sidecar %s: %s", side, exc)\n'
        '                return None\n'
        '        try:\n'
        '            path.rename(dest)\n'
        '        except OSError as exc:\n'
        '            for orig_side, archived_side in reversed(moved_sides):\n'
        '                with contextlib.suppress(OSError):\n'
        '                    archived_side.rename(orig_side)\n'
        '            logger.error("Failed to quarantine invalid %s: %s", path, exc)\n'
        '            return None\n'
        '        return dest\n',
    ),
)

TARGETS = (
    ("hermes_cli/profiles.py", PROFILES_SHA256, PROFILES_REPLACEMENTS),
    ("plugins/plugin_storage.py", PLUGIN_STORAGE_SHA256, PLUGIN_STORAGE_REPLACEMENTS),
    ("hermes_cli/sqlite_util.py", SQLITE_UTIL_SHA256, SQLITE_UTIL_REPLACEMENTS),
    ("hermes_cli/kanban_db_connect.py", KANBAN_CONNECT_SHA256, KANBAN_CONNECT_REPLACEMENTS),
    ("hermes_state.py", STATE_SHA256, STATE_REPLACEMENTS),
    ("hermes_state_dbfile.py", STATE_DBFILE_SHA256, STATE_DBFILE_REPLACEMENTS),
    ("hermes_state_wal.py", STATE_WAL_SHA256, STATE_WAL_REPLACEMENTS),
)


def _prepare(source: bytes | str, expected_sha256: str, replacements: tuple[tuple[str, str], ...], label: str) -> str:
    if isinstance(source, bytes):
        source = source.decode("utf-8")
    original = source
    for before, after in reversed(replacements):
        if after in original:
            original = original.replace(after, before, 1)
    if hashlib.sha256(original.encode("utf-8")).hexdigest() != expected_sha256:
        raise ValueError(f"Unsupported Hermes {label} source; review the pinned integration")
    updated = original
    for before, after in replacements:
        if updated.count(before) != 1:
            raise ValueError(f"Hermes {label} integration point changed")
        updated = updated.replace(before, after, 1)
    return updated


def prepare_patch(relative: str, source: bytes | str) -> str:
    for rel, expected_sha, replacements in TARGETS:
        if rel == relative:
            return _prepare(source, expected_sha, replacements, rel)
    raise ValueError(f"Unknown Hermes NFS SQLite patch target: {relative}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        # Prepare every target before writing any file so a refused source changes nothing.
        updated = [
            (args.root / rel, _prepare((args.root / rel).read_bytes(), expected_sha, replacements, rel))
            for rel, expected_sha, replacements in TARGETS
        ]
        if not args.check:
            for path, text in updated:
                path.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as error:
        parser.exit(1, str(error) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
