# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Shared per-profile SQLite WAL discovery, exclusive DELETE conversion, and NFS guards."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import tempfile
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


def _existing_ancestor(path: Path) -> Path | None:
    current = path
    while True:
        try:
            if current.exists():
                return current
        except OSError:
            return None
        parent = current.parent
        if parent == current:
            return None
        current = parent


def _path_device(path: Path) -> int | None:
    existing = _existing_ancestor(path)
    if existing is None:
        return None
    try:
        return os.stat(existing).st_dev
    except OSError:
        return None


def governed_home_root() -> Path | None:
    """Return the canonical governed HOME storage root for this Agent, or None if unavailable."""
    explicit = os.environ.get("CETIRUN_HERMES_HOME_ROOT", "").strip()
    if explicit:
        return Path(os.path.realpath(explicit))

    hermes_raw = os.environ.get("HERMES_HOME", "").strip()
    hermes_real: Path | None = None
    if hermes_raw:
        hermes_real = Path(os.path.realpath(hermes_raw))
    else:
        try:
            from hermes_constants import get_hermes_home
            hermes_real = Path(os.path.realpath(get_hermes_home()))
        except Exception:
            hermes_real = None

    home_raw = os.environ.get("HOME", "").strip()
    home_real = Path(os.path.realpath(home_raw)) if home_raw else None

    if hermes_real is not None and home_real is not None:
        if hermes_real == home_real or hermes_real.is_relative_to(home_real):
            h_dev = _path_device(hermes_real)
            u_dev = _path_device(home_real)
            if h_dev is not None and h_dev == u_dev:
                return home_real

    if hermes_real is not None:
        parent = hermes_real.parent
        temp_roots = {Path("/"), Path(os.path.realpath("/tmp")), Path(os.path.realpath(tempfile.gettempdir()))}
        if (
            hermes_real.name == ".hermes"
            and parent not in temp_roots
            and _path_device(hermes_real) is not None
            and _path_device(hermes_real) == _path_device(parent)
        ):
            return parent
        return hermes_real

    return home_real


def is_path_on_governed_home(path: Path) -> bool:
    """Return True only when path resolves onto the governed HOME storage mount."""
    root = governed_home_root()
    if root is None:
        return False
    root_dev = _path_device(root)
    if root_dev is None:
        return False
    try:
        target_real = Path(os.path.realpath(path))
    except OSError:
        return False
    if target_real != root and not target_real.is_relative_to(root):
        return False
    target_dev = _path_device(target_real)
    return target_dev is not None and target_dev == root_dev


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


def _check_sidecar_paths(display_root: Path | None, path: Path) -> bool:
    """Check -wal/-shm sidecars via lstat/stat only (never opening file descriptors)."""
    wal_path = path.with_name(path.name + "-wal")
    shm_path = path.with_name(path.name + "-shm")
    for sidecar in (wal_path, shm_path):
        if sidecar.is_symlink():
            raise RetainedWALError(wal_recovery_message(display_root, path, f"{sidecar.name} is a symlink"))
    return wal_path.exists() or shm_path.exists()


def resolve_database(display_root: Path, base: Path, relative: Path) -> Path | None:
    current = base
    for part in relative.parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise RetainedWALError(wal_recovery_message(display_root, current, "database parent directory is a symlink"))
        if not current.exists() or not current.is_dir():
            return None
    target = current / relative.parts[-1]
    has_sidecars = _check_sidecar_paths(display_root, target)
    if target.is_symlink():
        raise RetainedWALError(wal_recovery_message(display_root, target, "database path is a symlink"))
    if not target.exists():
        if has_sidecars:
            raise RetainedWALError(wal_recovery_message(display_root, target, "orphan WAL sidecar files exist"))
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
    """Inspect a quiesced database file by raw header bytes and sidecar presence.

    Reserve raw file reads for quiescent copies (startup init and staged profile imports)
    where no live SQLite connection holds POSIX locks on path in this process.
    """
    has_sidecars = _check_sidecar_paths(display_root, path)
    if path.is_symlink():
        raise RetainedWALError(wal_recovery_message(display_root, path, "database path is a symlink"))
    if not path.exists():
        if has_sidecars:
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
        if has_sidecars:
            raise RetainedWALError(
                wal_recovery_message(display_root, path, "orphan WAL sidecar files exist alongside invalid database file")
            )
        return False, False, False
    header_is_wal = header[18] == 2 or header[19] == 2
    return True, header_is_wal, has_sidecars


