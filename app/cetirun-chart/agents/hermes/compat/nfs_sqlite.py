# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Shared per-profile SQLite WAL discovery, exclusive DELETE conversion, and NFS guards."""

from __future__ import annotations

import errno
try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None
import os
from pathlib import Path
import re
import sqlite3
import stat
import struct
import sys
import tempfile
from urllib.parse import quote


SQLITE_MAGIC = b"SQLite format 3\x00"
_WAL_HEADER_SIZE = 32
_WAL_MAGIC_LE = 0x377F0682
_WAL_MAGIC_BE = 0x377F0683
_WAL_HEADER_STRUCT = struct.Struct(">IIIIIIII")
_WAL_INDEX_REGION_SIZE = 32768
_WAL_INDEX_HEADER_SIZE = 48
_WAL_INDEX_VERSION = 3007000
_WAL_INDEX_HDR_STRUCT = struct.Struct("=IIIBBHIIIIIIII")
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


def lstat_path(display_root: Path | None, path: Path, *, context: str = "filesystem lookup failed") -> os.stat_result | None:
    """Strict lstat wrapper that converts indeterminate lookup OSErrors into RetainedWALError."""
    try:
        return _lstat_entry(path)
    except OSError as exc:
        raise RetainedWALError(wal_recovery_message(display_root, path, f"{context}: {type(exc).__name__}")) from exc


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


def ambiguous_sidecar_recovery_message(display_root: Path | None, path: Path, detail: str) -> str:
    rel = _display_rel(display_root, path)
    return (
        f"RetainedSQLiteWALDatabase: {rel} ({detail}). "
        f"Stop all writers to HOME, preserve {rel} and any {rel}-wal/{rel}-shm files untouched "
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
        entry = lstat_path(display_root, sidecar, context=f"cannot inspect {sidecar.name}")
        if entry is None:
            continue
        if stat.S_ISLNK(entry.st_mode):
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(display_root, path, f"{sidecar.name} is a symlink")
            )
        found = True
    return found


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
    entry = lstat_path(display_root, target, context="cannot inspect database path")
    if entry is None:
        if has_sidecars:
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(display_root, target, "orphan WAL sidecar files exist")
            )
        return None
    if stat.S_ISLNK(entry.st_mode):
        raise RetainedWALError(wal_recovery_message(display_root, target, "database path is a symlink"))
    if not stat.S_ISREG(entry.st_mode):
        if allow_directory_fallback and stat.S_ISDIR(entry.st_mode):
            if has_sidecars:
                raise RetainedWALError(
                    ambiguous_sidecar_recovery_message(display_root, target, "orphan WAL sidecar files exist")
                )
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


def _wal_checksum(data: bytes, *, big_endian: bool) -> tuple[int, int]:
    """Compute SQLite's 64-bit cumulative WAL checksum over 8-byte words."""
    fmt = ">II" if big_endian else "<II"
    s0 = 0
    s1 = 0
    for offset in range(0, len(data), 8):
        x0, x1 = struct.unpack_from(fmt, data, offset)
        s0 = (s0 + x0 + s1) & 0xFFFFFFFF
        s1 = (s1 + x1 + s0) & 0xFFFFFFFF
    return s0, s1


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


def _read_unopened_db_wal_header(
    display_root: Path | None,
    path: Path,
    db_entry: os.stat_result | None,
) -> tuple[bool, int] | None:
    """Read (header_is_wal, page_size) from path only when this process does not hold path open.

    Skipping raw open()/close() whenever path is already open in this process preserves any
    POSIX advisory locks held by live SQLite connections in this process.
    """
    if db_entry is None or not stat.S_ISREG(db_entry.st_mode) or db_entry.st_size < 20:
        return None
    if _process_has_open_inode(display_root, path, path, db_entry.st_dev, db_entry.st_ino):
        return None
    ro_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        db_fd = os.open(os.fspath(path), ro_flags)
    except OSError:
        return None
    try:
        fd_stat = os.fstat(db_fd)
        if not stat.S_ISREG(fd_stat.st_mode) or fd_stat.st_ino != db_entry.st_ino or fd_stat.st_dev != db_entry.st_dev:
            return None
        header = _pread_exact(db_fd, 0, 20)
    except OSError:
        return None
    finally:
        os.close(db_fd)
    if len(header) < 20 or header[:16] != SQLITE_MAGIC:
        return False, 0
    header_is_wal = header[18] == 2 or header[19] == 2
    raw_ps = struct.unpack_from(">H", header, 16)[0]
    page_size = 65536 if raw_ps == 1 else raw_ps
    return header_is_wal, (page_size if page_size in _VALID_SQLITE_PAGE_SIZES else 0)


