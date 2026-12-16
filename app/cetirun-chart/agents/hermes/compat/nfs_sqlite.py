# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Shared per-profile SQLite WAL discovery, exclusive DELETE conversion, and NFS guards."""

from __future__ import annotations

import errno
try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
from urllib.parse import quote


SQLITE_MAGIC = b"SQLite format 3\x00"
_SQLITE_SIDECAR_SUFFIXES = ("-journal", "-wal", "-shm")
_ROLLBACK_JOURNAL_MAGIC = b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7"
_ROLLBACK_JOURNAL_HEADER_SIZE = 28
_WAL_HEADER_SIZE = 32
_WAL_FRAME_HEADER_SIZE = 24
_WAL_FRAME_HEADER_STRUCT = struct.Struct(">IIIIII")
_WAL_MAGIC_LE = 0x377F0682
_WAL_MAGIC_BE = 0x377F0683
_WAL_HEADER_STRUCT = struct.Struct(">IIIIIIII")
_WAL_INDEX_REGION_SIZE = 32768
_WAL_INDEX_HEADER_SIZE = 48
_WAL_INDEX_VERSION = 3007000
_WAL_INDEX_VERSION_BYTES = struct.pack("=I", _WAL_INDEX_VERSION)
_WAL_INDEX_HDR_STRUCT = struct.Struct("=IIIBBHIIIIIIII")
_WAL_INDEX_CKPT_OFFSET = 96
_WAL_INDEX_CKPT_SIZE = 40
_WAL_INDEX_PGNO_OFFSET_0 = 136
_WAL_INDEX_HASH_OFFSET = 16384
_WAL_INDEX_HASH_SLOTS = 8192
_WAL_INDEX_REGION0_FRAMES = 4062
_WAL_INDEX_REGIONN_FRAMES = 4096
_VALID_SQLITE_PAGE_SIZES = frozenset({512, 1024, 2048, 4096, 8192, 16384, 32768, 65536})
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
# Optional stores whose native constructors fall back to :memory: when disk open fails
# (for example when the target path is a non-symlink directory without recovery sidecars).
MEMORY_FALLBACK_SQLITE_DATABASES = frozenset({
    Path("response_store.db"),
    Path("runs_idempotency.db"),
})


_CETIRUN_MANAGED_DIR = Path("/etc/cetirun/hermes-managed")
_DEFAULT_MANAGED_DIR = Path("/etc/hermes")
_MOUNTINFO_PATH = "/proc/self/mountinfo"
_NFS_FSTYPES = frozenset({"nfs", "nfs4"})
_UNCERTAIN_FSTYPES = frozenset({"autofs"})
_OCTAL_ESCAPE_RE = re.compile(r"\\([0-7]{3})")


class RetainedWALError(ValueError):
    """Raised when a retained SQLite WAL database cannot be safely verified or converted to DELETE."""


def _load_yaml_safe_load():
    for module_name in ("hermes_yaml", "yaml"):
        try:
            module = __import__(module_name)
        except ImportError:
            continue
        safe_load = getattr(module, "safe_load", None)
        if callable(safe_load):
            return safe_load
    try:
        from utils import fast_safe_load
        return fast_safe_load
    except ImportError:
        return None


def _stat_with_retry(path: Path, *, retries: int = 1) -> os.stat_result:
    for attempt in range(retries + 1):
        try:
            return os.stat(path)
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            raise
        except OSError:
            if attempt == retries:
                raise
    raise AssertionError("unreachable")


def _read_text_with_retry(path: Path, *, retries: int = 1) -> str:
    for attempt in range(retries + 1):
        try:
            return path.read_text(encoding="utf-8-sig")
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError, PermissionError, UnicodeDecodeError):
            raise
        except OSError:
            if attempt == retries:
                raise
    raise AssertionError("unreachable")


def _read_managed_config_journal_mode(managed_dir: Path) -> str | None:
    """Strictly read database.journal_mode from managed_dir/config.yaml; raise OperationalError on any read/parse failure."""
    try:
        dir_stat = _stat_with_retry(managed_dir)
    except OSError as exc:
        raise sqlite3.OperationalError(
            f"cannot read managed SQLite journal_mode policy: managed directory unavailable ({type(exc).__name__})"
        ) from exc
    if not stat.S_ISDIR(dir_stat.st_mode):
        raise sqlite3.OperationalError(
            "cannot read managed SQLite journal_mode policy: managed path is not a directory"
        )
    cfg_path = managed_dir / "config.yaml"
    try:
        cfg_stat = _stat_with_retry(cfg_path)
    except OSError as exc:
        raise sqlite3.OperationalError(
            f"cannot read managed SQLite journal_mode policy: config.yaml unavailable ({type(exc).__name__})"
        ) from exc
    if not stat.S_ISREG(cfg_stat.st_mode):
        raise sqlite3.OperationalError(
            "cannot read managed SQLite journal_mode policy: config.yaml is not a regular file"
        )
    safe_load = _load_yaml_safe_load()
    if safe_load is None:
        raise sqlite3.OperationalError(
            "cannot read managed SQLite journal_mode policy: YAML parser unavailable"
        )
    try:
        text = _read_text_with_retry(cfg_path)
        parsed = safe_load(text)
    except Exception as exc:
        raise sqlite3.OperationalError(
            f"cannot read managed SQLite journal_mode policy: {type(exc).__name__}"
        ) from exc
    if not isinstance(parsed, dict):
        raise sqlite3.OperationalError(
            "cannot read managed SQLite journal_mode policy: config.yaml must be a mapping"
        )
    if "database" not in parsed or parsed["database"] is None:
        return None
    database = parsed["database"]
    if not isinstance(database, dict):
        raise sqlite3.OperationalError(
            "cannot read managed SQLite journal_mode policy: database section must be a mapping"
        )
    if "journal_mode" not in database or database["journal_mode"] is None:
        return None
    raw = database["journal_mode"]
    if not isinstance(raw, str):
        raise sqlite3.OperationalError(
            "cannot read managed SQLite journal_mode policy: invalid database.journal_mode"
        )
    mode = raw.strip().lower()
    if mode not in ("delete", "wal"):
        raise sqlite3.OperationalError(
            f"cannot read managed SQLite journal_mode policy: unsupported database.journal_mode={mode!r}"
        )
    return mode


def _read_managed_journal_mode_strict() -> str | None:
    """Resolve database.journal_mode from the active managed config directory without failing open."""
    override = os.environ.get("HERMES_MANAGED_DIR", "").strip()
    if override:
        return _read_managed_config_journal_mode(Path(override))
    if "PYTEST_CURRENT_TEST" in os.environ:
        return None
    for candidate_dir, probe_path in (
        (_CETIRUN_MANAGED_DIR, _CETIRUN_MANAGED_DIR),
        (_DEFAULT_MANAGED_DIR, _DEFAULT_MANAGED_DIR / "config.yaml"),
    ):
        try:
            entry = _lstat_entry(probe_path)
        except OSError as exc:
            raise sqlite3.OperationalError(
                f"cannot read managed SQLite journal_mode policy: {type(exc).__name__}"
            ) from exc
        if entry is not None:
            return _read_managed_config_journal_mode(candidate_dir)
    return None


def _unescape_mountinfo_path(raw: str) -> str:
    return _OCTAL_ESCAPE_RE.sub(lambda match: chr(int(match.group(1), 8)), raw)


def _nearest_existing_path(path: Path, *, retries: int = 1) -> Path | None:
    """Return path or its nearest existing ancestor without walking past non-ENOENT stat errors."""
    current = path
    while True:
        for attempt in range(retries + 1):
            try:
                os.stat(current)
                return current
            except (FileNotFoundError, NotADirectoryError):
                break
            except OSError:
                if attempt == retries:
                    return None
        else:
            return None
        parent = current.parent
        if parent == current:
            return None
        current = parent


def _mountinfo_fstype_for_path(target: Path, *, mountinfo_path: str | None = None, retries: int = 1) -> str | None:
    """Return the mounted filesystem type for target from Linux mountinfo, or None if unavailable."""
    if sys.platform != "linux":
        return None
    source = _MOUNTINFO_PATH if mountinfo_path is None else mountinfo_path
    try:
        text = _read_text_with_retry(Path(source), retries=retries)
    except OSError:
        return None
    target_str = os.fspath(target)
    best_len = -1
    best_fstype: str | None = None
    for line in text.splitlines():
        fields, sep, tail = line.partition(" - ")
        if not sep or not tail:
            continue
        parts = fields.split()
        tail_parts = tail.split()
        if len(parts) < 5 or not tail_parts:
            continue
        mount_point = _unescape_mountinfo_path(parts[4])
        if len(mount_point) > 1:
            mount_point = mount_point.rstrip("/")
        if mount_point == "/":
            matched = target_str.startswith("/")
        else:
            matched = target_str == mount_point or target_str.startswith(mount_point + "/")
        if matched and len(mount_point) >= best_len:
            best_len = len(mount_point)
            best_fstype = tail_parts[0].strip().lower()
    return best_fstype


def _inspect_path_nfs_mount(path: Path, *, mountinfo_path: str | None = None) -> str:
    """Classify path's backing mount as 'nfs', 'non-nfs', or 'uncertain'."""
    try:
        target_real = _realpath_with_retry(path)
    except OSError:
        return "uncertain"
    existing = _nearest_existing_path(target_real)
    if existing is None:
        return "uncertain"
    fstype = _mountinfo_fstype_for_path(existing, mountinfo_path=mountinfo_path)
    if not fstype or fstype in _UNCERTAIN_FSTYPES:
        return "uncertain"
    if fstype in _NFS_FSTYPES or fstype.startswith("nfs."):
        return "nfs"
    return "non-nfs"


def _inspect_governed_home_nfs_mount(*, mountinfo_path: str | None = None) -> str:
    """Classify the governed HOME mount as 'nfs', 'non-nfs', or 'uncertain'."""
    try:
        _, anchor = _governed_home_boundary()
    except OSError:
        return "uncertain"
    if anchor is None:
        return "uncertain"
    return _inspect_path_nfs_mount(anchor, mountinfo_path=mountinfo_path)


