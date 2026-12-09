# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Convert or reject WAL SQLite stores in an imported profile before NFS activation."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
from urllib.parse import quote


SQLITE_MAGIC = b"SQLite format 3\x00"
# Keep in sync with agents/hermes/bootstrap/hermes-apply-config.py HERMES_HOME_DATABASES.
PROFILE_SQLITE_DATABASES = (
    Path("state.db"),
    Path("projects.db"),
    Path("response_store.db"),
    Path("runs_idempotency.db"),
    Path("cron/executions.db"),
    Path("cron/deliveries.db"),
    Path("cron/notepad.db"),
    Path("verification_evidence.db"),
    Path("gateway/discord_message_recovery.db"),
    Path("telemetry/shared_metrics/metrics.sqlite3"),
)
PLUGIN_DATA_DIR = Path("plugin-data")
SQLITE_EXTENSIONS = frozenset({".db", ".sqlite", ".sqlite3"})


def nfs_delete_enforced() -> bool:
    """Return True when the Agent runs under the Operator-verified NFS DELETE policy."""
    if os.environ.get("CETIRUN_HERMES_NFS_HOME") == "true":
        return True
    try:
        from hermes_cli.managed_scope import load_managed_config
        managed = load_managed_config()
    except Exception:
        return False
    database = managed.get("database") if isinstance(managed, dict) else None
    raw = database.get("journal_mode") if isinstance(database, dict) else None
    return isinstance(raw, str) and raw.strip().lower() == "delete"


def _error_message(profile_root: Path, path: Path, detail: str) -> str:
    try:
        rel = path.relative_to(profile_root).as_posix()
    except ValueError:
        rel = path.name
    return (
        f"RetainedSQLiteWALDatabase: imported profile {rel} ({detail}). "
        "Convert WAL databases to DELETE mode offline before importing into an NFS Agent."
    )


def _resolve_profile_database(profile_root: Path, relative: Path) -> Path | None:
    current = profile_root
    for part in relative.parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise ValueError(_error_message(profile_root, current, "database parent directory is a symlink"))
        if not current.exists() or not current.is_dir():
            return None
    target = current / relative.parts[-1]
    if target.is_symlink():
        raise ValueError(_error_message(profile_root, target, "database path is a symlink"))
    if not target.exists():
        return None
    if not target.is_file():
        raise ValueError(_error_message(profile_root, target, "database path is not a regular file"))
    return target


def _iter_profile_databases(profile_root: Path) -> list[Path]:
    candidates: list[Path] = []
    for relative in PROFILE_SQLITE_DATABASES:
        found = _resolve_profile_database(profile_root, relative)
        if found is not None:
            candidates.append(found)
    plugin_root = profile_root / PLUGIN_DATA_DIR
    if plugin_root.is_symlink():
        raise ValueError(_error_message(profile_root, plugin_root, "plugin-data directory is a symlink"))
    if plugin_root.exists() and plugin_root.is_dir():
        for plugin_dir in sorted(plugin_root.iterdir()):
            if plugin_dir.is_symlink():
                raise ValueError(_error_message(profile_root, plugin_dir, "plugin-data subdirectory is a symlink"))
            if not plugin_dir.is_dir():
                continue
            for entry in sorted(plugin_dir.iterdir()):
                if entry.name.endswith(("-wal", "-shm", "-journal")):
                    continue
                if entry.is_symlink():
                    if entry.suffix.lower() in SQLITE_EXTENSIONS:
                        raise ValueError(_error_message(profile_root, entry, "database path is a symlink"))
                    continue
                if entry.is_file() and entry.suffix.lower() in SQLITE_EXTENSIONS:
                    candidates.append(entry)
    return candidates