def _verify_genuine_wal_file(
    display_root: Path | None,
    path: Path,
    wal_path: Path,
    size: int,
    header_bytes: bytes,
) -> int:
    """Confirm a non-empty -wal file carries a genuine SQLite WAL header and return its page_size."""
    if header_bytes[:16] == SQLITE_MAGIC:
        raise RetainedWALError(
            ambiguous_sidecar_recovery_message(display_root, path, f"{wal_path.name} is a SQLite database, not a WAL file")
        )
    if size < _WAL_HEADER_SIZE or len(header_bytes) < _WAL_HEADER_SIZE:
        raise RetainedWALError(
            ambiguous_sidecar_recovery_message(display_root, path, f"{wal_path.name} is not a recognized SQLite WAL file")
        )
    magic, fmt_version, page_size, _ckpt_seq, _salt0, _salt1, ck0, ck1 = _WAL_HEADER_STRUCT.unpack(
        header_bytes[:_WAL_HEADER_SIZE]
    )
    if magic not in (_WAL_MAGIC_LE, _WAL_MAGIC_BE):
        raise RetainedWALError(
            ambiguous_sidecar_recovery_message(display_root, path, f"{wal_path.name} is not a recognized SQLite WAL file")
        )
    if fmt_version != _WAL_INDEX_VERSION or page_size not in _VALID_SQLITE_PAGE_SIZES:
        raise RetainedWALError(
            ambiguous_sidecar_recovery_message(display_root, path, f"{wal_path.name} is not a recognized SQLite WAL file")
        )
    if _wal_checksum(header_bytes[:24], big_endian=(magic == _WAL_MAGIC_BE)) != (ck0, ck1):
        raise RetainedWALError(
            ambiguous_sidecar_recovery_message(display_root, path, f"{wal_path.name} is not a recognized SQLite WAL file")
        )
    return page_size