def nfs_delete_enforced() -> bool:
    """Return True when the Agent's governed HOME runs under the NFS DELETE policy.

    Disk-backed Agents whose governed HOME is verified non-NFS preserve native handling if
    the managed config becomes unreadable; when the NFS boundary is uncertain and a configured
    managed policy cannot be read, fail closed with sqlite3.OperationalError.
    """
    if os.environ.get("CETIRUN_HERMES_NFS_HOME") == "true":
        return True
    home_mount = _inspect_governed_home_nfs_mount()
    if home_mount == "nfs":
        return True
    try:
        managed_mode = _read_managed_journal_mode_strict()
    except sqlite3.OperationalError:
        if home_mount == "non-nfs":
            return False
        raise
    return managed_mode == "delete"


def _nfs_delete_applies_to_path(path: Path) -> bool:
    """Return True when path requires NFS DELETE enforcement, False when verified off NFS,
    or raise when the NFS boundary or required policy cannot be verified."""
    if os.environ.get("CETIRUN_HERMES_NFS_HOME") == "true":
        if is_path_on_governed_home(path):
            return True
        mount_kind = _inspect_path_nfs_mount(path)
        if mount_kind == "nfs":
            return True
        if mount_kind == "non-nfs":
            return False
        raise RetainedWALError(
            wal_recovery_message(None, path, "cannot verify filesystem mount type for database path")
        )

    mount_kind = _inspect_path_nfs_mount(path)
    if mount_kind == "nfs":
        return True
    try:
        managed_mode = _read_managed_journal_mode_strict()
    except sqlite3.OperationalError:
        if mount_kind == "non-nfs":
            return False
        raise
    if managed_mode == "delete":
        if is_path_on_governed_home(path):
            return True
        if mount_kind == "non-nfs":
            return False
        raise RetainedWALError(
            wal_recovery_message(None, path, "cannot verify filesystem mount type for database path")
        )
    return False


def resolve_required_journal_mode(db_file: str) -> str | None:
    """Return 'delete' when opening db_file must enforce DELETE, None when native handling
    applies, or fail closed when the NFS boundary or required policy cannot be verified."""
    if not db_file:
        return "delete" if nfs_delete_enforced() else None
    return "delete" if _nfs_delete_applies_to_path(Path(db_file)) else None


_MAX_SYMLINK_HOPS = 40


def _lstat_entry(path: Path, *, retries: int = 1) -> os.stat_result | None:
    """Call os.lstat with retry on transient non-ENOENT/ENOTDIR OSErrors.

    Returns None only when the path is genuinely absent (FileNotFoundError or
    NotADirectoryError). Raises OSError on indeterminate lookup failures such as
    NFS ESTALE, EIO, or EACCES instead of masking them as missing like Path.exists().
    """
    for attempt in range(retries + 1):
        try:
            return os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError:
            if attempt == retries:
                raise
    raise AssertionError("unreachable")


def _readlink_with_retry(path: Path, *, retries: int = 1) -> str:
    for attempt in range(retries + 1):
        try:
            return os.readlink(path)
        except OSError:
            if attempt == retries:
                raise
    raise AssertionError("unreachable")


def lstat_path(
    display_root: Path | None,
    path: Path,
    *,
    context: str = "filesystem lookup failed",
    ambiguous_sidecar: bool = False,
    target_path: Path | None = None,
) -> os.stat_result | None:
    """Strict lstat wrapper that converts indeterminate lookup OSErrors into RetainedWALError."""
    try:
        return _lstat_entry(path)
    except OSError as exc:
        msg_path = target_path if target_path is not None else path
        msg_fn = ambiguous_sidecar_recovery_message if ambiguous_sidecar else wal_recovery_message
        raise RetainedWALError(msg_fn(display_root, msg_path, f"{context}: {type(exc).__name__}")) from exc


def _realpath_with_retry(path: Path, *, retries: int = 1) -> Path:
    """Resolve symlinks strictly in POSIX filesystem traversal order.

    Unlike os.path.abspath (which collapses '..' lexically before following directory symlinks)
    or os.path.realpath(..., strict=False) (which masks transient NFS errors), this walks
    components left-to-right from '/' (or cwd for relative paths), dereferencing directory
    symlinks before applying '..' and retrying/failing closed on non-ENOENT/ENOTDIR OSErrors.
    """
    raw = os.fspath(path)
    if not os.path.isabs(raw):
        raw = os.path.join(os.getcwd(), raw)
    parts = [part for part in raw.split(os.sep) if part and part != "."]
    resolved = Path(os.sep)
    symlink_hops = 0
    idx = 0
    while idx < len(parts):
        part = parts[idx]
        idx += 1
        if part == "..":
            resolved = resolved.parent
            continue
        candidate = resolved / part
        entry = _lstat_entry(candidate, retries=retries)
        if entry is None:
            resolved = candidate
            continue
        if stat.S_ISLNK(entry.st_mode):
            symlink_hops += 1
            if symlink_hops > _MAX_SYMLINK_HOPS:
                raise OSError(errno.ELOOP, "Too many levels of symbolic links", str(candidate))
            target = _readlink_with_retry(candidate, retries=retries)
            target_parts = [item for item in target.split(os.sep) if item and item != "."]
            if os.path.isabs(target):
                resolved = Path(os.sep)
            parts = target_parts + parts[idx:]
            idx = 0
            continue
        if idx < len(parts) and not stat.S_ISDIR(entry.st_mode):
            raise OSError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(candidate))
        resolved = candidate
    return resolved


def _canonical_parent_target(display_root: Path | None, path: Path) -> Path:
    """Resolve parent directory symlinks and '..' in POSIX order while leaving the final entry
    unfollowed so lstat() still detects file symlinks."""
    try:
        if path.name in ("", ".", ".."):
            return _realpath_with_retry(path)
        parent_real = _realpath_with_retry(path.parent)
        return parent_real / path.name
    except OSError as exc:
        raise RetainedWALError(
            wal_recovery_message(display_root, path, f"cannot resolve database path: {type(exc).__name__}")
        ) from exc


def _path_device(path: Path, *, retries: int = 1) -> int | None:
    """Return st_dev for path or its nearest existing ancestor, retrying transient stat errors.

    Never walks past a non-ENOENT/ENOTDIR stat error (such as ESTALE, EIO, or EACCES), so an
    unverifiable path inside HOME cannot fall back to '/' and appear to be a different volume.
    """
    current = path
    while True:
        for attempt in range(retries + 1):
            try:
                return os.stat(current).st_dev
            except (FileNotFoundError, NotADirectoryError):
                break
            except OSError:
                if attempt == retries:
                    return None
        else:
            return None
        parent = current.parent
        if parent == current:
            return None
        current = parent


def _governed_home_boundary() -> tuple[Path | None, Path | None]:
    """Return (scope_root, device_anchor) for the Agent's governed HOME storage mount.

    When HERMES_HOME resides inside HOME (or a non-temp parent of .hermes) and device lookup
    cannot verify whether they are on separate volumes, keep the wider HOME directory as
    scope_root while anchoring mount-device verification on HERMES_HOME so in-HOME opens fail
    closed rather than looking like a separate scratch mount.
    """
    explicit = os.environ.get("CETIRUN_HERMES_HOME_ROOT", "").strip()
    if explicit:
        explicit_real = _realpath_with_retry(Path(explicit))
        return explicit_real, explicit_real

    hermes_raw = os.environ.get("HERMES_HOME", "").strip()
    hermes_real: Path | None = None
    if hermes_raw:
        hermes_real = _realpath_with_retry(Path(hermes_raw))
    else:
        try:
            from hermes_constants import get_hermes_home
            hermes_real = _realpath_with_retry(Path(get_hermes_home()))
        except Exception:
            hermes_real = None

    home_raw = os.environ.get("HOME", "").strip()
    home_real = _realpath_with_retry(Path(home_raw)) if home_raw else None

    if hermes_real is not None and home_real is not None:
        if hermes_real == home_real or hermes_real.is_relative_to(home_real):
            h_dev = _path_device(hermes_real)
            u_dev = _path_device(home_real)
            if h_dev is not None and u_dev is not None:
                if h_dev == u_dev:
                    return home_real, home_real
                return hermes_real, hermes_real
            return home_real, hermes_real

    if hermes_real is not None:
        parent = hermes_real.parent
        temp_roots = {Path("/"), Path(os.path.realpath("/tmp")), Path(os.path.realpath(tempfile.gettempdir()))}
        if hermes_real.name == ".hermes" and parent not in temp_roots:
            h_dev = _path_device(hermes_real)
            p_dev = _path_device(parent)
            if h_dev is not None and p_dev is not None:
                if h_dev == p_dev:
                    return parent, parent
                return hermes_real, hermes_real
            return parent, hermes_real
        return hermes_real, hermes_real

    return home_real, home_real


def governed_home_root() -> Path | None:
    """Return the canonical governed HOME storage root for this Agent, or None if unavailable."""
    try:
        return _governed_home_boundary()[0]
    except OSError:
        return None


def is_path_on_governed_home(path: Path) -> bool:
    """Return True when path is on the governed HOME mount; return False only when proven
    outside HOME or on a known different volume, and raise RetainedWALError if an in-HOME
    mount cannot be verified."""
    try:
        scope_root, anchor = _governed_home_boundary()
    except OSError as exc:
        raise RetainedWALError(
            wal_recovery_message(None, path, f"cannot verify governed HOME root: {type(exc).__name__}")
        ) from exc
    if scope_root is None or anchor is None:
        raise RetainedWALError(wal_recovery_message(None, path, "cannot determine governed HOME root"))
    try:
        target_real = _realpath_with_retry(path)
    except OSError as exc:
        raise RetainedWALError(
            wal_recovery_message(scope_root, path, f"cannot resolve database path: {type(exc).__name__}")
        ) from exc
    if target_real != scope_root and not target_real.is_relative_to(scope_root):
        return False
    anchor_dev = _path_device(anchor)
    target_dev = _path_device(target_real)
    if anchor_dev is None or target_dev is None:
        raise RetainedWALError(wal_recovery_message(scope_root, path, "cannot verify governed HOME mount device"))
    return target_dev == anchor_dev