def _inspect_or_convert_live_store(
    display_root: Path | None,
    path: Path,
    *,
    convert: bool,
) -> bool:
    """Inspect (and optionally convert) a potentially live SQLite store using only stat() and a
    SQLite-managed read-write connection.

    Never performs raw open()/close() on the database file, because closing a separate raw file
    descriptor on Linux cancels POSIX advisory locks held by existing SQLite connections in this
    process. Using a single mode=rw SQLite connection also ensures SQLite cleans up any -wal/-shm
    sidecars it opens during WAL inspection or DELETE conversion (unlike mode=ro, which cannot
    remove sidecars it creates on close).
    """
    has_sidecars = _check_sidecar_paths(display_root, path)
    if path.is_symlink():
        raise RetainedWALError(wal_recovery_message(display_root, path, "database path is a symlink"))
    if not path.exists():
        if has_sidecars:
            raise RetainedWALError(wal_recovery_message(display_root, path, "orphan WAL sidecar files exist"))
        return False
    if not path.is_file():
        raise RetainedWALError(wal_recovery_message(display_root, path, "database path is not a regular file"))
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise RetainedWALError(wal_recovery_message(display_root, path, f"unreadable file: {type(exc).__name__}")) from exc
    if size == 0:
        if has_sidecars:
            raise RetainedWALError(
                wal_recovery_message(display_root, path, "orphan WAL sidecar files exist alongside empty database file")
            )
        return False

    conn: sqlite3.Connection | None = None
    observed_wal = False
    try:
        rw_uri = f"file:{quote(str(path), safe='/')}?mode=rw"
        conn = sqlite3.connect(rw_uri, uri=True, timeout=0.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=0")
        row = conn.execute("PRAGMA journal_mode").fetchone()
        mode = str(row[0]).strip().lower() if row and row[0] is not None else ""
        needs_conversion = mode == "wal" or has_sidecars
        if not needs_conversion:
            return False
        observed_wal = True
        if not convert:
            return True

        # Convert in-place on this same SQLite-managed connection so SQLite deletes -wal/-shm cleanly.
        conn.execute("BEGIN EXCLUSIVE")
        conn.execute("COMMIT")
        ckpt = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if not ckpt or len(ckpt) < 3 or int(ckpt[0]) != 0 or int(ckpt[1]) != int(ckpt[2]):
            raise RetainedWALError(wal_recovery_message(display_root, path, "WAL checkpoint did not quiesce all frames"))
        mode_row = conn.execute("PRAGMA journal_mode=DELETE").fetchone()
        actual = str(mode_row[0]).strip().lower() if mode_row and mode_row[0] is not None else "unknown"
        if actual != "delete":
            raise RetainedWALError(wal_recovery_message(display_root, path, f"journal_mode remained {actual}"))
    except RetainedWALError:
        raise
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if ("locked" in msg or "busy" in msg) and not observed_wal and not has_sidecars:
            # In WAL mode, PRAGMA journal_mode succeeds even under an active EXCLUSIVE writer
            # and sidecars exist on disk. A lock error before observing WAL with no sidecars
            # indicates an active DELETE EXCLUSIVE transaction; leave it undisturbed.
            return False
        raise RetainedWALError(wal_recovery_message(display_root, path, f"exclusive conversion failed: {exc}")) from exc
    except sqlite3.DatabaseError:
        if has_sidecars:
            raise RetainedWALError(
                wal_recovery_message(display_root, path, "orphan WAL sidecar files exist alongside invalid database file")
            )
        return False
    finally:
        if conn is not None:
            conn.close()

    if _check_sidecar_paths(display_root, path):
        raise RetainedWALError(wal_recovery_message(display_root, path, "WAL sidecar files remain after conversion"))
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
    return True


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
    """Lock-safe probe used to detect WAL mode on a selected live store under governed NFS HOME."""
    if not nfs_delete_enforced() or not is_path_on_governed_home(path):
        return False
    return _inspect_or_convert_live_store(path.parent, path, convert=False)


def ensure_store_delete_for_nfs(path: Path, *, display_root: Path | None = None) -> bool:
    """Convert a single selected live SQLite store on governed NFS HOME from WAL to DELETE."""
    if not nfs_delete_enforced() or not is_path_on_governed_home(path):
        return False
    root = display_root if display_root is not None else path.parent
    return _inspect_or_convert_live_store(root, path, convert=True)


def prepare_imported_profile_for_nfs(profile_root: Path) -> list[Path]:
    """Convert staged per-profile WAL databases to DELETE or abort before profile activation."""
    if not nfs_delete_enforced():
        return []
    if profile_root.is_symlink() or not profile_root.is_dir():
        raise RetainedWALError("RetainedSQLiteWALDatabase: imported profile directory is invalid")
    return reconcile_databases(profile_root, iter_profile_databases(profile_root))