def _is_interrupted_wal_index_shm(
    shm_fd: int,
    size: int,
    header_bytes: bytes,
    page_size: int,
) -> bool:
    """Return True iff shm_fd matches an interrupted SQLite unixShmMap WAL-index initialization.

    SQLite extends a -shm region with zero bytes before mmap()/walIndexWriteHdr():
    - An interrupted first region is 0..32768 bytes containing strictly 0x00 bytes (zero user data).
    - An interrupted subsequent region (> 32768 bytes, not a 32 KiB multiple) already carries a
      valid 48-byte WalIndexHdr in region 0 and strictly 0x00 bytes in the trailing partial region.
    """
    if header_bytes[:16] == SQLITE_MAGIC:
        return False
    if size <= _WAL_INDEX_REGION_SIZE:
        return _is_all_zero_range(shm_fd, 0, size)
    if size % _WAL_INDEX_REGION_SIZE == 0 or len(header_bytes) < _WAL_INDEX_HEADER_SIZE * 2:
        return False
    hdr1 = header_bytes[:_WAL_INDEX_HEADER_SIZE]
    hdr2 = header_bytes[_WAL_INDEX_HEADER_SIZE:_WAL_INDEX_HEADER_SIZE * 2]
    if not (_is_valid_wal_index_header(hdr1, page_size) or _is_valid_wal_index_header(hdr2, page_size)):
        return False
    tail_offset = (size // _WAL_INDEX_REGION_SIZE) * _WAL_INDEX_REGION_SIZE
    return _is_all_zero_range(shm_fd, tail_offset, size - tail_offset)


def _validate_existing_sidecars_before_open(display_root: Path | None, path: Path) -> bool:
    """Validate any pre-existing -wal/-shm files before SQLite opens path.

    Opening a retained WAL database with SQLite can immediately initialize/overwrite -shm
    or delete an unrecognized -wal. Checking sidecar identity first—and refusing before
    open() whenever this process already holds an open descriptor to that inode—preserves
    both the contents and POSIX transaction locks of sibling databases sharing a directory.

    Returns True when a pre-existing -shm matches an interrupted SQLite WAL-index
    initialization beside a confirmed unopened WAL-mode database, signaling callers to run
    WAL-without-shm (PRAGMA locking_mode=EXCLUSIVE) conversion without modifying -shm
    unless checkpoint and DELETE conversion succeed.
    """
    db_entry = lstat_path(display_root, path, context="cannot inspect database path")
    ro_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    db_hdr_loaded = False
    db_hdr: tuple[bool, int] | None = None

    def get_db_hdr() -> tuple[bool, int] | None:
        nonlocal db_hdr_loaded, db_hdr
        if not db_hdr_loaded:
            db_hdr = _read_unopened_db_wal_header(display_root, path, db_entry)
            db_hdr_loaded = True
        return db_hdr

    wal_path = path.with_name(path.name + "-wal")
    wal_entry = lstat_path(display_root, wal_path, context=f"cannot inspect {wal_path.name}")
    if wal_entry is not None:
        if stat.S_ISLNK(wal_entry.st_mode):
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(display_root, path, f"{wal_path.name} is a symlink")
            )
        if not stat.S_ISREG(wal_entry.st_mode):
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(display_root, path, f"{wal_path.name} is not a regular file")
            )
        if db_entry is not None and wal_entry.st_ino == db_entry.st_ino and wal_entry.st_dev == db_entry.st_dev:
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(display_root, path, f"{wal_path.name} aliases database file")
            )
        if _process_has_open_inode(display_root, path, wal_path, wal_entry.st_dev, wal_entry.st_ino):
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(display_root, path, f"{wal_path.name} is currently open in this process")
            )
        wal_page_size = 0
        if wal_entry.st_size > 0:
            if wal_entry.st_size < _WAL_HEADER_SIZE:
                raise RetainedWALError(
                    ambiguous_sidecar_recovery_message(
                        display_root, path, f"{wal_path.name} is not a recognized SQLite WAL file"
                    )
                )
            try:
                wal_fd = os.open(os.fspath(wal_path), ro_flags)
            except FileNotFoundError:
                wal_fd = -1
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise RetainedWALError(
                        ambiguous_sidecar_recovery_message(display_root, path, f"{wal_path.name} is a symlink")
                    ) from exc
                raise RetainedWALError(
                    ambiguous_sidecar_recovery_message(
                        display_root, path, f"cannot inspect {wal_path.name}: {type(exc).__name__}"
                    )
                ) from exc
            if wal_fd >= 0:
                try:
                    fd_stat = os.fstat(wal_fd)
                    if not stat.S_ISREG(fd_stat.st_mode):
                        raise RetainedWALError(
                            ambiguous_sidecar_recovery_message(display_root, path, f"{wal_path.name} is not a regular file")
                        )
                    if fd_stat.st_ino != wal_entry.st_ino or fd_stat.st_dev != wal_entry.st_dev:
                        raise RetainedWALError(
                            ambiguous_sidecar_recovery_message(
                                display_root, path, f"{wal_path.name} changed during inspection"
                            )
                        )
                    header_bytes = _pread_exact(wal_fd, 0, _WAL_HEADER_SIZE)
                except RetainedWALError:
                    raise
                except OSError as exc:
                    raise RetainedWALError(
                        ambiguous_sidecar_recovery_message(
                            display_root, path, f"cannot inspect {wal_path.name}: {type(exc).__name__}"
                        )
                    ) from exc
                finally:
                    os.close(wal_fd)
                wal_page_size = _verify_genuine_wal_file(display_root, path, wal_path, fd_stat.st_size, header_bytes)

        primary_hdr = get_db_hdr()
        if primary_hdr is not None:
            primary_is_wal, primary_page_size = primary_hdr
            if not primary_is_wal:
                raise RetainedWALError(
                    ambiguous_sidecar_recovery_message(
                        display_root, path, f"{wal_path.name} exists alongside non-WAL database"
                    )
                )
            if wal_page_size > 0 and primary_page_size > 0 and wal_page_size != primary_page_size:
                raise RetainedWALError(
                    ambiguous_sidecar_recovery_message(
                        display_root, path, f"{wal_path.name} page size does not match database"
                    )
                )

    shm_is_interrupted = False
    shm_path = path.with_name(path.name + "-shm")
    shm_entry = lstat_path(display_root, shm_path, context=f"cannot inspect {shm_path.name}")
    if shm_entry is not None:
        if stat.S_ISLNK(shm_entry.st_mode):
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(display_root, path, f"{shm_path.name} is a symlink")
            )
        if not stat.S_ISREG(shm_entry.st_mode):
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(display_root, path, f"{shm_path.name} is not a regular file")
            )
        if db_entry is not None and shm_entry.st_ino == db_entry.st_ino and shm_entry.st_dev == db_entry.st_dev:
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(display_root, path, f"{shm_path.name} aliases database file")
            )
        if _process_has_open_inode(display_root, path, shm_path, shm_entry.st_dev, shm_entry.st_ino):
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(display_root, path, f"{shm_path.name} is currently open in this process")
            )
        primary_hdr = get_db_hdr()
        allow_interrupted = bool(primary_hdr is not None and primary_hdr[0])
        expected_page_size = primary_hdr[1] if (primary_hdr is not None and primary_hdr[1] > 0) else 0
        if not allow_interrupted and (
            shm_entry.st_size < _WAL_INDEX_REGION_SIZE or shm_entry.st_size % _WAL_INDEX_REGION_SIZE != 0
        ):
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(
                    display_root, path, f"{shm_path.name} is not a recognized SQLite WAL index"
                )
            )
        try:
            shm_fd = os.open(os.fspath(shm_path), ro_flags)
        except FileNotFoundError:
            return False
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise RetainedWALError(
                    ambiguous_sidecar_recovery_message(display_root, path, f"{shm_path.name} is a symlink")
                ) from exc
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(
                    display_root, path, f"cannot inspect {shm_path.name}: {type(exc).__name__}"
                )
            ) from exc
        try:
            fd_stat = os.fstat(shm_fd)
            if not stat.S_ISREG(fd_stat.st_mode):
                raise RetainedWALError(
                    ambiguous_sidecar_recovery_message(display_root, path, f"{shm_path.name} is not a regular file")
                )
            if fd_stat.st_ino != shm_entry.st_ino or fd_stat.st_dev != shm_entry.st_dev:
                raise RetainedWALError(
                    ambiguous_sidecar_recovery_message(display_root, path, f"{shm_path.name} changed during inspection")
                )
            header_bytes = _pread_exact(shm_fd, 0, _WAL_INDEX_HEADER_SIZE * 2)
            shm_is_interrupted = _verify_genuine_wal_index_shm(
                display_root,
                path,
                shm_path,
                fd_stat.st_size,
                header_bytes,
                expected_page_size,
                shm_fd=shm_fd,
                allow_interrupted=allow_interrupted,
            )
        except RetainedWALError:
            raise
        except OSError as exc:
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(
                    display_root, path, f"cannot inspect {shm_path.name}: {type(exc).__name__}"
                )
            ) from exc
        finally:
            os.close(shm_fd)
    return shm_is_interrupted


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