def _display_rel(display_root: Path | None, path: Path) -> str:
    rel = path.name
    if display_root is not None:
        try:
            rel = path.relative_to(display_root).as_posix()
        except ValueError:
            rel = path.name
    return rel


def wal_recovery_message(display_root: Path | None, path: Path, detail: str) -> str:
    rel = _display_rel(display_root, path)
    return (
        f"RetainedSQLiteWALDatabase: {rel} ({detail}). "
        f"Stop all writers to HOME, convert retained WAL databases offline with "
        f"'sqlite3 {rel} \"PRAGMA wal_checkpoint(TRUNCATE); PRAGMA journal_mode=DELETE;\"' "
        f"on a WAL-capable host or mount, verify no -wal/-shm files remain, and restart the Agent."
    )


def validate_plugin_db_filename(filename: str) -> str:
    """Reject SQLite sidecar suffixes on plugin DB names so two plugin stores remain
    disjoint from each other's -journal, -wal, and -shm files in both directions."""
    if not filename or Path(filename).name != filename:
        raise ValueError(f"invalid plugin db filename: {filename!r}")
    if filename.lower().endswith(_SQLITE_SIDECAR_SUFFIXES):
        raise ValueError(
            f"invalid plugin db filename: {filename!r} uses a reserved SQLite sidecar suffix"
        )
    return filename


def ambiguous_sidecar_recovery_message(display_root: Path | None, path: Path, detail: str) -> str:
    rel = _display_rel(display_root, path)
    return (
        f"RetainedSQLiteWALDatabase: {rel} ({detail}). "
        f"Stop all writers to HOME, preserve {rel} and any {rel}-wal/{rel}-shm/{rel}-journal files untouched "
        f"(copy the quiescent file set first), establish which store owns each file before opening "
        f"any of them writable, separate unrelated files, and restart the Agent."
    )


def _check_sidecar_paths(display_root: Path | None, path: Path) -> bool:
    """Check -wal/-shm sidecars via strict lstat only (never opening file descriptors or
    masking intermittent NFS lookup errors as absence)."""
    wal_path = path.with_name(path.name + "-wal")
    shm_path = path.with_name(path.name + "-shm")
    found = False
    for sidecar in (wal_path, shm_path):
        entry = lstat_path(
            display_root,
            sidecar,
            context=f"cannot inspect {sidecar.name}",
            ambiguous_sidecar=True,
            target_path=path,
        )
        if entry is None:
            continue
        if stat.S_ISLNK(entry.st_mode):
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(display_root, path, f"{sidecar.name} is a symlink")
            )
        found = True
    return found


def _check_rollback_journal_path(display_root: Path | None, path: Path) -> bool:
    """Check -journal via strict lstat only (never opening file descriptors)."""
    journal_path = path.with_name(path.name + "-journal")
    entry = lstat_path(
        display_root,
        journal_path,
        context=f"cannot inspect {journal_path.name}",
        ambiguous_sidecar=True,
        target_path=path,
    )
    if entry is None:
        return False
    if stat.S_ISLNK(entry.st_mode):
        raise RetainedWALError(
            ambiguous_sidecar_recovery_message(display_root, path, f"{journal_path.name} is a symlink")
        )
    return True


def resolve_database(
    display_root: Path,
    base: Path,
    relative: Path,
    *,
    allow_directory_fallback: bool = False,
) -> Path | None:
    current = base
    for part in relative.parts[:-1]:
        current = current / part
        entry = lstat_path(display_root, current, context="cannot inspect database parent directory")
        if entry is None:
            return None
        if stat.S_ISLNK(entry.st_mode):
            raise RetainedWALError(wal_recovery_message(display_root, current, "database parent directory is a symlink"))
        if not stat.S_ISDIR(entry.st_mode):
            return None
    target = current / relative.parts[-1]
    has_sidecars = _check_sidecar_paths(display_root, target)
    has_journal = _check_rollback_journal_path(display_root, target)
    entry = lstat_path(display_root, target, context="cannot inspect database path")
    if entry is None:
        if has_sidecars or has_journal:
            detail = "orphan WAL sidecar files exist" if has_sidecars else "orphan rollback journal file exists"
            raise RetainedWALError(ambiguous_sidecar_recovery_message(display_root, target, detail))
        return None
    if stat.S_ISLNK(entry.st_mode):
        raise RetainedWALError(wal_recovery_message(display_root, target, "database path is a symlink"))
    if not stat.S_ISREG(entry.st_mode):
        if allow_directory_fallback and stat.S_ISDIR(entry.st_mode):
            if has_sidecars or has_journal:
                detail = "orphan WAL sidecar files exist" if has_sidecars else "orphan rollback journal file exists"
                raise RetainedWALError(ambiguous_sidecar_recovery_message(display_root, target, detail))
            return None
        raise RetainedWALError(wal_recovery_message(display_root, target, "database path is not a regular file"))
    return target


def iter_profile_databases(profile_root: Path, *, display_root: Path | None = None) -> list[Path]:
    """Return existing per-profile Hermes SQLite database paths under profile_root."""
    root = display_root if display_root is not None else profile_root
    candidates: list[Path] = []
    for relative in PROFILE_SQLITE_DATABASES:
        found = resolve_database(
            root,
            profile_root,
            relative,
            allow_directory_fallback=relative in MEMORY_FALLBACK_SQLITE_DATABASES,
        )
        if found is not None:
            candidates.append(found)
    return candidates


def sqlite_wal_status(display_root: Path | None, path: Path) -> tuple[bool, bool, bool]:
    """Inspect a quiesced database file by raw header bytes and sidecar presence.

    Reserve raw file reads for quiescent copies (startup init and staged profile imports)
    where no live SQLite connection holds POSIX locks on path in this process.
    """
    has_sidecars = _check_sidecar_paths(display_root, path)
    entry = lstat_path(display_root, path, context="cannot inspect database path")
    if entry is None:
        if has_sidecars:
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(display_root, path, "orphan WAL sidecar files exist")
            )
        return False, False, False
    if stat.S_ISLNK(entry.st_mode):
        raise RetainedWALError(wal_recovery_message(display_root, path, "database path is a symlink"))
    if not stat.S_ISREG(entry.st_mode):
        raise RetainedWALError(wal_recovery_message(display_root, path, "database path is not a regular file"))
    try:
        with path.open("rb") as handle:
            header = handle.read(20)
    except OSError as exc:
        raise RetainedWALError(wal_recovery_message(display_root, path, f"unreadable file: {type(exc).__name__}")) from exc
    if len(header) < 20 or header[:16] != SQLITE_MAGIC:
        if has_sidecars:
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(
                    display_root, path, "orphan WAL sidecar files exist alongside invalid database file"
                )
            )
        return False, False, False
    header_is_wal = header[18] == 2 or header[19] == 2
    return True, header_is_wal, has_sidecars


def _checkpoint_and_switch_open_connection_to_delete(
    display_root: Path | None,
    path: Path,
    conn: sqlite3.Connection,
) -> None:
    """Quiesce WAL frames and switch an already-locked open SQLite connection to DELETE."""
    ckpt = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if not ckpt or len(ckpt) < 3 or int(ckpt[0]) != 0 or int(ckpt[1]) != int(ckpt[2]):
        raise RetainedWALError(wal_recovery_message(display_root, path, "WAL checkpoint did not quiesce all frames"))
    mode_row = conn.execute("PRAGMA journal_mode=DELETE").fetchone()
    actual = str(mode_row[0]).strip().lower() if mode_row and mode_row[0] is not None else "unknown"
    if actual != "delete":
        raise RetainedWALError(wal_recovery_message(display_root, path, f"journal_mode remained {actual}"))


def _connect_live_sqlite(
    target: str | Path,
    *,
    tracking_path: Path,
    **kwargs,
) -> sqlite3.Connection:
    """Open a SQLite connection via Hermes's native sqlite_safe_read.connect_tracked
    registry when running inside Hermes, so concurrent raw header probes
    (read_header_bytes_preopen) and compatibility cleanup/readback stay mutually
    exclusive on Linux."""
    try:
        from hermes_cli.sqlite_safe_read import connect_tracked
    except ModuleNotFoundError as exc:
        if exc.name in ("hermes_cli", "hermes_cli.sqlite_safe_read"):
            return sqlite3.connect(str(target), **kwargs)
        raise
    return connect_tracked(target, tracking_path=tracking_path, connect_fn=sqlite3.connect, **kwargs)


def _wal_checksum_update(s0: int, s1: int, data: bytes, *, big_endian: bool) -> tuple[int, int]:
    """Update SQLite's 64-bit cumulative WAL checksum over 8-byte words."""
    fmt = ">II" if big_endian else "<II"
    for offset in range(0, len(data), 8):
        x0, x1 = struct.unpack_from(fmt, data, offset)
        s0 = (s0 + x0 + s1) & 0xFFFFFFFF
        s1 = (s1 + x1 + s0) & 0xFFFFFFFF
    return s0, s1


def _wal_checksum(data: bytes, *, big_endian: bool) -> tuple[int, int]:
    """Compute SQLite's 64-bit cumulative WAL checksum over 8-byte words."""
    return _wal_checksum_update(0, 0, data, big_endian=big_endian)


def _wal_index_checksum(data: bytes) -> tuple[int, int]:
    """Compute SQLite's native-endian 64-bit WAL-index header checksum over 8-byte words."""
    return _wal_checksum(data, big_endian=(sys.byteorder == "big"))


def _process_has_open_inode(display_root: Path | None, path: Path, target_path: Path, st_dev: int, st_ino: int) -> bool:
    """Return True if any file descriptor in this process already references (st_dev, st_ino).

    Uses stat() on /proc/self/fd entries without ever opening or closing target_path, so
    POSIX advisory locks held by another open SQLite connection in this process (for example
    a sibling plugin database named like a sidecar) remain intact.
    """
    if sys.platform != "linux":
        return False
    fd_dir = "/proc/self/fd"
    try:
        entries = os.listdir(fd_dir)
    except OSError as exc:
        raise RetainedWALError(
            ambiguous_sidecar_recovery_message(
                display_root, path, f"cannot inspect open descriptors for {target_path.name}: {type(exc).__name__}"
            )
        ) from exc
    for entry in entries:
        try:
            fd_stat = os.stat(f"{fd_dir}/{entry}")
        except FileNotFoundError:
            continue
        except OSError:
            continue
        if fd_stat.st_dev == st_dev and fd_stat.st_ino == st_ino:
            return True
    return False