def _sqlite_wal_status(profile_root: Path, path: Path) -> tuple[bool, bool, bool]:
    if path.is_symlink():
        raise ValueError(_error_message(profile_root, path, "database path is a symlink"))
    wal_path = path.with_name(path.name + "-wal")
    shm_path = path.with_name(path.name + "-shm")
    for sidecar in (wal_path, shm_path):
        if sidecar.is_symlink():
            raise ValueError(_error_message(profile_root, path, f"{sidecar.name} is a symlink"))
    try:
        with path.open("rb") as handle:
            header = handle.read(20)
    except OSError as exc:
        raise ValueError(_error_message(profile_root, path, f"unreadable file: {type(exc).__name__}")) from exc
    if len(header) < 20 or header[:16] != SQLITE_MAGIC:
        return False, False, False
    header_is_wal = header[18] == 2 or header[19] == 2
    has_sidecars = wal_path.exists() or shm_path.exists()
    return True, header_is_wal, has_sidecars


def _convert_staged_database_to_delete(profile_root: Path, path: Path) -> None:
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(path), timeout=0.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=0")
        lock_row = conn.execute("PRAGMA locking_mode=EXCLUSIVE").fetchone()
        if not lock_row or str(lock_row[0]).strip().lower() != "exclusive":
            raise ValueError(_error_message(profile_root, path, "could not enter exclusive locking mode"))
        conn.execute("BEGIN EXCLUSIVE")
        conn.execute("COMMIT")
        ckpt = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if not ckpt or len(ckpt) < 3 or int(ckpt[0]) != 0 or int(ckpt[1]) != int(ckpt[2]):
            raise ValueError(_error_message(profile_root, path, "WAL checkpoint did not quiesce all frames"))
        mode_row = conn.execute("PRAGMA journal_mode=DELETE").fetchone()
        if not mode_row or str(mode_row[0]).strip().lower() != "delete":
            actual = str(mode_row[0]).strip().lower() if mode_row and mode_row[0] is not None else "unknown"
            raise ValueError(_error_message(profile_root, path, f"journal_mode remained {actual}"))
        conn.execute("PRAGMA locking_mode=NORMAL")
        conn.execute("SELECT 1").fetchone()
    except ValueError:
        raise
    except (sqlite3.Error, OSError) as exc:
        raise ValueError(_error_message(profile_root, path, f"exclusive conversion failed: {exc}")) from exc
    finally:
        if conn is not None:
            conn.close()

    is_sqlite, header_is_wal, has_sidecars = _sqlite_wal_status(profile_root, path)
    if not is_sqlite or header_is_wal or has_sidecars:
        raise ValueError(_error_message(profile_root, path, "WAL header or sidecar files remain after conversion"))
    verify_conn: sqlite3.Connection | None = None
    try:
        verify_uri = f"file:{quote(str(path), safe='/')}?mode=ro"
        verify_conn = sqlite3.connect(verify_uri, uri=True, timeout=0.0)
        verify_row = verify_conn.execute("PRAGMA journal_mode").fetchone()
        actual = str(verify_row[0]).strip().lower() if verify_row and verify_row[0] is not None else ""
        if actual != "delete":
            raise ValueError(_error_message(profile_root, path, f"verified journal_mode is {actual or 'unknown'}"))
    except ValueError:
        raise
    except sqlite3.Error as exc:
        raise ValueError(_error_message(profile_root, path, f"post-conversion verification failed: {exc}")) from exc
    finally:
        if verify_conn is not None:
            verify_conn.close()


def prepare_imported_profile_for_nfs(profile_root: Path) -> list[Path]:
    """Convert staged WAL databases to DELETE or raise ValueError before profile activation."""
    if not nfs_delete_enforced():
        return []
    if profile_root.is_symlink() or not profile_root.is_dir():
        raise ValueError("RetainedSQLiteWALDatabase: imported profile directory is invalid")
    converted: list[Path] = []
    for candidate in _iter_profile_databases(profile_root):
        is_sqlite, header_is_wal, has_sidecars = _sqlite_wal_status(profile_root, candidate)
        if is_sqlite and (header_is_wal or has_sidecars):
            _convert_staged_database_to_delete(profile_root, candidate)
            converted.append(candidate)
    return converted
