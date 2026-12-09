# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Shared per-profile SQLite WAL discovery, exclusive DELETE conversion, and NFS guards."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
from urllib.parse import quote


SQLITE_MAGIC = b"SQLite format 3\x00"
# Exact SQLite stores opened by pinned Hermes (v0.22.7 / b200f5bc) per HOME or named profile.
# Plugin stores (plugins/plugin_storage.py:plugin_db) and workspace Kanban boards
# (HERMES_KANBAN_DB) are guarded directly by exact selected path before writable open.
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


class RetainedWALError(ValueError):
    """Raised when a retained SQLite WAL database cannot be safely verified or converted to DELETE."""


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


def wal_recovery_message(display_root: Path | None, path: Path, detail: str) -> str:
    rel = path.name
    if display_root is not None:
        try:
            rel = path.relative_to(display_root).as_posix()
        except ValueError:
            rel = path.name
    return (
        f"RetainedSQLiteWALDatabase: {rel} ({detail}). "
        f"Stop all writers to HOME, convert retained WAL databases offline with "
        f"'sqlite3 {rel} \"PRAGMA wal_checkpoint(TRUNCATE); PRAGMA journal_mode=DELETE;\"' "
        f"on a WAL-capable host or mount, verify no -wal/-shm files remain, and restart the Agent."
    )


def resolve_database(display_root: Path, base: Path, relative: Path) -> Path | None:
    current = base
    for part in relative.parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise RetainedWALError(wal_recovery_message(display_root, current, "database parent directory is a symlink"))
        if not current.exists() or not current.is_dir():
            return None
    target = current / relative.parts[-1]
    if target.is_symlink():
        raise RetainedWALError(wal_recovery_message(display_root, target, "database path is a symlink"))
    if not target.exists():
        return None
    if not target.is_file():
        raise RetainedWALError(wal_recovery_message(display_root, target, "database path is not a regular file"))
    return target


def iter_profile_databases(profile_root: Path, *, display_root: Path | None = None) -> list[Path]:
    """Return existing per-profile Hermes SQLite database paths under profile_root."""
    root = display_root if display_root is not None else profile_root
    candidates: list[Path] = []
    for relative in PROFILE_SQLITE_DATABASES:
        found = resolve_database(root, profile_root, relative)
        if found is not None:
            candidates.append(found)
    return candidates


def sqlite_wal_status(display_root: Path | None, path: Path) -> tuple[bool, bool, bool]:
    if path.is_symlink():
        raise RetainedWALError(wal_recovery_message(display_root, path, "database path is a symlink"))
    wal_path = path.with_name(path.name + "-wal")
    shm_path = path.with_name(path.name + "-shm")
    for sidecar in (wal_path, shm_path):
        if sidecar.is_symlink():
            raise RetainedWALError(wal_recovery_message(display_root, path, f"{sidecar.name} is a symlink"))
    if not path.exists():
        if wal_path.exists() or shm_path.exists():
            raise RetainedWALError(wal_recovery_message(display_root, path, "orphan WAL sidecar files exist"))
        return False, False, False
    if not path.is_file():
        raise RetainedWALError(wal_recovery_message(display_root, path, "database path is not a regular file"))
    try:
        with path.open("rb") as handle:
            header = handle.read(20)
    except OSError as exc:
        raise RetainedWALError(wal_recovery_message(display_root, path, f"unreadable file: {type(exc).__name__}")) from exc
    if len(header) < 20 or header[:16] != SQLITE_MAGIC:
        return False, False, False
    header_is_wal = header[18] == 2 or header[19] == 2
    has_sidecars = wal_path.exists() or shm_path.exists()
    return True, header_is_wal, has_sidecars