def _pread_exact(fd: int, offset: int, length: int) -> bytes:
    """Read up to length bytes from fd starting at offset without relying on single-call reads."""
    if length <= 0:
        return b""
    chunks: list[bytes] = []
    pos = offset
    remaining = length
    has_pread = hasattr(os, "pread")
    if not has_pread:
        os.lseek(fd, offset, os.SEEK_SET)
    while remaining > 0:
        chunk = os.pread(fd, remaining, pos) if has_pread else os.read(fd, remaining)
        if not chunk:
            break
        chunks.append(chunk)
        pos += len(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _is_all_zero_range(fd: int, offset: int, length: int) -> bool:
    """Return True iff [offset, offset + length) exists in fd and contains only 0x00 bytes."""
    if length == 0:
        return True
    data = _pread_exact(fd, offset, length)
    return len(data) == length and not any(data)


def _hash_fd(fd: int, size: int) -> str:
    """Return SHA-256 hex digest of fd[0:size] using pread (leaving file offset unchanged)."""
    digest = hashlib.sha256()
    offset = 0
    chunk_size = 65536
    while offset < size:
        chunk = _pread_exact(fd, offset, min(chunk_size, size - offset))
        if not chunk:
            break
        digest.update(chunk)
        offset += len(chunk)
    if offset != size:
        raise OSError(errno.EIO, "file size changed during checksum read")
    return digest.hexdigest()


def _parse_wal_header_bytes(size: int, header_bytes: bytes) -> tuple[int, tuple[int, int, int, int, int, int, int, int]] | tuple[None, str]:
    """Validate a non-empty -wal file's 32-byte SQLite header and checksum.

    Returns (page_size, unpacked_header) on success or (None, detail_suffix) on failure.
    """
    if header_bytes[:16] == SQLITE_MAGIC:
        return None, "is a SQLite database, not a WAL file"
    if size < _WAL_HEADER_SIZE or len(header_bytes) < _WAL_HEADER_SIZE:
        return None, "is not a recognized SQLite WAL file"
    unpacked = _WAL_HEADER_STRUCT.unpack(header_bytes[:_WAL_HEADER_SIZE])
    magic, fmt_version, page_size, _ckpt_seq, _salt0, _salt1, ck0, ck1 = unpacked
    if magic not in (_WAL_MAGIC_LE, _WAL_MAGIC_BE):
        return None, "is not a recognized SQLite WAL file"
    if fmt_version != _WAL_INDEX_VERSION or page_size not in _VALID_SQLITE_PAGE_SIZES:
        return None, "is not a recognized SQLite WAL file"
    if _wal_checksum(header_bytes[:24], big_endian=(magic == _WAL_MAGIC_BE)) != (ck0, ck1):
        return None, "is not a recognized SQLite WAL file"
    return page_size, unpacked


def _parse_wal_frame_pgnos(
    wal_fd: int,
    wal_size: int,
    unpacked_hdr: tuple[int, int, int, int, int, int, int, int],
) -> list[int]:
    """Parse valid contiguous WAL frames (matching salt and cumulative 64-bit checksum)
    and return their 1-based page numbers, mirroring SQLite's walIndexRecover()."""
    magic, _fmt, page_size, _ckpt_seq, salt0, salt1, s0, s1 = unpacked_hdr
    big_endian = magic == _WAL_MAGIC_BE
    stride = _WAL_FRAME_HEADER_SIZE + page_size
    pgnos: list[int] = []
    offset = _WAL_HEADER_SIZE
    while offset + stride <= wal_size:
        frame_hdr = _pread_exact(wal_fd, offset, _WAL_FRAME_HEADER_SIZE)
        if len(frame_hdr) != _WAL_FRAME_HEADER_SIZE:
            break
        pgno, _db_size, f_salt0, f_salt1, f_ck0, f_ck1 = _WAL_FRAME_HEADER_STRUCT.unpack(frame_hdr)
        if pgno == 0 or f_salt0 != salt0 or f_salt1 != salt1:
            break
        page_data = _pread_exact(wal_fd, offset + _WAL_FRAME_HEADER_SIZE, page_size)
        if len(page_data) != page_size:
            break
        s0, s1 = _wal_checksum_update(s0, s1, frame_hdr[:8], big_endian=big_endian)
        s0, s1 = _wal_checksum_update(s0, s1, page_data, big_endian=big_endian)
        if (s0, s1) != (f_ck0, f_ck1):
            break
        pgnos.append(pgno)
        offset += stride
    return pgnos


def _verify_genuine_rollback_journal_fd(
    journal_fd: int,
    size: int,
    expected_page_size: int,
) -> tuple[bool, str]:
    """Confirm a -journal file is a genuine SQLite rollback journal (not a sibling DB or arbitrary file)."""
    if size == 0:
        return True, ""
    hdr = _pread_exact(journal_fd, 0, min(size, _ROLLBACK_JOURNAL_HEADER_SIZE))
    if hdr[:16] == SQLITE_MAGIC:
        return False, "is a SQLite database, not a rollback journal"
    if size < _ROLLBACK_JOURNAL_HEADER_SIZE:
        if not any(hdr):
            return True, ""
        return False, "is not a recognized SQLite rollback journal"
    # SQLite writes the rollback journal header fields (nonce, db size, sector size, page size)
    # with an 8-byte zero magic before sync, then writes _ROLLBACK_JOURNAL_MAGIC on sync (and
    # zeroes the header on PERSIST/TRUNCATE commit).
    if hdr[:8] == _ROLLBACK_JOURNAL_MAGIC:
        _n_page, _nonce, _init_db_size, sector_size, page_size = struct.unpack_from(">IIIII", hdr, 8)
        sector_ok = sector_size == 0 or (512 <= sector_size <= 65536 and (sector_size & (sector_size - 1)) == 0)
        page_ok = page_size == 0 or (
            page_size in _VALID_SQLITE_PAGE_SIZES and (expected_page_size == 0 or page_size == expected_page_size)
        )
        if sector_ok and page_ok:
            return True, ""
    elif hdr[:8] == b"\x00" * 8:
        if not any(hdr):
            return True, ""
        _n_page, _nonce, _init_db_size, sector_size, page_size = struct.unpack_from(">IIIII", hdr, 8)
        sector_ok = 512 <= sector_size <= 65536 and (sector_size & (sector_size - 1)) == 0
        page_ok = page_size in _VALID_SQLITE_PAGE_SIZES and (
            expected_page_size == 0 or page_size == expected_page_size
        )
        if sector_ok and page_ok:
            return True, ""
    return False, "is not a recognized SQLite rollback journal"


def _is_valid_wal_index_header(hdr: bytes, page_size: int) -> bool:
    """Return True iff hdr is a valid 48-byte SQLite WalIndexHdr for page_size."""
    if len(hdr) != _WAL_INDEX_HEADER_SIZE:
        return False
    (
        i_version,
        unused,
        _i_change,
        is_init,
        big_end_cksum,
        sz_page,
        mx_frame,
        n_page,
        _fc0,
        _fc1,
        _salt0,
        _salt1,
        ck0,
        ck1,
    ) = _WAL_INDEX_HDR_STRUCT.unpack(hdr)
    if i_version != _WAL_INDEX_VERSION or unused != 0 or is_init != 1 or big_end_cksum not in (0, 1):
        return False
    if page_size in _VALID_SQLITE_PAGE_SIZES:
        expected_sz_page = 1 if page_size == 65536 else page_size
        page_ok = sz_page == expected_sz_page or (sz_page == 0 and mx_frame == 0 and n_page == 0)
    else:
        page_ok = (sz_page == 0 and mx_frame == 0 and n_page == 0) or sz_page == 1 or sz_page in _VALID_SQLITE_PAGE_SIZES
    if not page_ok:
        return False
    return _wal_index_checksum(hdr[:40]) == (ck0, ck1)


def _is_in_progress_wal_index_header(hdr: bytes, page_size: int) -> bool:
    """Return True iff a 48-byte WalIndexHdr slot matches an uninitialized or in-progress
    walIndexRecover() state (zeroed, version prefix, or isInit=0/partial header)."""
    if len(hdr) != _WAL_INDEX_HEADER_SIZE:
        return False
    if not any(hdr):
        return True
    if hdr[:3] == _WAL_INDEX_VERSION_BYTES[:3] and not any(hdr[3:]):
        return True
    if hdr[:4] == _WAL_INDEX_VERSION_BYTES and not any(hdr[4:]):
        return True
    (
        i_version,
        unused,
        _i_change,
        is_init,
        big_end_cksum,
        sz_page,
        _mx_frame,
        _n_page,
        _fc0,
        _fc1,
        _salt0,
        _salt1,
        _ck0,
        _ck1,
    ) = _WAL_INDEX_HDR_STRUCT.unpack(hdr)
    if i_version != _WAL_INDEX_VERSION or unused != 0 or is_init not in (0, 1) or big_end_cksum not in (0, 1):
        return False
    if page_size in _VALID_SQLITE_PAGE_SIZES:
        expected_sz_page = 1 if page_size == 65536 else page_size
        return sz_page in (0, expected_sz_page)
    return sz_page in (0, 1) or sz_page in _VALID_SQLITE_PAGE_SIZES


def _build_wal_index_hash_table(pgnos: list[int]) -> list[int]:
    """Reconstruct SQLite's 8192-slot open-addressed WAL-index hash table for a region's pgnos."""
    table = [0] * _WAL_INDEX_HASH_SLOTS
    for i_key, pgno in enumerate(pgnos, 1):
        h = (pgno * 383) & (_WAL_INDEX_HASH_SLOTS - 1)
        while table[h] != 0:
            h = (h + 1) & (_WAL_INDEX_HASH_SLOTS - 1)
        table[h] = i_key
    return table


def _verify_interrupted_frame_map_shm(
    shm_fd: int,
    size: int,
    header_bytes: bytes,
    page_size: int,
    wal_pgnos: list[int],
) -> bool:
    """Return True iff shm_fd matches a SQLite walIndexRecover() interrupted after populating
    some or all aPgno/aHash entries from the intact -wal before finalizing either WalIndexHdr."""
    if size < _WAL_INDEX_REGION_SIZE or len(header_bytes) < _WAL_INDEX_HEADER_SIZE * 2:
        return False
    n_full = size // _WAL_INDEX_REGION_SIZE
    tail = size % _WAL_INDEX_REGION_SIZE
    if tail > 0 and not _is_all_zero_range(shm_fd, n_full * _WAL_INDEX_REGION_SIZE, tail):
        return False
    hdr1 = header_bytes[:_WAL_INDEX_HEADER_SIZE]
    hdr2 = header_bytes[_WAL_INDEX_HEADER_SIZE:_WAL_INDEX_HEADER_SIZE * 2]
    if not (_is_in_progress_wal_index_header(hdr1, page_size) and _is_in_progress_wal_index_header(hdr2, page_size)):
        return False
    ckpt = _pread_exact(shm_fd, _WAL_INDEX_CKPT_OFFSET, _WAL_INDEX_CKPT_SIZE)
    if len(ckpt) != _WAL_INDEX_CKPT_SIZE:
        return False
    # WalCkptInfo layout: nBackfill (u32), aReadMark[5] (5*u32), aLock[8] (8*u8, zero on disk),
    # nBackfillAttempted (u32), notUsed0 (u32, zero on disk).
    n_backfill, rm0, rm1, rm2, rm3, rm4 = struct.unpack_from("=6I", ckpt, 0)
    n_backfill_attempted, not_used0 = struct.unpack_from("=2I", ckpt, 32)
    max_wal = len(wal_pgnos)
    if (
        any(ckpt[24:32])
        or not_used0 != 0
        or n_backfill > max_wal
        or n_backfill_attempted > max_wal
        or rm0 != 0
        or any(rm not in (0, 0xFFFFFFFF) and rm > max_wal for rm in (rm1, rm2, rm3, rm4))
    ):
        return False

    total_populated = 0
    ended = False
    for region in range(n_full):
        base = region * _WAL_INDEX_REGION_SIZE
        pgno_off = _WAL_INDEX_PGNO_OFFSET_0 if region == 0 else 0
        max_frames = _WAL_INDEX_REGION0_FRAMES if region == 0 else _WAL_INDEX_REGIONN_FRAMES
        pgno_raw = _pread_exact(shm_fd, base + pgno_off, max_frames * 4)
        hash_raw = _pread_exact(shm_fd, base + _WAL_INDEX_HASH_OFFSET, _WAL_INDEX_HASH_SLOTS * 2)
        if len(pgno_raw) != max_frames * 4 or len(hash_raw) != _WAL_INDEX_HASH_SLOTS * 2:
            return False
        pgnos = struct.unpack(f"={max_frames}I", pgno_raw)
        actual_hash = list(struct.unpack(f"={_WAL_INDEX_HASH_SLOTS}H", hash_raw))
        if ended:
            if any(pgnos) or any(actual_hash):
                return False
            continue
        k_r = 0
        for val in pgnos:
            if val == 0:
                ended = True
                break
            k_r += 1
        if ended and any(pgnos[k_r:]):
            return False
        if total_populated + k_r > len(wal_pgnos):
            return False
        expected_slice = wal_pgnos[total_populated:total_populated + k_r]
        if list(pgnos[:k_r]) != expected_slice:
            return False
        if k_r == 0:
            if any(actual_hash):
                return False
        else:
            full_hash = _build_wal_index_hash_table(expected_slice)
            if actual_hash != full_hash:
                # Allow an interruption strictly between writing aPgno[K] and inserting K into aHash
                # on the final populated frame.
                partial_hash = _build_wal_index_hash_table(expected_slice[:-1])
                if not ended or actual_hash != partial_hash:
                    return False
        total_populated += k_r

    if total_populated > 0:
        return True
    # Zero frames populated yet (e.g., cleared/in-progress header right before frame 1 append).
    return True


def _is_interrupted_wal_index_shm(
    shm_fd: int,
    size: int,
    header_bytes: bytes,
    page_size: int,
    *,
    wal_pgnos: list[int] | None = None,
) -> bool:
    """Return True iff shm_fd matches a native SQLite interrupted WAL-index state.

    Covers:
    - Interrupted first-region creation: 0..32768 strictly 0x00 bytes.
    - Interrupted reattachment truncation (os_unix.c robust_ftruncate(fd, 3) + optional
      zero-extension): 1..32768 bytes starting with the native iVersion=3007000 prefix
      followed solely by 0x00 bytes.
    - Interrupted walIndexRecover() frame-map population: >= 32768 bytes with uninitialized
      or in-progress WalIndexHdr, valid WalCkptInfo, and aPgno/aHash matching a contiguous
      prefix of the intact verified -wal file's frames.
    - Interrupted subsequent-region extension: > 32768 bytes with valid region-0 WalIndexHdr
      plus an all-zero partial trailing region.
    """
    if header_bytes[:16] == SQLITE_MAGIC:
        return False
    if size <= _WAL_INDEX_REGION_SIZE:
        if _is_all_zero_range(shm_fd, 0, size):
            return True
        prefix_len = min(size, 3)
        if size >= 1 and header_bytes[:prefix_len] == _WAL_INDEX_VERSION_BYTES[:prefix_len]:
            if size <= 3:
                return True
            if _is_all_zero_range(shm_fd, 3, size - 3):
                return True
            if header_bytes[:4] == _WAL_INDEX_VERSION_BYTES and _is_all_zero_range(shm_fd, 4, size - 4):
                return True
        if size == _WAL_INDEX_REGION_SIZE and wal_pgnos is not None:
            return _verify_interrupted_frame_map_shm(shm_fd, size, header_bytes, page_size, wal_pgnos)
        return False
    if size % _WAL_INDEX_REGION_SIZE != 0 and len(header_bytes) >= _WAL_INDEX_HEADER_SIZE * 2:
        hdr1 = header_bytes[:_WAL_INDEX_HEADER_SIZE]
        hdr2 = header_bytes[_WAL_INDEX_HEADER_SIZE:_WAL_INDEX_HEADER_SIZE * 2]
        if _is_valid_wal_index_header(hdr1, page_size) or _is_valid_wal_index_header(hdr2, page_size):
            tail_offset = (size // _WAL_INDEX_REGION_SIZE) * _WAL_INDEX_REGION_SIZE
            return _is_all_zero_range(shm_fd, tail_offset, size - tail_offset)
    if wal_pgnos is not None:
        return _verify_interrupted_frame_map_shm(shm_fd, size, header_bytes, page_size, wal_pgnos)
    return False


def _inspect_sidecars_direct(payload: dict) -> dict:
    """Execute read-only primary-header and sidecar verification using O_NOFOLLOW.

    Intended to run inside a short-lived isolated child process so the lock-owning
    parent process never calls open()/close() on the primary DB or any sidecar inode.
    """
    ro_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    db_path = Path(payload["db_path"])
    expected_db_dev = payload.get("db_dev")
    expected_db_ino = payload.get("db_ino")

    def fail(detail: str, *, ambiguous: bool = True) -> dict:
        return {"ok": False, "ambiguous": ambiguous, "detail": detail}

    # 1. Always read and verify the primary DB's 20-byte SQLite header whenever any sidecar exists.
    #    A failed/invalid primary read MUST fail closed (never return None and skip checks).
    try:
        db_fd = os.open(os.fspath(db_path), ro_flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return fail("database path is a symlink", ambiguous=False)
        return fail(f"cannot inspect database header: {type(exc).__name__}")
    try:
        db_stat = os.fstat(db_fd)
        if not stat.S_ISREG(db_stat.st_mode):
            return fail("database path is not a regular file", ambiguous=False)
        if expected_db_dev is not None and (db_stat.st_dev != expected_db_dev or db_stat.st_ino != expected_db_ino):
            return fail("database file changed during inspection")
        if db_stat.st_size < 20:
            return fail("orphan WAL sidecar files exist alongside invalid database file")
        db_header = _pread_exact(db_fd, 0, 20)
    except OSError as exc:
        return fail(f"cannot inspect database header: {type(exc).__name__}")
    finally:
        os.close(db_fd)

    if len(db_header) < 20 or db_header[:16] != SQLITE_MAGIC:
        return fail("orphan WAL sidecar files exist alongside invalid database file")
    primary_is_wal = db_header[18] == 2 or db_header[19] == 2
    raw_ps = struct.unpack_from(">H", db_header, 16)[0]
    primary_page_size = 65536 if raw_ps == 1 else raw_ps
    if primary_page_size not in _VALID_SQLITE_PAGE_SIZES:
        return fail("database header has unsupported page size")

    # 2. Validate pre-existing rollback journal (-journal), if present.
    journal_info = payload.get("journal")
    if journal_info is not None:
        journal_path = Path(journal_info["path"])
        try:
            j_fd = os.open(os.fspath(journal_path), ro_flags)
        except FileNotFoundError:
            j_fd = -1
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return fail(f"{journal_path.name} is a symlink")
            return fail(f"cannot inspect {journal_path.name}: {type(exc).__name__}")
        if j_fd >= 0:
            try:
                j_stat = os.fstat(j_fd)
                if not stat.S_ISREG(j_stat.st_mode):
                    return fail(f"{journal_path.name} is not a regular file")
                if j_stat.st_dev != journal_info["dev"] or j_stat.st_ino != journal_info["ino"]:
                    return fail(f"{journal_path.name} changed during inspection")
                ok, reason = _verify_genuine_rollback_journal_fd(j_fd, j_stat.st_size, primary_page_size)
                if not ok:
                    return fail(f"{journal_path.name} {reason}")
            except OSError as exc:
                return fail(f"cannot inspect {journal_path.name}: {type(exc).__name__}")
            finally:
                os.close(j_fd)

    # 3. Validate pre-existing -wal, if present, and parse intact frame pgnos.
    wal_pgnos: list[int] | None = None
    wal_info = payload.get("wal")
    if wal_info is not None:
        wal_path = Path(wal_info["path"])
        if not primary_is_wal:
            return fail(f"{wal_path.name} exists alongside non-WAL database")
        try:
            wal_fd = os.open(os.fspath(wal_path), ro_flags)
        except FileNotFoundError:
            wal_fd = -1
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return fail(f"{wal_path.name} is a symlink")
            return fail(f"cannot inspect {wal_path.name}: {type(exc).__name__}")
        if wal_fd >= 0:
            try:
                w_stat = os.fstat(wal_fd)
                if not stat.S_ISREG(w_stat.st_mode):
                    return fail(f"{wal_path.name} is not a regular file")
                if w_stat.st_dev != wal_info["dev"] or w_stat.st_ino != wal_info["ino"]:
                    return fail(f"{wal_path.name} changed during inspection")
                if w_stat.st_size > 0:
                    if w_stat.st_size < _WAL_HEADER_SIZE:
                        return fail(f"{wal_path.name} is not a recognized SQLite WAL file")
                    wal_hdr = _pread_exact(wal_fd, 0, _WAL_HEADER_SIZE)
                    wal_page_size, hdr_or_err = _parse_wal_header_bytes(w_stat.st_size, wal_hdr)
                    if wal_page_size is None:
                        return fail(f"{wal_path.name} {hdr_or_err}")
                    if wal_page_size != primary_page_size:
                        return fail(f"{wal_path.name} page size does not match database")
                    wal_pgnos = _parse_wal_frame_pgnos(wal_fd, w_stat.st_size, hdr_or_err)
                else:
                    wal_pgnos = []
            except OSError as exc:
                return fail(f"cannot inspect {wal_path.name}: {type(exc).__name__}")
            finally:
                os.close(wal_fd)

    # 4. Validate pre-existing -shm, if present, and pin exact (dev, ino, size, sha256).
    shm_is_interrupted = False
    shm_pin: dict | None = None
    shm_info = payload.get("shm")
    if shm_info is not None:
        shm_path = Path(shm_info["path"])
        try:
            shm_fd = os.open(os.fspath(shm_path), ro_flags)
        except FileNotFoundError:
            shm_fd = -1
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return fail(f"{shm_path.name} is a symlink")
            return fail(f"cannot inspect {shm_path.name}: {type(exc).__name__}")
        if shm_fd >= 0:
            try:
                s_stat = os.fstat(shm_fd)
                if not stat.S_ISREG(s_stat.st_mode):
                    return fail(f"{shm_path.name} is not a regular file")
                if s_stat.st_dev != shm_info["dev"] or s_stat.st_ino != shm_info["ino"]:
                    return fail(f"{shm_path.name} changed during inspection")
                header_bytes = _pread_exact(shm_fd, 0, _WAL_INDEX_HEADER_SIZE * 2)
                if header_bytes[:16] == SQLITE_MAGIC:
                    return fail(f"{shm_path.name} is a SQLite database, not a WAL index")
                valid_complete = (
                    s_stat.st_size >= _WAL_INDEX_REGION_SIZE
                    and s_stat.st_size % _WAL_INDEX_REGION_SIZE == 0
                    and len(header_bytes) >= _WAL_INDEX_HEADER_SIZE * 2
                    and (
                        _is_valid_wal_index_header(header_bytes[:_WAL_INDEX_HEADER_SIZE], primary_page_size)
                        or _is_valid_wal_index_header(
                            header_bytes[_WAL_INDEX_HEADER_SIZE:_WAL_INDEX_HEADER_SIZE * 2], primary_page_size
                        )
                    )
                )
                if not valid_complete:
                    if primary_is_wal and _is_interrupted_wal_index_shm(
                        shm_fd, s_stat.st_size, header_bytes, primary_page_size, wal_pgnos=wal_pgnos
                    ):
                        shm_is_interrupted = True
                    else:
                        return fail(f"{shm_path.name} is not a recognized SQLite WAL index")
                shm_pin = {
                    "dev": s_stat.st_dev,
                    "ino": s_stat.st_ino,
                    "size": s_stat.st_size,
                    "sha256": _hash_fd(shm_fd, s_stat.st_size),
                    "interrupted": shm_is_interrupted,
                }
            except OSError as exc:
                return fail(f"cannot inspect {shm_path.name}: {type(exc).__name__}")
            finally:
                os.close(shm_fd)

    return {
        "ok": True,
        "primary_is_wal": primary_is_wal,
        "primary_page_size": primary_page_size,
        "shm_is_interrupted": shm_is_interrupted,
        "shm_pin": shm_pin,
    }


def _unlink_shm_direct(payload: dict) -> dict:
    """Verify, lock (non-blocking exclusive fcntl), and unlink a stale/interrupted -shm file.

    Running this in a separate child process guarantees that fcntl.lockf(LOCK_EX | LOCK_NB)
    conflicts with ANY POSIX lock held by ANY process (including another thread in the parent
    process) and that os.close(shm_fd) can never cancel any POSIX lock in the parent process.
    """
    shm_path = Path(payload["shm_path"])
    expected_dev = payload["dev"]
    expected_ino = payload["ino"]
    page_size = int(payload.get("page_size") or 0)
    shm_pin = payload.get("shm_pin")

    def fail(detail: str, *, ambiguous: bool = True) -> dict:
        return {"ok": False, "ambiguous": ambiguous, "detail": detail}

    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        shm_fd = os.open(os.fspath(shm_path), flags)
    except FileNotFoundError:
        return {"ok": True}
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return fail(f"{shm_path.name} is a symlink")
        return fail(f"cannot open stale {shm_path.name}: {type(exc).__name__}")
    try:
        fd_stat = os.fstat(shm_fd)
        if not stat.S_ISREG(fd_stat.st_mode):
            return fail(f"{shm_path.name} is not a regular file")
        if fd_stat.st_dev != expected_dev or fd_stat.st_ino != expected_ino:
            return fail(f"{shm_path.name} changed during inspection")
        if shm_pin is not None and shm_pin.get("interrupted"):
            # For an interrupted -shm (e.g., short/version-prefix/frame-map verified against
            # the pre-checkpoint -wal), require an exact inode + byte-for-byte SHA-256 match
            # so no concurrently replaced file can ever be unlinked.
            if (
                fd_stat.st_dev != shm_pin["dev"]
                or fd_stat.st_ino != shm_pin["ino"]
                or fd_stat.st_size != shm_pin["size"]
                or _hash_fd(shm_fd, fd_stat.st_size) != shm_pin["sha256"]
            ):
                return fail(f"{shm_path.name} changed during inspection")
        else:
            header_bytes = _pread_exact(shm_fd, 0, _WAL_INDEX_HEADER_SIZE * 2)
            if header_bytes[:16] == SQLITE_MAGIC:
                return fail(f"{shm_path.name} is a SQLite database, not a WAL index")
            if (
                fd_stat.st_size < _WAL_INDEX_REGION_SIZE
                or fd_stat.st_size % _WAL_INDEX_REGION_SIZE != 0
                or len(header_bytes) < _WAL_INDEX_HEADER_SIZE * 2
                or not (
                    _is_valid_wal_index_header(header_bytes[:_WAL_INDEX_HEADER_SIZE], page_size)
                    or _is_valid_wal_index_header(
                        header_bytes[_WAL_INDEX_HEADER_SIZE:_WAL_INDEX_HEADER_SIZE * 2], page_size
                    )
                )
            ):
                return fail(f"{shm_path.name} is not a recognized SQLite WAL index")
        if fcntl is not None:
            try:
                fcntl.lockf(shm_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EACCES):
                    return fail(f"{shm_path.name} is in use by an active reader", ambiguous=False)
                return fail(f"cannot lock stale {shm_path.name}: {type(exc).__name__}", ambiguous=False)
        try:
            shm_path.unlink()
        except FileNotFoundError:
            return {"ok": True}
        except OSError as exc:
            return fail(f"cannot remove stale {shm_path.name}: {type(exc).__name__}", ambiguous=False)
        return {"ok": True}
    except OSError as exc:
        return fail(f"cannot inspect {shm_path.name}: {type(exc).__name__}")
    finally:
        os.close(shm_fd)


def _run_isolated_sidecar_helper(
    display_root: Path | None,
    path: Path,
    mode: str,
    payload: dict,
) -> dict:
    """Run raw byte inspection or stale-shm unlink in a short-lived child process so the
    lock-owning parent process never calls open()/close() on the primary DB or sidecars."""
    script_path = Path(__file__).resolve()
    try:
        proc = subprocess.run(
            [sys.executable, "-I", os.fspath(script_path), mode],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RetainedWALError(
            ambiguous_sidecar_recovery_message(
                display_root, path, f"sidecar verification helper failed: {type(exc).__name__}"
            )
        ) from exc
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RetainedWALError(
            ambiguous_sidecar_recovery_message(
                display_root, path, f"sidecar verification helper exited with status {proc.returncode}"
            )
        )
    try:
        result = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RetainedWALError(
            ambiguous_sidecar_recovery_message(
                display_root, path, "sidecar verification helper returned invalid output"
            )
        ) from exc
    if not isinstance(result, dict):
        raise RetainedWALError(
            ambiguous_sidecar_recovery_message(
                display_root, path, "sidecar verification helper returned invalid output"
            )
        )
    if not result.get("ok"):
        detail = str(result.get("detail") or "sidecar verification failed")
        msg_fn = ambiguous_sidecar_recovery_message if result.get("ambiguous", True) else wal_recovery_message
        raise RetainedWALError(msg_fn(display_root, path, detail))
    return result


def _validate_existing_sidecars_before_open(display_root: Path | None, path: Path) -> dict:
    """Validate any pre-existing -wal/-shm/-journal files before SQLite opens path.

    Runs only lstat() and /proc/self/fd checks in-process, delegating all raw file reads to
    an isolated child process so neither the primary database nor any sibling store open in
    another thread of this process can ever lose its POSIX advisory locks.
    """
    db_entry = lstat_path(display_root, path, context="cannot inspect database path")
    if db_entry is None:
        raise RetainedWALError(
            ambiguous_sidecar_recovery_message(display_root, path, "orphan WAL sidecar files exist")
        )
    if stat.S_ISLNK(db_entry.st_mode):
        raise RetainedWALError(wal_recovery_message(display_root, path, "database path is a symlink"))
    if not stat.S_ISREG(db_entry.st_mode):
        raise RetainedWALError(wal_recovery_message(display_root, path, "database path is not a regular file"))

    payload: dict[str, object] = {
        "db_path": os.fspath(path),
        "db_dev": db_entry.st_dev,
        "db_ino": db_entry.st_ino,
    }
    has_any_sidecar = False
    for key, suffix in (("journal", "-journal"), ("wal", "-wal"), ("shm", "-shm")):
        sidecar_path = path.with_name(path.name + suffix)
        entry = lstat_path(
            display_root,
            sidecar_path,
            context=f"cannot inspect {sidecar_path.name}",
            ambiguous_sidecar=True,
            target_path=path,
        )
        if entry is None:
            continue
        if stat.S_ISLNK(entry.st_mode):
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(display_root, path, f"{sidecar_path.name} is a symlink")
            )
        if not stat.S_ISREG(entry.st_mode):
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(display_root, path, f"{sidecar_path.name} is not a regular file")
            )
        if entry.st_ino == db_entry.st_ino and entry.st_dev == db_entry.st_dev:
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(display_root, path, f"{sidecar_path.name} aliases database file")
            )
        # For -wal/-shm, refuse immediately if open in this process; for -journal, let the
        # isolated child inspect it first so an active DELETE-mode transaction in this process
        # (which legitimately holds -journal open) stays undisturbed while an open sibling
        # SQLite database at -journal is still rejected without touching its POSIX locks.
        if key != "journal" and _process_has_open_inode(display_root, path, sidecar_path, entry.st_dev, entry.st_ino):
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(
                    display_root, path, f"{sidecar_path.name} is currently open in this process"
                )
            )
        payload[key] = {"path": os.fspath(sidecar_path), "dev": entry.st_dev, "ino": entry.st_ino}
        has_any_sidecar = True

    if not has_any_sidecar:
        return {"ok": True, "primary_is_wal": False, "primary_page_size": 0, "shm_is_interrupted": False, "shm_pin": None}

    return _run_isolated_sidecar_helper(display_root, path, "--inspect-sidecars", payload)