def _verify_genuine_wal_index_shm(
    display_root: Path | None,
    path: Path,
    shm_path: Path,
    size: int,
    header_bytes: bytes,
    page_size: int,
    *,
    shm_fd: int | None = None,
    allow_interrupted: bool = False,
) -> bool:
    """Confirm shm_path is a genuine SQLite WAL-index (-shm) file before open/unlink.

    Refuses ambiguous regular files (including recognizable SQLite databases, arbitrary
    user files, short non-zero files, and uninitialized zero buffers beside non-WAL
    databases) fail-closed so unrelated stores sharing a directory are never modified.

    Returns True iff shm_path was accepted specifically as an interrupted SQLite
    WAL-index initialization (zero-filled initial region or valid region 0 plus
    zero-filled partial trailing region) when allow_interrupted is True.
    """
    if header_bytes[:16] == SQLITE_MAGIC:
        raise RetainedWALError(
            ambiguous_sidecar_recovery_message(display_root, path, f"{shm_path.name} is a SQLite database, not a WAL index")
        )
    if size >= _WAL_INDEX_REGION_SIZE and size % _WAL_INDEX_REGION_SIZE == 0 and len(header_bytes) >= _WAL_INDEX_HEADER_SIZE * 2:
        hdr1 = header_bytes[:_WAL_INDEX_HEADER_SIZE]
        hdr2 = header_bytes[_WAL_INDEX_HEADER_SIZE:_WAL_INDEX_HEADER_SIZE * 2]
        if _is_valid_wal_index_header(hdr1, page_size) or _is_valid_wal_index_header(hdr2, page_size):
            return False
    if allow_interrupted and shm_fd is not None and _is_interrupted_wal_index_shm(shm_fd, size, header_bytes, page_size):
        return True
    raise RetainedWALError(
        ambiguous_sidecar_recovery_message(display_root, path, f"{shm_path.name} is not a recognized SQLite WAL index")
    )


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
    target = _canonical_parent_target(display_root, path)
    has_sidecars = _check_sidecar_paths(display_root, target)
    entry = lstat_path(display_root, target, context="cannot inspect database path")
    if entry is None:
        if has_sidecars:
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(display_root, target, "orphan WAL sidecar files exist")
            )
        return False
    if stat.S_ISLNK(entry.st_mode):
        raise RetainedWALError(wal_recovery_message(display_root, target, "database path is a symlink"))
    if not stat.S_ISREG(entry.st_mode):
        raise RetainedWALError(wal_recovery_message(display_root, target, "database path is not a regular file"))
    if entry.st_size == 0:
        if has_sidecars:
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(
                    display_root, target, "orphan WAL sidecar files exist alongside empty database file"
                )
            )
        return False

    shm_is_interrupted = False
    if has_sidecars:
        shm_is_interrupted = _validate_existing_sidecars_before_open(display_root, target)
        if shm_is_interrupted and not convert:
            # Avoid letting a normal mode=rw probe extend/modify an interrupted -shm before
            # explicit exclusive WAL-without-shm conversion runs.
            return True

    conn: sqlite3.Connection | None = None
    try:
        rw_uri = f"file:{quote(str(target), safe='/')}?mode=rw"
        try:
            conn = _connect_live_sqlite(rw_uri, tracking_path=target, uri=True, timeout=0.0, isolation_level=None)
            conn.execute("PRAGMA busy_timeout=0")
            if shm_is_interrupted:
                lock_row = conn.execute("PRAGMA locking_mode=EXCLUSIVE").fetchone()
                if not lock_row or str(lock_row[0]).strip().lower() != "exclusive":
                    raise RetainedWALError(wal_recovery_message(display_root, target, "could not enter exclusive locking mode"))
            row = conn.execute("PRAGMA journal_mode").fetchone()
        except RetainedWALError:
            raise
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if ("locked" in msg or "busy" in msg) and not has_sidecars:
                # In WAL mode, PRAGMA journal_mode succeeds even under an active EXCLUSIVE writer
                # and sidecars exist on disk. A lock error before observing WAL with no sidecars
                # indicates an active DELETE EXCLUSIVE transaction; leave it undisturbed.
                return False
            raise RetainedWALError(wal_recovery_message(display_root, target, f"exclusive conversion failed: {exc}")) from exc
        except sqlite3.DatabaseError:
            if has_sidecars:
                raise RetainedWALError(
                    ambiguous_sidecar_recovery_message(
                        display_root, target, "orphan WAL sidecar files exist alongside invalid database file"
                    )
                )
            return False
        except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
            raise RetainedWALError(wal_recovery_message(display_root, target, f"exclusive conversion failed: {exc}")) from exc

        mode = str(row[0]).strip().lower() if row and row[0] is not None else ""
        if mode != "wal" and not has_sidecars:
            return False
        if not convert:
            return True

        # Convert in-place on this same SQLite-managed connection so SQLite deletes -wal/-shm cleanly.
        # Once WAL or WAL sidecars are observed, every conversion failure must abort fail-closed.
        try:
            if mode == "wal":
                conn.execute("BEGIN EXCLUSIVE")
                conn.execute("COMMIT")
                _checkpoint_and_switch_open_connection_to_delete(display_root, target, conn)
                if shm_is_interrupted:
                    _unlink_stale_shm_under_exclusive_lock(display_root, target, conn, allow_interrupted_shm=True)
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
    allow_interrupted_shm: bool = False,
) -> None:
    """Remove a genuine stale SQLite WAL-index (-shm) file while holding an exclusive DB lock.

    Under PRAGMA locking_mode=EXCLUSIVE, SQLite uses a heap WAL index (WAL-without-shm):
    it checkpoints and unlinks -wal and rewrites the DB header to DELETE without opening
    or unlinking any pre-existing -shm file left behind by a crash or read-only opener.
    Live on-demand opens (plugin DBs and workspace Kanban boards) also call this helper
    under BEGIN EXCLUSIVE when a DELETE-mode database still has a stale regular -shm
    sidecar with no -wal, or after exclusive WAL-without-shm recovery of an interrupted
    -shm initialization.

    Caller must hold an exclusive OS lock on path and have already verified DELETE mode.
    Refuses ambiguous files (including SQLite databases or arbitrary files placed at the
    -shm path) and acquires a non-blocking exclusive fcntl lock on -shm before unlinking
    so shared memory still pinned by an active reader is never removed.
    """
    wal_path = path.with_name(path.name + "-wal")
    if lstat_path(display_root, wal_path, context=f"cannot inspect {wal_path.name}") is not None:
        raise RetainedWALError(
            ambiguous_sidecar_recovery_message(
                display_root, path, f"{wal_path.name} exists alongside DELETE-mode database"
            )
        )
    shm_path = path.with_name(path.name + "-shm")
    shm_entry = lstat_path(display_root, shm_path, context=f"cannot inspect {shm_path.name}")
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
    if not allow_interrupted_shm and (
        shm_entry.st_size < _WAL_INDEX_REGION_SIZE or shm_entry.st_size % _WAL_INDEX_REGION_SIZE != 0
    ):
        raise RetainedWALError(
            ambiguous_sidecar_recovery_message(display_root, path, f"{shm_path.name} is not a recognized SQLite WAL index")
        )

    ps_row = conn.execute("PRAGMA page_size").fetchone()
    page_size = int(ps_row[0]) if ps_row and ps_row[0] is not None else 0

    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        shm_fd = os.open(os.fspath(shm_path), flags)
    except FileNotFoundError:
        return
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(display_root, path, f"{shm_path.name} is a symlink")
            ) from exc
        raise RetainedWALError(
            ambiguous_sidecar_recovery_message(
                display_root, path, f"cannot open stale {shm_path.name}: {type(exc).__name__}"
            )
        ) from exc
    try:
        fd_stat = os.fstat(shm_fd)
        if not stat.S_ISREG(fd_stat.st_mode):
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(display_root, path, f"{shm_path.name} is not a regular file")
            )
        if fd_stat.st_ino != shm_entry.st_ino or fd_stat.st_dev != shm_entry.st_dev:
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(display_root, path, f"{shm_path.name} changed during inspection")
            )
        try:
            header_bytes = _pread_exact(shm_fd, 0, _WAL_INDEX_HEADER_SIZE * 2)
        except OSError as exc:
            raise RetainedWALError(
                ambiguous_sidecar_recovery_message(
                    display_root, path, f"cannot inspect {shm_path.name}: {type(exc).__name__}"
                )
            ) from exc
        _verify_genuine_wal_index_shm(
            display_root,
            path,
            shm_path,
            fd_stat.st_size,
            header_bytes,
            page_size,
            shm_fd=shm_fd,
            allow_interrupted=allow_interrupted_shm,
        )
        if fcntl is not None:
            try:
                fcntl.lockf(shm_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EACCES):
                    raise RetainedWALError(
                        wal_recovery_message(display_root, path, f"{shm_path.name} is in use by an active reader")
                    ) from exc
                raise RetainedWALError(
                    wal_recovery_message(display_root, path, f"cannot lock stale {shm_path.name}: {type(exc).__name__}")
                ) from exc
        try:
            shm_path.unlink()
        except FileNotFoundError:
            return
        except OSError as exc:
            raise RetainedWALError(
                wal_recovery_message(display_root, path, f"cannot remove stale {shm_path.name}: {type(exc).__name__}")
            ) from exc
    finally:
        os.close(shm_fd)


def convert_wal_database_to_delete(display_root: Path | None, path: Path) -> None:
    """Convert a quiesced SQLite WAL database to DELETE mode using an exclusive lock."""
    shm_is_interrupted = _validate_existing_sidecars_before_open(display_root, path)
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
        if mode_before != "delete":
            _checkpoint_and_switch_open_connection_to_delete(display_root, path, conn)
        _unlink_stale_shm_under_exclusive_lock(
            display_root,
            path,
            conn,
            allow_interrupted_shm=(shm_is_interrupted and mode_before == "wal"),
        )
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