def convert_wal_database_to_delete(display_root: Path | None, path: Path) -> None:
    """Convert a quiesced SQLite WAL database to DELETE mode using an exclusive lock."""
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(path), timeout=0.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=0")
        lock_row = conn.execute("PRAGMA locking_mode=EXCLUSIVE").fetchone()
        if not lock_row or str(lock_row[0]).strip().lower() != "exclusive":
            raise RetainedWALError(wal_recovery_message(display_root, path, "could not enter exclusive locking mode"))
        # Force SQLite to acquire the exclusive OS lock immediately so any concurrent
        # opener fails fast instead of losing uncheckpointed WAL frames.
        conn.execute("BEGIN EXCLUSIVE")
        conn.execute("COMMIT")
        ckpt = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if not ckpt or len(ckpt) < 3 or int(ckpt[0]) != 0 or int(ckpt[1]) != int(ckpt[2]):
            raise RetainedWALError(wal_recovery_message(display_root, path, "WAL checkpoint did not quiesce all frames"))
        mode_row = conn.execute("PRAGMA journal_mode=DELETE").fetchone()
        if not mode_row or str(mode_row[0]).strip().lower() != "delete":
            actual = str(mode_row[0]).strip().lower() if mode_row and mode_row[0] is not None else "unknown"
            raise RetainedWALError(wal_recovery_message(display_root, path, f"journal_mode remained {actual}"))
        conn.execute("PRAGMA locking_mode=NORMAL")
        conn.execute("SELECT 1").fetchone()
    except RetainedWALError:
        raise
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise RetainedWALError(wal_recovery_message(display_root, path, f"exclusive conversion failed: {exc}")) from exc
    finally:
        if conn is not None:
            conn.close()

    # Read back both the raw header/sidecars and a fresh read-only PRAGMA probe.
    is_sqlite, header_is_wal, has_sidecars = sqlite_wal_status(display_root, path)
    if not is_sqlite or header_is_wal or has_sidecars:
        raise RetainedWALError(wal_recovery_message(display_root, path, "WAL header or sidecar files remain after conversion"))
    verify_conn: sqlite3.Connection | None = None
    try:
        verify_uri = f"file:{quote(str(path), safe='/')}?mode=ro"
        verify_conn = sqlite3.connect(verify_uri, uri=True, timeout=0.0)
        verify_row = verify_conn.execute("PRAGMA journal_mode").fetchone()
        actual = str(verify_row[0]).strip().lower() if verify_row and verify_row[0] is not None else ""
        if actual != "delete":
            raise RetainedWALError(wal_recovery_message(display_root, path, f"verified journal_mode is {actual or 'unknown'}"))
    except RetainedWALError:
        raise
    except sqlite3.Error as exc:
        raise RetainedWALError(wal_recovery_message(display_root, path, f"post-conversion verification failed: {exc}")) from exc
    finally:
        if verify_conn is not None:
            verify_conn.close()


def find_wal_databases(display_root: Path | None, paths: list[Path]) -> list[Path]:
    retained: list[Path] = []
    for candidate in paths:
        is_sqlite, header_is_wal, has_sidecars = sqlite_wal_status(display_root, candidate)
        if is_sqlite and (header_is_wal or has_sidecars):
            retained.append(candidate)
    return retained


def reconcile_databases(display_root: Path | None, paths: list[Path], *, check_only: bool = False) -> list[Path]:
    """Convert or verify retained WAL SQLite databases in paths."""
    wal_dbs = find_wal_databases(display_root, paths)
    if check_only:
        if wal_dbs:
            raise RetainedWALError(wal_recovery_message(display_root, wal_dbs[0], "database is still in WAL mode"))
        return []
    for db_path in wal_dbs:
        convert_wal_database_to_delete(display_root, db_path)
    return wal_dbs


def is_wal_store_for_nfs(path: Path) -> bool:
    """Fast header/sidecar probe used to detect WAL mode on a selected store under NFS."""
    if not nfs_delete_enforced():
        return False
    is_sqlite, header_is_wal, has_sidecars = sqlite_wal_status(path.parent, path)
    return is_sqlite and (header_is_wal or has_sidecars)


def ensure_store_delete_for_nfs(path: Path, *, display_root: Path | None = None) -> bool:
    """Convert a single selected SQLite store from WAL to DELETE before writable NFS use."""
    if not nfs_delete_enforced():
        return False
    root = display_root if display_root is not None else path.parent
    is_sqlite, header_is_wal, has_sidecars = sqlite_wal_status(root, path)
    if is_sqlite and (header_is_wal or has_sidecars):
        convert_wal_database_to_delete(root, path)
        return True
    return False


def prepare_imported_profile_for_nfs(profile_root: Path) -> list[Path]:
    """Convert staged per-profile WAL databases to DELETE or abort before profile activation."""
    if not nfs_delete_enforced():
        return []
    if profile_root.is_symlink() or not profile_root.is_dir():
        raise RetainedWALError("RetainedSQLiteWALDatabase: imported profile directory is invalid")
    return reconcile_databases(profile_root, iter_profile_databases(profile_root))