def _verify_converted_delete_mode(
    display_root: Path | None,
    path: Path,
    *,
    check_raw_header: bool,
) -> None:
    """Verify no WAL sidecars (or WAL header bytes on quiescent stores) remain and read back DELETE."""
    if check_raw_header:
        is_sqlite, header_is_wal, has_sidecars = sqlite_wal_status(display_root, path)
        if not is_sqlite or header_is_wal or has_sidecars:
            raise RetainedWALError(wal_recovery_message(display_root, path, "WAL header or sidecar files remain after conversion"))
    elif _check_sidecar_paths(display_root, path):
        raise RetainedWALError(wal_recovery_message(display_root, path, "WAL sidecar files remain after conversion"))

    verify_conn: sqlite3.Connection | None = None
    try:
        verify_uri = f"file:{quote(str(path), safe='/')}?mode=ro"
        verify_conn = _connect_live_sqlite(verify_uri, tracking_path=path, uri=True, timeout=0.0)
        verify_row = verify_conn.execute("PRAGMA journal_mode").fetchone()
        actual = str(verify_row[0]).strip().lower() if verify_row and verify_row[0] is not None else ""
        if actual != "delete":
            raise RetainedWALError(wal_recovery_message(display_root, path, f"verified journal_mode is {actual or 'unknown'}"))
    except RetainedWALError:
        raise
    except (sqlite3.Error, RuntimeError) as exc:
        raise RetainedWALError(wal_recovery_message(display_root, path, f"post-conversion verification failed: {exc}")) from exc
    finally:
        if verify_conn is not None:
            verify_conn.close()


def _checkpoint_open_connection_only(
    display_root: Path | None,
    path: Path,
    conn: sqlite3.Connection,
) -> None:
    """Quiesce all WAL frames without yet switching journal_mode out of WAL."""
    ckpt = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if not ckpt or len(ckpt) < 3 or int(ckpt[0]) != 0 or int(ckpt[1]) != int(ckpt[2]):
        raise RetainedWALError(wal_recovery_message(display_root, path, "WAL checkpoint did not quiesce all frames"))


def _switch_open_connection_to_delete_only(
    display_root: Path | None,
    path: Path,
    conn: sqlite3.Connection,
) -> None:
    """Switch an exclusively locked connection from WAL to DELETE."""
    mode_row = conn.execute("PRAGMA journal_mode=DELETE").fetchone()
    actual = str(mode_row[0]).strip().lower() if mode_row and mode_row[0] is not None else "unknown"
    if actual != "delete":
        raise RetainedWALError(wal_recovery_message(display_root, path, f"journal_mode remained {actual}"))


def _inspect_or_convert_live_store(
    display_root: Path | None,
    path: Path,
    *,
    convert: bool,
) -> bool:
    """Inspect (and optionally convert) a potentially live SQLite store without ever performing
    raw open()/close() on the database or sidecars in the lock-owning process.

    All pre-open header/sidecar byte validation and stale-shm unlink operations execute in a
    short-lived child process so POSIX advisory locks held by any thread in this process remain
    intact. When converting a WAL database that has a -shm file, WAL-without-shm
    (PRAGMA locking_mode=EXCLUSIVE) checkpoints all frames and atomically unlinks the verified
    -shm BEFORE switching journal_mode to DELETE, so interruption at any point stays resumable.
    """
    target = _canonical_parent_target(display_root, path)
    has_wal_sidecars = _check_sidecar_paths(display_root, target)
    has_journal = _check_rollback_journal_path(display_root, target)
    entry = lstat_path(display_root, target, context="cannot inspect database path")
    if entry is None:
        if has_wal_sidecars or has_journal:
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(display_root, target, "orphan WAL sidecar files exist")
            )
        return False
    if stat.S_ISLNK(entry.st_mode):
        raise RetainedWALError(wal_recovery_message(display_root, target, "database path is a symlink"))
    if not stat.S_ISREG(entry.st_mode):
        raise RetainedWALError(wal_recovery_message(display_root, target, "database path is not a regular file"))
    if entry.st_size == 0:
        if has_wal_sidecars or has_journal:
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(
                    display_root, target, "orphan WAL sidecar files exist alongside empty database file"
                )
            )
        return False

    shm_pin: dict | None = None
    shm_is_interrupted = False
    if has_wal_sidecars or has_journal:
        inspection = _validate_existing_sidecars_before_open(display_root, target)
        shm_pin = inspection.get("shm_pin")
        shm_is_interrupted = bool(inspection.get("shm_is_interrupted"))
        if shm_is_interrupted and not convert:
            # Avoid letting a normal mode=rw probe extend/modify an interrupted -shm before
            # explicit exclusive WAL-without-shm conversion runs.
            return True

    use_exclusive_wal_without_shm = bool(convert and shm_pin is not None and (shm_is_interrupted or has_wal_sidecars))
    conn: sqlite3.Connection | None = None
    try:
        rw_uri = f"file:{quote(str(target), safe='/')}?mode=rw"
        try:
            conn = _connect_live_sqlite(rw_uri, tracking_path=target, uri=True, timeout=0.0, isolation_level=None)
            conn.execute("PRAGMA busy_timeout=0")
            if use_exclusive_wal_without_shm:
                lock_row = conn.execute("PRAGMA locking_mode=EXCLUSIVE").fetchone()
                if not lock_row or str(lock_row[0]).strip().lower() != "exclusive":
                    raise RetainedWALError(wal_recovery_message(display_root, target, "could not enter exclusive locking mode"))
            row = conn.execute("PRAGMA journal_mode").fetchone()
        except RetainedWALError:
            raise
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if ("locked" in msg or "busy" in msg) and not has_wal_sidecars:
                # In WAL mode, PRAGMA journal_mode succeeds even under an active EXCLUSIVE writer
                # and sidecars exist on disk. A lock error before observing WAL with no WAL sidecars
                # indicates an active DELETE EXCLUSIVE transaction; leave it undisturbed.
                return False
            raise RetainedWALError(wal_recovery_message(display_root, target, f"exclusive conversion failed: {exc}")) from exc
        except sqlite3.DatabaseError:
            if has_wal_sidecars or has_journal:
                raise RetainedWALError(
                    ambiguous_sidecar_recovery_message(
                        display_root, target, "orphan WAL sidecar files exist alongside invalid database file"
                    )
                )
            return False
        except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
            raise RetainedWALError(wal_recovery_message(display_root, target, f"exclusive conversion failed: {exc}")) from exc

        mode = str(row[0]).strip().lower() if row and row[0] is not None else ""
        if mode != "wal" and not has_wal_sidecars:
            return False
        if not convert:
            return True

        try:
            if mode == "wal":
                conn.execute("BEGIN EXCLUSIVE")
                conn.execute("COMMIT")
                if shm_pin is not None:
                    # Under WAL-without-shm, checkpoint all frames and unlink the verified -shm
                    # BEFORE switching journal_mode=DELETE so an interruption at any point leaves
                    # either WAL+shm (resumable), WAL without -shm (resumable), or DELETE without -shm.
                    _checkpoint_open_connection_only(display_root, target, conn)
                    _unlink_stale_shm_under_exclusive_lock(
                        display_root,
                        target,
                        conn,
                        shm_pin=shm_pin,
                        allow_zero_wal=True,
                    )
                    _switch_open_connection_to_delete_only(display_root, target, conn)
                else:
                    _checkpoint_and_switch_open_connection_to_delete(display_root, target, conn)
                if use_exclusive_wal_without_shm:
                    conn.execute("PRAGMA locking_mode=NORMAL")
                    conn.execute("SELECT 1").fetchone()
            elif shm_is_interrupted:
                raise RetainedWALError(
                    ambiguous_sidecar_recovery_message(
                        display_root, target, f"{target.name}-shm is not a recognized SQLite WAL index"
                    )
                )
            else:
                # Database is already non-WAL (typically DELETE) with leftover sidecars such as a
                # stale regular -shm left after an interrupted cleanup. Acquire an exclusive
                # database lock, recheck journal_mode, and unlink a stale -shm only while holding
                # the exclusive lock and confirming it is a genuine unlocked SQLite WAL index.
                conn.execute("BEGIN EXCLUSIVE")
                try:
                    recheck = conn.execute("PRAGMA journal_mode").fetchone()
                    recheck_mode = str(recheck[0]).strip().lower() if recheck and recheck[0] is not None else ""
                    if recheck_mode == "wal":
                        conn.execute("COMMIT")
                        _checkpoint_and_switch_open_connection_to_delete(display_root, target, conn)
                    elif recheck_mode == "delete":
                        _unlink_stale_shm_under_exclusive_lock(display_root, target, conn)
                    else:
                        conn.execute("COMMIT")
                        _checkpoint_and_switch_open_connection_to_delete(display_root, target, conn)
                        conn.execute("BEGIN EXCLUSIVE")
                        _unlink_stale_shm_under_exclusive_lock(display_root, target, conn)
                finally:
                    if conn.in_transaction:
                        conn.execute("COMMIT")
                if use_exclusive_wal_without_shm:
                    conn.execute("PRAGMA locking_mode=NORMAL")
                    conn.execute("SELECT 1").fetchone()
        except RetainedWALError:
            raise
        except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
            raise RetainedWALError(wal_recovery_message(display_root, target, f"exclusive conversion failed: {exc}")) from exc
    finally:
        if conn is not None:
            conn.close()

    _verify_converted_delete_mode(display_root, target, check_raw_header=False)
    return True


def _unlink_stale_shm_under_exclusive_lock(
    display_root: Path | None,
    path: Path,
    conn: sqlite3.Connection,
    *,
    shm_pin: dict | None = None,
    allow_zero_wal: bool = False,
) -> None:
    """Remove a genuine stale/interrupted SQLite WAL-index (-shm) while holding an exclusive DB lock.

    Delegates raw open, identity/SHA-256 verification, non-blocking exclusive fcntl lock, and
    unlink to an isolated child process so this process never drops any POSIX advisory locks
    and fcntl.lockf() also detects any lock held by another thread in this process.
    """
    wal_path = path.with_name(path.name + "-wal")
    wal_entry = lstat_path(
        display_root,
        wal_path,
        context=f"cannot inspect {wal_path.name}",
        ambiguous_sidecar=True,
        target_path=path,
    )
    if wal_entry is not None:
        if not (allow_zero_wal and stat.S_ISREG(wal_entry.st_mode) and wal_entry.st_size == 0):
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(
                    display_root, path, f"{wal_path.name} exists alongside non-WAL or uncheckpointed database"
                )
            )
    shm_path = path.with_name(path.name + "-shm")
    shm_entry = lstat_path(
        display_root,
        shm_path,
        context=f"cannot inspect {shm_path.name}",
        ambiguous_sidecar=True,
        target_path=path,
    )
    if shm_entry is None:
        return
    if stat.S_ISLNK(shm_entry.st_mode):
        raise RetainedWALError(
            ambiguous_sidecar_recovery_message(display_root, path, f"{shm_path.name} is a symlink")
        )
    if not stat.S_ISREG(shm_entry.st_mode):
        raise RetainedWALError(
            ambiguous_sidecar_recovery_message(display_root, path, f"{shm_path.name} is not a regular file")
        )
    db_entry = lstat_path(display_root, path, context="cannot inspect database path")
    if db_entry is not None and shm_entry.st_ino == db_entry.st_ino and shm_entry.st_dev == db_entry.st_dev:
        raise RetainedWALError(
            ambiguous_sidecar_recovery_message(display_root, path, f"{shm_path.name} aliases database file")
        )
    if _process_has_open_inode(display_root, path, shm_path, shm_entry.st_dev, shm_entry.st_ino):
        raise RetainedWALError(
            ambiguous_sidecar_recovery_message(display_root, path, f"{shm_path.name} is currently open in this process")
        )

    ps_row = conn.execute("PRAGMA page_size").fetchone()
    page_size = int(ps_row[0]) if ps_row and ps_row[0] is not None else 0

    _run_isolated_sidecar_helper(
        display_root,
        path,
        "--unlink-shm",
        {
            "shm_path": os.fspath(shm_path),
            "dev": shm_entry.st_dev,
            "ino": shm_entry.st_ino,
            "page_size": page_size,
            "shm_pin": shm_pin,
        },
    )


def convert_wal_database_to_delete(display_root: Path | None, path: Path) -> None:
    """Convert a quiesced SQLite WAL database to DELETE mode using an exclusive lock."""
    inspection = _validate_existing_sidecars_before_open(display_root, path)
    shm_pin = inspection.get("shm_pin")
    conn: sqlite3.Connection | None = None
    try:
        conn = _connect_live_sqlite(path, tracking_path=path, timeout=0.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=0")
        lock_row = conn.execute("PRAGMA locking_mode=EXCLUSIVE").fetchone()
        if not lock_row or str(lock_row[0]).strip().lower() != "exclusive":
            raise RetainedWALError(wal_recovery_message(display_root, path, "could not enter exclusive locking mode"))
        # Force SQLite to acquire the exclusive OS lock immediately so any concurrent
        # opener fails fast instead of losing uncheckpointed WAL frames.
        conn.execute("BEGIN EXCLUSIVE")
        conn.execute("COMMIT")
        mode_row = conn.execute("PRAGMA journal_mode").fetchone()
        mode_before = str(mode_row[0]).strip().lower() if mode_row and mode_row[0] is not None else ""
        if mode_before == "wal":
            _checkpoint_open_connection_only(display_root, path, conn)
            if shm_pin is not None:
                _unlink_stale_shm_under_exclusive_lock(
                    display_root,
                    path,
                    conn,
                    shm_pin=shm_pin,
                    allow_zero_wal=True,
                )
            _switch_open_connection_to_delete_only(display_root, path, conn)
        elif mode_before == "delete":
            _unlink_stale_shm_under_exclusive_lock(display_root, path, conn)
        else:
            _checkpoint_and_switch_open_connection_to_delete(display_root, path, conn)
            _unlink_stale_shm_under_exclusive_lock(display_root, path, conn)
        conn.execute("PRAGMA locking_mode=NORMAL")
        conn.execute("SELECT 1").fetchone()
    except RetainedWALError:
        raise
    except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
        raise RetainedWALError(wal_recovery_message(display_root, path, f"exclusive conversion failed: {exc}")) from exc
    finally:
        if conn is not None:
            conn.close()

    _verify_converted_delete_mode(display_root, path, check_raw_header=True)


def find_wal_databases(display_root: Path | None, paths: list[Path]) -> list[Path]:
    retained: list[Path] = []
    for candidate in paths:
        is_sqlite, header_is_wal, has_sidecars = sqlite_wal_status(display_root, candidate)
        if is_sqlite and (header_is_wal or has_sidecars):
            retained.append(candidate)
    return retained


def reconcile_databases(display_root: Path | None, paths: list[Path], *, check_only: bool = False) -> list[Path]:
    """Convert or verify retained WAL SQLite databases in paths."""
    retained: list[tuple[Path, bool, bool]] = []
    for candidate in paths:
        has_journal = _check_rollback_journal_path(display_root, candidate)
        is_sqlite, header_is_wal, has_sidecars = sqlite_wal_status(display_root, candidate)
        if has_journal and not (is_sqlite and (header_is_wal or has_sidecars)):
            _validate_existing_sidecars_before_open(display_root, candidate)
        if is_sqlite and (header_is_wal or has_sidecars):
            retained.append((candidate, header_is_wal, has_sidecars))
    if check_only:
        for candidate, header_is_wal, has_sidecars in retained:
            if has_sidecars:
                _validate_existing_sidecars_before_open(display_root, candidate)
            if not header_is_wal:
                raise RetainedWALError(
                    ambiguous_sidecar_recovery_message(
                        display_root, candidate, "WAL sidecar files remain alongside non-WAL database"
                    )
                )
            raise RetainedWALError(wal_recovery_message(display_root, candidate, "database is still in WAL mode"))
        return []
    for candidate, _header_is_wal, _has_sidecars in retained:
        convert_wal_database_to_delete(display_root, candidate)
    return [candidate for candidate, _, _ in retained]


def is_wal_store_for_nfs(path: Path) -> bool:
    """Lock-safe probe used to detect WAL mode on a selected live store under governed NFS HOME."""
    if not _nfs_delete_applies_to_path(path):
        return False
    return _inspect_or_convert_live_store(path.parent, path, convert=False)


def ensure_store_delete_for_nfs(path: Path, *, display_root: Path | None = None) -> bool:
    """Convert a single selected live SQLite store on governed NFS HOME from WAL to DELETE."""
    if not _nfs_delete_applies_to_path(path):
        return False
    root = display_root if display_root is not None else path.parent
    return _inspect_or_convert_live_store(root, path, convert=True)


def prepare_imported_profile_for_nfs(profile_root: Path) -> list[Path]:
    """Convert staged per-profile WAL databases to DELETE or abort before profile activation."""
    if not nfs_delete_enforced():
        return []
    entry = lstat_path(profile_root, profile_root, context="cannot inspect imported profile directory")
    if entry is None or stat.S_ISLNK(entry.st_mode) or not stat.S_ISDIR(entry.st_mode):
        raise RetainedWALError("RetainedSQLiteWALDatabase: imported profile directory is invalid")
    return reconcile_databases(profile_root, iter_profile_databases(profile_root))


def _cli_main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in ("--inspect-sidecars", "--unlink-shm"):
        return 2
    payload = json.loads(sys.stdin.read())
    if argv[1] == "--inspect-sidecars":
        result = _inspect_sidecars_direct(payload)
    else:
        result = _unlink_shm_direct(payload)
    sys.stdout.write(json.dumps(result))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main(sys.argv))
